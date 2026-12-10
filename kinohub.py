"""
Kinohub — Telegram kino/serial katalogi boti + Web ilova (Telegram Mini App).

Barcha sozlamalar environment variable orqali beriladi (Render dashboard'da
"Environment" bo'limiga qo'yiladi), kodning hech bir joyida token yozilmaydi:

  BOT_TOKEN      - @BotFather'dan olingan token (majburiy)
  ADMIN_IDS      - admin Telegram ID'lari, vergul bilan: "123456789,987654321" (majburiy)
  WEBAPP_URL     - web ilova ochiladigan to'liq https manzil (ixtiyoriy, Render
                   bo'lsa avtomatik aniqlanadi)
  PORT           - web server porti (Render o'zi beradi, standart 8080)
  DB_PATH        - sqlite fayl yo'li (standart: kinohub.db)
"""

import asyncio
import logging
import os
import random
import string
from datetime import datetime, timedelta, timezone

import aiosqlite
from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode, ChatMemberStatus
from aiogram.filters import CommandStart, Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ReplyKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardRemove,
    WebAppInfo,
    MenuButtonWebApp,
    MenuButtonDefault,
    BotCommand,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("kinohub")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
ADMIN_IDS = {
    int(x) for x in os.environ.get("ADMIN_IDS", "").replace(" ", "").split(",") if x
}
DB_PATH = os.environ.get("DB_PATH", "kinohub.db")
PORT = int(os.environ.get("PORT", "8080"))

_render_host = os.environ.get("RENDER_EXTERNAL_HOSTNAME")
WEBAPP_URL = os.environ.get("WEBAPP_URL") or (
    f"https://{_render_host}" if _render_host else ""
)

if not BOT_TOKEN:
    raise SystemExit("BOT_TOKEN environment variable kerak (Render > Environment'ga qo'ying)")
if not ADMIN_IDS:
    log.warning("ADMIN_IDS berilmagan — admin panel hech kimga ko'rinmaydi")

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())
router = Router()
dp.include_router(router)


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS movies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT UNIQUE NOT NULL,
    title TEXT NOT NULL,
    genre TEXT DEFAULT '',
    year INTEGER,
    description TEXT DEFAULT '',
    file_id TEXT NOT NULL,
    file_type TEXT NOT NULL,
    poster_file_id TEXT,
    is_premium INTEGER DEFAULT 0,
    views INTEGER DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    username TEXT,
    first_name TEXT,
    joined_at TEXT NOT NULL,
    is_premium INTEGER DEFAULT 0,
    premium_until TEXT,
    is_blocked INTEGER DEFAULT 0,
    last_active TEXT
);

CREATE TABLE IF NOT EXISTS channels (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id TEXT NOT NULL,
    title TEXT,
    invite_link TEXT
);

CREATE TABLE IF NOT EXISTS saved (
    user_id INTEGER NOT NULL,
    movie_id INTEGER NOT NULL,
    PRIMARY KEY (user_id, movie_id)
);

