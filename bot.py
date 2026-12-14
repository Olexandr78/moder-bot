import asyncio
import logging
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from html import escape

from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiohttp import web

TOKEN = os.getenv("TOKEN")
DEVELOPER_ID = 6686583349
DB_PATH = os.getenv("DATABASE_PATH", "bot_database.db")
WARN_LIMIT = 3
WARN_MUTE_SECONDS = 3600

if not TOKEN:
    raise RuntimeError("Set the TOKEN environment variable before starting the bot.")

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("moder-bot")
bot = Bot(token=TOKEN)
dp = Dispatcher()

# SQLite: keep existing user/chat data and add new settings without destructive resets.
conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=30)
conn.row_factory = sqlite3.Row
conn.execute("PRAGMA journal_mode=WAL")
conn.execute("PRAGMA foreign_keys=ON")
db_lock = asyncio.Lock()

def db_exec(sql, params=()):
    cur = conn.execute(sql, params)
    conn.commit()
    return cur

def db_one(sql, params=()):
    return conn.execute(sql, params).fetchone()

def db_all(sql, params=()):
    return conn.execute(sql, params).fetchall()

def ensure_column(table, column, definition):
    names = {row["name"] for row in db_all("PRAGMA table_info(" + table + ")")}
    if column not in names:
        db_exec("ALTER TABLE " + table + " ADD COLUMN " + column + " " + definition)

def init_db():
    db_exec("""CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL,
        messages INTEGER DEFAULT 0, xp INTEGER DEFAULT 0, level INTEGER DEFAULT 1,
        karma INTEGER DEFAULT 0, warns INTEGER DEFAULT 0, credits INTEGER DEFAULT 100,
        PRIMARY KEY(user_id, chat_id))""")
    db_exec("""CREATE TABLE IF NOT EXISTS chats (
        chat_id INTEGER PRIMARY KEY, title TEXT, is_active INTEGER DEFAULT 1,
        is_blacklisted INTEGER DEFAULT 0, dev_enabled INTEGER DEFAULT 1,
        close_mode TEXT DEFAULT 'native')""")
    db_exec("""CREATE TABLE IF NOT EXISTS bot_admins (
        chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, role TEXT NOT NULL,
        PRIMARY KEY(chat_id,user_id))""")
    db_exec("""CREATE TABLE IF NOT EXISTS triggers (
        chat_id INTEGER NOT NULL, keyword TEXT NOT NULL, response TEXT NOT NULL,
        PRIMARY KEY(chat_id,keyword))""")
    db_exec("""CREATE TABLE IF NOT EXISTS chat_settings (
        chat_id INTEGER NOT NULL, setting TEXT NOT NULL, value TEXT NOT NULL,
        PRIMARY KEY(chat_id,setting))""")
    ensure_column("chats", "close_mode", "TEXT DEFAULT 'native'")
    ensure_column("users", "messages", "INTEGER DEFAULT 0")
    ensure_column("users", "xp", "INTEGER DEFAULT 0")
    ensure_column("users", "level", "INTEGER DEFAULT 1")
    ensure_column("users", "karma", "INTEGER DEFAULT 0")
    ensure_column("users", "warns", "INTEGER DEFAULT 0")
    ensure_column("users", "credits", "INTEGER DEFAULT 100")
    conn.commit()

init_db()

DEFAULTS = {
    "antilink": "1", "allow_links": "0", "antiflood": "1", "flood_limit": "5",
    "flood_window": "8", "welcome": "0", "goodbye": "0",
    "welcome_text": "👋 Добро пожаловать, {name}!",
    "goodbye_text": "👋 {name} покинул(а) группу.",
    "xp_enabled": "1", "karma_enabled": "1", "economy_enabled": "1",
    "warn_enabled": "1", "warn_limit": "3", "warn_mute_minutes": "60",
    "delete_service": "1", "log_chat_id": "", "slowmode": "0",
    "media_links": "1", "triggers_enabled": "1", "profile_public": "1",
    "levelup_notice": "1", "credits_per_message": "2", "xp_per_message": "10",
}

def get_setting(chat_id, key):
    row = db_one("SELECT value FROM chat_settings WHERE chat_id=? AND setting=?", (chat_id, key))
    return row["value"] if row else DEFAULTS.get(key, "")

def set_setting(chat_id, key, value):
    db_exec("INSERT INTO chat_settings(chat_id,setting,value) VALUES(?,?,?) "
            "ON CONFLICT(chat_id,setting) DO UPDATE SET value=excluded.value",
            (chat_id, key, str(value)))

def setting_on(chat_id, key):
    return get_setting(chat_id, key) == "1"

def save_chat_info(chat_id, title):
    db_exec("INSERT INTO chats(chat_id,title) VALUES(?,?) "
            "ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title", (chat_id, title or "Telegram chat"))

def is_chat_active(chat_id):
    row = db_one("SELECT is_active,is_blacklisted FROM chats WHERE chat_id=?", (chat_id,))
    return not row or (bool(row["is_active"]) and not bool(row["is_blacklisted"]))

