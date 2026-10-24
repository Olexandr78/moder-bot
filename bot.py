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

# Токен заменен на заглушку
TOKEN = os.getenv("TOKEN", "you-wont-get-the-token-troll")

# Уникальный Telegram ID и Юзернейм Разработчика
DEVELOPER_ID = 6686583349
DEVELOPER_USERNAME = "olexandrjapustian"

bot = Bot(token=TOKEN)
dp = Dispatcher()

# -------------------------------------------------------------
# МИКРО-ВЕБ-СЕРВЕР ДЛЯ RENDER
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
    dev_enabled INTEGER DEFAULT 1,
    close_mode TEXT DEFAULT 'native'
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

# Проверка и добавление колонки close_mode, если её ещё нет в БД
try:
    cursor.execute("ALTER TABLE chats ADD COLUMN close_mode TEXT DEFAULT 'native'")
    conn.commit()
except sqlite3.OperationalError:
    pass

# -------------------------------------------------------------
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ И ВРЕМЯ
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
    if not match:
        return None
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

def get_close_mode(chat_id: int) -> str:
    cursor.execute("SELECT close_mode FROM chats WHERE chat_id = ?", (chat_id,))
    row = cursor.fetchone()
    if not row or not row[0]: return 'native'
    return row[0]

async def get_admin_rank(chat_id: int, user_id: int, username: str = None) -> int:
    is_dev = (user_id == DEVELOPER_ID) or (username and username.lower() == DEVELOPER_USERNAME)
    if is_dev and is_dev_allowed(chat_id):
        return 4
        
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        if member.status == "creator":
            return 3
    except Exception:
        pass
    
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
# 1. СПИСОК АДМИНИСТРАТОРОВ (!админы / !состав)
# -------------------------------------------------------------
@dp.message(F.chat.type.in_({"group", "supergroup"}) & F.text.lower().in_({"!админы", "!состав", "!состав_админов"}))
async def cmd_list_admins(message: types.Message):
    if not is_chat_active(message.chat.id): return
    chat_id = message.chat.id

    cursor.execute("SELECT user_id, role FROM bot_admins WHERE chat_id = ?", (chat_id,))
    db_admins = dict(cursor.fetchall())

    creator_id = None
    try:
        chat_admins = await bot.get_chat_administrators(chat_id)
        for admin in chat_admins:
            if admin.status == "creator":
                creator_id = admin.user.id
                break
    except Exception:
        pass

    all_admin_ids = set(db_admins.keys())
    if creator_id: all_admin_ids.add(creator_id)
    all_admin_ids.add(DEVELOPER_ID)

    admins_by_rank = {4: [], 3: [], 2: [], 1: []}

    for u_id in all_admin_ids:
        try:
            member = await bot.get_chat_member(chat_id, u_id)
            user_name = member.user.full_name
            username_str = member.user.username
        except Exception:
            user_name = f"ID: {u_id}"
            username_str = None

        rank = await get_admin_rank(chat_id, u_id, username_str)
        if rank > 0:
            admins_by_rank[rank].append(f"• {user_name}")

    text = f"🛡 <b>Состав администрации группы «{message.chat.title}»:</b>\n\n"
    if admins_by_rank[4]: text += "👑 <b>Разработчик:</b>\n" + "\n".join(admins_by_rank[4]) + "\n\n"
    if admins_by_rank[3]: text += "⚜️ <b>Создатели / Владельцы:</b>\n" + "\n".join(admins_by_rank[3]) + "\n\n"
    if admins_by_rank[2]: text += "💎 <b>Старшие администраторы:</b>\n" + "\n".join(admins_by_rank[2]) + "\n\n"
    if admins_by_rank[1]: text += "🛡 <b>Младшие администраторы:</b>\n" + "\n".join(admins_by_rank[1]) + "\n\n"

    if not any(admins_by_rank.values()): text += "<i>Администрация не найдена.</i>"
    await message.answer(text, parse_mode="HTML")