CREATE TABLE IF NOT EXISTS ratings (
    user_id INTEGER NOT NULL,
    movie_id INTEGER NOT NULL,
    rating INTEGER NOT NULL,
    PRIMARY KEY (user_id, movie_id)
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


async def db_init():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(SCHEMA)
        await db.commit()


async def get_setting(key: str, default: str = "") -> str:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT value FROM settings WHERE key=?", (key,))
        row = await cur.fetchone()
        return row[0] if row else default


async def set_setting(key: str, value: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO settings(key, value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        await db.commit()


def gen_code() -> str:
    return "".join(random.choices(string.digits, k=5))


async def touch_user(u):
    now = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO users(user_id, username, first_name, joined_at, last_active) "
            "VALUES(?,?,?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, "
            "first_name=excluded.first_name, last_active=excluded.last_active",
            (u.id, u.username or "", u.first_name or "", now, now),
        )
        await db.commit()


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


# --------------------------------------------------------------------------
# Mandatory subscription
# --------------------------------------------------------------------------

async def get_channels():
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT id, chat_id, title, invite_link FROM channels")
        return await cur.fetchall()


async def not_subscribed_channels(user_id: int):
    missing = []
    for _id, chat_id, title, invite_link in await get_channels():
        try:
            member = await bot.get_chat_member(chat_id, user_id)
            if member.status in (ChatMemberStatus.LEFT, ChatMemberStatus.KICKED):
                missing.append((chat_id, title, invite_link))
        except Exception as e:
            log.warning("Kanal tekshirishda xato (%s): %s", chat_id, e)
    return missing


def subscribe_keyboard(missing):
    rows = []
    for chat_id, title, invite_link in missing:
        url = invite_link or f"https://t.me/{str(chat_id).lstrip('@')}"
        rows.append([InlineKeyboardButton(text=f"➕ {title or chat_id}", url=url)])
    rows.append([InlineKeyboardButton(text="✅ Tekshirish", callback_data="check_sub")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# --------------------------------------------------------------------------
# Keyboards
# --------------------------------------------------------------------------

def main_menu(user_id: int) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text="🔍 Qidirish"), KeyboardButton(text="🎲 Tasodifiy")],
        [KeyboardButton(text="🔥 Top"), KeyboardButton(text="🆕 Yangi")],
        [KeyboardButton(text="⭐ Reyting"), KeyboardButton(text="❤️ Saqlanganlar")],
        [KeyboardButton(text="🎞 Janrlar")],
    ]
    if WEBAPP_URL:
        rows.append([KeyboardButton(text="🌐 Kino katalogi", web_app=WebAppInfo(url=WEBAPP_URL))])
    if is_admin(user_id):
        rows.append([KeyboardButton(text="🗄 Boshqaruv")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def admin_menu() -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text="🎬 Kinolar"), KeyboardButton(text="📊 Statistika")],
        [KeyboardButton(text="📨 Xabar yuborish"), KeyboardButton(text="🔍 Foydalanuvchini topish")],
        [KeyboardButton(text="🔐 Majburiy kanallar"), KeyboardButton(text="💎 Premium/VIP sozlash")],
        [KeyboardButton(text="⬅️ Orqaga")],
    ]
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def movies_menu() -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text="➕ Kino yuklash")],
        [KeyboardButton(text="📋 Kinolar ro'yxati")],
        [KeyboardButton(text="⬅️ Orqaga")],
    ]
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


# --------------------------------------------------------------------------
# FSM states
# --------------------------------------------------------------------------

class AddMovie(StatesGroup):
    waiting_file = State()
    waiting_title = State()
    waiting_genre = State()
    waiting_year = State()
    waiting_description = State()


class SearchMovie(StatesGroup):
    waiting_query = State()


class Broadcast(StatesGroup):
    waiting_message = State()


class FindUser(StatesGroup):
    waiting_query = State()


class AddChannel(StatesGroup):
    waiting_channel = State()


class GrantPremium(StatesGroup):
    waiting_user = State()
    waiting_days = State()


# --------------------------------------------------------------------------
# Helpers to render a movie card
# --------------------------------------------------------------------------

async def send_movie(chat_id: int, movie_row, user_id: int):
    (mid, code, title, genre, year, description, file_id, file_type,
     poster_file_id, is_premium, views) = movie_row

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE movies SET views = views + 1 WHERE id=?", (mid,))
        await db.commit()
        cur = await db.execute(
            "SELECT 1 FROM saved WHERE user_id=? AND movie_id=?", (user_id, mid)
        )
        saved = await cur.fetchone() is not None

    caption = f"🎬 <b>{title}</b>\n"
    if genre:
        caption += f"🏷 Janr: {genre}\n"
    if year:
        caption += f"📅 Yil: {year}\n"
    if description:
        caption += f"\n{description}\n"
    caption += f"\n🔑 Kod: <code>{code}</code>"

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="💔 Saqlangandan olib tashlash" if saved else "❤️ Saqlash",
                    callback_data=f"save:{mid}",
                ),
                InlineKeyboardButton(text="⭐ Baholash", callback_data=f"rate:{mid}"),
            ]
        ]
    )

    if file_type == "video":
        await bot.send_video(chat_id, file_id, caption=caption, reply_markup=kb)
    else:
        await bot.send_document(chat_id, file_id, caption=caption, reply_markup=kb)


async def find_movie_by_code_or_title(query: str):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT id, code, title, genre, year, description, file_id, file_type, "
            "poster_file_id, is_premium, views FROM movies WHERE code=?",
            (query,),
        )
        row = await cur.fetchone()
        if row:
            return [row]
        cur = await db.execute(
            "SELECT id, code, title, genre, year, description, file_id, file_type, "
            "poster_file_id, is_premium, views FROM movies WHERE title LIKE ? LIMIT 20",
            (f"%{query}%",),
        )
        return await cur.fetchall()


# --------------------------------------------------------------------------
# User handlers
# --------------------------------------------------------------------------