def is_dev_allowed(chat_id):
    row = db_one("SELECT dev_enabled FROM chats WHERE chat_id=?", (chat_id,))
    return True if not row else bool(row["dev_enabled"])

def get_close_mode(chat_id):
    row = db_one("SELECT close_mode FROM chats WHERE chat_id=?", (chat_id,))
    return row["close_mode"] if row and row["close_mode"] else "native"

async def get_admin_rank(chat_id, user_id):
    # Developer authority is tied to the immutable Telegram ID, never a username.
    if user_id == DEVELOPER_ID and is_dev_allowed(chat_id):
        return 4
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        if member.status == "creator":
            return 3
        if member.status == "administrator":
            return 2
    except Exception:
        pass
    row = db_one("SELECT role FROM bot_admins WHERE chat_id=? AND user_id=?", (chat_id, user_id))
    return {"creator": 3, "senior": 2, "junior": 1}.get(row["role"], 0) if row else 0

def get_user_data(user_id, chat_id):
    row = db_one("SELECT messages,xp,level,karma,warns,credits FROM users WHERE user_id=? AND chat_id=?",
                 (user_id, chat_id))
    if not row:
        db_exec("INSERT OR IGNORE INTO users(user_id,chat_id) VALUES(?,?)", (user_id, chat_id))
        return (0, 0, 1, 0, 0, 100)
    return tuple(row)

def parse_time(value):
    match = re.fullmatch(r"(\d+)([smhdмчдс])", value.lower())
    if not match:
        return None
    n, unit = int(match.group(1)), match.group(2)
    if n <= 0:
        return None
    return timedelta(seconds=n) if unit in ("s", "с") else (
        timedelta(minutes=n) if unit in ("m", "м") else (
        timedelta(hours=n) if unit in ("h", "ч") else timedelta(days=n)))

def duration_text(td):
    seconds = int(td.total_seconds())
    parts = []
    for size, label in ((86400, "дн."), (3600, "ч."), (60, "мин."), (1, "сек.")):
        amount, seconds = divmod(seconds, size)
        if amount:
            parts.append(f"{amount} {label}")
    return " ".join(parts) or "0 сек."

async def log_action(chat_id, text):
    target = get_setting(chat_id, "log_chat_id").strip()
    if not target:
        return
    try:
        await bot.send_message(int(target), text)
    except Exception:
        log.exception("Could not send moderation log for chat %s", chat_id)

async def require_rank(message, rank, description="Недостаточно прав."):
    actual = await get_admin_rank(message.chat.id, message.from_user.id)
    if actual < rank:
        await message.reply(description)
        return False
    return True

# Render health endpoint.
async def handle_ping(request):
    return web.Response(text="moder-bot is alive")

async def start_web_server():
    app = web.Application()
    app.router.add_get("/", handle_ping)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "8080")))
    await site.start()

# -------------------- SETTINGS UI --------------------
SETTINGS_PAGES = {
    "moderation": ("🛡 Модерация", [
        ("antilink", "Фильтр ссылок", "toggle"),
        ("allow_links", "Разрешить ссылки участникам", "toggle"),
        ("antiflood", "Антифлуд", "toggle"),
        ("warn_enabled", "Система предупреждений", "toggle"),
        ("warn_limit", "Лимит предупреждений", "number"),
        ("warn_mute_minutes", "Автомут (мин.)", "number"),
        ("flood_limit", "Лимит антифлуда", "number"),
        ("flood_window", "Окно антифлуда (сек.)", "number"),
        ("delete_service", "Удалять сервисные сообщения", "toggle"),
        ("media_links", "Блокировать ссылки в подписях", "toggle"),
        ("triggers_enabled", "Автоответы-триггеры", "toggle"),
    ]),
    "community": ("👥 Сообщество", [
        ("welcome", "Приветствия", "toggle"),
        ("goodbye", "Прощания", "toggle"),
        ("profile_public", "Публичные профили", "toggle"),
        ("levelup_notice", "Уведомления о новых уровнях", "toggle"),
        ("welcome_text", "Текст приветствия", "text"),
        ("goodbye_text", "Текст прощания", "text"),
    ]),
    "economy": ("⭐ Опыт и экономика", [
        ("xp_enabled", "Начислять опыт", "toggle"),
        ("karma_enabled", "Система кармы", "toggle"),
        ("economy_enabled", "Экономика и кредиты", "toggle"),
        ("xp_per_message", "XP за сообщение", "number"),
        ("credits_per_message", "Кредиты за сообщение", "number"),
    ]),
    "advanced": ("⚙️ Дополнительно", [
        ("close_mode", "Режим закрытия чата", "choice"),
        ("slowmode", "Медленный режим (сек.)", "number"),
        ("log_chat_id", "ID чата для логов", "text"),
    ]),
}