# -------------------------------------------------------------
# 2. УПРАВЛЕНИЕ ЧАТОМ И МОДЕРАЦИЯ (-чат, +чат, Мут, Размут, Бан, Разбан)
# -------------------------------------------------------------
@dp.message(F.chat.type.in_({"group", "supergroup"}) & F.text.lower().startswith(("-чат", "/closechat")))
async def close_chat(message: types.Message):
    if not is_chat_active(message.chat.id): return
    if await get_admin_rank(message.chat.id, message.from_user.id, message.from_user.username) < 1:
        return await message.reply("❌ Закрывать чат могут только администраторы.")

    mode = get_close_mode(message.chat.id)

    if mode == "native":
        await bot.set_chat_permissions(message.chat.id, types.ChatPermissions(can_send_messages=False))
        await message.answer("🔒 <b>Чат закрыт!</b> (Нативное закрытие Telegram: писать могут только админы)", parse_mode="HTML")
    else:
        # Режим массового мута всех участников ниже ранга Младший Админ (Ранг 1+)
        args = message.text.split()
        duration = parse_time(args[1]) if len(args) > 1 else timedelta(hours=1)
        until = datetime.now() + duration

        cursor.execute("SELECT user_id FROM users WHERE chat_id = ?", (message.chat.id,))
        users = cursor.fetchall()

        muted_count = 0
        for (u_id,) in users:
            rank = await get_admin_rank(message.chat.id, u_id)
            if rank < 1:
                try:
                    await bot.restrict_chat_member(
                        message.chat.id, 
                        u_id, 
                        types.ChatPermissions(can_send_messages=False), 
                        until_date=until
                    )
                    muted_count += 1
                except Exception:
                    pass

        await message.answer(
            f"🔇 <b>Чат переведен в режим мута!</b>\n"
            f"Ограничены обычные участники ({muted_count} чел.) на <b>{format_duration(duration)}</b>.\n"
            f"<i>Младшие админы и выше сохранили право писать.</i>",
            parse_mode="HTML"
        )

@dp.message(F.chat.type.in_({"group", "supergroup"}) & F.text.lower().in_({"+чат", "/openchat"}))
async def open_chat(message: types.Message):
    if not is_chat_active(message.chat.id): return
    if await get_admin_rank(message.chat.id, message.from_user.id, message.from_user.username) < 1:
        return await message.reply("❌ Открывать чат могут только администраторы.")

    mode = get_close_mode(message.chat.id)

    if mode == "native":
        await bot.set_chat_permissions(
            message.chat.id,
            types.ChatPermissions(
                can_send_messages=True, can_send_media_messages=True,
                can_send_other_messages=True, can_add_web_page_previews=True
            )
        )
        await message.answer("🔓 <b>Чат снова открыт!</b> Все участники могут писать.", parse_mode="HTML")
    else:
        cursor.execute("SELECT user_id FROM users WHERE chat_id = ?", (message.chat.id,))
        users = cursor.fetchall()

        unmuted_count = 0
        for (u_id,) in users:
            rank = await get_admin_rank(message.chat.id, u_id)
            if rank < 1:
                try:
                    await bot.restrict_chat_member(
                        message.chat.id, 
                        u_id, 
                        types.ChatPermissions(
                            can_send_messages=True, can_send_media_messages=True,
                            can_send_other_messages=True, can_add_web_page_previews=True
                        )
                    )
                    unmuted_count += 1
                except Exception:
                    pass

        await message.answer(f"🔓 <b>Сняты ограничения!</b> Права отправки сообщений возвращены ({unmuted_count} чел.).", parse_mode="HTML")

@dp.message(F.text.lower().startswith(("!мут", "/mute")), F.reply_to_message)
async def cmd_mute(message: types.Message):
    if not is_chat_active(message.chat.id): return
    if await get_admin_rank(message.chat.id, message.from_user.id, message.from_user.username) < 1:
        return await message.reply("❌ Доступно только администраторам.")

    args = message.text.split()
    duration = parse_time(args[1]) if len(args) > 1 else timedelta(hours=1)
    if not duration: return await message.reply("⚠️ Формат: `!мут 30м`, `!мут 2ч`", parse_mode="Markdown")

    target = message.reply_to_message.from_user
    until = datetime.now() + duration
    await bot.restrict_chat_member(message.chat.id, target.id, types.ChatPermissions(can_send_messages=False), until_date=until)
    await message.answer(f"🔇 Пользователь <b>{target.full_name}</b> замучен на <b>{format_duration(duration)}</b>", parse_mode="HTML")

@dp.message(F.text.lower().startswith(("!размут", "/unmute")), F.reply_to_message)
async def cmd_unmute(message: types.Message):
    if not is_chat_active(message.chat.id): return
    if await get_admin_rank(message.chat.id, message.from_user.id, message.from_user.username) < 1:
        return await message.reply("❌ Доступно только администраторам.")

    target = message.reply_to_message.from_user
    await bot.restrict_chat_member(
        message.chat.id, 
        target.id, 
        types.ChatPermissions(
            can_send_messages=True, 
            can_send_media_messages=True,
            can_send_other_messages=True, 
            can_add_web_page_previews=True
        )
    )
    await message.answer(f"🔊 Пользователь <b>{target.full_name}</b> размучен.", parse_mode="HTML")

