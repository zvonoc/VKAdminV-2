import asyncio
import hashlib
import html
import json
import os
import tempfile
import time
import traceback
from datetime import datetime, timezone, timedelta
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

# Порт сервера: локально удобен 8080, на Amvera должен совпадать с containerPort
PORT = int(os.getenv("PORT", "80"))

# Настройки опроса правок постов (в Callback API ВК нет события wall_post_edit,
# поэтому правки ловим фоновым опросом wall.get)
EDIT_POLL_SECONDS = int(os.getenv("EDIT_POLL_SECONDS", "300"))
EDIT_POLL_DEPTH = int(os.getenv("EDIT_POLL_DEPTH", "20"))

# Лимит Telegram на размер загружаемого файла
MAX_TG_UPLOAD_BYTES = 49 * 1024 * 1024

# Лимит подписи у медиасообщений Telegram — 1024 символа.
# Держим запас, чтобы не поймать BadRequest.
CAPTION_LIMIT = 1000

# Московское время
MSK = timezone(timedelta(hours=3))

# Собираем группы из .env: перебираем все переменные вида VK_TOKEN_<ИМЯ>.
# ИМЯ может быть любым: VIRTUAL, PETERSBURG, MOSCOW, 1, 2, 3...
PREFIX = "VK_TOKEN_"
SUFFIXES = sorted(
    {key[len(PREFIX):] for key in os.environ if key.startswith(PREFIX) and len(key) > len(PREFIX)}
)

# Для каждой группы — свой бот и свой чат.
# TELEGRAM_CHAT_ID_<ИМЯ> — персональный чат группы.
# Если персонального нет, используется общий TELEGRAM_CHAT_ID (fallback).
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
        "bot": None,  # создаётся лениво
    }

_vk_sessions = {}
_group_names = {}

# Кэш правок постов: (group_id, post_id) -> {"edited": ts, "hash": md5}
_edit_cache = {}

# Дедупликация вебхуков: ВК при сбоях повторяет запросы, один пост может прийти дважды
_seen_events = {}


def get_vk(group_id):
    """Лениво создаёт сессию VK для группы (для API-запросов)."""
    if group_id not in _vk_sessions:
        session = vk_api.VkApi(token=GROUPS[group_id]["token"])
        _vk_sessions[group_id] = session.get_api()
    return _vk_sessions[group_id]


def get_bot(cfg):
    """Лениво создаёт Telegram-бота для конкретной группы."""
    if cfg["bot"] is None:
        cfg["bot"] = Bot(
            token=cfg["tg_token"],
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )
    return cfg["bot"]


async def tg_call(bot, func, **params):
    """Вызов метода Telegram с обработкой лимитов и ошибок."""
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


def fmt_ts(ts):
    """Unix-время -> '29.12.2024 19:20' по МСК."""
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(int(ts), tz=MSK).strftime("%d.%m.%Y %H:%M")
    except Exception:
        return ""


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
    """Прямая ссылка на mp4-файл (из поля files) или пустая строка.

    Прямые файлы ВК отдаёт не для всех роликов: для некоторых доступен
    только player — такое видео уедет ссылкой, это ограничение API.
    """
    try:
        key = video.get("access_key", "")
        vid = f"{video['owner_id']}_{video['id']}" + (f"_{key}" if key else "")
        items = vk.video.get(videos=vid, count=1)["items"]
        if not items:
            return ""
        files = items[0].get("files") or {}
        # от лучшего качества к худшему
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


def collect_media(vk, attachments):
    """Возвращает (фото, видео_с_прямой_ссылкой, прочее).

    Видео с прямой mp4-ссылкой едет в медиагруппу как InputMediaVideo;
    если файла нет (только player) — уходит ссылкой в блок ссылок.
    """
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


def split_text(text, limit=4000):
    """Режет длинный текст по границе абзаца/слова, не задевая HTML-теги."""
    parts = []
    while len(text) > limit:
        cut = limit
        lt = text.rfind("<", 0, limit)
        gt = text.rfind(">", 0, limit)
        if lt > gt:
            # не задеть незакрытый тег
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
    # Telegram принимает до 4096 символов на сообщение
    for part in split_text(text):
        await tg_call(bot, bot.send_message, chat_id=chat_id, text=part)


async def send_media(bot, chat_id, caption, items):
    """Отправляет фото и видео одной медиагруппой (чанками по 10).

    items — список кортежей ("photo", url) или ("video", url).
    Файлы скачиваются во временные файлы с уникальными именами, чтобы
    одновременные события не затирали друг друга.
    """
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
                    # фолбэк: если альбом не собрался, шлём по одному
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


