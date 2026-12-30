import asyncio
import base64
import hashlib
import json
import logging
import os
import tempfile
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo
from http.server import HTTPServer, BaseHTTPRequestHandler
from cryptography.fernet import Fernet, InvalidToken
from dotenv import load_dotenv
from maxapi import Bot, Dispatcher
from maxapi.types import (
    MessageCreated, BotStarted, Command, BotCommand,
    MessageCallback, CallbackButton, ButtonsPayload, Attachment
)
from brain import ask_bot, clear_user_history

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("bot")

MAX_BOT_TOKEN = os.getenv("MAX_BOT_TOKEN")
if not MAX_BOT_TOKEN:
    raise ValueError("Ошибка: не найден MAX_BOT_TOKEN в файле .env!")

ADMIN_ID = os.getenv("ADMIN_ID", "").strip()
MSK_TZ = ZoneInfo("Europe/Moscow")


def _now_msk() -> datetime:
    return datetime.now(MSK_TZ)


def _resolve_data_dir() -> str:
    """Выбирает доступную для записи изолированную папку вне исходников проекта."""
    candidates = []
    if os.name == "nt":
        local_app = os.getenv("LOCALAPPDATA")
        if local_app:
            candidates.append(os.path.join(local_app, "dnevnik_bot"))
    else:
        candidates.append(os.path.join(os.path.expanduser("~"), ".local", "share", "dnevnik_bot"))
    candidates.append(os.path.join(tempfile.gettempdir(), "dnevnik_bot_secure"))

    for path in candidates:
        try:
            os.makedirs(path, mode=0o700, exist_ok=True)
            test_file = os.path.join(path, ".write_test")
            with open(test_file, "wb") as f:
                f.write(b"1")
            os.remove(test_file)
            return path
        except OSError:
            continue
    raise RuntimeError("Не найдена директория с правами на запись для дневника!")


DATA_DIR = _resolve_data_dir()
JOURNAL_FILE = os.path.join(DATA_DIR, "journal.enc")


def _get_cipher() -> Fernet:
    """Создаёт шифратор из JOURNAL_KEY или детерминированно из MAX_BOT_TOKEN."""
    env_key = os.getenv("JOURNAL_KEY")
    if env_key:
        return Fernet(env_key.encode("utf-8"))
    digest = hashlib.sha256(MAX_BOT_TOKEN.encode("utf-8")).digest()
    derived_key = base64.urlsafe_b64encode(digest)
    return Fernet(derived_key)


cipher = _get_cipher()
journal_lock = threading.Lock()

bot = Bot(token=MAX_BOT_TOKEN)
dp = Dispatcher()

user_state: dict[str, str] = {}

processed_events: dict[str, float] = {}
DEDUP_WINDOW_SEC = 180
dedup_lock = threading.Lock()

WELCOME_TEXT = (
    "Добро пожаловать в дневник осознанности и знаков.\n\n"
    "Я — твой тихий собеседник. Всё вокруг — случайные встречи, сны, числа, погода или обрывки фраз — "
    "не просто шум, а живая дорожная карта, которая откликается на твои мысли.\n\n"
    "Просто напиши мне о том, что приснилось, что зацепило взгляд сегодня или что тревожит на душе — "
    "я бережно сохраню это в дневник и помогу увидеть смысл.\n\n"
    "Дополнительные команды:\n"
    "• /dream — подробный разбор утреннего сна\n"
    "• /sign — зафиксировать знак дня и свою мысль\n"
    "• /itog — подвести итоги дня по всей нашей переписке\n"
    "• /cancel — отменить выбранный режим"
)
MAIN_MENU = Attachment(
    type="inline_keyboard",
    payload=ButtonsPayload(
        buttons=[
            [
                CallbackButton(text="🌙 Разобрать сон", payload="mode_dream"),
                CallbackButton(text="✨ Записать знак", payload="mode_sign"),
            ],
            [
                CallbackButton(text="📖 Итог дня", payload="mode_itog"),
                CallbackButton(text="❓ Как это работает", payload="mode_help"),
            ]
        ]
    )
)

def is_duplicate(event: MessageCreated) -> bool:
    """Отсекает повторную обработку одного и того же входящего сообщения по его mid."""
    mid = getattr(event.message.body, "mid", None) or getattr(event.message, "id", None)
    user_id = str(event.message.sender.user_id)
    text = (event.message.body.text or "").strip()
    key = f"mid:{mid}" if mid else f"txt:{user_id}:{text}"

    now = time.time()
    with dedup_lock:
        expired = [k for k, ts in processed_events.items() if now - ts > DEDUP_WINDOW_SEC]
        for k in expired:
            processed_events.pop(k, None)

        if key in processed_events:
            return True
        processed_events[key] = now
        return False