@dp.message(F.text.lower().startswith(("!бан", "/ban")), F.reply_to_message)
async def cmd_ban(message: types.Message):
    if not is_chat_active(message.chat.id): return
    if await get_admin_rank(message.chat.id, message.from_user.id, message.from_user.username) < 2:
        return await message.reply("❌ Требуется ранг Старшего администратора.")

    args = message.text.split()
    target = message.reply_to_message.from_user

    if len(args) > 1 and (duration := parse_time(args[1])):
        until = datetime.now() + duration
        await bot.ban_chat_member(message.chat.id, target.id, until_date=until)
        return await message.answer(f"🚫 Пользователь <b>{target.full_name}</b> забанен на <b>{format_duration(duration)}</b>", parse_mode="HTML")

    await bot.ban_chat_member(message.chat.id, target.id)
    await message.answer(f"🚫 Пользователь <b>{target.full_name}</b> забанен навсегда.", parse_mode="HTML")

@dp.message(F.text.lower().startswith(("!разбан", "/unban")), F.reply_to_message)
async def cmd_unban(message: types.Message):
    if not is_chat_active(message.chat.id): return
    if await get_admin_rank(message.chat.id, message.from_user.id, message.from_user.username) < 2:
        return await message.reply("❌ Требуется ранг Старшего администратора.")

    target = message.reply_to_message.from_user
    await bot.unban_chat_member(message.chat.id, target.id, only_if_banned=False)
    
    dm_sent = False
    try:
        chat_invite = await bot.create_chat_invite_link(message.chat.id, expire_date=datetime.now() + timedelta(days=1), member_limit=1)
        builder = InlineKeyboardBuilder()
        builder.button(text=f"Войти в {message.chat.title}", url=chat_invite.invite_link)
        
        await bot.send_message(
            chat_id=target.id,
            text=f"🎉 <b>Отличные новости!</b>\n\nВы были разбанены в группе <b>«{message.chat.title}»</b>. Нажмите на кнопку ниже, чтобы вернуться:",
            reply_markup=builder.as_markup(),
            parse_mode="HTML"
        )
        dm_sent = True
    except Exception:
        dm_sent = False

    status_msg = f"✅ Пользователь <b>{target.full_name}</b> разбанен."
    if dm_sent:
        status_msg += "\n📩 <i>Приглашение отправлено ему в личные сообщения!</i>"
    else:
        status_msg += "\n⚠️ <i>Не удалось отправить приглашение в ЛС (возможно, бот заблокирован).</i>"

    await message.answer(status_msg, parse_mode="HTML")

# -------------------------------------------------------------
# 3. НАСТРОЙКИ ЧАТА
# -------------------------------------------------------------
@dp.message(F.text.lower().in_({"!настройки", "/settings"}))
async def show_settings(message: types.Message):
    if await get_admin_rank(message.chat.id, message.from_user.id, message.from_user.username) < 3:
        return await message.reply("❌ Только Создатель группы может открывать настройки.")

    dev_status = is_dev_allowed(message.chat.id)
    status_text = "🟢 ВКЛЮЧЕНЫ" if dev_status else "🔴 ВЫКЛЮЧЕНЫ"
    
    mode = get_close_mode(message.chat.id)
    mode_text = "🔒 Telegram Нативный" if mode == "native" else "🔇 Мут участников"

    builder = InlineKeyboardBuilder()
    builder.button(text=f"Права Разработчика: {status_text}", callback_data="toggle_dev_rights")
    builder.button(text=f"Способ закрытия: {mode_text}", callback_data="toggle_close_mode")
    builder.adjust(1)

    await message.answer(
        f"⚙️ <b>Настройки группы «{message.chat.title}»</b>\n\n"
        f"• Доступ Разработчика: <b>{status_text}</b>\n"
        f"• Режим закрытия чата: <b>{mode_text}</b>",
        reply_markup=builder.as_markup(), parse_mode="HTML"
    )