@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandStart = None):
    await touch_user(message.from_user)

    # deep-link orqali kelgan kod: /start m_12345
    args = message.text.split(maxsplit=1)
    if len(args) > 1 and args[1].startswith("m_"):
        code = args[1][2:]
        missing = await not_subscribed_channels(message.from_user.id)
        if missing:
            await message.answer(
                "📢 Botdan foydalanish uchun quyidagi kanallarga obuna bo'ling:",
                reply_markup=subscribe_keyboard(missing),
            )
            return
        rows = await find_movie_by_code_or_title(code)
        if rows:
            await send_movie(message.chat.id, rows[0], message.from_user.id)
        else:
            await message.answer("Kino topilmadi.")
        return

    missing = await not_subscribed_channels(message.from_user.id)
    if missing:
        await message.answer(
            "📢 Botdan foydalanish uchun quyidagi kanallarga obuna bo'ling, "
            "so'ng \"✅ Tekshirish\" tugmasini bosing:",
            reply_markup=subscribe_keyboard(missing),
        )
        return

    await message.answer(
        f"👋 Assalomu alaykum, {message.from_user.first_name}!\n\n"
        "Botimizga xush kelibsiz. Kino kodini yuboring yoki pastdagi menyudan foydalaning.",
        reply_markup=main_menu(message.from_user.id),
    )


@router.callback_query(F.data == "check_sub")
async def cb_check_sub(call: CallbackQuery):
    missing = await not_subscribed_channels(call.from_user.id)
    if missing:
        await call.answer("Hali barcha kanallarga obuna bo'lmadingiz ❌", show_alert=True)
        return
    await call.message.delete()
    await call.message.answer(
        "✅ Obuna tasdiqlandi! Botdan foydalanishingiz mumkin.",
        reply_markup=main_menu(call.from_user.id),
    )


@router.callback_query(F.data.startswith("save:"))
async def cb_save(call: CallbackQuery):
    mid = int(call.data.split(":")[1])
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT 1 FROM saved WHERE user_id=? AND movie_id=?",
            (call.from_user.id, mid),
        )
        exists = await cur.fetchone()
        if exists:
            await db.execute(
                "DELETE FROM saved WHERE user_id=? AND movie_id=?",
                (call.from_user.id, mid),
            )
            await call.answer("Saqlanganlardan olib tashlandi")
        else:
            await db.execute(
                "INSERT INTO saved(user_id, movie_id) VALUES(?,?)",
                (call.from_user.id, mid),
            )
            await call.answer("Saqlandi ❤️")
        await db.commit()


@router.callback_query(F.data.startswith("rate:"))
async def cb_rate(call: CallbackQuery):
    mid = int(call.data.split(":")[1])
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text=str(n), callback_data=f"rateval:{mid}:{n}")
            for n in range(1, 6)
        ]]
    )
    await call.message.answer("Nechchi baho qo'yasiz?", reply_markup=kb)
    await call.answer()


@router.callback_query(F.data.startswith("rateval:"))
async def cb_rateval(call: CallbackQuery):
    _, mid, val = call.data.split(":")
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO ratings(user_id, movie_id, rating) VALUES(?,?,?) "
            "ON CONFLICT(user_id, movie_id) DO UPDATE SET rating=excluded.rating",
            (call.from_user.id, int(mid), int(val)),
        )
        await db.commit()
    await call.message.edit_text(f"Rahmat! Bahoyingiz: {'⭐' * int(val)}")
    await call.answer()


@router.message(F.text == "🔍 Qidirish")
async def btn_search(message: Message, state: FSMContext):
    await state.set_state(SearchMovie.waiting_query)
    await message.answer("Kino nomi yoki kodini yuboring:")


@router.message(StateFilter(SearchMovie.waiting_query))
async def do_search(message: Message, state: FSMContext):
    await state.clear()
    rows = await find_movie_by_code_or_title(message.text.strip())
    if not rows:
        await message.answer("Hech narsa topilmadi 😔")
        return
    if len(rows) == 1:
        await send_movie(message.chat.id, rows[0], message.from_user.id)
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"{r[2]} ({r[4] or '—'})", callback_data=f"open:{r[0]}")]
            for r in rows
        ]
    )
    await message.answer(f"{len(rows)} ta natija topildi:", reply_markup=kb)