def _load_journal_unlocked() -> dict:
    if not os.path.exists(JOURNAL_FILE):
        return {}
    try:
        with open(JOURNAL_FILE, "rb") as f:
            encrypted_data = f.read()
        if not encrypted_data:
            return {}
        decrypted_bytes = cipher.decrypt(encrypted_data)
        return json.loads(decrypted_bytes.decode("utf-8"))
    except InvalidToken:
        logger.error("Не удалось расшифровать дневник: неверный ключ JOURNAL_KEY!")
        return {}
    except Exception:
        logger.exception("Ошибка при чтении файла дневника")
        return {}


def _save_journal_unlocked(data: dict) -> None:
    raw_bytes = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    encrypted_bytes = cipher.encrypt(raw_bytes)

    fd, tmp_path = tempfile.mkstemp(dir=DATA_DIR, prefix="journal_", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as tmp_file:
            tmp_file.write(encrypted_bytes)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, JOURNAL_FILE)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def register_user(user_id: str) -> None:
    """Фиксирует уникального пользователя в обезличенной базе без текста переписки."""
    with journal_lock:
        journal = _load_journal_unlocked()
        if user_id not in journal:
            journal[user_id] = {}
            _save_journal_unlocked(journal)


def add_entry(user_id: str, entry_type: str, text: str) -> None:
    with journal_lock:
        journal = _load_journal_unlocked()
        now = _now_msk()
        today = now.strftime("%Y-%m-%d")
        journal.setdefault(user_id, {}).setdefault(today, []).append({
            "time": now.strftime("%H:%M"),
            "type": entry_type,
            "text": text
        })
        _save_journal_unlocked(journal)


def get_today_entries(user_id: str) -> list[dict]:
    with journal_lock:
        journal = _load_journal_unlocked()
        today = _now_msk().strftime("%Y-%m-%d")
        return list(journal.get(user_id, {}).get(today, []))


def get_stats_summary() -> dict:
    """Возвращает обезличенную статистику пользователей без доступа к текстам."""
    with journal_lock:
        journal = _load_journal_unlocked()
        today = _now_msk().strftime("%Y-%m-%d")
        total_users = len(journal)
        active_today = 0
        messages_today = 0
        total_messages = 0

        for days in journal.values():
            if not isinstance(days, dict):
                continue
            if today in days and days[today]:
                active_today += 1
                messages_today += len(days[today])
            for entries in days.values():
                if isinstance(entries, list):
                    total_messages += len(entries)

        return {
            "total_users": total_users,
            "active_today": active_today,
            "messages_today": messages_today,
            "total_messages": total_messages,
        }


async def _process_itog(event: MessageCreated, user_id: str) -> None:
    user_state.pop(user_id, None)
    entries = await asyncio.to_thread(get_today_entries, user_id)
    if not entries:
        await event.message.answer(
            "За сегодня в дневнике пока нет ни одной мысли или сна — "
            "но день ещё идёт. Напиши мне пару слов о том, что запомнилось сегодня, и мы соберём картину дня."
        )
        return

    history_text = "\n".join([f"[{e['time']}] {e['type']}: {e['text']}" for e in entries])
    await event.message.answer("Собираю картину дня и подвожу итоги...")

    reply = await asyncio.to_thread(
        ask_bot,
        f"Режим: ИТОГ ДНЯ. Вот все записи и реплики пользователя за сегодня:\n{history_text}\n"
        "Подведи тёплый, ясный итог: какая динамика состояния прослеживается за день, какие темы или знаки "
        "повторяются и на что мягко обратить внимание.",
        user_id
    )
    await event.message.answer(reply)


@dp.bot_started()
async def on_bot_started(event: BotStarted):
    user_id = str(getattr(event.user, "user_id", "") or event.chat_id)
    await asyncio.to_thread(register_user, user_id)
    await event.bot.send_message(
        chat_id=event.chat_id,
        text=WELCOME_TEXT,
        attachments=[MAIN_MENU]
    )


@dp.message_created(Command("start"))
async def cmd_start(event: MessageCreated):
    if is_duplicate(event):
        return
    user_id = str(event.message.sender.user_id)
    await asyncio.to_thread(register_user, user_id)
    user_state.pop(user_id, None)
    clear_user_history(user_id)
    await event.message.answer(WELCOME_TEXT, attachments=[MAIN_MENU])