def settings_keyboard(chat_id, page):
    builder = InlineKeyboardBuilder()
    if page in SETTINGS_PAGES:
        _, entries = SETTINGS_PAGES[page]
        for key, label, kind in entries:
            value = get_close_mode(chat_id) if key == "close_mode" else get_setting(chat_id, key)
            if kind == "toggle":
                state = "🟢 ВКЛ" if value == "1" else "🔴 ВЫКЛ"
            elif kind == "choice":
                state = "Telegram" if value == "native" else "Мут участников"
            else:
                state = str(value) if value else "не задано"
            builder.button(text=f"{label}: {state}", callback_data=f"cfg:{page}:{key}")
        builder.adjust(1)
    builder.button(text="⬅️ Разделы", callback_data="cfg:home")
    builder.adjust(1)
    return builder.as_markup()

def settings_home_keyboard():
    builder = InlineKeyboardBuilder()
    for key, (label, _) in SETTINGS_PAGES.items():
        builder.button(text=label, callback_data=f"cfg:{key}")
    builder.adjust(2)
    return builder.as_markup()

def settings_text(chat_id, page=None):
    if page is None:
        return "⚙️ <b>Настройки группы</b>\nВыберите раздел. Все изменения сохраняются автоматически."
    title, entries = SETTINGS_PAGES[page]
    lines = [f"<b>{title}</b>", ""]
    for key, label, kind in entries:
        value = get_close_mode(chat_id) if key == "close_mode" else get_setting(chat_id, key)
        state = ("ВКЛЮЧЕНО" if value == "1" else "ВЫКЛЮЧЕНО") if kind == "toggle" else (
            "Нативный режим Telegram" if value == "native" else "Мут участников" if kind == "choice" else (value or "не задано"))
        lines.append(f"• {escape(label)}: <b>{state}</b>")
    if page == "moderation":
        lines += ["", f"• Лимит флуда: <b>{get_setting(chat_id,'flood_limit')}</b> сообщений",
                  f"• Окно флуда: <b>{get_setting(chat_id,'flood_window')}</b> сек.",
                  f"• Лимит предупреждений: <b>{get_setting(chat_id,'warn_limit')}</b>",
                  f"• Мут после лимита: <b>{get_setting(chat_id,'warn_mute_minutes')}</b> мин."]
    if page == "economy":
        lines += ["", f"• XP за сообщение: <b>{get_setting(chat_id,'xp_per_message')}</b>",
                  f"• Кредиты за сообщение: <b>{get_setting(chat_id,'credits_per_message')}</b>"]
    if page == "community":
        lines += ["", f"• Текст приветствия: <code>{escape(get_setting(chat_id,'welcome_text'))}</code>",
                  f"• Текст прощания: <code>{escape(get_setting(chat_id,'goodbye_text'))}</code>"]
    if page == "advanced":
        lines += ["", f"• Лог-чат: <code>{escape(get_setting(chat_id,'log_chat_id') or 'не задан')}</code>",
                  f"• Медленный режим: <b>{get_setting(chat_id,'slowmode')} сек.</b>"]
    return "\n".join(lines)

@dp.message(F.text.lower().in_({"!настройки", "/settings"}))
async def show_settings(message: types.Message):
    if message.chat.type not in ("group", "supergroup"):
        return await message.answer("Откройте настройки в группе.")
    if not await require_rank(message, 3, "❌ Настройки доступны создателю группы."):
        return
    await message.answer(settings_text(message.chat.id), reply_markup=settings_home_keyboard(), parse_mode="HTML")

@dp.callback_query(F.data.startswith("cfg:"))
async def settings_callback(callback: types.CallbackQuery):
    chat_id = callback.message.chat.id
    if await get_admin_rank(chat_id, callback.from_user.id) < 3:
        return await callback.answer("Только создатель группы может менять настройки.", show_alert=True)
    parts = callback.data.split(":")
    if len(parts) == 2 and parts[1] == "home":
        await callback.message.edit_text(settings_text(chat_id), reply_markup=settings_home_keyboard(), parse_mode="HTML")
        return await callback.answer()
    if len(parts) == 2 and parts[1] in SETTINGS_PAGES:
        page = parts[1]
        await callback.message.edit_text(settings_text(chat_id, page),
            reply_markup=settings_keyboard(chat_id, page), parse_mode="HTML")
        return await callback.answer()
    if len(parts) != 3:
        return await callback.answer("Некорректная настройка.", show_alert=True)
    page, key = parts[1], parts[2]
    allowed = {entry[0]: entry[2] for entry in SETTINGS_PAGES.get(page, (None, []))[1]}
    if key not in allowed:
        return await callback.answer("Неизвестная настройка.", show_alert=True)
    if allowed[key] == "choice":
        value = "mute" if get_close_mode(chat_id) == "native" else "native"
        db_exec("UPDATE chats SET close_mode=? WHERE chat_id=?", (value, chat_id))
    elif allowed[key] == "toggle":
        set_setting(chat_id, key, "0" if setting_on(chat_id, key) else "1")
    elif allowed[key] == "number":
        limits = {"warn_limit": (1, 10), "warn_mute_minutes": (1, 10080), "flood_limit": (2, 30), "flood_window": (2, 60), "slowmode": (0, 21600), "xp_per_message": (0, 1000), "credits_per_message": (0, 1000)}
        low, high = limits[key]
        current = int(get_setting(chat_id, key) or 0)
        step = 5 if key == "warn_mute_minutes" else 1
        value = low if current + step > high else current + step
        set_setting(chat_id, key, value)
        if key == "slowmode":
            try:
                await bot.set_chat_slow_mode_delay(chat_id, value)
            except Exception:
                pass
    elif allowed[key] == "text":
        return await callback.answer("Используйте !параметр " + key + " значение", show_alert=True)
    await callback.message.edit_text(settings_text(chat_id, page),
        reply_markup=settings_keyboard(chat_id, page), parse_mode="HTML")
    await callback.answer("Настройка сохранена.")

