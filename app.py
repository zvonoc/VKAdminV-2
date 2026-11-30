import asyncio
import hashlib
import html
import itertools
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
from aiogram.types import FSInputFile, InputMediaPhoto, InputMediaVideo
from aiohttp import web

load_dotenv()

PORT = int(os.getenv("PORT", "80"))

MAX_TG_UPLOAD_BYTES = 49 * 1024 * 1024
TG_MSG_LIMIT = 4096
TEXT_BUDGET_RESERVE = 96
TRUNCATE_MARK = " >>>"
REPLY_PREFIX = ">>> "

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

# Карта reply: message_id в Telegram -> {"group_id", "peer_id"}.
# По ней reply на уведомление о ЛС превращается в ответ в VK.
_reply_map = OrderedDict()

# Счётчик random_id для messages.send (защита от дублей отправки)
_random_ids = itertools.count(int(time.time() * 1000) % 2**31)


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


def _chunk(text, limit):
    # Режет текст на куски не длиннее limit: по пробелу/переводу строки.
    # Разделитель остаётся в куске — на стыках ничего не теряется.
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
        if cut < limit and text[cut] in (" ", "\n"):
            cut += 1
        parts.append(text[:cut])
        text = text[cut:]
    if text:
        parts.append(text)
    return parts


def fit_chain(text, first_limit=TG_MSG_LIMIT - TEXT_BUDGET_RESERVE):
    # Цепочка сообщений: не последнее заканчивается на " >>>",
    # каждое продолжение начинается с ">>> ".
    text = (text or "").strip()
    cont_limit = first_limit - len(REPLY_PREFIX)
    if len(text) <= first_limit:
        return [text] if text else []
    head_chunks = _chunk(text, first_limit)
    parts = [head_chunks[0] + TRUNCATE_MARK]
    rest = "".join(head_chunks[1:])
    if rest:
        subs = _chunk(rest, cont_limit)
        for i, c in enumerate(subs):
            body = REPLY_PREFIX + c
            if i < len(subs) - 1:
                body += TRUNCATE_MARK
            parts.append(body)
    return parts


async def send_text(bot, chat_id, text):
    # Универсальный отправщик текста цепочкой ">>>"
    for part in fit_chain(text):
        await tg_call(bot, bot.send_message, chat_id=chat_id, text=part)


async def send_media(bot, chat_id, caption, items):
    # Пересылает фото/видео файлами; возвращает id отправленных сообщений
    sent_ids = []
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
                res = await tg_call(bot, bot.send_media_group, chat_id=chat_id, media=media)
                if res:
                    sent_ids += [m.message_id for m in res]
                sent = res is not None

            if not sent:
                if len(downloaded) == 1:
                    kind, p = downloaded[0]
                    if kind == "photo":
                        res = await tg_call(bot, bot.send_photo, chat_id=chat_id,
                                            photo=FSInputFile(p), caption=cap)
                    else:
                        res = await tg_call(bot, bot.send_video, chat_id=chat_id,
                                            video=FSInputFile(p), caption=cap,
                                            supports_streaming=True)
                    if res:
                        sent_ids.append(res.message_id)
                else:
                    print("[!] Медиагруппа не отправилась, шлю по одному")
                    for j, (kind, p) in enumerate(downloaded):
                        c = cap if j == 0 else None
                        if kind == "photo":
                            res = await tg_call(bot, bot.send_photo, chat_id=chat_id,
                                                photo=FSInputFile(p), caption=c)
                        else:
                            res = await tg_call(bot, bot.send_video, chat_id=chat_id,
                                                video=FSInputFile(p), caption=c,
                                                supports_streaming=True)
                        if res:
                            sent_ids.append(res.message_id)

            for _, p in downloaded:
                p.unlink(missing_ok=True)
    return sent_ids


def _links_block(lines, obj, other):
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

    return header + "\n\n" + body if body else header


async def post_message(bot, chat_id, vk, group_id, obj):
    # Пост уходит одним текстом (с цепочкой >>>, если длинный), медиа не пересылаем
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
    return header + "\n\n" + text if text else header


async def comment_message(bot, chat_id, vk, group_id, obj, action):
    await send_text(bot, chat_id, build_comment_message(vk, group_id, obj, action))