@dp.message_callback()
async def on_menu_click(event: MessageCallback):
    user_id = str(event.callback.user.user_id)
    action = event.callback.payload

    if action == "mode_dream":
        user_state[user_id] = "dream"
        await event.message.answer("Режим записи сна включён. Опиши свой утренний сон (или нажми /cancel для отмены):")
    elif action == "mode_sign":
        user_state[user_id] = "sign"
        await event.message.answer("Режим записи знака включён. Опиши увиденный знак и свои мысли (или /cancel для отмены):")
    elif action == "mode_itog":
        await _process_itog(event, user_id)
    elif action == "mode_help":
        reply = await asyncio.to_thread(ask_bot, "Кто ты и как тобой пользоваться?", user_id)
        await event.message.answer(reply, attachments=[MAIN_MENU])

@dp.message_created(Command("stats"))
async def cmd_stats(event: MessageCreated):
    if is_duplicate(event):
        return
    user_id = str(event.message.sender.user_id)
    if ADMIN_ID and user_id != ADMIN_ID:
        await event.message.answer("Эта команда доступна только автору бота.")
        return

    stats = await asyncio.to_thread(get_stats_summary)
    await event.message.answer(
        f"📊 Обезличенная статистика бота:\n"
        f"• Всего уникальных пользователей: {stats['total_users']}\n"
        f"• Активных пользователей сегодня: {stats['active_today']}\n"
        f"• Сообщений за сегодня: {stats['messages_today']}\n"
        f"• Всего записей за всё время: {stats['total_messages']}"
    )


@dp.message_created(Command("dream"))
async def cmd_dream(event: MessageCreated):
    if is_duplicate(event):
        return
    user_id = str(event.message.sender.user_id)
    user_state[user_id] = "dream"
    await event.message.answer("Режим записи сна включён. Опишите ваш утренний сон (или /cancel для отмены):")


@dp.message_created(Command("sign"))
async def cmd_sign(event: MessageCreated):
    if is_duplicate(event):
        return
    user_id = str(event.message.sender.user_id)
    user_state[user_id] = "sign"
    await event.message.answer("Режим записи знака включён. Опишите увиденный знак и свои мысли (или /cancel для отмены):")


@dp.message_created(Command("cancel"))
async def cmd_cancel(event: MessageCreated):
    if is_duplicate(event):
        return
    user_id = str(event.message.sender.user_id)
    if user_state.pop(user_id, None):
        await event.message.answer("Режим записи отменён. Продолжаем обычный диалог.")
    else:
        await event.message.answer("Активного режима записи сейчас нет.")


@dp.message_created(Command("itog"))
async def cmd_itog(event: MessageCreated):
    if is_duplicate(event):
        return
    user_id = str(event.message.sender.user_id)
    await _process_itog(event, user_id)


@dp.message_created()
async def handle_text(event: MessageCreated):
    if is_duplicate(event):
        return

    text = (event.message.body.text or "").strip()
    if not text or text.startswith("/"):
        return

    user_id = str(event.message.sender.user_id)
    clean_text = text.lower().rstrip("?!., ")

    if any(phrase in clean_text for phrase in ("итог дня", "подведи итог", "итоги дня", "картину дня")):
        await _process_itog(event, user_id)
        return

    mode = user_state.pop(user_id, None)
    await event.message.answer("Минуту...")

    if mode == "dream":
        reply = await asyncio.to_thread(
            ask_bot, f"Режим: УТРЕННИЙ СОН. Пользователь описал сон: {text}", user_id
        )
        await asyncio.to_thread(add_entry, user_id, "Сон", text)
    elif mode == "sign":
        reply = await asyncio.to_thread(
            ask_bot, f"Режим: ЗНАК И МЫСЛЬ ДНЯ. Запись пользователя: {text}", user_id
        )
        await asyncio.to_thread(add_entry, user_id, "Знак/Мысль", text)
    else:
        reply = await asyncio.to_thread(ask_bot, text, user_id)
        await asyncio.to_thread(add_entry, user_id, "Диалог", text)

    await event.message.answer(reply)


async def main():
    await bot.set_commands(
        BotCommand(name="start", description="Начало работы и список команд"),
        BotCommand(name="dream", description="Записать утренний сон"),
        BotCommand(name="sign", description="Зафиксировать знак и мысль дня"),
        BotCommand(name="itog", description="Подвести итоги дня"),
        BotCommand(name="cancel", description="Отменить режим записи")
    )
    logger.info("Бот MAX запущен и ждёт сообщений...")
    await dp.start_polling(bot, skip_updates=True)


if __name__ == "__main__":
    class HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"OK")

        def log_message(self, format, *args):
            pass

    threading.Thread(
        target=lambda: HTTPServer(("0.0.0.0", 8080), HealthHandler).serve_forever(),
        daemon=True
    ).start()
    asyncio.run(main())