@dp.message(F.text.lower().startswith("!параметр"))
async def set_parameter(message: types.Message):
    if message.chat.type not in ("group", "supergroup") or not await require_rank(message, 3):
        return
    args = message.text.split(maxsplit=2)
    usage = ("Формат: !параметр flood_limit 5\nДоступно: flood_limit, flood_window, "
             "warn_limit, warn_mute_minutes, xp_per_message, credits_per_message, slowmode, log_chat_id, welcome_text, goodbye_text")
    if len(args) < 3:
        return await message.reply(usage)
    key, value = args[1], args[2].strip()
    numeric = {"flood_limit": (2, 30), "flood_window": (2, 60), "warn_limit": (1, 10),
               "warn_mute_minutes": (1, 10080), "xp_per_message": (0, 1000),
               "credits_per_message": (0, 1000), "slowmode": (0, 21600)}
    if key not in numeric and key not in ("log_chat_id", "welcome_text", "goodbye_text"):
        return await message.reply(usage)
    if key in numeric:
        try:
            n = int(value)
            low, high = numeric[key]
            if not low <= n <= high:
                raise ValueError
        except ValueError:
            return await message.reply(f"Значение должно быть числом от {numeric[key][0]} до {numeric[key][1]}.")
    if key == "log_chat_id":
        try:
            if value:
                int(value)
        except ValueError:
            return await message.reply("ID лог-чата должен быть числом.")
    set_setting(message.chat.id, key, value)
    if key == "slowmode":
        try:
            await bot.set_chat_slow_mode_delay(message.chat.id, int(value))
        except Exception as exc:
            await message.reply("Настройка сохранена, но Telegram не применил slowmode: " + escape(str(exc)))
            return
    await message.reply(f"✅ Параметр <b>{escape(key)}</b> сохранён.", parse_mode="HTML")

# -------------------- ADMIN LIST AND ROLES --------------------
@dp.message(F.chat.type.in_({"group", "supergroup"}) & F.text.lower().in_({"!админы", "!состав", "!состав_админов"}))
async def cmd_list_admins(message: types.Message):
    if not is_chat_active(message.chat.id):
        return
    rows = db_all("SELECT user_id,role FROM bot_admins WHERE chat_id=?", (message.chat.id,))
    lines = ["🛡 <b>Администрация группы</b>"]
    for row in rows:
        try:
            member = await bot.get_chat_member(message.chat.id, row["user_id"])
            name = escape(member.user.full_name)
        except Exception:
            name = "ID " + str(row["user_id"])
        lines.append(f"• {name} — {row['role']}")
    try:
        admins = await bot.get_chat_administrators(message.chat.id)
        for member in admins:
            if member.status == "creator":
                lines.append("• " + escape(member.user.full_name) + " — владелец")
    except Exception:
        pass
    if len(lines) == 1:
        lines.append("Администраторы не найдены.")
    await message.answer("\n".join(lines), parse_mode="HTML")

@dp.message(F.text.lower().startswith(("!выдать", "!снятьроль")), F.reply_to_message)
async def manage_role(message: types.Message):
    if message.chat.type not in ("group", "supergroup") or not await require_rank(message, 3):
        return
    args = message.text.lower().split()
    target = message.reply_to_message.from_user
    if target.is_bot or target.id == message.from_user.id:
        return await message.reply("Нельзя назначить роль боту или самому себе.")
    if args[0] == "!снятьроль":
        db_exec("DELETE FROM bot_admins WHERE chat_id=? AND user_id=?", (message.chat.id, target.id))
        return await message.reply("Роль бота снята.")
    if len(args) != 2 or args[1] not in ("младший", "старший"):
        return await message.reply("Ответьте на сообщение командой !выдать младший или !выдать старший.")
    role = "junior" if args[1] == "младший" else "senior"
    db_exec("INSERT INTO bot_admins(chat_id,user_id,role) VALUES(?,?,?) "
            "ON CONFLICT(chat_id,user_id) DO UPDATE SET role=excluded.role",
            (message.chat.id, target.id, role))
    await message.reply(f"✅ {escape(target.full_name)} назначен: {args[1]} администратор.")

