import asyncio
import hashlib
import html
import json
import os
import tempfile
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp
import vk_api
from dotenv import load_dotenv

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import FSInputFile, InputMediaPhoto, InputMediaVideo
from aiohttp import web

load_dotenv()

PORT = int(os.getenv("PORT", "80"))

EDIT_POLL_SECONDS = int(os.getenv("EDIT_POLL_SECONDS", "300"))
EDIT_POLL_DEPTH = int(os.getenv("EDIT_POLL_DEPTH", "20"))

MAX_TG_UPLOAD_BYTES = 49 * 1024 * 1024
TG_MSG_LIMIT = 4096
TEXT_BUDGET_RESERVE = 96

MSK = timezone(timedelta(hours=3))

PREFIX = "VK_TOKEN_"
SUFFIXES = sorted(
    {key[len(PREFIX):] for key in os.environ if key.startswith(PREFIX) and len(key) > len(PREFIX)}
)

GROUPS = {}
for suffix in SUFFIXES:
    token = os.getenv(f"VK_TOKEN_{suffix}")
    group_id = os.getenv(f"VK_GROUP_ID_{suffix}")
    if not token or not group_id:
        print(f"[!] Для VK_TOKEN_{suffix} нет VK_GROUP_ID_{suffix} — пропускаю")
        continue
    chat_id = os.getenv(f"TELEGRAM_CHAT_ID_{suffix}") or os.getenv("TELEGRAM_CHAT_ID")
    tg_token = os.getenv(f"TELEGRAM_TOKEN_{suffix}")
    if not chat_id or not tg_token:
        print(f"[!] Для {suffix} нет TELEGRAM_TOKEN_{suffix} или chat_id — пропускаю")
        continue
    GROUPS[int(group_id)] = {
        "name": suffix,
        "token": token,
        "confirm": os.getenv(f"VK_CONFIRM_TOKEN_{suffix}") or "",
        "secret": os.getenv(f"VK_SECRET_{suffix}") or "",
        "tg_token": tg_token,
        "chat_id": int(chat_id),
        "bot": None,
    }

_vk_sessions = {}
_group_names = {}
_edit_cache = {}
_seen_events = {}


def get_vk(group_id):
    if group_id not in _vk_sessions:
        session = vk_api.VkApi(token=GROUPS[group_id]["token"])
        _vk_sessions[group_id] = session.get_api()
    return _vk_sessions[group_id]


def get_bot(cfg):
    if cfg["bot"] is None:
        cfg["bot"] = Bot(
            token=cfg["tg_token"],
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )
    return cfg["bot"]


async def tg_call(bot, func, **params):
    while True:
        try:
            return await func(**params)
        except TelegramRetryAfter as e:
            print(f"Лимит Telegram, ждём {e.retry_after} сек...")
            await asyncio.sleep(e.retry_after)
        except TelegramBadRequest as e:
            print("Ошибка Telegram:", e.message)
            return None


def esc(s):
    return html.escape(s or "")


def fmt_time(ts):
    try:
        return datetime.fromtimestamp(int(ts or 0), MSK).strftime("%d.%m.%Y %H:%M")
    except Exception:
        return "—"


def get_group_name(vk, group_id):
    gid = abs(group_id)
    if gid not in _group_names:
        try:
            resp = vk.groups.getById(group_id=gid)
            info = resp.get("groups", [{}])[0] if isinstance(resp, dict) and "groups" in resp else resp
            if isinstance(info, list):
                info = info[0]
            _group_names[gid] = info.get("name", f"Группа {gid}")
        except Exception:
            _group_names[gid] = f"Группа {gid}"
    return _group_names[gid]


def get_author(vk, from_id):
    if not from_id:
        return "неизвестен"
    if from_id > 0:
        try:
            u = vk.users.get(user_ids=from_id)[0]
            return f"{u['first_name']} {u['last_name']}"
        except Exception:
            return f"id{from_id}"
    return get_group_name(vk, from_id)


