import asyncio
import json
import os
import tempfile
import threading
import time
from datetime import datetime
from http.server import HTTPServer, BaseHTTPRequestHandler
from dotenv import load_dotenv
from maxapi import Bot, Dispatcher
from maxapi.types import MessageCreated, BotStarted, Command, BotCommand
from brain import ask_bot, chat_history

# Загружаем ключи из скрытого файла .env
load_dotenv()

MAX_BOT_TOKEN = os.getenv("MAX_BOT_TOKEN")
if not MAX_BOT_TOKEN:
    raise ValueError("Ошибка: не найден MAX_BOT_TOKEN в файле .env!")

JOURNAL_FILE = os.path.join(tempfile.gettempdir(), "journal_max.json") if os.name != "nt" else "journal_max.json"

bot = Bot(token=MAX_BOT_TOKEN)
dp = Dispatcher()

# Храним текущий режим диалога для каждого пользователя (сон или знак)
user_state = {}

# Надёжная защита от дублей: храним (user_id, text) -> время последнего ответа
recent_messages = {}
DEDUP_WINDOW_SEC = 25

WELCOME_TEXT = """Добро пожаловать в дневник осознанности и знаков.

Я — твой проводник. Всё вокруг — случайные встречи, числа, птицы, погода или обрывки фраз — не просто шум, а живая дорожная карта, которая откликается на твои мысли. Мы будем сверять эти подсказки с одним главным камертоном: аксиомой «Бог есть Любовь».

Ты можешь писать мне свободно в течение дня или использовать команды:
• /dream — записать и разобрать утренний сон
• /sign — зафиксировать знак дня и свои мысли
• /itog — подвести вечерние итоги дня

Если какой-то ответ покажется туманным, просто напиши «не понял» или «расшифруй» — и я объясню всё простыми словами.

С чего начнём прямо сейчас? Расскажи, что приснилось сегодня, какая мысль крутилась в голове или что необычного ты заметил за день."""

# Фразы-вопросы и служебные реплики, которые не нужно сохранять в дневник как знаки дня
IGNORE_JOURNAL_PHRASES = {
    "не понял", "ничего не понял", "расшифруй", "поясни", "поясни подробнее",
    "что это", "это что", "кто ты", "что", "а", "смешно", "спасибо", "понял", "привет"
}


def is_duplicate(user_id: str, text: str) -> bool:
    now = time.time()
    expired = [k for k, ts in recent_messages.items() if now - ts > DEDUP_WINDOW_SEC]
    for k in expired:
        recent_messages.pop(k, None)

    key = (user_id, text.strip())
    if key in recent_messages:
        return True
    recent_messages[key] = now
    return False


def load_journal() -> dict:
    if os.path.exists(JOURNAL_FILE):
        with open(JOURNAL_FILE, "r", encoding="utf-8") as f:
            content = f.read().strip()
            if content:
                return json.loads(content)
    return {}


def save_journal(data: dict):
    with open(JOURNAL_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def add_entry(user_id: str, entry_type: str, text: str):
    journal = load_journal()
    today = datetime.now().strftime("%Y-%m-%d")
    journal.setdefault(user_id, {}).setdefault(today, []).append({
        "time": datetime.now().strftime("%H:%M"),
        "type": entry_type,
        "text": text
    })
    save_journal(journal)


@dp.bot_started()
async def on_bot_started(event: BotStarted):
    await event.bot.send_message(
        chat_id=event.chat_id,
        text=WELCOME_TEXT
    )


@dp.message_created(Command("start"))
async def cmd_start(event: MessageCreated):
    user_id = str(event.message.sender.user_id)
    if is_duplicate(user_id, "/start"):
        return
    user_state.pop(user_id, None)
    chat_history.pop(user_id, None)
    await event.message.answer(WELCOME_TEXT)


@dp.message_created(Command("dream"))
async def cmd_dream(event: MessageCreated):
    user_id = str(event.message.sender.user_id)
    if is_duplicate(user_id, "/dream"):
        return
    user_state[user_id] = "dream"
    await event.message.answer("Опишите ваш утренний сон:")


@dp.message_created(Command("sign"))
async def cmd_sign(event: MessageCreated):
    user_id = str(event.message.sender.user_id)
    if is_duplicate(user_id, "/sign"):
        return
    user_state[user_id] = "sign"
    await event.message.answer("Опишите увиденный знак и о чём вы думали в этот момент:")


@dp.message_created(Command("itog"))
async def cmd_itog(event: MessageCreated):
    user_id = str(event.message.sender.user_id)
    if is_duplicate(user_id, "/itog"):
        return
    user_state.pop(user_id, None)
    journal = load_journal()
    today = datetime.now().strftime("%Y-%m-%d")
    entries = journal.get(user_id, {}).get(today, [])

    if not entries:
        await event.message.answer(
            "За сегодня пока нет записей. Расскажите о сне или знаке дня, либо используйте /dream или /sign.")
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


@dp.message_created()
async def handle_text(event: MessageCreated):
    text = (event.message.body.text or "").strip()
    if not text or text.startswith("/"):
        return

    user_id = str(event.message.sender.user_id)

    # Блокируем любой повтор того же сообщения в течение 25 секунд
    if is_duplicate(user_id, text):
        return

    clean_text = text.lower().rstrip("?!., ")

    # Если пользователь просит подвести итог обычными словами (без команды /itog)
    if any(phrase in clean_text for phrase in ("итог дня", "подведи итог", "итоги дня", "картину дня")):
        await cmd_itog(event)
        return

    mode = user_state.pop(user_id, None)
    await event.message.answer("Минуту...")

    if mode == "dream":
        reply = await asyncio.to_thread(
            ask_bot, f"Режим: УТРЕННИЙ СОН. Пользователь описал сон: {text}", user_id
        )
        add_entry(user_id, "Сон", text)
    elif mode == "sign":
        reply = await asyncio.to_thread(
            ask_bot, f"Режим: ЗНАК И МЫСЛЬ ДНЯ. Запись пользователя: {text}", user_id
        )
        add_entry(user_id, "Знак/Мысль", text)
    else:
        reply = await asyncio.to_thread(ask_bot, text, user_id)
        if len(clean_text) > 3 and clean_text not in IGNORE_JOURNAL_PHRASES:
            entry_label = "Сон" if any(w in clean_text for w in ("приснилось", "во сне", "снился", "снилась", "сон")) else "Знак/Мысль"
            add_entry(user_id, entry_label, text)

    await event.message.answer(reply)


async def main():
    await bot.set_commands(
        BotCommand(name="start", description="Начало работы и список команд"),
        BotCommand(name="dream", description="Записать утренний сон"),
        BotCommand(name="sign", description="Зафиксировать знак и мысль дня"),
        BotCommand(name="itog", description="Подвести итоги дня")
    )
    print("Бот MAX запущен и ждёт сообщений...")
    await dp.start_polling(bot, skip_updates=True)


if __name__ == "__main__":
    class HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"OK")

        def log_message(self, format, *args):
            pass


    threading.Thread(target=lambda: HTTPServer(("0.0.0.0", 8080), HealthHandler).serve_forever(), daemon=True).start()
    asyncio.run(main())