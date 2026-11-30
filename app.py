import asyncio
import hashlib
import html
import json
import os
import tempfile
import time
import traceback
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp
import vk_api
from dotenv import load_dotenv

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiohttp import web

load_dotenv()

PORT = int(os.getenv("PORT", "80"))

MAX_TG_UPLOAD_BYTES = 49 * 1024 * 1024
TG_MSG_LIMIT = 4096
TEXT_BUDGET_RESERVE = 96
TRUNCATE_MARK = " >>>"

CACHE_MAX = 500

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
_seen_events = {}

# Кэш комментариев: нужен, чтобы показать текст удалённого/восстановленного
# комментария — VK присылает удаление без содержимого.
_comment_cache = OrderedDict()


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


def _media_line(attachments):
    photos, videos = media_counts(attachments)
    return _counts_line(photos, videos)


def _counts_line(photos, videos):
    parts = []
    if photos:
        parts.append(f"📷 Фото: {photos}")
    if videos:
        parts.append(f"🎬 Видео: {videos}")
    return " | ".join(parts)


def split_text(text, limit=TG_MSG_LIMIT):
    # Цепочка сообщений: первый кусок заканчивается " >>>",
    # каждый следующий начинается с ">>> " (и тоже заканчивается " >>>",
    # если за ним есть ещё). Рез — по пробелу/переводу строки,
    # html-сущности (&amp; и т.п.) не рвём.
    if len(text) <= limit:
        return [text]
    cap = limit - 8  # запас под оба маркера
    chunks = []
    rest = text
    while True:
        if len(rest) <= cap:
            chunks.append(rest)
            break
        cut = cap
        amp = rest.rfind("&", 0, cap)
        if amp != -1 and ";" not in rest[amp:cap]:
            cut = amp
        else:
            nl = rest.rfind("\n", 0, cap)
            sp = rest.rfind(" ", 0, cap)
            if nl < cap // 2 and sp < cap // 2:
                cut = cap
            elif nl > sp:
                cut = nl
            else:
                cut = sp
        chunks.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    out = []
    total = len(chunks)
    for i, ch in enumerate(chunks):
        s = ">>> " + ch if i > 0 else ch
        if i < total - 1:
            s += TRUNCATE_MARK
        out.append(s)
    return out


async def send_text(bot, chat_id, text):
    for part in split_text(text):
        await tg_call(bot, bot.send_message, chat_id=chat_id, text=part)


async def send_media(bot, chat_id, caption, items):
    # Используется только для личных сообщений группы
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
                        item = InputMediaPhoto(media=FSInputFile(p), caption=cap)
                    else:
                        item = InputMediaVideo(media=FSInputFile(p), caption=cap)
                    media.append(item)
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
    # Блок ссылок для личных сообщений; для событий стены post_id обычно отсутствует
    lines.append("")
    if obj.get("post_id") is not None and obj.get("id") is not None:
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


def _fit_text(header, text):
    # Шапка + текст одним куском; переполнение обрабатывает send_text (цепочка >>>)
    text = (text or "").strip()
    if not text:
        return header
    return header + "\n\n" + text


def build_post_message(vk, group_id, obj):
    post_id = obj.get("id")
    owner_id = obj.get("owner_id") or -abs(group_id)
    group_name = esc(get_group_name(vk, group_id))
    author = esc(get_author(vk, obj.get("from_id")))

    lines = [
        f"🆔 Пост #{post_id}",
        f"📢 Группа: {group_name}",
        f"👤 Автор: {author}",
        f"🕐 Время: {fmt_time(obj.get('date'))}",
        f"🔗 Пост: https://vk.com/wall{owner_id}_{post_id}",
    ]

    mline = _media_line(obj.get("attachments"))
    if mline:
        lines.append(mline)

    header = "\n".join(lines)

    body = esc((obj.get("text") or "").strip())

    copy = (obj.get("copy_history") or [None])[-1]
    if copy:
        src_owner = copy.get("owner_id") or copy.get("from_id") or 0
        src_id = copy.get("id")
        src_author = esc(get_author(vk, copy.get("from_id") or copy.get("owner_id")))
        block = f"🔁 Пересланный пост от {src_author}\n🔗 https://vk.com/wall{src_owner}_{src_id}"
        rtext = esc((copy.get("text") or "").strip())
        if rtext:
            block += "\n\n" + rtext
        body = (body + "\n\n" + block).strip() if body else block

    return _fit_text(header, body)


async def post_message(bot, chat_id, vk, group_id, obj):
    # Пост уходит одним текстовым сообщением, медиа не пересылаем
    await send_text(bot, chat_id, build_post_message(vk, group_id, obj))


def cache_comment(obj, group_id):
    key = (obj.get("owner_id"), obj.get("id"))
    photos, videos = media_counts(obj.get("attachments"))
    _comment_cache[key] = {
        "from_id": obj.get("from_id"),
        "date": obj.get("date"),
        "text": (obj.get("text") or "").strip(),
        "post_id": obj.get("post_id"),
        "owner_id": obj.get("owner_id") if obj.get("owner_id") is not None else -abs(group_id),
        "photos": photos,
        "videos": videos,
    }
    while len(_comment_cache) > CACHE_MAX:
        _comment_cache.popitem(last=False)


def deleter_label(vk, deleter_id, author_id):
    if not deleter_id:
        return None
    if author_id and deleter_id == author_id:
        return "сам автор"
    return esc(get_author(vk, deleter_id))


