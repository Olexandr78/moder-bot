import asyncio
import logging
import os
import re
import sqlite3
from datetime import datetime, timedelta
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiohttp import web

# Токен берется из переменных окружения Render (или вставь сюда для теста)
TOKEN = os.getenv("TOKEN", "YOUR_BOT_TOKEN_HERE")

# Твой уникальный Telegram ID и Юзернейм
DEVELOPER_ID = 6686583349
DEVELOPER_USERNAME = "olexandrjapustian"

bot = Bot(token=TOKEN)
dp = Dispatcher()

# -------------------------------------------------------------
# МИКРО-ВЕБ-СЕРВЕР ДЛЯ RENDER (Чтобы платформа не выключала бота)
# -------------------------------------------------------------
async def handle_ping(request):
    return web.Response(text="Bot is alive and running!")

async def start_web_server():
    app = web.Application()
    app.router.add_get("/", handle_ping)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 8080))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()

# -------------------------------------------------------------
# БАЗА ДАННЫХ SQLITE
# -------------------------------------------------------------
conn = sqlite3.connect("bot_database.db", check_same_thread=False)
cursor = conn.cursor()

cursor.execute("""
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER,
    chat_id INTEGER,
    messages INTEGER DEFAULT 0,
    xp INTEGER DEFAULT 0,
    level INTEGER DEFAULT 1,
    karma INTEGER DEFAULT 0,
    warns INTEGER DEFAULT 0,
    credits INTEGER DEFAULT 100,
    PRIMARY KEY (user_id, chat_id)
)
""")

cursor.execute("""
CREATE TABLE IF NOT EXISTS chats (
    chat_id INTEGER PRIMARY KEY,
    title TEXT,
    is_active INTEGER DEFAULT 1,
    is_blacklisted INTEGER DEFAULT 0,
    dev_enabled INTEGER DEFAULT 1
)
""")

cursor.execute("""
CREATE TABLE IF NOT EXISTS bot_admins (
    chat_id INTEGER,
    user_id INTEGER,
    role TEXT,
    PRIMARY KEY (chat_id, user_id)
)
""")

cursor.execute("""
CREATE TABLE IF NOT EXISTS triggers (
    chat_id INTEGER,
    keyword TEXT,
    response TEXT,
    PRIMARY KEY (chat_id, keyword)
)
""")
conn.commit()

BAD_WORDS = ["казино", "крипта", "заработок", "выигрыш", "ставки"]

# -------------------------------------------------------------
# УМНОЕ ФОРМАТИРОВАНИЕ ВРЕМЕНИ
# -------------------------------------------------------------
def format_duration(td: timedelta) -> str:
    total_seconds = int(td.total_seconds())
    days = total_seconds // 86400
    hours = (total_seconds % 86400) // 3600
    minutes = (total_seconds % 3600) // 60
    seconds = total_seconds % 60

    parts = []
    if days > 0: parts.append(f"{days} дн.")
    if hours > 0: parts.append(f"{hours} ч.")
    if minutes > 0: parts.append(f"{minutes} мин.")
    if seconds > 0 or not parts: parts.append(f"{seconds} сек.")
    return " ".join(parts)

def parse_time(time_str: str) -> timedelta | None:
    match = re.match(r"^(\d+)([mhdsмчдс])$", time_str.lower())
    if not match: return None
    amount, unit = int(match.group(1)), match.group(2)

    if unit in ["m", "м"]: return timedelta(minutes=amount)
    if unit in ["h", "ч"]: return timedelta(hours=amount)
    if unit in ["d", "д"]: return timedelta(days=amount)
    if unit in ["s", "с"]: return timedelta(seconds=amount)
    return None

def is_dev_allowed(chat_id: int) -> bool:
    cursor.execute("SELECT dev_enabled FROM chats WHERE chat_id = ?", (chat_id,))
    row = cursor.fetchone()
    if not row: return True
    return bool(row[0])

async def get_admin_rank(chat_id: int, user_id: int, username: str = None) -> int:
    is_dev = (user_id == DEVELOPER_ID) or (username and username.lower() == DEVELOPER_USERNAME)
    if is_dev and is_dev_allowed(chat_id): return 4
        
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        if member.status == "creator": return 3
    except Exception: pass
    
    cursor.execute("SELECT role FROM bot_admins WHERE chat_id = ? AND user_id = ?", (chat_id, user_id))
    row = cursor.fetchone()
    if row:
        role = row[0]
        if role == "creator": return 3
        elif role == "senior": return 2
        elif role == "junior": return 1
    return 0