def build_wall_caption(vk, group_id, obj, is_comment=False, is_edit=False):
    """Шапка в формате пользователя.

    Строки:
      1) Пост / Комментарий (+ пометка «обновлён»)
      2) Группа: ...
      3) Автор: ...
      4) Фото: N | Видео: M (только если медиа есть)
      5) Время: ... (изменено ...)
    Дальше — текст и ссылки отдельными частями.

    Возвращает (header, body, photos, videos):
      header  — шапка (короткая, всегда влезает в подпись);
      body    — текст поста + ссылки (может быть длинным).
    """
    group_name = get_group_name(vk, group_id)
    author = get_author(vk, obj.get("from_id"))
    photos, videos, other = collect_media(vk, obj.get("attachments"))

    label = "Комментарий" if is_comment else "Пост"
    if is_edit:
        label += " (обновлён)"

    lines = [label, f"Группа: {esc(group_name)}", f"Автор: {esc(author)}"]

    # строка с медиа
    media_bits = []
    if photos:
        media_bits.append(f"Фото: {len(photos)}")
    if videos:
        media_bits.append(f"Видео: {len(videos)}")
    if media_bits:
        lines.append(" | ".join(media_bits))

    # строка времени
    created = fmt_ts(obj.get("date"))
    edited = fmt_ts(obj.get("edited")) if obj.get("edited") else ""
    if is_comment and not created:
        created = fmt_ts(obj.get("reply_date") or obj.get("date"))
    time_line = f"Время: {created}" if created else "Время: —"
    if edited:
        time_line += f" (изменено {edited})"
    lines.append(time_line)

    header = "\n".join(lines)

    # тело: текст поста + ссылки
    body_parts = []
    text = esc(obj.get("text") or "")
    if text:
        body_parts.append(text)

    link_lines = []
    if is_comment:
        post_link = f"https://vk.com/wall{obj['owner_id']}_{obj['post_id']}"
        link_lines.append(f"🔗 Пост: {post_link}")
        link_lines.append(f"💬 Комментарий: {post_link}?reply={obj['id']}")
    elif obj.get("owner_id") and obj.get("id"):
        link_lines.append(f"🔗 Пост: https://vk.com/wall{obj['owner_id']}_{obj['id']}")
    for title, url in other:
        link_lines.append(f"• {esc(title)}{' — ' + url if url else ''}")
    if link_lines:
        body_parts.append("\n".join(link_lines))

    body = "\n\n".join(body_parts)
    return header, body, photos, videos


def build_message_caption(vk, group_id, msg):
    """Шапка для личного сообщения в сообществе."""
    group_name = get_group_name(vk, group_id)
    from_id = msg.get("from_id")
    author = get_author(vk, from_id)
    photos, videos, other = collect_media(vk, msg.get("attachments"))

    lines = [
        f"✉️ <b>Сообщение в группе {esc(group_name)}</b>",
        f"👤 От: {esc(author)}",
        f"👤 Профиль: https://vk.com/id{from_id}",
    ]
    if photos or videos:
        bits = []
        if photos:
            bits.append(f"Фото: {len(photos)}")
        if videos:
            bits.append(f"Видео: {len(videos)}")
        lines.append(" | ".join(bits))
    body_parts = []
    if msg.get("text"):
        body_parts.append(esc(msg["text"]))
    link_lines = [f"• {esc(title)}{' — ' + url if url else ''}" for title, url in other]
    if link_lines:
        body_parts.append("\n".join(link_lines))
    return "\n".join(lines), "\n\n".join(body_parts), photos, videos


async def deliver(bot, chat_id, header, body, photos, videos):
    """Первое сообщение — шапка (+ медиа в подписи), текст и ссылки — следом.

    Если шапка+текст влезают в лимит подписи (1000 симв.) — всё одним
    сообщением. Если нет — в подписи только шапка, текст и ссылки уходят
    следующим сообщением.
    """
    combined = header + ("\n\n" + body if body else "")
    if len(combined) <= CAPTION_LIMIT:
        # всё одним сообщением
        if photos or videos:
            items = [("photo", u) for u in photos] + [("video", u) for u in videos]
            await send_media(bot, chat_id, combined, items)
        else:
            await send_text(bot, chat_id, combined)
        return

    # не влезает: подпись = только шапка, тело — следующим сообщением
    if photos or videos:
        items = [("photo", u) for u in photos] + [("video", u) for u in videos]
        await send_media(bot, chat_id, header, items)
    else:
        await send_text(bot, chat_id, header)
    if body:
        await send_text(bot, chat_id, body)