# -------------------- MODERATION --------------------
@dp.message(F.chat.type.in_({"group", "supergroup"}) & F.text.lower().startswith(("-чат", "/closechat")))
async def close_chat(message: types.Message):
    if not is_chat_active(message.chat.id):
        return
    if not await require_rank(message, 1, "❌ Закрывать чат могут администраторы."):
        return
    if get_close_mode(message.chat.id) == "native":
        await bot.set_chat_permissions(message.chat.id, types.ChatPermissions(can_send_messages=False))
        await message.answer("🔒 Чат закрыт средствами Telegram.")
    else:
        duration = parse_time(message.text.split()[1]) if len(message.text.split()) > 1 else timedelta(hours=1)
        if not duration:
            return await message.reply("Укажите длительность, например: -чат 30м")
        members = db_all("SELECT user_id FROM users WHERE chat_id=?", (message.chat.id,))
        count = 0
        until = datetime.now(timezone.utc) + duration
        for row in members:
            uid = row["user_id"]
            if await get_admin_rank(message.chat.id, uid) < 1:
                try:
                    await bot.restrict_chat_member(message.chat.id, uid,
                        types.ChatPermissions(can_send_messages=False), until_date=until)
                    count += 1
                except Exception:
                    log.debug("Could not restrict %s", uid, exc_info=True)
        await message.answer(f"🔇 Ограничены {count} известных боту участников на {duration_text(duration)}.")
    await log_action(message.chat.id, "🔒 Чат закрыт администратором " + escape(message.from_user.full_name))

@dp.message(F.chat.type.in_({"group", "supergroup"}) & F.text.lower().in_({"+чат", "/openchat"}))
async def open_chat(message: types.Message):
    if not is_chat_active(message.chat.id) or not await require_rank(message, 1):
        return
    perms = types.ChatPermissions(can_send_messages=True, can_send_media_messages=True,
        can_send_other_messages=True, can_add_web_page_previews=True)
    if get_close_mode(message.chat.id) == "native":
        await bot.set_chat_permissions(message.chat.id, perms)
        await message.answer("🔓 Чат открыт.")
    else:
        count = 0
        for row in db_all("SELECT user_id FROM users WHERE chat_id=?", (message.chat.id,)):
            if await get_admin_rank(message.chat.id, row["user_id"]) < 1:
                try:
                    await bot.restrict_chat_member(message.chat.id, row["user_id"], perms)
                    count += 1
                except Exception:
                    pass
        await message.answer(f"🔓 Ограничения сняты у {count} известных участников.")

async def moderate_reply(message, action):
    if not message.reply_to_message:
        return await message.reply("Ответьте на сообщение участника.")
    target = message.reply_to_message.from_user
    if not target or target.is_bot or target.id == message.from_user.id:
        return await message.reply("Эту цель нельзя использовать.")
    actor_rank = await get_admin_rank(message.chat.id, message.from_user.id)
    target_rank = await get_admin_rank(message.chat.id, target.id)
    needed = 2 if action in ("ban", "unban") else 1
    if actor_rank < needed:
        return await message.reply("Недостаточно прав для этой команды.")
    if target_rank >= actor_rank and target_rank > 0:
        return await message.reply("Нельзя применять это действие к администратору равного или более высокого ранга.")
    args = message.text.split()
    duration = parse_time(args[1]) if len(args) > 1 else None
    if action == "mute":
        duration = duration or timedelta(hours=1)
        await bot.restrict_chat_member(message.chat.id, target.id,
            types.ChatPermissions(can_send_messages=False), until_date=datetime.now(timezone.utc)+duration)
        result = f"🔇 {escape(target.full_name)} получил мут на {duration_text(duration)}."
    elif action == "unmute":
        await bot.restrict_chat_member(message.chat.id, target.id, types.ChatPermissions(
            can_send_messages=True, can_send_media_messages=True, can_send_other_messages=True,
            can_add_web_page_previews=True))
        result = f"🔊 Ограничения для {escape(target.full_name)} сняты."
    elif action == "ban":
        await bot.ban_chat_member(message.chat.id, target.id,
            until_date=datetime.now(timezone.utc)+duration if duration else None)
        result = f"🚫 {escape(target.full_name)} заблокирован" + (f" на {duration_text(duration)}." if duration else " навсегда.")
    else:
        await bot.unban_chat_member(message.chat.id, target.id, only_if_banned=False)
        result = f"✅ {escape(target.full_name)} разблокирован."
    await message.answer(result, parse_mode="HTML")
    await log_action(message.chat.id, result)

@dp.message(F.text.lower().startswith(("!мут", "/mute")), F.reply_to_message)
async def cmd_mute(message):
    if is_chat_active(message.chat.id): await moderate_reply(message, "mute")

@dp.message(F.text.lower().startswith(("!размут", "/unmute")), F.reply_to_message)
async def cmd_unmute(message):
    if is_chat_active(message.chat.id): await moderate_reply(message, "unmute")