def is_chat_active(chat_id: int) -> bool:
    cursor.execute("SELECT is_active, is_blacklisted FROM chats WHERE chat_id = ?", (chat_id,))
    row = cursor.fetchone()
    if not row: return True
    return bool(row[0]) and not bool(row[1])

def get_user_data(user_id: int, chat_id: int):
    cursor.execute("SELECT messages, xp, level, karma, warns, credits FROM users WHERE user_id = ? AND chat_id = ?", (user_id, chat_id))
    row = cursor.fetchone()
    if not row:
        cursor.execute("INSERT INTO users (user_id, chat_id, credits) VALUES (?, ?, 100)", (user_id, chat_id))
        conn.commit()
        return 0, 0, 1, 0, 0, 100
    return row

def save_chat_info(chat_id: int, title: str):
    cursor.execute("INSERT INTO chats (chat_id, title) VALUES (?, ?) ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title", (chat_id, title))
    conn.commit()

# -------------------------------------------------------------
# ХЕНДЛЕРЫ МОДЕРАЦИИ И ЧАТА (-чат / +чат)
# -------------------------------------------------------------
@dp.message(F.text.lower().in_({"-чат", "/closechat"}))
async def close_chat(message: types.Message):
    if not is_chat_active(message.chat.id): return
    if await get_admin_rank(message.chat.id, message.from_user.id, message.from_user.username) < 1:
        return await message.reply("❌ Только для администраторов.")
    await bot.set_chat_permissions(message.chat.id, types.ChatPermissions(can_send_messages=False))
    await message.answer("🔒 <b>Чат закрыт!</b> Писать могут только администраторы.", parse_mode="HTML")

@dp.message(F.text.lower().in_({"+чат", "/openchat"}))
async def open_chat(message: types.Message):
    if not is_chat_active(message.chat.id): return
    if await get_admin_rank(message.chat.id, message.from_user.id, message.from_user.username) < 1:
        return await message.reply("❌ Только для администраторов.")
    await bot.set_chat_permissions(message.chat.id, types.ChatPermissions(can_send_messages=True, can_send_media_messages=True, can_send_other_messages=True, can_add_web_page_previews=True))
    await message.answer("🔓 <b>Чат открыт!</b> Все участники могут писать.", parse_mode="HTML")

@dp.message(F.text.lower().startswith(("!мут", "/mute")), F.reply_to_message)
async def cmd_mute(message: types.Message):
    if not is_chat_active(message.chat.id): return
    if await get_admin_rank(message.chat.id, message.from_user.id, message.from_user.username) < 1: return
    args = message.text.split()
    duration = parse_time(args[1]) if len(args) > 1 else timedelta(hours=1)
    if not duration: return await message.reply("⚠️ Формат: `!мут 30м`, `!мут 9999с`", parse_mode="Markdown")

    target = message.reply_to_message.from_user
    until = datetime.now() + duration
    await bot.restrict_chat_member(message.chat.id, target.id, types.ChatPermissions(can_send_messages=False), until_date=until)
    await message.answer(f"🔇 Пользователь <b>{target.full_name}</b> замучен на <b>{format_duration(duration)}</b>", parse_mode="HTML")

@dp.message(F.text.lower().startswith(("!бан", "/ban")), F.reply_to_message)
async def cmd_ban(message: types.Message):
    if not is_chat_active(message.chat.id): return
    if await get_admin_rank(message.chat.id, message.from_user.id, message.from_user.username) < 2: return
    args = message.text.split()
    target = message.reply_to_message.from_user
    if len(args) > 1 and (duration := parse_time(args[1])):
        until = datetime.now() + duration
        await bot.ban_chat_member(message.chat.id, target.id, until_date=until)
        return await message.answer(f"🚫 <b>{target.full_name}</b> забанен на <b>{format_duration(duration)}</b>", parse_mode="HTML")
    await bot.ban_chat_member(message.chat.id, target.id)
    await message.answer(f"🚫 <b>{target.full_name}</b> забанен навсегда.", parse_mode="HTML")