async def post_message(bot, chat_id, vk, group_id, obj, is_edit=False):
    header, body, photos, videos = build_wall_caption(vk, group_id, obj, is_comment=False, is_edit=is_edit)
    await deliver(bot, chat_id, header, body, photos, videos)


async def comment_message(bot, chat_id, vk, group_id, obj, is_edit=False):
    header, body, photos, videos = build_wall_caption(vk, group_id, obj, is_comment=True, is_edit=is_edit)
    await deliver(bot, chat_id, header, body, photos, videos)


async def message_message(bot, chat_id, vk, group_id, obj):
    # В новых версиях API сообщение вложено в ключ "message"
    msg = obj.get("message", obj)
    header, body, photos, videos = build_message_caption(vk, group_id, msg)
    await deliver(bot, chat_id, header, body, photos, videos)


async def user_event(bot, chat_id, vk, group_id, etype, obj):
    """События подписчиков: вступил/вышел/разрешил или запретил сообщения."""
    group_name = get_group_name(vk, group_id)
    user_id = obj.get("user_id")
    author = get_author(vk, user_id)
    link = f"https://vk.com/id{user_id}"

    texts = {
        "group_join": "👥 Подписчик добавился",
        "group_leave": "👋 Подписчик вышел",
        "message_allow": "✅ Разрешил сообщения",
        "message_deny": "🚫 Запретил сообщения",
    }
    head = texts.get(etype, "👤 Событие")
    caption = f"{head}\nГруппа: {esc(group_name)}\nАвтор: {esc(author)}\nПрофиль: {link}"
    await deliver(bot, chat_id, caption, "", [], [])


def event_fingerprint(event):
    """Идентификатор события для дедупликации; None — если сравнить нельзя."""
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
    """Глушит повтор вебхука в течение часа."""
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
    """Синхронный запрос последних постов (выполняется в отдельном потоке)."""
    gid = abs(group_id)
    try:
        # filter="all" — ловим и посты группы, и посты участников
        return vk.wall.get(owner_id=-gid, count=depth, filter="all").get("items", [])
    except Exception as e:
        print(f"[!] Ошибка wall.get для {group_id}: {e}")
        return []


def _post_state(post):
    edited = post.get("edited") or 0
    text_hash = hashlib.md5((post.get("text") or "").encode()).hexdigest()
    return edited, text_hash


async def scan_group_edits(cfg, vk, group_id, announce):
    """Сравнивает состояние постов с кэшем; при изменении шлёт обновлённый пост."""
    items = await asyncio.to_thread(sync_fetch_wall, vk, group_id, EDIT_POLL_DEPTH)
    for post in items:
        pid = post.get("id")
        if not pid:
            continue
        key = (group_id, pid)
        edited, th = _post_state(post)
        prev = _edit_cache.get(key)
        if prev is None:
            # первое знакомство с постом — только запоминаем
            _edit_cache[key] = {"edited": edited, "hash": th}
            continue
        changed = (edited and edited != prev["edited"]) or (not edited and th != prev["hash"])
        _edit_cache[key].update(edited=edited, hash=th)
        if changed and announce:
            bot = get_bot(cfg)
            try:
                await post_message(bot, cfg["chat_id"], vk, group_id, post, is_edit=True)
            except Exception:
                traceback.print_exc()


async def edit_poller():
    """Фоновый опрос стены на правки постов."""
    # первичный проход: запоминаем текущее состояние без отправки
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
    """Точка входа для Callback API ВКонтакте."""
    try:
        data = await request.json()
    except Exception:
        return web.Response(text="ok")

    group_id = data.get("group_id")
    cfg = GROUPS.get(group_id)
    if cfg is None:
        print(f"[!] Запрос от неизвестной группы {group_id}")
        return web.Response(text="ok")

    # Первая проверка адреса: ВК ждёт строку подтверждения
    if data.get("type") == "confirmation":
        return web.Response(text=cfg["confirm"])

    # Защита от подделки запросов
    if cfg["secret"] and data.get("secret") != cfg["secret"]:
        print(f"[!] Неверный secret для группы {group_id}")
        return web.Response(status=403, text="forbidden")

    try:
        if not is_duplicate(data):
            await handle_event(cfg, data)
    except Exception:
        traceback.print_exc()

    # Обязательно "ok", иначе ВК будет повторять запрос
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

    # фоновая задача опроса правок
    asyncio.create_task(edit_poller())

    await asyncio.Event().wait()  # держим сервер живым навсегда


if __name__ == "__main__":
    asyncio.run(main())