@dp.message(F.text.lower().startswith(("!бан", "/ban")), F.reply_to_message)
async def cmd_ban(message):
    if is_chat_active(message.chat.id): await moderate_reply(message, "ban")

@dp.message(F.text.lower().startswith(("!разбан", "/unban")), F.reply_to_message)
async def cmd_unban(message):
    if is_chat_active(message.chat.id): await moderate_reply(message, "unban")

@dp.message(F.text.lower().startswith(("!варн", "!предупреждение")), F.reply_to_message)
async def cmd_warn(message):
    if not is_chat_active(message.chat.id) or not setting_on(message.chat.id, "warn_enabled"):
        return
    if not await require_rank(message, 1):
        return
    target = message.reply_to_message.from_user
    if not target or target.is_bot or target.id == message.from_user.id:
        return await message.reply("Некорректная цель.")
    if await get_admin_rank(message.chat.id, target.id) >= await get_admin_rank(message.chat.id, message.from_user.id):
        return await message.reply("Нельзя выдать предупреждение администратору равного или более высокого ранга.")
    data = get_user_data(target.id, message.chat.id)
    warns = data[4] + 1
    db_exec("UPDATE users SET warns=? WHERE user_id=? AND chat_id=?", (warns, target.id, message.chat.id))
    limit = int(get_setting(message.chat.id, "warn_limit"))
    result = f"⚠️ {escape(target.full_name)} получил предупреждение ({warns}/{limit})."
    if warns >= limit:
        minutes = int(get_setting(message.chat.id, "warn_mute_minutes"))
        try:
            await bot.restrict_chat_member(message.chat.id, target.id,
                types.ChatPermissions(can_send_messages=False),
                until_date=datetime.now(timezone.utc)+timedelta(minutes=minutes))
            db_exec("UPDATE users SET warns=0 WHERE user_id=? AND chat_id=?", (target.id, message.chat.id))
            result += f"\n🔇 Автоматический мут на {minutes} мин.; счётчик предупреждений сброшен."
        except Exception as exc:
            result += "\n⚠️ Автомут не выполнен: " + escape(str(exc))
    await message.answer(result, parse_mode="HTML")
    await log_action(message.chat.id, result)

@dp.message(F.text.lower().startswith("!снятьварн"), F.reply_to_message)
async def cmd_unwarn(message):
    if not await require_rank(message, 1): return
    target = message.reply_to_message.from_user
    data = get_user_data(target.id, message.chat.id)
    warns = max(0, data[4]-1)
    db_exec("UPDATE users SET warns=? WHERE user_id=? AND chat_id=?", (warns, target.id, message.chat.id))
    await message.reply(f"✅ Предупреждений у {escape(target.full_name)}: {warns}.", parse_mode="HTML")

# -------------------- DEVELOPER COMMANDS --------------------
@dp.message(F.text.lower().in_({"!выключить", "!пауза", "/off"}))
async def disable_bot(message):
    if message.from_user.id != DEVELOPER_ID: return
    save_chat_info(message.chat.id, message.chat.title)
    db_exec("UPDATE chats SET is_active=0 WHERE chat_id=?", (message.chat.id,))
    await message.answer("🛑 Бот отключён в этом чате.")

@dp.message(F.text.lower().in_({"!включить", "!старт", "/on"}))
async def enable_bot(message):
    if message.from_user.id != DEVELOPER_ID: return
    save_chat_info(message.chat.id, message.chat.title)
    db_exec("UPDATE chats SET is_active=1 WHERE chat_id=?", (message.chat.id,))
    await message.answer("✅ Бот включён в этом чате.")

@dp.message(F.text.lower().in_({"!бан_чата", "/banchat"}))
async def blacklist_chat(message):
    if message.from_user.id != DEVELOPER_ID: return
    save_chat_info(message.chat.id, message.chat.title)
    db_exec("UPDATE chats SET is_blacklisted=1,is_active=0 WHERE chat_id=?", (message.chat.id,))
    await message.answer("🚫 Чат добавлен в чёрный список.")
    await bot.leave_chat(message.chat.id)

@dp.message(F.text.lower().startswith("!рассылка"))
async def broadcast_message(message):
    if message.from_user.id != DEVELOPER_ID: return
    body = message.text.partition(" ")[2].strip()
    if not body: return await message.reply("После команды укажите текст рассылки.")
    sent = failed = 0
    for row in db_all("SELECT chat_id FROM chats WHERE is_active=1 AND is_blacklisted=0"):
        try:
            await bot.send_message(row["chat_id"], "📢 <b>Объявление:</b>\n\n" + escape(body), parse_mode="HTML")
            sent += 1
        except Exception:
            failed += 1
    await message.reply(f"📊 Рассылка завершена. Отправлено: {sent}; ошибок: {failed}.")