def photo_url(vk, photo):
    sizes = photo.get("sizes") or []
    if not sizes:
        try:
            key = photo.get("access_key", "")
            pid = f"{photo['owner_id']}_{photo['id']}" + (f"_{key}" if key else "")
            resp = vk.photos.getById(photos=pid)
            item = resp[0] if isinstance(resp, list) else resp["items"][0]
            sizes = item.get("sizes", [])
        except Exception:
            return None
    best = max(sizes, key=lambda s: s.get("width", 0) * s.get("height", 0))
    return best.get("url")


def video_file_url(vk, video):
    try:
        key = video.get("access_key", "")
        vid = f"{video['owner_id']}_{video['id']}" + (f"_{key}" if key else "")
        items = vk.video.get(videos=vid, count=1)["items"]
        if not items:
            return ""
        files = items[0].get("files") or {}
        for q in ("mp4_1080", "mp4_720", "mp4_480", "mp4_360", "mp4_240"):
            if files.get(q):
                return files[q]
        return ""
    except Exception:
        return ""


def doc_url(vk, doc):
    try:
        key = doc.get("access_key", "")
        did = f"{doc['owner_id']}_{doc['id']}" + (f"_{key}" if key else "")
        resp = vk.docs.getById(docs=did)
        item = resp[0] if isinstance(resp, list) else resp["items"][0]
        return item.get("url", "")
    except Exception:
        return ""


def media_counts(attachments):
    photos = videos = 0
    for att in attachments or []:
        t = att.get("type")
        if t in ("photo", "sticker"):
            photos += 1
        elif t == "video":
            videos += 1
    return photos, videos


def split_text(text, limit=4000):
    parts = []
    while len(text) > limit:
        cut = limit
        lt = text.rfind("<", 0, limit)
        gt = text.rfind(">", 0, limit)
        if lt > gt:
            cut = lt
        else:
            nl = text.rfind("\n", 0, limit)
            sp = text.rfind(" ", 0, limit)
            if nl < limit // 2 and sp < limit // 2:
                cut = limit
            elif nl > sp:
                cut = nl
            else:
                cut = sp
        parts.append(text[:cut])
        text = text[cut:].lstrip()
    parts.append(text)
    return parts


async def send_text(bot, chat_id, text):
    for part in split_text(text):
        await tg_call(bot, bot.send_message, chat_id=chat_id, text=part)


async def send_media(bot, chat_id, caption, items):
    # Используется только для комментариев и личных сообщений; посты медиа не пересылают
    async with aiohttp.ClientSession() as session:
        for start in range(0, len(items), 10):
            chunk = items[start:start + 10]
            downloaded = []
            for kind, url in chunk:
                try:
                    async with session.get(url, timeout=aiohttp.ClientTimeout(total=300)) as r:
                        if r.status != 200:
                            print(f"[!] Скачивание {kind} не удалось: HTTP {r.status}")
                            continue
                        data = await r.read()
                except Exception as e:
                    print(f"[!] Ошибка скачивания {kind}: {e}")
                    continue
                if not data or len(data) > MAX_TG_UPLOAD_BYTES:
                    if data:
                        print(f"[!] Файл {kind} слишком большой ({len(data)} байт), пропускаю")
                    continue
                ext = ".jpg" if kind == "photo" else ".mp4"
                fd, tmp = tempfile.mkstemp(prefix="vkmedia_", suffix=ext)
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                downloaded.append((kind, Path(tmp)))

            if not downloaded:
                continue

            cap = caption if start == 0 else None
            sent = False

            if len(downloaded) > 1:
                media = []
                for kind, p in downloaded:
                    if kind == "photo":
                        media.append(InputMediaPhoto(media=FSInputFile(p)))
                    else:
                        media.append(InputMediaVideo(media=FSInputFile(p)))
                if cap:
                    media[0].caption = cap
                sent = await tg_call(bot, bot.send_media_group, chat_id=chat_id, media=media) is not None

            if not sent:
                if len(downloaded) == 1:
                    kind, p = downloaded[0]
                    if kind == "photo":
                        await tg_call(bot, bot.send_photo, chat_id=chat_id,
                                      photo=FSInputFile(p), caption=cap)
                    else:
                        await tg_call(bot, bot.send_video, chat_id=chat_id,
                                      video=FSInputFile(p), caption=cap,
                                      supports_streaming=True)
                else:
                    print("[!] Медиагруппа не отправилась, шлю по одному")
                    for j, (kind, p) in enumerate(downloaded):
                        c = cap if j == 0 else None
                        if kind == "photo":
                            await tg_call(bot, bot.send_photo, chat_id=chat_id,
                                          photo=FSInputFile(p), caption=c)
                        else:
                            await tg_call(bot, bot.send_video, chat_id=chat_id,
                                          video=FSInputFile(p), caption=c,
                                          supports_streaming=True)

            for _, p in downloaded:
                p.unlink(missing_ok=True)