def vk_send_text(vk, peer_id, text):
    # Отправка от имени сообщества; длинный текст — несколькими сообщениями
    text = (text or "").strip()
    if not text:
        return
    for part in _chunk(text, 4000):
        vk.messages.send(
            peer_id=peer_id,
            message=part,
            random_id=next(_random_ids),
        )


async def message_message(bot, chat_id, vk, group_id, obj):
    msg = obj.get("message", obj)
    peer_id = msg.get("peer_id") or msg.get("from_id")
    author = get_author(vk, msg.get("from_id"))
    group_name = get_group_name(vk, group_id)
    photos, videos, other = collect_media(vk, msg.get("attachments"))

    lines = [
        "✉️ Сообщение в группу",
        f"📢 Группа: {esc(group_name)}",
        f"👤 Автор: {esc(author)}",
        f"🕐 Время: {fmt_time(msg.get('date'))}",
    ]
    if other:
        lines.append("")
        lines.append("📎 Медиа и ссылки:")
        lines += [f"• {esc(title)}{' — ' + url if url else ''}" for title, url in other]
    header = "\n".join(lines)

    text = esc((msg.get("text") or "").strip())
    sent_ids = []

    if photos or videos:
        items = [("photo", u) for u in photos] + [("video", u) for u in videos]
        sent_ids += await send_media(bot, chat_id, header, items)
        if text:
            for part in fit_chain(text):
                m = await tg_call(bot, bot.send_message, chat_id=chat_id, text=part)
                if m:
                    sent_ids.append(m.message_id)
    elif text:
        for part in fit_chain(header + "\n\n" + text):
            m = await tg_call(bot, bot.send_message, chat_id=chat_id, text=part)
            if m:
                sent_ids.append(m.message_id)
    else:
        m = await tg_call(bot, bot.send_message, chat_id=chat_id, text=header)
        if m:
            sent_ids.append(m.message_id)

    # Запоминаем все сообщения уведомления: reply на любое из них = ответ в VK
    for mid in sent_ids:
        _reply_map[mid] = {"group_id": group_id, "peer_id": peer_id}
    while len(_reply_map) > CACHE_MAX:
        _reply_map.popitem(last=False)


async def handle_tg_reply(cfg, msg):
    info = _reply_map.get(msg.reply_to_message.message_id)
    if info is None:
        return  # это не уведомление о ЛС (пост/комментарий) — игнорируем

    bot = get_bot(cfg)
    text = (msg.text or "").strip()
    if not text:
        await tg_call(bot, bot.send_message, chat_id=cfg["chat_id"],
                      reply_to_message_id=msg.message_id,
                      text="⚠️ Отправить в VK можно только текстом.")
        return

    try:
        vk = get_vk(info["group_id"])
        vk_send_text(vk, info["peer_id"], text)
        await tg_call(bot, bot.send_message, chat_id=cfg["chat_id"],
                      reply_to_message_id=msg.message_id,
                      text="✅ Отправлено в VK")
    except Exception as e:
        traceback.print_exc()
        await tg_call(bot, bot.send_message, chat_id=cfg["chat_id"],
                      reply_to_message_id=msg.message_id,
                      text=f"⚠️ Не отправилось: {esc(str(e))}")


async def reply_watcher(cfg):
    # Long polling Telegram: ловим reply на уведомления о ЛС
    bot = get_bot(cfg)
    offset = None
    first = True
    print(f"[OK] Слежу за ответами в Telegram: чат {cfg['chat_id']} "
          f"(бот ...{cfg['tg_token'][-6:]})")
    while True:
        try:
            updates = await bot.get_updates(offset=offset, timeout=25,
                                            allowed_updates=["message"])
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after)
            continue
        except Exception as e:
            print("Ошибка Telegram polling:", e)
            await asyncio.sleep(5)
            continue
        if not updates:
            continue
        offset = updates[-1].update_id + 1
        if first:
            # Накопившиеся до старта апдейты не обрабатываем
            first = False
            continue
        for upd in updates:
            msg = upd.message
            if not msg or not msg.reply_to_message or not msg.text:
                continue
            try:
                await handle_tg_reply(cfg, msg)
            except Exception:
                traceback.print_exc()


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
        await send_text(bot, chat_id, build_comment_message(vk, group_id, obj, action, cached))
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
        asyncio.create_task(reply_watcher(cfg))

    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())