@router.callback_query(F.data.startswith("open:"))
async def cb_open(call: CallbackQuery):
    mid = int(call.data.split(":")[1])
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT id, code, title, genre, year, description, file_id, file_type, "
            "poster_file_id, is_premium, views FROM movies WHERE id=?",
            (mid,),
        )
        row = await cur.fetchone()
    if row:
        await send_movie(call.message.chat.id, row, call.from_user.id)
    await call.answer()


@router.message(F.text == "🎲 Tasodifiy")
async def btn_random(message: Message):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT id, code, title, genre, year, description, file_id, file_type, "
            "poster_file_id, is_premium, views FROM movies ORDER BY RANDOM() LIMIT 1"
        )
        row = await cur.fetchone()
    if row:
        await send_movie(message.chat.id, row, message.from_user.id)
    else:
        await message.answer("Hozircha kinolar bazasi bo'sh.")


@router.message(F.text == "🔥 Top")
async def btn_top(message: Message):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT id, title, views FROM movies ORDER BY views DESC LIMIT 10"
        )
        rows = await cur.fetchall()
    if not rows:
        await message.answer("Hozircha kinolar bazasi bo'sh.")
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"{r[1]} ({r[2]} 👁)", callback_data=f"open:{r[0]}")]
            for r in rows
        ]
    )
    await message.answer("🔥 Eng ko'p ko'rilgan kinolar:", reply_markup=kb)


@router.message(F.text == "🆕 Yangi")
async def btn_new(message: Message):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT id, title FROM movies ORDER BY created_at DESC LIMIT 10"
        )
        rows = await cur.fetchall()
    if not rows:
        await message.answer("Hozircha kinolar bazasi bo'sh.")
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=r[1], callback_data=f"open:{r[0]}")] for r in rows
        ]
    )
    await message.answer("🆕 Yangi qo'shilgan kinolar:", reply_markup=kb)


@router.message(F.text == "⭐ Reyting")
async def btn_rating(message: Message):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT m.id, m.title, AVG(r.rating) a FROM movies m "
            "JOIN ratings r ON r.movie_id = m.id "
            "GROUP BY m.id ORDER BY a DESC LIMIT 10"
        )
        rows = await cur.fetchall()
    if not rows:
        await message.answer("Hali hech bir kino baholanmagan.")
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"{r[1]} ({r[2]:.1f}⭐)", callback_data=f"open:{r[0]}")]
            for r in rows
        ]
    )
    await message.answer("⭐ Eng yuqori baholangan kinolar:", reply_markup=kb)


@router.message(F.text == "❤️ Saqlanganlar")
async def btn_saved(message: Message):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT m.id, m.title FROM saved s JOIN movies m ON m.id = s.movie_id "
            "WHERE s.user_id=?",
            (message.from_user.id,),
        )
        rows = await cur.fetchall()
    if not rows:
        await message.answer("Saqlangan kinolaringiz yo'q.")
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=r[1], callback_data=f"open:{r[0]}")] for r in rows
        ]
    )
    await message.answer("❤️ Saqlangan kinolaringiz:", reply_markup=kb)


@router.message(F.text == "🎞 Janrlar")
async def btn_genres(message: Message):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT DISTINCT genre FROM movies WHERE genre != '' ORDER BY genre"
        )
        rows = await cur.fetchall()
    if not rows:
        await message.answer("Hozircha janrlar yo'q.")
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=r[0], callback_data=f"genre:{r[0]}")] for r in rows
        ]
    )
    await message.answer("🎞 Janrni tanlang:", reply_markup=kb)


@router.callback_query(F.data.startswith("genre:"))
async def cb_genre(call: CallbackQuery):
    genre = call.data.split(":", 1)[1]
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT id, title FROM movies WHERE genre=? LIMIT 20", (genre,)
        )
        rows = await cur.fetchall()
    if not rows:
        await call.answer("Bu janrda kino yo'q", show_alert=True)
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=r[1], callback_data=f"open:{r[0]}")] for r in rows
        ]
    )
    await call.message.answer(f"🎞 {genre}:", reply_markup=kb)
    await call.answer()


# To'g'ridan-to'g'ri kino kodi yuborilsa (masalan "10025") — default handler
# pastda, admin matn-state handlerlaridan keyin ro'yxatga olinadi.


# --------------------------------------------------------------------------
# Admin: panel kirish/chiqish
# --------------------------------------------------------------------------