@dp.message(F.text.lower().in_({"!статусбота", "/botstatus"}))
async def bot_status(message):
    if message.from_user.id != DEVELOPER_ID: return
    chats = db_one("SELECT COUNT(*) AS n FROM chats")["n"]
    users = db_one("SELECT COUNT(DISTINCT user_id) AS n FROM users")["n"]
    await message.answer(f"🤖 <b>moder-bot</b>\nГрупп в базе: {chats}\nПользователей в базе: {users}", parse_mode="HTML")

@dp.message(F.text.lower().startswith("!триггер"))
async def manage_trigger(message):
    if message.chat.type not in ("group", "supergroup") or not await require_rank(message, 2):
        return
    raw = message.text.partition(" ")[2].strip()
    if raw.lower().startswith("добавить "):
        payload = raw[8:].strip()
        if "|" not in payload:
            return await message.reply("Формат: !триггер добавить ключ | ответ")
        keyword, response = [part.strip() for part in payload.split("|", 1)]
        if not keyword or not response or len(keyword) > 80 or len(response) > 1500:
            return await message.reply("Ключ: до 80 символов, ответ: до 1500 символов.")
        db_exec("INSERT INTO triggers(chat_id,keyword,response) VALUES(?,?,?) ON CONFLICT(chat_id,keyword) DO UPDATE SET response=excluded.response", (message.chat.id, keyword.lower(), response))
        return await message.reply("Триггер сохранён.")
    if raw.lower().startswith("удалить "):
        keyword = raw[8:].strip().lower()
        db_exec("DELETE FROM triggers WHERE chat_id=? AND keyword=?", (message.chat.id, keyword))
        return await message.reply("Триггер удалён, если он существовал.")
    rows = db_all("SELECT keyword FROM triggers WHERE chat_id=? ORDER BY keyword", (message.chat.id,))
    listing = "\\n".join("• " + escape(row["keyword"]) for row in rows) or "Триггеров пока нет."
    await message.reply("Триггеры группы:\\n" + listing + "\\nДобавить: !триггер добавить привет | Привет!", parse_mode="HTML")

@dp.message(F.text.lower().in_({"!помощь", "/help"}))
async def help_command(message):
    await message.answer("<b>moder-bot — команды</b>\\n!настройки — настройки группы\\n!профиль — профиль\\n!мут 30м / !размут — мут и размут (ответом)\\n!бан / !разбан — блокировка (ответом)\\n!варн / !снятьварн — предупреждения (ответом)\\n!выдать младший / !выдать старший — роли (ответом)\\n!триггер — управление автоответами\\n!параметр ключ значение — точная настройка", parse_mode="HTML")

# -------------------- PROFILES AND CHAT EVENTS --------------------
@dp.message(F.text.lower().in_({"!профиль", "!стата", "/profile", "!баланс", "статус", "профиль"}))
async def cmd_profile(message):
    target = message.reply_to_message.from_user if message.reply_to_message else message.from_user
    if message.chat.type == "private":
        row = db_one("SELECT SUM(messages) msgs,SUM(xp) xp,MAX(level) lvl,SUM(karma) karma,SUM(credits) credits "
                     "FROM users WHERE user_id=?", (target.id,))
        if not row or row["msgs"] is None:
            return await message.reply("Пока нет статистики. Напишите сообщение в группе с ботом.")
        return await message.reply(
            f"👤 <b>Профиль: {escape(target.full_name)}</b>\n"
            f"💰 Кредиты: <b>{row['credits'] or 0}</b>\n⭐ Уровень: <b>{row['lvl'] or 1}</b> ({row['xp'] or 0} XP)\n"
            f"💬 Сообщений: <b>{row['msgs'] or 0}</b>\n💖 Карма: <b>{row['karma'] or 0}</b>", parse_mode="HTML")
    if not setting_on(message.chat.id, "profile_public") and target.id != message.from_user.id:
        if await get_admin_rank(message.chat.id, message.from_user.id) < 1:
            return await message.reply("Просмотр чужих профилей отключён.")
    msgs, xp, level, karma, warns, credits = get_user_data(target.id, message.chat.id)
    rank = await get_admin_rank(message.chat.id, target.id)
    rank_name = {4:"Разработчик",3:"Создатель",2:"Старший администратор",1:"Младший администратор",0:"Участник"}.get(rank)
    await message.reply(
        f"📊 <b>Профиль: {escape(target.full_name)}</b>\n"
        f"🔹 Статус: <b>{rank_name}</b>\n💰 Кредиты: <b>{credits}</b>\n"
        f"⭐ Уровень: <b>{level}</b> ({xp} XP)\n💬 Сообщений: <b>{msgs}</b>\n"
        f"💖 Карма: <b>{karma}</b>\n⚠️ Предупреждения: <b>{warns}</b>", parse_mode="HTML")