def build_comment_message(vk, group_id, obj, action, cached=None):
    # action: new | edit | delete | restore
    comment_id = obj.get("id")

    post_owner = obj.get("owner_id")
    if post_owner is None and cached:
        post_owner = cached.get("owner_id")
    if post_owner is None:
        post_owner = -abs(group_id)

    post_id = obj.get("post_id")
    if post_id is None and cached:
        post_id = cached.get("post_id")

    post_link = f"https://vk.com/wall{post_owner}_{post_id}" if post_id is not None else None
    comment_link = f"{post_link}?reply={comment_id}" if post_link and comment_id is not None else None

    from_id = obj.get("from_id")
    if from_id is None and cached:
        from_id = cached.get("from_id")

    group_name = esc(get_group_name(vk, group_id))
    author = esc(get_author(vk, from_id)) if from_id else "неизвестен"

    if action in ("new", "edit"):
        first = f"💬 Комментарий #{comment_id}"
        date = obj.get("date")
        edited = obj.get("edited") if action == "edit" else None
    else:
        verb = "удалён" if action == "delete" else "восстановлен"
        icon = "🗑" if action == "delete" else "♻️"
        first = f"{icon} Комментарий #{comment_id} {verb}"
        date = (cached or {}).get("date")

    lines = [first]
    if post_id is not None:
        lines.append(f"🆔 Пост #{post_id}")
    lines.append(f"📢 Группа: {group_name}")
    lines.append(f"👤 Автор: {author}")

    if action == "edit":
        t = fmt_time(date)
        if edited:
            t += f" (изменено {fmt_time(edited)})"
        lines.append(f"🕐 Время: {t}")
    elif date:
        lines.append(f"🕐 Время: {fmt_time(date)}")

    if post_link:
        lines.append(f"🔗 Пост: {post_link}")
    if comment_link:
        lines.append(f"💬 Комментарий: {comment_link}")

    if action == "delete":
        label = deleter_label(vk, obj.get("deleter_id"), from_id)
        if label:
            lines.append(f"🗑 Удалил: {label}")

    if action in ("new", "edit"):
        mline = _media_line(obj.get("attachments"))
        if mline:
            lines.append(mline)
        text = esc((obj.get("text") or "").strip())
    else:
        if action == "restore" and cached:
            mline = _counts_line(cached.get("photos", 0), cached.get("videos", 0))
            if mline:
                lines.append(mline)
        if action == "delete":
            text = (cached or {}).get("text", "")
            text = esc(text).strip() if cached else ""
            if not text:
                text = "Текст неизвестен — комментария не было в кэше."
        else:
            raw = (cached or {}).get("text") or (obj.get("text") or "")
            text = esc(raw).strip() or "Текст неизвестен."

    header = "\n".join(lines)
    return _fit_text(header, text)


async def comment_message(bot, chat_id, vk, group_id, obj, action, cached=None):
    await send_text(bot, chat_id, build_comment_message(vk, group_id, obj, action, cached))


async def message_message(bot, chat_id, vk, group_id, obj):
    msg = obj.get("message", obj)
    group_name = get_group_name(vk, group_id)
    from_id = msg.get("from_id")
    author = get_author(vk, from_id)
    photos, videos, other = collect_media(vk, msg.get("attachments"))

    lines = [
        "✉️ Сообщение в группу",
        f"📢 Группа: {esc(group_name)}",
        f"👤 Автор: {esc(author)}",
        f"🕐 Время: {fmt_time(msg.get('date'))}",
    ]
    if other:
        lines.append("📎 Медиа и ссылки:")
        lines += [f"• {esc(title)}{' — ' + url if url else ''}" for title, url in other]
    header = "\n".join(lines)

    items = [("photo", u) for u in photos] + [("video", u) for u in videos]
    if items:
        # Медиа пересылаем файлами, шапка — подписью к первому
        await send_media(bot, chat_id, header, items)
        text = esc((msg.get("text") or "").strip())
        if text:
            await send_text(bot, chat_id, text)
    else:
        text = esc((msg.get("text") or "").strip())
        full = header + ("\n\n" + text if text else "")
        await send_text(bot, chat_id, full)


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
    elif etype in ("wall_reply_new", "wall_reply_edit", "wall_reply_delete", "wall_reply_restore"):
        if obj.get("owner_id") is None or obj.get("id") is None:
            return None
        # Для правок добавляем время правки: два разных edit по одному комментарию
        # не должны склеиваться в дубль
        if etype == "wall_reply_edit" and obj.get("edited"):
            payload["o"] = f"{obj.get('owner_id')}_{obj.get('id')}_{obj.get('edited')}"
        else:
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


async def handle_event(cfg, event):
    group_id = event.get("group_id")
    etype = event.get("type")
    obj = event.get("object", {})
    vk = get_vk(group_id)
    bot = get_bot(cfg)
    chat_id = cfg["chat_id"]

    if etype == "wall_post_new":
        await post_message(bot, chat_id, vk, group_id, obj)
    elif etype in ("wall_reply_new", "wall_reply_edit"):
        action = "edit" if etype == "wall_reply_edit" else "new"
        await comment_message(bot, chat_id, vk, group_id, obj, action)
        cache_comment(obj, group_id)
    elif etype in ("wall_reply_delete", "wall_reply_restore"):
        action = "delete" if etype == "wall_reply_delete" else "restore"
        key = (obj.get("owner_id"), obj.get("id"))
        cached = _comment_cache.get(key)
        if action == "restore" and cached is not None:
            _comment_cache.move_to_end(key)
        await comment_message(bot, chat_id, vk, group_id, obj, action, cached)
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

    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())