@dp.callback_query(F.data == "toggle_dev_rights")
async def toggle_dev_rights_callback(callback: types.CallbackQuery):
    if await get_admin_rank(callback.message.chat.id, callback.from_user.id, callback.from_user.username) < 3:
        return await callback.answer("Только Создатель группы!", show_alert=True)

    new_status = 0 if is_dev_allowed(callback.message.chat.id) else 1
    cursor.execute("UPDATE chats SET dev_enabled = ? WHERE chat_id = ?", (new_status, callback.message.chat.id))
    conn.commit()

    dev_status = is_dev_allowed(callback.message.chat.id)
    status_text = "🟢 ВКЛЮЧЕНЫ" if dev_status else "🔴 ВЫКЛЮЧЕНЫ"
    mode = get_close_mode(callback.message.chat.id)
    mode_text = "🔒 Telegram Нативный" if mode == "native" else "🔇 Мут участников"

    builder = InlineKeyboardBuilder()
    builder.button(text=f"Права Разработчика: {status_text}", callback_data="toggle_dev_rights")
    builder.button(text=f"Способ закрытия: {mode_text}", callback_data="toggle_close_mode")
    builder.adjust(1)

    await callback.message.edit_text(
        f"⚙️ <b>Настройки группы «{callback.message.chat.title}»</b>\n\n"
        f"• Доступ Разработчика: <b>{status_text}</b>\n"
        f"• Режим закрытия чата: <b>{mode_text}</b>",
        reply_markup=builder.as_markup(), parse_mode="HTML"
    )
    await callback.answer("Статус прав изменен")

@dp.callback_query(F.data == "toggle_close_mode")
async def toggle_close_mode_callback(callback: types.CallbackQuery):
    if await get_admin_rank(callback.message.chat.id, callback.from_user.id, callback.from_user.username) < 3:
        return await callback.answer("Только Создатель группы!", show_alert=True)

    current_mode = get_close_mode(callback.message.chat.id)
    new_mode = "mute" if current_mode == "native" else "native"
    
    cursor.execute("UPDATE chats SET close_mode = ? WHERE chat_id = ?", (new_mode, callback.message.chat.id))
    conn.commit()

    dev_status = is_dev_allowed(callback.message.chat.id)
    status_text = "🟢 ВКЛЮЧЕНЫ" if dev_status else "🔴 ВЫКЛЮЧЕНЫ"
    mode_text = "🔒 Telegram Нативный" if new_mode == "native" else "🔇 Мут участников"

    builder = InlineKeyboardBuilder()
    builder.button(text=f"Права Разработчика: {status_text}", callback_data="toggle_dev_rights")
    builder.button(text=f"Способ закрытия: {mode_text}", callback_data="toggle_close_mode")
    builder.adjust(1)

    await callback.message.edit_text(
        f"⚙️ <b>Настройки группы «{callback.message.chat.title}»</b>\n\n"
        f"• Доступ Разработчика: <b>{status_text}</b>\n"
        f"• Режим закрытия чата: <b>{mode_text}</b>",
        reply_markup=builder.as_markup(), parse_mode="HTML"
    )
    await callback.answer(f"Способ закрытия изменен на: {mode_text}")

# -------------------------------------------------------------
# 4. КОМАНДЫ РАЗРАБОТЧИКА
# -------------------------------------------------------------
@dp.message(F.text.lower().in_({"!выключить", "!пауза", "/off"}))
async def disable_bot_in_chat(message: types.Message):
    if await get_admin_rank(message.chat.id, message.from_user.id, message.from_user.username) < 4: return
    cursor.execute("UPDATE chats SET is_active = 0 WHERE chat_id = ?", (message.chat.id,))
    conn.commit()
    await message.answer("🛑 <b>Бот отключен!</b>", parse_mode="HTML")

@dp.message(F.text.lower().in_({"!включить", "!старт", "/on"}))
async def enable_bot_in_chat(message: types.Message):
    if await get_admin_rank(message.chat.id, message.from_user.id, message.from_user.username) < 4: return
    cursor.execute("UPDATE chats SET is_active = 1 WHERE chat_id = ?", (message.chat.id,))
    conn.commit()
    await message.answer("✅ <b>Бот включен!</b>", parse_mode="HTML")

@dp.message(F.text.lower().in_({"!бан_чата", "/banchat"}))
async def blacklist_chat(message: types.Message):
    if await get_admin_rank(message.chat.id, message.from_user.id, message.from_user.username) < 4: return
    cursor.execute("UPDATE chats SET is_blacklisted = 1, is_active = 0 WHERE chat_id = ?", (message.chat.id,))
    conn.commit()
    await message.answer("🚫 Чат в черном списке. Покидаю группу.")
    await bot.leave_chat(message.chat.id)

