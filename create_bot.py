import asyncio
import html
import os
import threading
import time
import traceback
from pathlib import Path

import aiohttp
import vk_api
from dotenv import load_dotenv
from vk_api.bot_longpoll import VkBotLongPoll

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import FSInputFile, InputMediaPhoto

load_dotenv()

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = int(os.getenv("TELEGRAM_CHAT_ID"))

# Собираем список групп из .env
GROUPS = []
i = 1
while True:
    token = os.getenv(f"VK_TOKEN_{i}")
    if not token:
        break
    GROUPS.append({"token": token, "group_id": int(os.getenv(f"VK_GROUP_ID_{i}"))})
    i += 1

bot: Bot | None = None
loop: asyncio.AbstractEventLoop | None = None
_group_names = {}


async def tg_call(func, **params):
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


async def send_text(text):
    # Telegram принимает до 4096 символов на сообщение
    for i in range(0, len(text), 4000):
        await tg_call(bot.send_message, chat_id=TELEGRAM_CHAT_ID, text=text[i:i + 4000])


async def send_media(caption, photo_urls):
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
                await tg_call(bot.send_photo, chat_id=TELEGRAM_CHAT_ID,
                              photo=FSInputFile(downloaded[0]), caption=cap)
            else:
                media = [InputMediaPhoto(media=FSInputFile(p)) for p in downloaded]
                if cap:
                    media[0].caption = cap
                await tg_call(bot.send_media_group, chat_id=TELEGRAM_CHAT_ID, media=media)

            for p in downloaded:
                p.unlink(missing_ok=True)


def run_in_loop(coro):
    """Запускает корутину из синхронного потока VK и ждёт её завершения."""
    asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=300)


def _links_block(lines, is_comment, obj, other):
    """Все ссылки — единым блоком в самом низу."""
    lines.append("")
    if is_comment:
        post_link = f"https://vk.com/wall{obj['owner_id']}_{obj['post_id']}"
        lines.append(f"🔗 Пост: {post_link}")
        lines.append(f"💬 Комментарий: {post_link}?reply={obj['id']}")
    else:
        lines.append(f"🔗 Пост: https://vk.com/wall{obj['owner_id']}_{obj['id']}")
    if other:
        lines.append("📎 Медиа и ссылки:")
        lines += [f"• {esc(title)}{' — ' + url if url else ''}" for title, url in other]


def build_wall_caption(vk, group_id, obj, is_comment=False):
    """Шапка для постов и комментариев: инфа сверху, ссылки внизу."""
    group_name = get_group_name(vk, group_id)
    author = get_author(vk, obj.get("from_id"))
    photos, other = collect_media(vk, obj.get("attachments"))

    head = "💬 Комментарий в группе " if is_comment else "📢 "
    if not is_comment:
        lines = [f"{head}<b>{esc(group_name)}</b>", f"👤 Автор: {esc(author)}"]
    else:
        lines = [f"{head}{esc(group_name)}", f"👤 Автор: {esc(author)}"]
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
    _links_block(lines, is_comment=False, obj={"owner_id": "", "id": ""}, other=other)
    # убираем пустую строку "Пост:" — для сообщений она не нужна
    lines = [l for l in lines if not l.startswith("🔗 Пост:")]
    return "\n".join(lines), photos


def post_message(vk, group_id, obj):
    caption, photos = build_wall_caption(vk, group_id, obj, is_comment=False)
    run_in_loop(deliver(caption, photos, obj.get("text", "")))


def comment_message(vk, group_id, obj):
    caption, photos = build_wall_caption(vk, group_id, obj, is_comment=True)
    run_in_loop(deliver(caption, photos, obj.get("text", "")))


def message_message(vk, group_id, obj):
    # В новых версиях API сообщение вложено в ключ "message"
    msg = obj.get("message", obj)
    caption, photos = build_message_caption(vk, group_id, msg)
    run_in_loop(deliver(caption, photos, msg.get("text", "")))


def user_event(vk, group_id, etype, obj):
    """События подписчиков: вступил/вышел/разрешил или запретил сообщения."""
    group_name = get_group_name(vk, group_id)
    user_id = obj.get("user_id")
    author = get_author(vk, user_id)
    link = f"https://vk.com/id{user_id}"

    texts = {
        "group_join": ("👥 <b>Новый подписчик</b>", "вступил в группу"),
        "group_leave": ("👋 <b>Подписчик вышел</b>", "покинул группу"),
        "message_allow": ("✅ <b>Разрешил сообщения</b>", "разрешил писать в сообщения группы"),
        "message_deny": ("🚫 <b>Запретил сообщения</b>", "запретил писать в сообщения группы"),
    }
    head, action = texts.get(etype, ("👤 <b>Событие</b>", etype))
    caption = f"{head} в группе {esc(group_name)}\n👤 {esc(author)}\n👤 Профиль: {link}"
    run_in_loop(deliver(caption, [], ""))


async def deliver(caption, photos, text):
    """Два сообщения: сначала медиа со всей информацией, потом текст."""
    if photos:
        await send_media(caption, photos)
    else:
        await send_text(caption)
    if text:
        await send_text("📝 Текст:\n\n" + text)


def handle_event(vk, event, group_id):
    etype = event.get("type")
    obj = event.get("object", {})
    if etype == "wall_post_new":
        post_message(vk, group_id, obj)
    elif etype == "wall_reply_new":
        comment_message(vk, obj.get("owner_id", group_id), obj)
    elif etype == "message_new":
        message_message(vk, group_id, obj)
    elif etype in ("group_join", "group_leave", "message_allow", "message_deny"):
        user_event(vk, group_id, etype, obj)


def run_group(cfg):
    session = vk_api.VkApi(token=cfg["token"])
    vk = session.get_api()
    longpoll = VkBotLongPoll(session, group_id=abs(cfg["group_id"]))
    print(f"[OK] Слушаю события группы {cfg['group_id']}...")
    for event in longpoll.listen():
        try:
            handle_event(vk, event.raw, cfg["group_id"])
        except Exception:
            print("Ошибка при обработке события:")
            traceback.print_exc()
            time.sleep(5)


async def main():
    global bot, loop
    bot = Bot(token=TELEGRAM_TOKEN,
              default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    loop = asyncio.get_running_loop()

    for cfg in GROUPS:
        threading.Thread(target=run_group, args=(cfg,), daemon=True).start()
        time.sleep(1)  # пауза, чтобы не мешать авторизации соседним потокам

    await asyncio.Event().wait()  # держим цикл событий живым навсегда


if __name__ == "__main__":
    asyncio.run(main())






