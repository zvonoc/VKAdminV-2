import asyncio
import html
import os
import traceback
from pathlib import Path

import aiohttp
import vk_api
from dotenv import load_dotenv

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import FSInputFile, InputMediaPhoto
from aiohttp import web

load_dotenv()

# Порт сервера: локально удобен 8080, на Amvera должен совпадать с containerPort
PORT = int(os.getenv("PORT", "80"))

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


def video_url(vk, video):
    try:
        key = video.get("access_key", "")
        vid = f"{video['owner_id']}_{video['id']}" + (f"_{key}" if key else "")
        items = vk.video.get(videos=vid, count=1)["items"]
        return items[0].get("player", "") if items else ""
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
    photos, other = [], []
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
            url = video_url(vk, o)
            if url:
                other.append(("🎬 Видео", url))
        elif t == "doc":
            url = doc_url(vk, o)
            other.append(("📄 " + o.get("title", "документ"), url))
        elif t == "audio":
            other.append(("🎵 Аудио: " + o.get("artist", "") + " — " + o.get("title", ""), ""))
        elif t == "link":
            other.append(("🔗 " + o.get("title", "ссылка"), o.get("url", "")))
    return photos, other


async def send_text(bot, chat_id, text):
    # Telegram принимает до 4096 символов на сообщение
    for i in range(0, len(text), 4000):
        await tg_call(bot, bot.send_message, chat_id=chat_id, text=text[i:i + 4000])


async def send_media(bot, chat_id, caption, photo_urls):
    """Отправляет медиа с подписью."""
    async with aiohttp.ClientSession() as session:
        for start in range(0, len(photo_urls), 10):
            chunk = photo_urls[start:start + 10]
            downloaded = []
            for i, url in enumerate(chunk):
                try:
                    async with session.get(url) as r:
                        data = await r.read()
                except Exception:
                    continue
                path = Path(f"ph{i}.jpg")
                path.write_bytes(data)
                downloaded.append(path)

            if not downloaded:
                continue

            cap = caption if start == 0 else None
            if len(downloaded) == 1:
                # Telegram не принимает альбом из одного фото
                await tg_call(bot, bot.send_photo, chat_id=chat_id,
                              photo=FSInputFile(downloaded[0]), caption=cap)
            else:
                media = [InputMediaPhoto(media=FSInputFile(p)) for p in downloaded]
                if cap:
                    media[0].caption = cap
                await tg_call(bot, bot.send_media_group, chat_id=chat_id, media=media)

            for p in downloaded:
                p.unlink(missing_ok=True)


def _links_block(lines, is_comment, obj, other):
    """Все ссылки — единым блоком в самом низу."""
    lines.append("")
    if is_comment:
        post_link = f"https://vk.com/wall{obj['owner_id']}_{obj['post_id']}"
        lines.append(f"🔗 Пост: {post_link}")
        lines.append(f"💬 Комментарий: {post_link}?reply={obj['id']}")
    elif obj.get("owner_id") and obj.get("id"):
        lines.append(f"🔗 Пост: https://vk.com/wall{obj['owner_id']}_{obj['id']}")
    if other:
        lines.append("📎 Медиа и ссылки:")
        lines += [f"• {esc(title)}{' — ' + url if url else ''}" for title, url in other]


def build_wall_caption(vk, group_id, obj, is_comment=False):
    """Шапка для постов и комментариев: инфа сверху, ссылки внизу."""
    group_name = get_group_name(vk, group_id)
    author = get_author(vk, obj.get("from_id"))
    photos, other = collect_media(vk, obj.get("attachments"))

    if is_comment:
        lines = [f"💬 <b>Комментарий в группе {esc(group_name)}</b>",
                 f"👤 Автор: {esc(author)}"]
    else:
        lines = [f"📢 <b>{esc(group_name)}</b>",
                 f"👤 Автор: {esc(author)}"]
    _links_block(lines, is_comment, obj, other)
    return "\n".join(lines), photos


def build_message_caption(vk, group_id, msg):
    """Шапка для личного сообщения в сообществе."""
    group_name = get_group_name(vk, group_id)
    from_id = msg.get("from_id")
    author = get_author(vk, from_id)
    photos, other = collect_media(vk, msg.get("attachments"))

    lines = [
        f"✉️ <b>Сообщение в группе {esc(group_name)}</b>",
        f"👤 От: {esc(author)}",
        f"👤 Профиль: https://vk.com/id{from_id}",
    ]
    _links_block(lines, is_comment=False, obj={}, other=other)
    return "\n".join(lines), photos


async def deliver(bot, chat_id, caption, photos, text):
    """Два сообщения: сначала медиа со всей информацией, потом текст."""
    if photos:
        await send_media(bot, chat_id, caption, photos)
    else:
        await send_text(bot, chat_id, caption)
    if text:
        await send_text(bot, chat_id, "📝 Текст:\n\n" + text)


async def post_message(bot, chat_id, vk, group_id, obj):
    caption, photos = build_wall_caption(vk, group_id, obj, is_comment=False)
    await deliver(bot, chat_id, caption, photos, obj.get("text", ""))


async def comment_message(bot, chat_id, vk, group_id, obj):
    caption, photos = build_wall_caption(vk, group_id, obj, is_comment=True)
    await deliver(bot, chat_id, caption, photos, obj.get("text", ""))


async def message_message(bot, chat_id, vk, group_id, obj):
    # В новых версиях API сообщение вложено в ключ "message"
    msg = obj.get("message", obj)
    caption, photos = build_message_caption(vk, group_id, msg)
    await deliver(bot, chat_id, caption, photos, msg.get("text", ""))


async def user_event(bot, chat_id, vk, group_id, etype, obj):
    """События подписчиков: вступил/вышел/разрешил или запретил сообщения."""
    group_name = get_group_name(vk, group_id)
    user_id = obj.get("user_id")
    author = get_author(vk, user_id)
    link = f"https://vk.com/id{user_id}"

    texts = {
        "group_join": ("👥 <b>Новый подписчик</b>", None),
        "group_leave": ("👋 <b>Подписчик вышел</b>", None),
        "message_allow": ("✅ <b>Разрешил сообщения</b>", None),
        "message_deny": ("🚫 <b>Запретил сообщения</b>", None),
    }
    head, _ = texts.get(etype, ("👤 <b>Событие</b>", None))
    caption = f"{head} в группе {esc(group_name)}\n👤 {esc(author)}\n👤 Профиль: {link}"
    await deliver(bot, chat_id, caption, [], "")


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

    await asyncio.Event().wait()  # держим сервер живым навсегда


if __name__ == "__main__":
    asyncio.run(main())