def _links_block(lines, obj, other):
    lines.append("")
    post_link = f"https://vk.com/wall{obj['owner_id']}_{obj['post_id']}"
    lines.append(f"🔗 Пост: {post_link}")
    lines.append(f"💬 Комментарий: {post_link}?reply={obj['id']}")
    if other:
        lines.append("📎 Медиа и ссылки:")
        lines += [f"• {esc(title)}{' — ' + url if url else ''}" for title, url in other]


def collect_media(vk, attachments):
    photos, videos, other = [], [], []
    for att in attachments or []:
        t = att.get("type")
        o = att.get(t) or {}
        if t == "photo":
            url = photo_url(vk, o)
            if url:
                photos.append(url)
        elif t == "sticker":
            imgs = o.get("images") or []
            if imgs:
                photos.append(imgs[-1]["url"])
        elif t == "video":
            direct = video_file_url(vk, o)
            if direct:
                videos.append(direct)
            else:
                player = o.get("player", "")
                title = o.get("title", "видео")
                other.append(("🎬 " + title, player))
        elif t == "doc":
            url = doc_url(vk, o)
            other.append(("📄 " + o.get("title", "документ"), url))
        elif t == "audio":
            other.append(("🎵 Аудио: " + o.get("artist", "") + " — " + o.get("title", ""), ""))
        elif t == "link":
            other.append(("🔗 " + o.get("title", "ссылка"), o.get("url", "")))
    return photos, videos, other


def build_post_message(vk, group_id, obj, edited_ts=None):
    post_id = obj.get("id")
    owner_id = obj.get("owner_id") or -abs(group_id)
    group_name = get_group_name(vk, group_id)
    author = get_author(vk, obj.get("from_id"))

    lines = [
        f"🆔 Пост #{post_id}",
        f"📢 Группа: {esc(group_name)}",
        f"👤 Автор: {esc(author)}",
    ]

    t = f"🕐 Время: {fmt_time(obj.get('date'))}"
    if edited_ts:
        t += f" (изменено {fmt_time(edited_ts)})"
    lines.append(t)

    lines.append(f"🔗 Пост: https://vk.com/wall{owner_id}_{post_id}")

    photos, videos = media_counts(obj.get("attachments"))
    parts = []
    if photos:
        parts.append(f"📷 Фото: {photos}")
    if videos:
        parts.append(f"🎬 Видео: {videos}")
    if parts:
        lines.append(" | ".join(parts))

    header = "\n".join(lines)

    text = (obj.get("text") or "").strip()
    if not text:
        return header

    budget = TG_MSG_LIMIT - TEXT_BUDGET_RESERVE - len(header) - 2
    if len(text) <= budget:
        return header + "\n\n" + text
    return header + "\n\n" + text[:budget].rstrip() + "..."


async def post_message(bot, chat_id, vk, group_id, obj):
    # Пост уходит одним текстовым сообщением, медиа не пересылаем
    await send_text(bot, chat_id, build_post_message(vk, group_id, obj))