@dp.message(F.text.lower().startswith("!рассылка"))
async def broadcast_message(message: types.Message):
    if await get_admin_rank(message.chat.id, message.from_user.id, message.from_user.username) < 4: return
    text = message.text.replace("!рассылка", "").strip()
    if not text: return await message.reply("Введите текст рассылки.")

    cursor.execute("SELECT chat_id FROM chats WHERE is_active = 1 AND is_blacklisted = 0")
    for chat_id, in cursor.fetchall():
        try: await bot.send_message(chat_id, f"📢 <b>Объявление:</b>\n\n{text}", parse_mode="HTML")
        except: pass
    await message.reply("📊 Рассылка завершена.")

# -------------------------------------------------------------
# 5. ОБРАБОТКА ПРОФИЛЯ В ЛС И ЧАТАХ
# -------------------------------------------------------------
@dp.message(F.text.lower().in_({"!профиль", "!стата", "/profile", "!баланс", "статус", "профиль"}))
async def cmd_profile(message: types.Message):
    target = message.reply_to_message.from_user if message.reply_to_message else message.from_user

    if message.chat.type == "private":
        cursor.execute("SELECT SUM(messages), SUM(xp), MAX(level), SUM(karma), SUM(credits) FROM users WHERE user_id = ?", (target.id,))
        row = cursor.fetchone()
        
        sum_msgs = row[0] or 0
        sum_xp = row[1] or 0
        max_lvl = row[2] or 1
        sum_karma = row[3] or 0
        sum_credits = row[4] or 100

        is_dev = (target.id == DEVELOPER_ID) or (target.username and target.username.lower() == DEVELOPER_USERNAME)
        status = "Разработчик Ботa 👑" if is_dev else "Участник 👤"

        return await message.reply(
            f"👤 <b>Личный профиль: {target.full_name}</b>\n\n"
            f"🔹 Статус: <b>{status}</b>\n"
            f"💰 Общий баланс кредитов: <b>{sum_credits} cr.</b>\n"
            f"⭐ Максимальный уровень: <b>{max_lvl}</b> ({sum_xp} XP)\n"
            f"💬 Всего сообщений во всех чатах: <b>{sum_msgs}</b>\n"
            f"💖 Суммарная карма: <b>{sum_karma}</b>",
            parse_mode="HTML"
        )

    chat_id = message.chat.id
    msgs, xp, level, karma, warns, credits_amount = get_user_data(target.id, chat_id)
    rank_num = await get_admin_rank(chat_id, target.id, target.username)

    rank_names = {4: "Разработчик 👑", 3: "Создатель ⚜️", 2: "Старший админ 👑", 1: "Младший админ 🛡", 0: "Участник 👤"}

    await message.reply(
        f"📊 <b>Профиль в чате: {target.full_name}</b>\n\n"
        f"🔹 Статус: <b>{rank_names.get(rank_num, 'Участник')}</b>\n"
        f"💰 Кредиты: <b>{credits_amount} cr.</b>\n"
        f"⭐ Уровень: <b>{level}</b> ({xp} XP)\n"
        f"💬 Сообщений: <b>{msgs}</b>\n"
        f"💖 Карма: <b>{karma}</b>",
        parse_mode="HTML"
    )

# -------------------------------------------------------------
# 6. ГЛАВНЫЙ ОБРАБОТЧИК ЧАТА (КАРМА, ССЫЛКИ, ОПЫТ)
# -------------------------------------------------------------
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
            return await message.reply(f"⭐ Карма повышена!")

    msgs, xp, level, karma, warns, cr = get_user_data(user_id, chat_id)
    msgs += 1; xp += 10; cr += 2

    if xp >= level * 100:
        level += 1; cr += 50
        await message.answer(f"🎉 {message.from_user.first_name} получил уровень <b>{level}</b> (+50 cr.)!", parse_mode="HTML")

    cursor.execute("UPDATE users SET messages = ?, xp = ?, level = ?, credits = ? WHERE user_id = ? AND chat_id = ?", (msgs, xp, level, cr, user_id, chat_id))
    conn.commit()

    if await get_admin_rank(chat_id, user_id, username) > 0: return

    if "http://" in text or "https://" in text or "t.me/" in text:
        try: await message.delete()
        except: pass
        return await message.answer(f"⚠️ {message.from_user.first_name}, ссылки запрещены!")

# -------------------------------------------------------------
# ЗАПУСК
# -------------------------------------------------------------
async def main():
    logging.basicConfig(level=logging.INFO)
    asyncio.create_task(start_web_server())
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