@router.message(F.text == "🗄 Boshqaruv")
async def btn_admin(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer("Admin paneliga xush kelibsiz!\n\nBo'limni tanlang 👇", reply_markup=admin_menu())


@router.message(F.text == "⬅️ Orqaga")
async def btn_back(message: Message, state: FSMContext):
    await state.clear()
    if is_admin(message.from_user.id):
        await message.answer("Asosiy menyudasiz!", reply_markup=main_menu(message.from_user.id))
    else:
        await message.answer("Asosiy menyu:", reply_markup=main_menu(message.from_user.id))


# --------------------------------------------------------------------------
# Admin: Kinolar
# --------------------------------------------------------------------------

@router.message(F.text == "🎬 Kinolar")
async def btn_movies_admin(message: Message):
    if not is_admin(message.from_user.id):
        return
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT COUNT(*) FROM movies")
        count = (await cur.fetchone())[0]
    await message.answer(
        f"🎬 Kinolar bo'limi\n\nJami: {count} ta kino\n\n"
        "➕ Kino yuklash: videoni caption bilan yuboring.\n"
        "Caption formati:\nNomi | Janr | Yil | Tavsif",
        reply_markup=movies_menu(),
    )


@router.message(F.text == "➕ Kino yuklash")
async def btn_add_movie(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.set_state(AddMovie.waiting_file)
    await message.answer(
        "🎬 Kino videosini (yoki faylini) yuboring.\n\n"
        "Caption'ga shu formatda yozsangiz, hammasi bir yo'la saqlanadi:\n"
        "<code>Nomi | Janr | Yil | Tavsif</code>\n\n"
        "Caption yozmasangiz, keyin alohida so'rayman.",
    )


@router.message(StateFilter(AddMovie.waiting_file), F.video | F.document)
async def got_movie_file(message: Message, state: FSMContext):
    if message.video:
        file_id = message.video.file_id
        file_type = "video"
    else:
        file_id = message.document.file_id
        file_type = "document"

    await state.update_data(file_id=file_id, file_type=file_type)

    caption = message.caption or ""
    parts = [p.strip() for p in caption.split("|")]
    if len(parts) >= 1 and parts[0]:
        data = await state.get_data()
        title = parts[0]
        genre = parts[1] if len(parts) > 1 else ""
        year = None
        if len(parts) > 2 and parts[2].isdigit():
            year = int(parts[2])
        description = parts[3] if len(parts) > 3 else ""
        await save_movie(message, state, title, genre, year, description, data)
        return

    await state.set_state(AddMovie.waiting_title)
    await message.answer("Kino nomini yuboring:")


@router.message(StateFilter(AddMovie.waiting_title))
async def got_title(message: Message, state: FSMContext):
    await state.update_data(title=message.text.strip())
    await state.set_state(AddMovie.waiting_genre)
    await message.answer("Janrini yuboring (masalan: Drama):")


@router.message(StateFilter(AddMovie.waiting_genre))
async def got_genre(message: Message, state: FSMContext):
    await state.update_data(genre=message.text.strip())
    await state.set_state(AddMovie.waiting_year)
    await message.answer("Chiqqan yilini yuboring (masalan: 2024), yoki \"-\" deb o'tkazib yuboring:")


@router.message(StateFilter(AddMovie.waiting_year))
async def got_year(message: Message, state: FSMContext):
    text = message.text.strip()
    year = int(text) if text.isdigit() else None
    await state.update_data(year=year)
    await state.set_state(AddMovie.waiting_description)
    await message.answer("Qisqacha tavsif yuboring, yoki \"-\" deb o'tkazib yuboring:")


@router.message(StateFilter(AddMovie.waiting_description))
async def got_description(message: Message, state: FSMContext):
    description = "" if message.text.strip() == "-" else message.text.strip()
    data = await state.get_data()
    await save_movie(
        message, state, data["title"], data.get("genre", ""),
        data.get("year"), description, data,
    )


async def save_movie(message, state, title, genre, year, description, data):
    code = gen_code()
    now = datetime.now(timezone.utc).isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO movies(code, title, genre, year, description, file_id, "
            "file_type, created_at) VALUES(?,?,?,?,?,?,?,?)",
            (code, title, genre, year, description, data["file_id"], data["file_type"], now),
        )
        await db.commit()
    await state.clear()
    await message.answer(
        f"✅ Kino saqlandi!\n\n🎬 {title}\n🔑 Kod: <code>{code}</code>",
        reply_markup=movies_menu(),
    )


@router.message(F.text == "📋 Kinolar ro'yxati")
async def btn_movies_list(message: Message):
    if not is_admin(message.from_user.id):
        return
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT id, code, title FROM movies ORDER BY id DESC LIMIT 30"
        )
        rows = await cur.fetchall()
    if not rows:
        await message.answer("Hozircha kino yo'q.")
        return
    text = "\n".join(f"<code>{r[1]}</code> — {r[2]}" for r in rows)
    await message.answer(f"📋 Oxirgi 30 ta kino:\n\n{text}")


# --------------------------------------------------------------------------
# Admin: Statistika
# --------------------------------------------------------------------------

@router.message(F.text == "📊 Statistika")
async def btn_stats(message: Message):
    if not is_admin(message.from_user.id):
        return
    now = datetime.now(timezone.utc)
    day_ago = (now - timedelta(days=1)).isoformat()
    week_ago = (now - timedelta(days=7)).isoformat()
    month_ago = (now - timedelta(days=30)).isoformat()

    async with aiosqlite.connect(DB_PATH) as db:
        total_users = (await (await db.execute("SELECT COUNT(*) FROM users")).fetchone())[0]
        blocked = (await (await db.execute("SELECT COUNT(*) FROM users WHERE is_blocked=1")).fetchone())[0]
        new_today = (await (await db.execute(
            "SELECT COUNT(*) FROM users WHERE joined_at >= ?", (day_ago,))).fetchone())[0]
        new_week = (await (await db.execute(
            "SELECT COUNT(*) FROM users WHERE joined_at >= ?", (week_ago,))).fetchone())[0]
        new_month = (await (await db.execute(
            "SELECT COUNT(*) FROM users WHERE joined_at >= ?", (month_ago,))).fetchone())[0]
        total_movies = (await (await db.execute("SELECT COUNT(*) FROM movies")).fetchone())[0]

    me = await bot.get_me()
    await message.answer(
        f"📊 Bot statistikasi\n{now.strftime('%d.%m.%Y, %H:%M')}\n\n"
        f"👥 Foydalanuvchilar\n"
        f"• Jami: {total_users} ta\n"
        f"• Botni bloklagan: {blocked} ta\n\n"
        f"📈 Yangi foydalanuvchilar\n"
        f"• Bugun: +{new_today}\n"
        f"• 7 kunda: +{new_week}\n"
        f"• 30 kunda: +{new_month}\n\n"
        f"🎬 Bazadagi kinolar: {total_movies} ta\n\n"
        f"🤖 @{me.username}"
    )


# --------------------------------------------------------------------------
# Admin: Xabar yuborish (broadcast)
# --------------------------------------------------------------------------

@router.message(F.text == "📨 Xabar yuborish")
async def btn_broadcast(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.set_state(Broadcast.waiting_message)
    await message.answer("Barcha foydalanuvchilarga yuboriladigan xabarni yuboring:")


@router.message(StateFilter(Broadcast.waiting_message))
async def do_broadcast(message: Message, state: FSMContext):
    await state.clear()
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT user_id FROM users WHERE is_blocked=0")
        users = [r[0] for r in await cur.fetchall()]

    sent, failed = 0, 0
    status = await message.answer(f"Yuborilmoqda... 0/{len(users)}")
    for i, uid in enumerate(users, 1):
        try:
            await message.copy_to(uid)
            sent += 1
        except Exception:
            failed += 1
        if i % 25 == 0:
            await status.edit_text(f"Yuborilmoqda... {i}/{len(users)}")
        await asyncio.sleep(0.05)
    await status.edit_text(f"✅ Yuborildi: {sent} ta\n❌ Xato: {failed} ta")


# --------------------------------------------------------------------------
# Admin: Foydalanuvchini topish
# --------------------------------------------------------------------------

@router.message(F.text == "🔍 Foydalanuvchini topish")
async def btn_find_user(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.set_state(FindUser.waiting_query)
    await message.answer("Foydalanuvchi ID raqamini yuboring:")


@router.message(StateFilter(FindUser.waiting_query))
async def do_find_user(message: Message, state: FSMContext):
    await state.clear()
    if not message.text.strip().isdigit():
        await message.answer("ID faqat raqamlardan iborat bo'lishi kerak.")
        return
    uid = int(message.text.strip())
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT username, first_name, joined_at, is_premium, is_blocked "
            "FROM users WHERE user_id=?",
            (uid,),
        )
        row = await cur.fetchone()
    if not row:
        await message.answer("Bunday foydalanuvchi topilmadi.")
        return
    username, first_name, joined_at, is_premium, is_blocked = row
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(
                text="🔓 Blokdan chiqarish" if is_blocked else "🚫 Bloklash",
                callback_data=f"toggleblock:{uid}",
            )
        ]]
    )
    await message.answer(
        f"👤 {first_name} (@{username or '—'})\n"
        f"ID: <code>{uid}</code>\n"
        f"Ro'yxatdan o'tgan: {joined_at[:10]}\n"
        f"Premium: {'✅' if is_premium else '❌'}\n"
        f"Bloklangan: {'✅' if is_blocked else '❌'}",
        reply_markup=kb,
    )