async def comment_message(bot, chat_id, vk, group_id, obj, is_edit=False):
    group_name = get_group_name(vk, group_id)
    author = get_author(vk, obj.get("from_id"))
    photos, videos, other = collect_media(vk, obj.get("attachments"))

    head = "💬 <b>Комментарий обновлён</b>" if is_edit else "💬 <b>Комментарий</b>"
    lines = [
        head,
        f"📢 Группа: {esc(group_name)}",
        f"👤 Автор: {esc(author)}",
        f"🕐 Время: {fmt_time(obj.get('date'))}",
    ]
    _links_block(lines, obj, other)
    caption = "\n".join(lines)

    items = [("photo", u) for u in photos] + [("video", u) for u in videos]
    if items:
        await send_media(bot, chat_id, caption, items)
    else:
        await send_text(bot, chat_id, caption)
    if obj.get("text"):
        await send_text(bot, chat_id, "📝 Текст:\n\n" + obj["text"])


async def message_message(bot, chat_id, vk, group_id, obj):
    msg = obj.get("message", obj)
    group_name = get_group_name(vk, group_id)
    from_id = msg.get("from_id")
    author = get_author(vk, from_id)
    photos, videos, other = collect_media(vk, msg.get("attachments"))

    lines = [
        "✉️ <b>Сообщение в группу</b>",
        f"📢 Группа: {esc(group_name)}",
        f"👤 От: {esc(author)}",
        f"🕐 Время: {fmt_time(msg.get('date'))}",
        f"👤 Профиль: https://vk.com/id{from_id}",
    ]
    _links_block(lines, {}, other)
    caption = "\n".join(lines)

    items = [("photo", u) for u in photos] + [("video", u) for u in videos]
    if items:
        await send_media(bot, chat_id, caption, items)
    else:
        await send_text(bot, chat_id, caption)
    if msg.get("text"):
        await send_text(bot, chat_id, "📝 Текст:\n\n" + msg["text"])


async def user_event(bot, chat_id, vk, group_id, etype, obj):
    group_name = get_group_name(vk, group_id)
    user_id = obj.get("user_id")
    author = get_author(vk, user_id)
    link = f"https://vk.com/id{user_id}"

    texts = {
        "group_join": "👥 <b>Новый подписчик</b>",
        "group_leave": "👋 <b>Подписчик вышел</b>",
        "message_allow": "✅ <b>Разрешил сообщения</b>",
        "message_deny": "🚫 <b>Запретил сообщения</b>",
    }
    head = texts.get(etype, "👤 <b>Событие</b>")
    caption = f"{head}\n📢 Группа: {esc(group_name)}\n👤 {esc(author)}\n👤 Профиль: {link}"
    await send_text(bot, chat_id, caption)