@dp.message(F.chat.type.in_({"group", "supergroup"}))
async def group_handler(message: types.Message):
    if not message.from_user or message.from_user.is_bot:
        return
    chat_id, user_id = message.chat.id, message.from_user.id
    save_chat_info(chat_id, message.chat.title)
    if not is_chat_active(chat_id):
        return
    # Service messages and membership events.
    if message.new_chat_members:
        if setting_on(chat_id, "welcome"):
            for member in message.new_chat_members:
                template = get_setting(chat_id, "welcome_text")
                text = template.replace("{name}", escape(member.full_name)).replace("{id}", str(member.id))
                await message.answer(text, parse_mode="HTML")
        if setting_on(chat_id, "delete_service"):
            try:
                await message.delete()
            except Exception:
                pass
        return
    if message.left_chat_member:
        if setting_on(chat_id, "goodbye"):
            template = get_setting(chat_id, "goodbye_text")
            text = template.replace("{name}", escape(message.left_chat_member.full_name))
            await message.answer(text, parse_mode="HTML")
        if setting_on(chat_id, "delete_service"):
            try:
                await message.delete()
            except Exception:
                pass
        return
    if not message.text and not message.caption:
        return
    body = (message.text or message.caption or "").strip()
    lower = body.lower()
    db_exec("INSERT OR IGNORE INTO users(user_id,chat_id) VALUES(?,?)", (user_id, chat_id))

    if message.reply_to_message and lower in ("+", "спс", "спасибо", "благодарю") and setting_on(chat_id, "karma_enabled"):
        target = message.reply_to_message.from_user
        if target and target.id != user_id:
            db_exec("INSERT OR IGNORE INTO users(user_id,chat_id) VALUES(?,?)", (target.id, chat_id))
            db_exec("UPDATE users SET karma=karma+1 WHERE user_id=? AND chat_id=?", (target.id, chat_id))
            return await message.reply("⭐ Карма повышена!")

    if setting_on(chat_id, "antiflood"):
        now = time.monotonic()
        key = (chat_id, user_id)
        bucket = FLOOD.setdefault(key, [])
        bucket[:] = [stamp for stamp in bucket if now-stamp <= int(get_setting(chat_id, "flood_window"))]
        bucket.append(now)
        if len(bucket) > int(get_setting(chat_id, "flood_limit")) and await get_admin_rank(chat_id, user_id) == 0:
            try:
                await message.delete()
                await bot.restrict_chat_member(chat_id, user_id,
                    types.ChatPermissions(can_send_messages=False),
                    until_date=datetime.now(timezone.utc)+timedelta(seconds=30))
                await message.answer(f"🚦 {escape(message.from_user.first_name)}, слишком много сообщений. Мут на 30 секунд.")
                await log_action(chat_id, f"Антифлуд: {escape(message.from_user.full_name)} ({user_id})")
            except Exception:
                log.exception("Antiflood action failed")
            bucket.clear()
            return

    if setting_on(chat_id, "antilink") and not setting_on(chat_id, "allow_links") and await get_admin_rank(chat_id, user_id) == 0:
        has_link = bool(re.search(r"(https?://|www\.|t\.me/|telegram\.me/)", lower))
        if has_link and (message.text or setting_on(chat_id, "media_links")):
            try:
                await message.delete()
                await message.answer(f"⚠️ {escape(message.from_user.first_name)}, ссылки здесь запрещены.")
                await log_action(chat_id, f"Удалена ссылка от {escape(message.from_user.full_name)}")
            except Exception:
                log.exception("Could not delete link")
            return

    if message.from_user and message.reply_to_message and lower.startswith("!"):
        pass
    if setting_on(chat_id, "triggers_enabled"):
        trigger = db_one("SELECT response FROM triggers WHERE chat_id=? AND keyword=?", (chat_id, lower))
        if trigger:
            await message.reply(trigger["response"])

    msgs, xp, level, karma, warns, credits = get_user_data(user_id, chat_id)
    msgs += 1
    if setting_on(chat_id, "xp_enabled"):
        xp += int(get_setting(chat_id, "xp_per_message"))
        new_level = level
        while xp >= new_level * 100:
            xp -= new_level * 100
            new_level += 1
            if setting_on(chat_id, "economy_enabled"):
                credits += 50
            if setting_on(chat_id, "levelup_notice"):
                await message.answer(f"🎉 {escape(message.from_user.first_name)} достиг уровня <b>{new_level}</b>!", parse_mode="HTML")
        level = new_level
    if setting_on(chat_id, "economy_enabled"):
        credits += int(get_setting(chat_id, "credits_per_message"))
    db_exec("UPDATE users SET messages=?,xp=?,level=?,credits=? WHERE user_id=? AND chat_id=?",
            (msgs, xp, level, credits, user_id, chat_id))

FLOOD = {}

@dp.message(F.chat.type == "private", Command("start"))
async def private_start(message):
    await message.answer("Привет! Я moder-bot. Добавьте меня в группу и выдайте права администратора.\n"
                         "Команда настроек в группе: !настройки")

async def main():
    await start_web_server()
    log.info("moder-bot starting")
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await bot.session.close()
        conn.close()

if __name__ == "__main__":
    asyncio.run(main())