@router.callback_query(F.data.startswith("toggleblock:"))
async def cb_toggleblock(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        return
    uid = int(call.data.split(":")[1])
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT is_blocked FROM users WHERE user_id=?", (uid,))
        blocked = (await cur.fetchone())[0]
        await db.execute(
            "UPDATE users SET is_blocked=? WHERE user_id=?", (0 if blocked else 1, uid)
        )
        await db.commit()
    await call.answer("Holat o'zgartirildi ✅")
    await call.message.edit_reply_markup(reply_markup=None)


# --------------------------------------------------------------------------
# Admin: Majburiy kanallar
# --------------------------------------------------------------------------

@router.message(F.text == "🔐 Majburiy kanallar")
async def btn_channels(message: Message):
    if not is_admin(message.from_user.id):
        return
    channels = await get_channels()
    kb_rows = [[InlineKeyboardButton(text=f"🗑 {t or c}", callback_data=f"delchannel:{i}")]
               for i, c, t, l in channels]
    kb_rows.append([InlineKeyboardButton(text="➕ Kanal qo'shish", callback_data="addchannel")])
    await message.answer(
        f"🔐 Majburiy obuna kanallar\n\nJami: {len(channels)} ta",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows),
    )


@router.callback_query(F.data == "addchannel")
async def cb_addchannel(call: CallbackQuery, state: FSMContext):
    await state.set_state(AddChannel.waiting_channel)
    await call.message.answer(
        "Kanal username'ini (@kanal) yoki ID raqamini yuboring.\n"
        "Bot o'sha kanalda ADMIN bo'lishi shart!"
    )
    await call.answer()