def event_fingerprint(event):
    etype = event.get("type")
    obj = event.get("object", {})
    payload = {"g": event.get("group_id"), "t": etype}
    if etype == "wall_post_new":
        if obj.get("owner_id") is None or obj.get("id") is None:
            return None
        payload["o"] = f"{obj.get('owner_id')}_{obj.get('id')}"
    elif etype in ("wall_reply_new", "wall_reply_edit"):
        if obj.get("owner_id") is None or obj.get("id") is None:
            return None
        payload["o"] = f"{obj.get('owner_id')}_{obj.get('id')}"
    elif etype == "message_new":
        m = obj.get("message", obj)
        payload["o"] = m.get("id") or m.get("random_id") or f"{m.get('from_id')}_{m.get('date')}"
        if not payload["o"]:
            return None
    elif etype in ("group_join", "group_leave", "message_allow", "message_deny"):
        if obj.get("user_id") is None:
            return None
        payload["o"] = obj.get("user_id")
    else:
        return None
    return hashlib.md5(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def is_duplicate(event):
    fp = event_fingerprint(event)
    if fp is None:
        return False
    now = time.time()
    for k, ts in list(_seen_events.items()):
        if now - ts > 3600:
            del _seen_events[k]
    if fp in _seen_events:
        return True
    _seen_events[fp] = now
    return False


def sync_fetch_wall(vk, group_id, depth):
    gid = abs(group_id)
    try:
        return vk.wall.get(owner_id=-gid, count=depth, filter="all").get("items", [])
    except Exception as e:
        print(f"[!] Ошибка wall.get для {group_id}: {e}")
        return []


def _post_state(post):
    edited = post.get("edited") or 0
    text_hash = hashlib.md5((post.get("text") or "").encode()).hexdigest()
    return edited, text_hash


async def scan_group_edits(cfg, vk, group_id, announce):
    items = await asyncio.to_thread(sync_fetch_wall, vk, group_id, EDIT_POLL_DEPTH)
    for post in items:
        pid = post.get("id")
        if not pid:
            continue
        key = (group_id, pid)
        edited, th = _post_state(post)
        prev = _edit_cache.get(key)
        if prev is None:
            _edit_cache[key] = {"edited": edited, "hash": th}
            continue
        changed = (edited and edited != prev["edited"]) or (not edited and th != prev["hash"])
        _edit_cache[key].update(edited=edited, hash=th)
        if changed and announce:
            bot = get_bot(cfg)
            try:
                msg = build_post_message(vk, group_id, post, edited_ts=post.get("edited") or None)
                await send_text(bot, cfg["chat_id"], msg)
            except Exception:
                traceback.print_exc()


async def edit_poller():
    for group_id, cfg in GROUPS.items():
        try:
            vk = get_vk(group_id)
            await scan_group_edits(cfg, vk, group_id, announce=False)
        except Exception:
            traceback.print_exc()

    while True:
        await asyncio.sleep(EDIT_POLL_SECONDS)
        for group_id, cfg in GROUPS.items():
            try:
                vk = get_vk(group_id)
                await scan_group_edits(cfg, vk, group_id, announce=True)
            except Exception:
                traceback.print_exc()


async def handle_event(cfg, event):
    group_id = event.get("group_id")
    etype = event.get("type")
    obj = event.get("object", {})
    vk = get_vk(group_id)
    bot = get_bot(cfg)
    chat_id = cfg["chat_id"]

    if etype == "wall_post_new":
        await post_message(bot, chat_id, vk, group_id, obj)
    elif etype == "wall_reply_new":
        await comment_message(bot, chat_id, vk, obj.get("owner_id", group_id), obj)
    elif etype == "wall_reply_edit":
        await comment_message(bot, chat_id, vk, obj.get("owner_id", group_id), obj, is_edit=True)
    elif etype == "message_new":
        await message_message(bot, chat_id, vk, group_id, obj)
    elif etype in ("group_join", "group_leave", "message_allow", "message_deny"):
        await user_event(bot, chat_id, vk, group_id, etype, obj)


async def vk_callback(request):
    try:
        data = await request.json()
    except Exception:
        return web.Response(text="ok")

    group_id = data.get("group_id")
    cfg = GROUPS.get(group_id)
    if cfg is None:
        print(f"[!] Запрос от неизвестной группы {group_id}")
        return web.Response(text="ok")

    if data.get("type") == "confirmation":
        return web.Response(text=cfg["confirm"])

    if cfg["secret"] and data.get("secret") != cfg["secret"]:
        print(f"[!] Неверный secret для группы {group_id}")
        return web.Response(status=403, text="forbidden")

    try:
        if not is_duplicate(data):
            await handle_event(cfg, data)
    except Exception:
        traceback.print_exc()

    return web.Response(text="ok")


async def main():
    app = web.Application()
    app.router.add_post("/callback", vk_callback)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()

    print(f"[OK] Callback-сервер слушает порт {PORT}. Групп: {len(GROUPS)}")
    for gid, cfg in GROUPS.items():
        print(f"  {cfg['name']}: ВК {gid} -> бот ...{cfg['tg_token'][-6:]} -> чат {cfg['chat_id']}")
    print(f"[OK] Опрос правок постов: каждые {EDIT_POLL_SECONDS} сек, глубина {EDIT_POLL_DEPTH}")

    asyncio.create_task(edit_poller())

    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())