# Настройки разработчика
@dp.message(F.text.lower().in_({"!настройки", "/settings"}))
async def show_settings(message: types.Message):
    if await get_admin_rank(message.chat.id, message.from_user.id, message.from_user.username) < 3: return
    dev_status = is_dev_allowed(message.chat.id)
    status_text = "🟢 ВКЛЮЧЕНЫ" if dev_status else "🔴 ВЫКЛЮЧЕНЫ"
    builder = InlineKeyboardBuilder()
    builder.button(text=f"Права Разработчика: {status_text}", callback_data="toggle_dev_rights")
    await message.answer(f"⚙️ <b>Настройки чата</b>\nПрава Разработчика (ID: {DEVELOPER_ID}): <b>{status_text}</b>", reply_markup=builder.as_markup(), parse_mode="HTML")

@dp.callback_query(F.data == "toggle_dev_rights")
async def toggle_dev_rights_callback(callback: types.CallbackQuery):
    if await get_admin_rank(callback.message.chat.id, callback.from_user.id, callback.from_user.username) < 3:
        return await callback.answer("Только для Создателя!", show_alert=True)
    new_status = 0 if is_dev_allowed(callback.message.chat.id) else 1
    cursor.execute("UPDATE chats SET dev_enabled = ? WHERE chat_id = ?", (new_status, callback.message.chat.id))
    conn.commit()
    status_text = "🟢 ВКЛЮЧЕНЫ" if new_status else "🔴 ВЫКЛЮЧЕНЫ"
    builder = InlineKeyboardBuilder()
    builder.button(text=f"Права Разработчика: {status_text}", callback_data="toggle_dev_rights")
    await callback.message.edit_text(f"⚙️ <b>Настройки чата</b>\nПрава Разработчика: <b>{status_text}</b>", reply_markup=builder.as_markup(), parse_mode="HTML")
    await callback.answer(f"Права {status_text}")

@dp.message(F.text.lower().in_({"!выключить", "/off"}))
async def disable_bot(message: types.Message):
    if await get_admin_rank(message.chat.id, message.from_user.id, message.from_user.username) < 4: return
    cursor.execute("UPDATE chats SET is_active = 0 WHERE chat_id = ?", (message.chat.id,))
    conn.commit()
    await message.answer("🛑 Бот отключен в этой группе.")

@dp.message(F.text.lower().in_({"!включить", "/on"}))
async def enable_bot(message: types.Message):
    if await get_admin_rank(message.chat.id, message.from_user.id, message.from_user.username) < 4: return
    cursor.execute("UPDATE chats SET is_active = 1 WHERE chat_id = ?", (message.chat.id,))
    conn.commit()
    await message.answer("✅ Бот активирован.")

# Главный обработчик сообщений
@dp.message(F.chat.type.in_({"group", "supergroup"}))
async def group_handler(message: types.Message):
    if not message.from_user or message.from_user.is_bot: return
    chat_id, user_id, username = message.chat.id, message.from_user.id, message.from_user.username
    text = message.text.lower() if message.text else ""

    save_chat_info(chat_id, message.chat.title)
    if not is_chat_active(chat_id): return

    cursor.execute("INSERT OR IGNORE INTO users (user_id, chat_id, credits) VALUES (?, ?, 100)", (user_id, chat_id))
    conn.commit()

    if message.reply_to_message and text in ["+", "спс", "спасибо", "благодарю"]:
        target_id = message.reply_to_message.from_user.id
        if target_id != user_id:
            cursor.execute("UPDATE users SET karma = karma + 1 WHERE user_id = ? AND chat_id = ?", (target_id, chat_id))
            conn.commit()
            return await message.reply("⭐ Карма повышена!")

    if await get_admin_rank(chat_id, user_id, username) > 0: return

    if "http://" in text or "https://" in text or "t.me/" in text:
        try: await message.delete()
        except: pass
        return await message.answer(f"⚠️ {message.from_user.first_name}, ссылки запрещены!", delete_after=4)

# -------------------------------------------------------------
# ЗАПУСК БОТА И ВЕБ-СЕРВЕРА
# -------------------------------------------------------------
async def main():
    logging.basicConfig(level=logging.INFO)
    # Запускаем веб-сервер в фоне для Render
    asyncio.create_task(start_web_server())
    # Запуск бота
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