@router.message(StateFilter(AddChannel.waiting_channel))
async def do_addchannel(message: Message, state: FSMContext):
    await state.clear()
    chat_id = message.text.strip()
    try:
        chat = await bot.get_chat(chat_id)
        link = chat.invite_link or f"https://t.me/{chat.username}" if chat.username else None
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "INSERT INTO channels(chat_id, title, invite_link) VALUES(?,?,?)",
                (chat_id, chat.title, link),
            )
            await db.commit()
        await message.answer(f"✅ Kanal qo'shildi: {chat.title}")
    except Exception as e:
        await message.answer(
            f"❌ Xato: {e}\n\nBot shu kanalda ADMIN ekanini tekshiring."
        )


@router.callback_query(F.data.startswith("delchannel:"))
async def cb_delchannel(call: CallbackQuery):
    cid = int(call.data.split(":")[1])
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM channels WHERE id=?", (cid,))
        await db.commit()
    await call.answer("O'chirildi ✅")
    await call.message.delete()


# --------------------------------------------------------------------------
# Admin: Premium/VIP
# --------------------------------------------------------------------------

@router.message(F.text == "💎 Premium/VIP sozlash")
async def btn_premium(message: Message):
    if not is_admin(message.from_user.id):
        return
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT COUNT(*) FROM users WHERE is_premium=1")
        count = (await cur.fetchone())[0]
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="➕ Premium berish", callback_data="grantpremium")],
        ]
    )
    await message.answer(
        f"💎 Premium sozlamalar\n\nJami Premium foydalanuvchilar: {count} ta",
        reply_markup=kb,
    )


@router.callback_query(F.data == "grantpremium")
async def cb_grantpremium(call: CallbackQuery, state: FSMContext):
    await state.set_state(GrantPremium.waiting_user)
    await call.message.answer("Foydalanuvchi ID raqamini yuboring:")
    await call.answer()


@router.message(StateFilter(GrantPremium.waiting_user))
async def gp_user(message: Message, state: FSMContext):
    if not message.text.strip().isdigit():
        await message.answer("ID faqat raqam bo'lishi kerak.")
        return
    await state.update_data(uid=int(message.text.strip()))
    await state.set_state(GrantPremium.waiting_days)
    await message.answer("Necha kunga Premium berilsin? (masalan: 30)")


