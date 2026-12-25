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
from http.server import HTTPServer, BaseHTTPRequestHandler
from cryptography.fernet import Fernet, InvalidToken
from dotenv import load_dotenv
from maxapi import Bot, Dispatcher
from maxapi.types import MessageCreated, BotStarted, Command, BotCommand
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

# Изолированная директория для данных (не в /tmp и не рядом с исходниками)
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

# Храним текущий режим диалога для каждого пользователя ("dream" или "sign")
user_state: dict[str, str] = {}

# Храним ID уже обработанных сообщений: key -> timestamp
processed_events: dict[str, float] = {}
DEDUP_WINDOW_SEC = 180
dedup_lock = threading.Lock()

WELCOME_TEXT = (
    "Добро пожаловать в дневник осознанности и знаков.\n\n"
    "Я — твой проводник. Всё вокруг — случайные встречи, числа, птицы, погода или обрывки фраз — "
    "не просто шум, а живая дорожная карта, которая откликается на твои мысли. Мы будем сверять эти подсказки "
    "с одним главным камертоном: аксиомой «Бог есть Любовь».\n\n"
    "Чтобы запись сохранилась в дневник и вошла в вечерний итог, выбери режим:\n"
    "• /dream — записать и разобрать утренний сон\n"
    "• /sign — зафиксировать знак дня и свои мысли\n"
    "• /itog — подвести вечерние итоги дня\n"
    "• /cancel — отменить выбранный режим записи\n\n"
    "В остальное время можешь просто общаться со мной свободно — бытовые реплики не засоряют дневник. "
    "Если ответ покажется туманным, напиши «не понял» или «расшифруй»."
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

def add_entry(user_id: str, entry_type: str, text: str) -> None:
    with journal_lock:
        journal = _load_journal_unlocked()
        today = datetime.now().strftime("%Y-%m-%d")
        journal.setdefault(user_id, {}).setdefault(today, []).append({
            "time": datetime.now().strftime("%H:%M"),
            "type": entry_type,
            "text": text
        })
        _save_journal_unlocked(journal)

def get_today_entries(user_id: str) -> list[dict]:
    with journal_lock:
        journal = _load_journal_unlocked()
        today = datetime.now().strftime("%Y-%m-%d")
        return list(journal.get(user_id, {}).get(today, []))

async def _process_itog(event: MessageCreated, user_id: str) -> None:
    user_state.pop(user_id, None)
    entries = await asyncio.to_thread(get_today_entries, user_id)
    if not entries:
        await event.message.answer(
            "За сегодня в дневнике пока нет записей. Чтобы зафиксировать сон или знак для вечернего итога, "
            "используй команды /dream или /sign."
        )
        return

    history_text = "\n".join([f"[{e['time']}] {e['type']}: {e['text']}" for e in entries])
    await event.message.answer("Собираю картину дня и подвожу итоги...")

    reply = await asyncio.to_thread(
        ask_bot,
        f"Режим: ВЕЧЕРНИЙ ИТОГ ДНЯ. Вот все записи пользователя за сегодня:\n{history_text}\n"
        "Подведи итог: какая динамика сознания прослеживается, есть ли повторяющиеся знаки и на что обратить внимание.",
        user_id
    )
    await event.message.answer(reply)

@dp.bot_started()
async def on_bot_started(event: BotStarted):
    await event.bot.send_message(chat_id=event.chat_id, text=WELCOME_TEXT)

@dp.message_created(Command("start"))
async def cmd_start(event: MessageCreated):
    if is_duplicate(event):
        return
    user_id = str(event.message.sender.user_id)
    user_state.pop(user_id, None)
    clear_user_history(user_id)
    await event.message.answer(WELCOME_TEXT)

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