@router.message(StateFilter(GrantPremium.waiting_days))
async def gp_days(message: Message, state: FSMContext):
    if not message.text.strip().isdigit():
        await message.answer("Kunlar soni faqat raqam bo'lishi kerak.")
        return
    data = await state.get_data()
    days = int(message.text.strip())
    until = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET is_premium=1, premium_until=? WHERE user_id=?",
            (until, data["uid"]),
        )
        await db.commit()
    await state.clear()
    await message.answer(f"✅ Foydalanuvchiga {days} kunlik Premium berildi.")
    try:
        await bot.send_message(data["uid"], f"🎉 Sizga {days} kunlik Premium obuna berildi!")
    except Exception:
        pass


# --------------------------------------------------------------------------
# Default: matn = kino kodi
# --------------------------------------------------------------------------

@router.message(F.text)
async def default_text(message: Message):
    await touch_user(message.from_user)
    missing = await not_subscribed_channels(message.from_user.id)
    if missing:
        await message.answer(
            "📢 Avval kanallarga obuna bo'ling:", reply_markup=subscribe_keyboard(missing)
        )
        return
    rows = await find_movie_by_code_or_title(message.text.strip())
    if not rows:
        await message.answer("Kino topilmadi. Kod yoki nomini to'g'ri yuboring.")
        return
    if len(rows) == 1:
        await send_movie(message.chat.id, rows[0], message.from_user.id)
    else:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=r[2], callback_data=f"open:{r[0]}")] for r in rows
            ]
        )
        await message.answer(f"{len(rows)} ta natija topildi:", reply_markup=kb)


# --------------------------------------------------------------------------
# Web app (aiohttp) — katalogni ko'rsatuvchi Mini App + oddiy JSON API
# --------------------------------------------------------------------------

async def api_movies(request: web.Request):
    search = request.query.get("search", "").strip()
    genre = request.query.get("genre", "").strip()
    sql = (
        "SELECT id, code, title, genre, year, description, views FROM movies WHERE 1=1"
    )
    params = []
    if search:
        sql += " AND title LIKE ?"
        params.append(f"%{search}%")
    if genre:
        sql += " AND genre = ?"
        params.append(genre)
    sql += " ORDER BY id DESC LIMIT 100"

    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(sql, params)
        rows = await cur.fetchall()

    data = [
        {
            "id": r[0], "code": r[1], "title": r[2], "genre": r[3],
            "year": r[4], "description": r[5], "views": r[6],
        }
        for r in rows
    ]
    return web.json_response(data)


async def api_genres(request: web.Request):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT DISTINCT genre FROM movies WHERE genre != '' ORDER BY genre")
        rows = await cur.fetchall()
    return web.json_response([r[0] for r in rows])


async def api_bot_username(request: web.Request):
    me = await bot.get_me()
    return web.json_response({"username": me.username})


async def health(request: web.Request):
    return web.Response(text="ok")


async def index_page(request: web.Request):
    base = os.path.dirname(os.path.abspath(__file__))
    for path in (os.path.join(base, "web", "index.html"), os.path.join(base, "index.html")):
        if os.path.isfile(path):
            return web.FileResponse(path)
    return web.Response(text="index.html topilmadi", status=404)


def build_web_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/", index_page)
    app.router.add_get("/index.html", index_page)
    app.router.add_get("/health", health)
    app.router.add_get("/api/movies", api_movies)
    app.router.add_get("/api/genres", api_genres)
    app.router.add_get("/api/bot", api_bot_username)
    web_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
    if os.path.isdir(web_dir):
        app.router.add_static("/static", path=web_dir, name="web")
    return app


# --------------------------------------------------------------------------
# Startup / main
# --------------------------------------------------------------------------

async def on_startup():
    await db_init()
    me = await bot.get_me()
    log.info("Bot ishga tushdi: @%s", me.username)

    await bot.set_my_commands([BotCommand(command="start", description="Botni ishga tushirish")])

    if WEBAPP_URL:
        try:
            await bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(text="🎬 Katalog", web_app=WebAppInfo(url=WEBAPP_URL))
            )
        except Exception as e:
            log.warning("Menu button o'rnatilmadi: %s", e)
    else:
        await bot.set_chat_menu_button(menu_button=MenuButtonDefault())


async def main():
    await on_startup()

    web_app = build_web_app()
    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    log.info("Web server %s portda ishga tushdi", PORT)

    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
