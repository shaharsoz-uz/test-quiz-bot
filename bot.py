import asyncio
import json
import logging
import os
import re
import sqlite3
import time
import uuid
from typing import Dict, List, Optional
from urllib.parse import urlencode

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode, PollType
from aiogram.exceptions import TelegramAPIError, TelegramNetworkError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InlineQueryResultsButton,
    InputTextMessageContent,
    Message,
    PollAnswer,
)
from dotenv import load_dotenv

# ================= SOZLAMALAR =================
load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN or BOT_TOKEN == "BU_YERGA_BOT_TOKENINGIZNI_QOYING":
    raise RuntimeError("BOT_TOKEN topilmadi. Loyiha papkasidagi .env fayliga tokenni kiriting.")
try:
    ADMIN_IDS = {
        int(admin_id.strip())
        for admin_id in os.getenv("ADMIN_IDS", "").split(",")
        if admin_id.strip()
    }
except ValueError as exc:
    raise RuntimeError("ADMIN_IDS .env faylida vergul bilan ajratilgan raqamli ID bo‘lishi kerak.") from exc
if not ADMIN_IDS:
    raise RuntimeError("ADMIN_IDS topilmadi. .env fayliga admin Telegram ID’ingizni kiriting.")

DB_NAME = "quiz_bot.db"
REQUIRED_CHANNEL = "@testlar_borr"
REQUIRED_CHANNEL_URL = "https://t.me/testlar_borr"
SUBSCRIPTION_CACHE_SECONDS = 300
SUBSCRIPTION_DENIED_CACHE_SECONDS = 30

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())
router = Router()
dp.include_router(router)
subscription_cache: Dict[int, tuple[bool, float]] = {}


# ================= MA'LUMOTLAR BAZASI (SQLite) =================
def init_db():
    conn = sqlite3.connect(DB_NAME)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS tests (
            test_id TEXT PRIMARY KEY,
            creator_id INTEGER,
            title TEXT,
            questions_json TEXT,
            timer INTEGER,
            ad_type TEXT,
            ad_content TEXT,
            ad_caption TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            full_name TEXT NOT NULL,
            first_seen REAL NOT NULL,
            last_seen REAL NOT NULL
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS chats (
            chat_id INTEGER PRIMARY KEY,
            chat_type TEXT NOT NULL,
            title TEXT,
            first_seen REAL NOT NULL,
            last_seen REAL NOT NULL
        )
    """)
    conn.commit()
    conn.close()


def record_activity(user, chat=None):
    if user is None:
        return

    now = time.time()
    with sqlite3.connect(DB_NAME) as conn:
        conn.execute("""
            INSERT INTO users (user_id, username, full_name, first_seen, last_seen)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                full_name = excluded.full_name,
                last_seen = excluded.last_seen
        """, (user.id, user.username, user.full_name, now, now))

        if chat is not None:
            chat_type = getattr(chat.type, "value", chat.type)
            conn.execute("""
                INSERT INTO chats (chat_id, chat_type, title, first_seen, last_seen)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    chat_type = excluded.chat_type,
                    title = excluded.title,
                    last_seen = excluded.last_seen
            """, (chat.id, chat_type, chat.title, now, now))


async def activity_middleware(handler, event, data):
    user = getattr(event, "from_user", None)
    if user is None:
        user = getattr(event, "user", None)
    message = getattr(event, "message", None)
    chat = getattr(event, "chat", None) or getattr(message, "chat", None)
    record_activity(user, chat)
    return await handler(event, data)


async def check_channel_subscription(user_id: int, force_refresh: bool = False) -> Optional[bool]:
    now = time.monotonic()
    cached = subscription_cache.get(user_id)
    if not force_refresh and cached and cached[1] > now:
        return cached[0]

    try:
        member = await bot.get_chat_member(chat_id=REQUIRED_CHANNEL, user_id=user_id)
    except TelegramAPIError as exc:
        subscription_cache.pop(user_id, None)
        logging.error("Kanal a'zoligini tekshirib bo'lmadi: %s", exc)
        return None

    status = getattr(member.status, "value", member.status)
    is_member = status in {"creator", "administrator", "member"} or (
        status == "restricted" and getattr(member, "is_member", False)
    )
    cache_seconds = SUBSCRIPTION_CACHE_SECONDS if is_member else SUBSCRIPTION_DENIED_CACHE_SECONDS
    subscription_cache[user_id] = (is_member, now + cache_seconds)
    return is_member


def build_subscription_keyboard(payload: str) -> InlineKeyboardMarkup:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", payload):
        payload = "home"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📢 Kanalga a'zo bo'lish", url=REQUIRED_CHANNEL_URL)],
        [InlineKeyboardButton(
            text="✅ A'zo bo'ldim, tekshirish",
            callback_data=f"check_subscription_{payload}",
        )],
    ])


async def send_subscription_prompt(event, payload: str = "home", check_failed: bool = False):
    if check_failed:
        text = (
            "⚠️ Kanalga a'zolikni tekshirib bo'lmadi. "
            "Bot kanalga admin qilinganini tekshiring va qayta urinib ko'ring."
        )
    else:
        text = (
            "🔒 Botdan foydalanish uchun avval @testlar_borr kanaliga a'zo bo'ling, "
            "so'ng tekshirish tugmasini bosing."
        )
    keyboard = build_subscription_keyboard(payload)

    if isinstance(event, Message):
        await event.answer(text, reply_markup=keyboard)
    elif isinstance(event, CallbackQuery):
        await event.answer("Avval kanalga a'zo bo'ling.", show_alert=True)
        if event.message and hasattr(event.message, "answer"):
            await event.message.answer(text, reply_markup=keyboard)
    elif isinstance(event, InlineQuery):
        await event.answer(
            [],
            cache_time=0,
            button=InlineQueryResultsButton(
                text="Kanalga a'zo bo'lish va tekshirish",
                start_parameter="join_channel",
            ),
        )


async def subscription_middleware(handler, event, data):
    if isinstance(event, CallbackQuery) and (event.data or "").startswith("check_subscription_"):
        return await handler(event, data)

    if isinstance(event, Message):
        chat = event.chat
    elif isinstance(event, CallbackQuery) and event.message:
        chat = event.message.chat
    else:
        return await handler(event, data)

    if chat.type != "private":
        return await handler(event, data)

    user = getattr(event, "from_user", None)
    if user is None:
        user = getattr(event, "user", None)
    if user is None:
        return await handler(event, data)

    membership = await check_channel_subscription(user.id)
    if membership is True:
        return await handler(event, data)

    payload = "home"
    if isinstance(event, Message) and event.text:
        parts = event.text.split(maxsplit=1)
        if len(parts) == 2 and parts[0].split("@", 1)[0] == "/start":
            payload = parts[1]
    elif isinstance(event, CallbackQuery) and event.data == "create_test":
        payload = "create_test"
    await send_subscription_prompt(event, payload, check_failed=membership is None)


router.message.middleware(activity_middleware)
router.callback_query.middleware(activity_middleware)
router.inline_query.middleware(activity_middleware)
router.poll_answer.middleware(activity_middleware)
router.message.middleware(subscription_middleware)
router.callback_query.middleware(subscription_middleware)
router.inline_query.middleware(subscription_middleware)


def get_admin_stats():
    now = time.time()
    with sqlite3.connect(DB_NAME) as conn:
        total_users, online_users, daily_users = conn.execute("""
            SELECT
                COUNT(*),
                COALESCE(SUM(last_seen >= ?), 0),
                COALESCE(SUM(last_seen >= ?), 0)
            FROM users
        """, (now - 5 * 60, now - 24 * 60 * 60)).fetchone()
        groups = conn.execute("""
            SELECT COUNT(*) FROM chats WHERE chat_type IN ('group', 'supergroup')
        """).fetchone()[0]
        tests = conn.execute("SELECT COUNT(*) FROM tests").fetchone()[0]

    running_games = sum(game.get("is_running", False) for game in active_games.values())
    return total_users, online_users, daily_users, groups, tests, running_games


def save_test_to_db(test_id: str, creator_id: int, title: str, questions: list, timer: int, ad_type: str = None, ad_content: str = None, ad_caption: str = None):
    conn = sqlite3.connect(DB_NAME)
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO tests (test_id, creator_id, title, questions_json, timer, ad_type, ad_content, ad_caption)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (test_id, creator_id, title, json.dumps(questions, ensure_ascii=False), timer, ad_type, ad_content, ad_caption))
    conn.commit()
    conn.close()


def get_test_from_db(test_id: str) -> Optional[dict]:
    conn = sqlite3.connect(DB_NAME)
    cur = conn.cursor()
    cur.execute("SELECT * FROM tests WHERE test_id = ?", (test_id,))
    row = cur.fetchone()
    conn.close()
    if not row:
        return None
    return {
        "test_id": row[0],
        "creator_id": row[1],
        "title": row[2],
        "questions": json.loads(row[3]),
        "timer": row[4],
        "ad_type": row[5],
        "ad_content": row[6],
        "ad_caption": row[7],
    }


# ================= TEST VA KALITNI AJRATUVCHI (PARSER) =================
def parse_bulk_questions(text: str) -> List[dict]:
    """
    Har qanday standart ko'rinishdagi testlarni (1. Savol? A) ... B) ... C) ... D) ...)
    bittada ajratib oladi.
    """
    # Savollarni raqami bo'yicha bo'lish (masalan: 1. yoki 1) )
    blocks = re.split(r'\n(?=\d+[\.\)]\s)', text.strip())
    parsed_questions = []

    for block in blocks:
        lines = [line.strip() for line in block.strip().split('\n') if line.strip()]
        if len(lines) < 3:
            continue

        # Savol matnidan boshidagi raqamni olib tashlash
        q_text = re.sub(r'^\d+[\.\)]\s*', '', lines[0]).strip()
        options = []
        
        # Qolgan qatorlardan A, B, C, D variantlarni ajratish
        rest_text = "\n".join(lines[1:])
        opt_matches = re.findall(r'(?:^|\n|\s)([A-Ja-j])[\)\.\-]\s*(.+?)(?=(?:\s+[A-Ja-j][\)\.\-]\s|\n[A-Ja-j][\)\.\-]\s|$))', rest_text, re.DOTALL)
        
        if len(opt_matches) >= 2:
            for _, opt_val in opt_matches:
                options.append(opt_val.strip()[:100])  # Telegram Poll limiti 100 belgi
        else:
            # Agar har bir variant alohida qatorda bo'lsa
            for line in lines[1:]:
                cleaned_opt = re.sub(r'^[A-Ja-j][\)\.\-]\s*', '', line).strip()
                if cleaned_opt:
                    options.append(cleaned_opt[:100])

        if q_text and 2 <= len(options) <= 10:
            parsed_questions.append({
                "question": q_text[:300],  # Telegram Poll savol limiti 300 belgi
                "options": options,
                "correct_id": 0
            })

    return parsed_questions


def parse_answer_keys(key_text: str, total_questions: int) -> Optional[List[int]]:
    """
    '1-A, 2-B, 3-C' yoki 'ABCD...' ko'rinishidagi kalitlarni indeksga (0, 1, 2, 3) o'giradi.
    """
    mapping = {chr(ord('A') + index): index for index in range(10)}
    letters = re.findall(r'[A-J]', key_text.upper())
    
    if len(letters) != total_questions:
        return None
    
    return [mapping[ch] for ch in letters]


# ================= HOLATLAR (FSM) =================
class CreateTestState(StatesGroup):
    waiting_title = State()
    waiting_questions = State()
    waiting_keys = State()
    waiting_timer = State()
    waiting_ad_choice = State()
    waiting_ad_content = State()


# ================= GURUH O'YINI HOLATI (XOTIRADA) =================
# active_games[chat_id] = {...}
active_games: Dict[int, dict] = {}
# poll_to_chat[poll_id] = {"chat_id": int, "q_index": int, "sent_time": float}
poll_to_chat: Dict[str, dict] = {}
BOT_USERNAME: Optional[str] = None


async def get_test_links(test_id: str, title: str):
    global BOT_USERNAME
    if BOT_USERNAME is None:
        bot_info = await bot.get_me()
        if not bot_info.username:
            raise RuntimeError("Bot username topilmadi; havola yaratib bo‘lmadi.")
        BOT_USERNAME = bot_info.username

    test_link = f"https://t.me/{BOT_USERNAME}?start=start_{test_id}"
    share_link = "https://t.me/share/url?" + urlencode({
        "url": test_link,
        "text": f"🎯 {title} viktorina testini boshlang!",
    })
    return test_link, share_link


async def build_test_keyboard(test_id: str, title: str) -> InlineKeyboardMarkup:
    test_link, share_link = await get_test_links(test_id, title)
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="▶️ Bu testni boshlash", callback_data=f"runquiz_{test_id}_0")],
        [InlineKeyboardButton(text="👥 Guruhda testni boshlash", switch_inline_query=test_id)],
        [InlineKeyboardButton(text="📤 Kanal/guruhga ulashish", url=share_link)],
        [InlineKeyboardButton(
            text="🔗 Test havolasini nusxalash",
            copy_text=CopyTextButton(text=test_link),
        )],
    ])


async def build_channel_test_keyboard(test_id: str, title: str) -> InlineKeyboardMarkup:
    test_link, share_link = await get_test_links(test_id, title)
    group_link = f"https://t.me/{BOT_USERNAME}?startgroup=group_{test_id}"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="▶️ Bu testni boshlash", url=test_link)],
        [InlineKeyboardButton(text="👥 Guruhda testni boshlash", url=group_link)],
        [InlineKeyboardButton(text="📤 Testni ulashish", url=share_link)],
    ])


async def build_group_test_keyboard(test_id: str, title: str) -> InlineKeyboardMarkup:
    _, share_link = await get_test_links(test_id, title)
    group_link = f"https://t.me/{BOT_USERNAME}?startgroup=group_{test_id}"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="▶️ Guruhda testni boshlash",
            url=group_link,
        )],
        [InlineKeyboardButton(text="📤 Testni ulashish", url=share_link)],
    ])


def build_group_quiz_keyboard(test_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="▶️ Testni boshlash", callback_data=f"runquiz_{test_id}_0")]
    ])


async def send_group_quiz_prompt(message: Message, test: dict):
    test_id = test["test_id"]
    await message.answer(
        f"🎯 <b>{test['title']}</b>\n\n"
        f"❓ Savollar: <b>{len(test['questions'])} ta</b>\n"
        f"⏱ Vaqt: <b>{test['timer']} soniya</b>\n\n"
        f"<i>Testni boshlash uchun tugmani bosing. Bot guruhda bo‘lmasa, uni avval guruhga qo‘shing.</i>",
        reply_markup=build_group_quiz_keyboard(test_id),
    )


# ================= SHAXSIY CHAT: TEST YARATISH =================
@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    # Agar guruhdan deep-link orqali kelsa
    args = message.text.split()
    if (
        len(args) > 1
        and args[1].startswith("group_")
        and message.chat.type in {"group", "supergroup"}
    ):
        test_id = args[1][len("group_"):]
        test = get_test_from_db(test_id)
        if test:
            await send_group_quiz_prompt(message, test)
        else:
            await message.answer("❌ Bunday test topilmadi.")
        return

    if message.chat.type != "private":
        return

    if len(args) > 1 and args[1].startswith("start_"):
        test_id = args[1].replace("start_", "")
        test = get_test_from_db(test_id)
        if test:
            kb = await build_test_keyboard(test_id, test["title"])
            await message.answer(
                f"📌 <b>Test:</b> {test['title']}\n"
                f"❓ <b>Savollar soni:</b> {len(test['questions'])} ta\n"
                f"⏱ <b>Vaqt:</b> {test['timer']} soniya\n\n"
                f"Testni boshlash yoki ulashish uchun tugmalardan foydalaning:",
                reply_markup=kb
            )
            return

    kb = build_home_keyboard()
    await message.answer(
        "👋 <b>Assalomu alaykum!</b>\n\n"
        "Tayyor testlaringizni bittada tashlab, guruhlarda viktorina o‘tkazuvchi botga xush kelibsiz!\n\n"
        "Boshlash uchun quyidagi tugmani bosing:",
        reply_markup=kb
    )


def build_home_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Yangi test tuzish", callback_data="create_test")]
    ])


def build_creation_back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="⬅️ Orqaga", callback_data="creation_back")
    ]])


def build_timer_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="10 soniya", callback_data="timer_10"),
            InlineKeyboardButton(text="15 soniya", callback_data="timer_15"),
            InlineKeyboardButton(text="20 soniya", callback_data="timer_20"),
        ],
        [
            InlineKeyboardButton(text="25 soniya", callback_data="timer_25"),
            InlineKeyboardButton(text="30 soniya", callback_data="timer_30"),
            InlineKeyboardButton(text="35 soniya", callback_data="timer_35"),
        ],
        [InlineKeyboardButton(text="40 soniya", callback_data="timer_40")],
        [InlineKeyboardButton(text="⬅️ Orqaga", callback_data="creation_back")],
    ])


def build_ad_choice_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Ha, reklama qo‘shish", callback_data="ad_yes"),
            InlineKeyboardButton(text="❌ Yo‘q, shart emas", callback_data="ad_no"),
        ],
        [InlineKeyboardButton(text="⬅️ Orqaga", callback_data="creation_back")],
    ])


async def require_private_callback(call: CallbackQuery) -> bool:
    if call.message is None or call.message.chat.type != "private":
        await call.answer(
            "Test yaratish faqat bot bilan shaxsiy chatda mumkin.",
            show_alert=True,
        )
        return False
    return True


@router.callback_query(F.data.startswith("check_subscription_"))
async def confirm_channel_subscription(call: CallbackQuery, state: FSMContext):
    membership = await check_channel_subscription(call.from_user.id, force_refresh=True)
    if membership is not True:
        message = (
            "Kanalga hali a'zo emassiz."
            if membership is False
            else "A'zolikni tekshirib bo'lmadi. Bot kanal admini ekanini tekshiring."
        )
        await call.answer(message, show_alert=True)
        return

    await call.answer("✅ A'zoligingiz tasdiqlandi!")
    payload = (call.data or "").split("_", 2)[-1]
    if (
        payload == "create_test"
        and call.message
        and call.message.chat.type == "private"
    ):
        await state.clear()
        await state.set_state(CreateTestState.waiting_title)
        await call.message.edit_text(
            "📝 <b>1-qadam:</b> Test sarlavhasini (nomini) kiriting:\n\n"
            "<i>Masalan: Ona tili 1-nazorat ishi</i>"
        )
        return

    if payload.startswith("start_"):
        test_id = payload[len("start_"):]
        test = get_test_from_db(test_id)
        if test and call.message and hasattr(call.message, "edit_text"):
            await call.message.edit_text(
                f"📌 <b>Test:</b> {test['title']}\n"
                f"❓ <b>Savollar soni:</b> {len(test['questions'])} ta\n"
                f"⏱ <b>Vaqt:</b> {test['timer']} soniya\n\n"
                "Testni boshlash yoki ulashish uchun tugmalardan foydalaning:",
                reply_markup=await build_test_keyboard(test_id, test["title"]),
            )
            return

    if call.message and hasattr(call.message, "edit_text"):
        if call.message.chat.type == "private":
            await call.message.edit_text(
                "✅ Kanalga a'zoligingiz tasdiqlandi. Endi botdan foydalanishingiz mumkin:",
                reply_markup=build_home_keyboard(),
            )
        else:
            await call.message.edit_text(
                "✅ Kanalga a'zoligingiz tasdiqlandi. Endi test buyrug'ini qayta yuboring."
            )


@router.message(Command("admin"))
async def admin_panel(message: Message):
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        await message.answer("⛔️ Bu bo‘lim faqat admin uchun.")
        return
    if message.chat.type != "private":
        await message.answer("Admin panelni bot bilan shaxsiy chatda oching: /admin")
        return

    total_users, online_users, daily_users, groups, tests, running_games = get_admin_stats()
    await message.answer(
        "📊 <b>Admin panel</b>\n\n"
        f"👥 Jami foydalanuvchilar: <b>{total_users}</b>\n"
        f"🟢 Online (so‘nggi 5 daqiqa): <b>{online_users}</b>\n"
        f"📅 So‘nggi 24 soat faol: <b>{daily_users}</b>\n"
        f"👨‍👩‍👧‍👦 Guruhlar: <b>{groups}</b>\n"
        f"📝 Yaratilgan testlar: <b>{tests}</b>\n"
        f"🎮 Hozirgi viktorinalar: <b>{running_games}</b>"
    )


@router.callback_query(F.data == "create_test")
async def start_creation(call: CallbackQuery, state: FSMContext):
    if not await require_private_callback(call):
        return
    await state.clear()
    await state.set_state(CreateTestState.waiting_title)
    await call.message.edit_text("📝 <b>1-qadam:</b> Test sarlavhasini (nomini) kiriting:\n\n<i>Masalan: Ona tili 1-nazorat ishi</i>")


@router.callback_query(F.data == "creation_back")
async def go_back_in_creation(call: CallbackQuery, state: FSMContext):
    if not await require_private_callback(call):
        return

    current_state = await state.get_state()
    data = await state.get_data()
    if current_state not in {
        CreateTestState.waiting_questions.state,
        CreateTestState.waiting_keys.state,
        CreateTestState.waiting_timer.state,
        CreateTestState.waiting_ad_choice.state,
        CreateTestState.waiting_ad_content.state,
    }:
        await call.answer("Oldingi qadam mavjud emas.", show_alert=True)
        return

    await call.answer()

    if current_state == CreateTestState.waiting_questions.state:
        await state.set_state(CreateTestState.waiting_title)
        await call.message.edit_text(
            "📝 <b>1-qadam:</b> Test sarlavhasini qayta kiriting:\n\n"
            f"Hozirgi sarlavha: <b>{data.get('title', '')}</b>"
        )
    elif current_state == CreateTestState.waiting_keys.state:
        await state.update_data(questions=[])
        await state.set_state(CreateTestState.waiting_questions)
        await call.message.edit_text(
            "📋 <b>2-qadam:</b> Savollarni tuzatish uchun hammasini qaytadan yuboring. "
            "Oldingi savollar tozalandi; savollarni bir nechta xabarga bo‘lib yuborishingiz mumkin. "
            "Tugatgach, <b>Davom etish</b> tugmasini bosing.",
            reply_markup=build_creation_back_keyboard(),
        )
    elif current_state == CreateTestState.waiting_timer.state:
        await state.set_state(CreateTestState.waiting_keys)
        await call.message.edit_text(
            f"🔑 <b>3-qadam:</b> Jami <b>{len(data.get('questions', []))} ta</b> savol uchun "
            "to‘g‘ri javoblar kalitini qayta yuboring.\n\n"
            "<i>Namuna 1:</i> <code>1-B, 2-C, 3-A...</code>\n"
            "<i>Namuna 2:</i> <code>BCA...</code>",
            reply_markup=build_creation_back_keyboard(),
        )
    elif current_state == CreateTestState.waiting_ad_choice.state:
        await state.set_state(CreateTestState.waiting_timer)
        await call.message.edit_text(
            "⏱ <b>4-qadam:</b> Har bir savol uchun qancha vaqt berilsin?",
            reply_markup=build_timer_keyboard(),
        )
    elif current_state == CreateTestState.waiting_ad_content.state:
        await state.set_state(CreateTestState.waiting_ad_choice)
        await call.message.edit_text(
            "📢 <b>5-qadam:</b> Har bir test savoli orasida reklama yoki eslatma chiqsinmi?",
            reply_markup=build_ad_choice_keyboard(),
        )


@router.message(CreateTestState.waiting_title, F.chat.type == "private")
async def get_title(message: Message, state: FSMContext):
    await state.update_data(title=message.text.strip())
    await state.set_state(CreateTestState.waiting_questions)
    await message.answer(
        "📋 <b>2-qadam:</b> Savol va variantlarni yuboring. Xabar sig‘masa, savollarni bir nechta xabarga bo‘lib yuborishingiz mumkin.\n"
        "Har bir bo‘lakni to‘liq savollar bilan yuboring. Hammasini yuborgach, <b>Davom etish</b> tugmasini bosing.\n\n"
        "<b>Namuna format:</b>\n"
        "<code>1. O‘zbekiston poytaxti qaysi shahar?\n"
        "A) Samarqand\n"
        "B) Toshkent\n"
        "C) Buxoro\n"
        "D) Xiva\n\n"
        "2. 5 + 7 nechaga teng?\n"
        "A) 10\n"
        "B) 11\n"
        "C) 12\n"
        "D) 13</code>",
        reply_markup=build_creation_back_keyboard(),
    )


@router.message(CreateTestState.waiting_questions, F.chat.type == "private")
async def get_questions(message: Message, state: FSMContext):
    new_questions = parse_bulk_questions(message.text or "")
    if not new_questions:
        data = await state.get_data()
        saved_count = len(data.get("questions", []))
        await message.answer(
            "❌ <b>Bu xabardan savol ajratib bo‘lmadi.</b>\n"
            "Savollar raqamlangan (<code>1.</code>) va variantlari (<code>A) B) C) D)</code>) to‘liq ekanini tekshirib, shu bo‘lakni qayta yuboring.\n"
            f"Avvalgi bo‘laklardan saqlangan savollar: <b>{saved_count}</b> ta.",
            reply_markup=build_creation_back_keyboard(),
        )
        return

    data = await state.get_data()
    questions = data.get("questions", []) + new_questions
    await state.update_data(questions=questions)
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="➡️ Davom etish — kalitlarga o‘tish",
            callback_data="questions_done",
        )],
        [InlineKeyboardButton(text="⬅️ Orqaga", callback_data="creation_back")]
    ])
    await message.answer(
        f"✅ Bu xabardan <b>{len(new_questions)} ta</b> savol olindi. Jami <b>{len(questions)} ta</b> savol saqlandi.\n\n"
        "Yana savollar bo‘lsa, keyingi xabarda yuboring. Hammasi tayyor bo‘lsa, quyidagi tugmani bosing:",
        reply_markup=keyboard,
    )


@router.callback_query(CreateTestState.waiting_questions, F.data == "questions_done")
async def finish_questions(call: CallbackQuery, state: FSMContext):
    if not await require_private_callback(call):
        return
    data = await state.get_data()
    questions = data.get("questions", [])
    if not questions:
        await call.answer("Avval savollarni yuboring.", show_alert=True)
        return

    await state.set_state(CreateTestState.waiting_keys)
    await call.answer()
    await call.message.edit_text(
        f"🔑 <b>3-qadam:</b> Jami <b>{len(questions)} ta</b> savol uchun to‘g‘ri javoblar kalitini yuboring.\n\n"
        "<i>Namuna 1:</i> <code>1-B, 2-C, 3-A...</code>\n"
        "<i>Namuna 2:</i> <code>BCA...</code>",
        reply_markup=build_creation_back_keyboard(),
    )


@router.message(CreateTestState.waiting_keys, F.chat.type == "private")
async def get_keys(message: Message, state: FSMContext):
    data = await state.get_data()
    questions = data["questions"]
    keys = parse_answer_keys(message.text, len(questions))

    if not keys:
        await message.answer(
            f"❌ <b>Kalitlar soni mos kelmadi!</b>\n"
            f"Sizda <b>{len(questions)} ta</b> savol bor. Iltimos, aynan {len(questions)} ta harfdan (A, B, C, D) iborat kalitni qayta yuboring:",
            reply_markup=build_creation_back_keyboard(),
        )
        return

    for idx, correct_idx in enumerate(keys):
        if correct_idx >= len(questions[idx]["options"]):
            await message.answer(
                f"❌ {idx + 1}-savolda bunday variant mavjud emas. Kalitni tekshirib qayta yuboring.",
                reply_markup=build_creation_back_keyboard(),
            )
            return
        questions[idx]["correct_id"] = correct_idx

    await state.update_data(questions=questions)
    await state.set_state(CreateTestState.waiting_timer)

    await message.answer(
        "⏱ <b>4-qadam:</b> Har bir savol uchun qancha vaqt berilsin?",
        reply_markup=build_timer_keyboard(),
    )


@router.callback_query(CreateTestState.waiting_timer, F.data.startswith("timer_"))
async def get_timer(call: CallbackQuery, state: FSMContext):
    if not await require_private_callback(call):
        return
    timer = int(call.data.split("_")[1])
    await state.update_data(timer=timer)
    await state.set_state(CreateTestState.waiting_ad_choice)

    await call.message.edit_text(
        "📢 <b>5-qadam:</b> Har bir test savoli orasida reklama yoki eslatma chiqsinmi?",
        reply_markup=build_ad_choice_keyboard(),
    )


@router.callback_query(CreateTestState.waiting_ad_choice, F.data == "ad_no")
async def finish_without_ad(call: CallbackQuery, state: FSMContext):
    if not await require_private_callback(call):
        return
    data = await state.get_data()
    test_id = str(uuid.uuid4())[:8]
    save_test_to_db(
        test_id=test_id,
        creator_id=call.from_user.id,
        title=data["title"],
        questions=data["questions"],
        timer=data["timer"]
    )
    await state.clear()
    await send_ready_test_card(call.message, test_id, data["title"], len(data["questions"]), data["timer"], has_ad=False, edit=True)


@router.callback_query(CreateTestState.waiting_ad_choice, F.data == "ad_yes")
async def ask_ad_content(call: CallbackQuery, state: FSMContext):
    if not await require_private_callback(call):
        return
    await state.set_state(CreateTestState.waiting_ad_content)
    await call.message.edit_text(
        "📥 Savollar orasida chiqishi kerak bo‘lgan <b>reklama matnini, havolani (link) yoki rasmni</b> yuboring:",
        reply_markup=build_creation_back_keyboard(),
    )


@router.message(CreateTestState.waiting_ad_content, F.chat.type == "private")
async def save_with_ad(message: Message, state: FSMContext):
    data = await state.get_data()
    test_id = str(uuid.uuid4())[:8]

    ad_type = "text"
    ad_content = message.html_text or message.text or ""
    ad_caption = ""

    if message.photo:
        ad_type = "photo"
        ad_content = message.photo[-1].file_id
        ad_caption = message.html_text or ""

    save_test_to_db(
        test_id=test_id,
        creator_id=message.from_user.id,
        title=data["title"],
        questions=data["questions"],
        timer=data["timer"],
        ad_type=ad_type,
        ad_content=ad_content,
        ad_caption=ad_caption
    )
    await state.clear()
    await send_ready_test_card(message, test_id, data["title"], len(data["questions"]), data["timer"], has_ad=True, edit=False)


async def send_ready_test_card(message: Message, test_id: str, title: str, q_count: int, timer: int, has_ad: bool, edit: bool):
    ad_status = "Bor ✅" if has_ad else "Yo‘q ❌"
    text = (
        f"🎉 <b>Test muvaffaqiyatli tayyorlandi!</b>\n\n"
        f"📌 <b>Sarlavha:</b> {title}\n"
        f"❓ <b>Savollar soni:</b> {q_count} ta\n"
        f"⏱ <b>Har bir savol vaqti:</b> {timer} soniya\n"
        f"📢 <b>Reklama:</b> {ad_status}\n\n"
        f"Testni boshlash yoki ulashish uchun quyidagi tugmalardan foydalaning:"
    )
    kb = await build_test_keyboard(test_id, title)
    if edit:
        await message.edit_text(text, reply_markup=kb)
    else:
        await message.answer(text, reply_markup=kb)


# ================= INLINE REJIM (GURUHGA TASHLASH) =================
@router.inline_query()
async def inline_share_test(inline_query: InlineQuery):
    test_id = inline_query.query.strip()
    test = get_test_from_db(test_id)
    if not test:
        return

    chat_type = getattr(inline_query.chat_type, "value", inline_query.chat_type)
    is_group = chat_type in {"group", "supergroup"}
    keyboard = (
        await build_group_test_keyboard(test_id, test["title"])
        if is_group
        else await build_channel_test_keyboard(test_id, test["title"])
    )
    instructions = (
        f"👇 <i>Guruhda boshlash uchun tugmani bosing yoki "
        f"<code>/quiz_{test_id}</code> buyrug'ini yuboring.</i>"
        if is_group
        else "👇 <i>Testni boshlash yoki ulashish uchun tugmalardan foydalaning.</i>"
    )
    result = InlineQueryResultArticle(
        id=test_id,
        title=f"📌 {test['title']} ({len(test['questions'])} ta savol)",
        description=f"⏱ Vaqt: {test['timer']} soniya | Guruhda boshlash uchun bosing",
        reply_markup=keyboard,
        input_message_content=InputTextMessageContent(
            message_text=(
                f"📝 <b>YANGI VIKTORINA TESTI!</b>\n\n"
                f"📌 <b>Mavzu:</b> {test['title']}\n"
                f"❓ <b>Savollar soni:</b> {len(test['questions'])} ta\n"
                f"⏱ <b>Har bir savolga:</b> {test['timer']} soniya\n\n"
                f"{instructions}"
            )
        )
    )
    await inline_query.answer([result], cache_time=1)


# ================= GURUHDA TESTNI BOSHLASH VA BOSHQARISH =================
@router.message(F.text.regexp(r'^/quiz_([a-zA-Z0-9]+)(?:@\w+)?$'))
async def group_prepare_quiz(message: Message):
    if message.chat.type == "private":
        await message.answer("❗️ Bu buyruq faqat guruhlarda ishlaydi.")
        return

    match = re.match(r'^/quiz_([a-zA-Z0-9]+)', message.text)
    test_id = match.group(1)
    test = get_test_from_db(test_id)

    if not test:
        await message.answer("❌ Bunday test topilmadi.")
        return

    await send_group_quiz_prompt(message, test)


@router.callback_query(F.data.startswith("runquiz_"))
async def start_or_resume_quiz(call: CallbackQuery):
    if call.message is None:
        parts = (call.data or "").split("_")
        test_id = parts[1] if len(parts) > 1 else ""
        await call.answer(
            f"Inline postdan guruhni aniqlab bo'lmaydi. Guruhda /quiz_{test_id} yuboring.",
            show_alert=True,
        )
        return

    chat_id = call.message.chat.id
    parts = call.data.split("_")
    test_id = parts[1]
    start_index = int(parts[2])

    if chat_id in active_games and active_games[chat_id].get("is_running"):
        await call.answer("⚠️ Bu guruhda hozir test ketmoqda!", show_alert=True)
        return

    test = get_test_from_db(test_id)
    if not test:
        await call.answer("❌ Test bazadan topilmadi.", show_alert=True)
        return

    await call.answer("🚀 Test boshlanmoqda!")
    await call.message.edit_text(
        f"🚀 <b>{test['title']}</b> boshlanmoqda!\n"
        f"Tayyorlaning: <b>3... 2... 1...</b>"
    )
    await asyncio.sleep(3)

    game = active_games.get(chat_id)
    if not game or game["test"]["test_id"] != test_id:
        active_games[chat_id] = {
            "test": test,
            "is_running": True,
            "current_index": start_index,
            "unanswered_streak": 0,
            "current_poll_answered": False,
            "current_poll_id": None,
            "responses": {},
            "scores": {},
        }
    else:
        game["is_running"] = True
        if start_index > 0:
            game["current_index"] = start_index
        game["unanswered_streak"] = 0

    asyncio.create_task(quiz_loop(chat_id))


async def quiz_loop(chat_id: int):
    game = active_games.get(chat_id)
    if not game:
        return

    test = game["test"]
    questions = test["questions"]
    total_q = len(questions)
    timer = test["timer"]

    while game["current_index"] < total_q and game["is_running"]:
        idx = game["current_index"]
        q_data = questions[idx]
        game["current_poll_answered"] = False

        try:
            poll_msg = await bot.send_poll(
                chat_id=chat_id,
                question=f"[{idx + 1}/{total_q}] {q_data['question']}",
                options=q_data["options"],
                type=PollType.QUIZ,
                correct_option_id=q_data["correct_id"],
                is_anonymous=False,
                open_period=timer
            )
        except TelegramNetworkError as exc:
            game["is_running"] = False
            game["current_poll_id"] = None
            logging.error(
                "Test %s, chat %s: savol yuborishda tarmoq xatosi: %s",
                test["test_id"],
                chat_id,
                exc,
            )
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text="▶️ Ulanish tiklangach davom ettirish",
                    callback_data=f"runquiz_{test['test_id']}_{idx}"
                )
            ]])
            try:
                await bot.send_message(
                    chat_id=chat_id,
                    text=(
                        "⏸ <b>Test tarmoq xatosi sabab pauza qilindi.</b>\n\n"
                        f"{idx + 1}-savol yuborilgani tasdiqlanmadi. Ulanish tiklangach tugmani bosing; "
                        "shu savol qayta yuboriladi."
                    ),
                    reply_markup=kb,
                )
            except TelegramNetworkError as notify_exc:
                logging.error("Pauza xabarini yuborib bo‘lmadi: %s", notify_exc)
            return

        poll_id = poll_msg.poll.id
        game["current_poll_id"] = poll_id
        poll_to_chat[poll_id] = {
            "chat_id": chat_id,
            "q_index": idx,
            "sent_time": time.time(),
            "correct_id": q_data["correct_id"]
        }

        await asyncio.sleep(timer + 0.5)
        poll_to_chat.pop(poll_id, None)
        game["current_poll_id"] = None

        if not game["current_poll_answered"]:
            game["unanswered_streak"] += 1
        else:
            game["unanswered_streak"] = 0

        if game["unanswered_streak"] >= 2:
            game["is_running"] = False
            next_idx = idx + 1
            if next_idx < total_q:
                kb = InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(
                        text=f"▶️ Kelgan joyidan davom ettirish ({next_idx + 1}/{total_q})",
                        callback_data=f"runquiz_{test['test_id']}_{next_idx}"
                    )]
                ])
                await bot.send_message(
                    chat_id=chat_id,
                    text=(
                        f"⏸ <b>Test vaqtincha to‘xtatildi!</b>\n\n"
                        f"Ketma-ket 2 ta savolga hech kim javob belgilamadi.\n"
                        f"To‘xtagan joy: <b>{next_idx}/{total_q}-savol</b>"
                    ),
                    reply_markup=kb
                )
            else:
                await send_final_leaderboard(chat_id)
            return

        if test.get("ad_type") and (idx + 1) < total_q:
            try:
                if test["ad_type"] == "photo":
                    await bot.send_photo(chat_id=chat_id, photo=test["ad_content"], caption=test.get("ad_caption", ""))
                else:
                    await bot.send_message(chat_id=chat_id, text=test["ad_content"], disable_web_page_preview=False)
                await asyncio.sleep(1)
            except Exception as e:
                logging.error(f"Reklama yuborishda xatolik: {e}")

        game["current_index"] += 1

    if game["is_running"]:
        game["is_running"] = False
        await send_final_leaderboard(chat_id)


# ================= FOYDALANUVCHI JAVOBLARINI HISOBLASH =================
@router.poll_answer()
async def handle_poll_answer(poll_answer: PollAnswer):
    poll_id = poll_answer.poll_id
    info = poll_to_chat.get(poll_id)
    if not info:
        return

    chat_id = info["chat_id"]
    game = active_games.get(chat_id)

    if not game or not game["is_running"] or game.get("current_poll_id") != poll_id:
        return

    user = poll_answer.user
    user_id = user.id
    elapsed = round(time.time() - info["sent_time"], 2)
    option_ids = tuple(poll_answer.option_ids)
    response_key = (poll_id, user_id)
    previous_response = game["responses"].get(response_key)
    previous_option_ids, previous_elapsed = previous_response or ((), 0.0)
    if option_ids == previous_option_ids:
        return

    if option_ids:
        game["current_poll_answered"] = True
    game["responses"][response_key] = (option_ids, elapsed)

    if user_id not in game["scores"]:
        game["scores"][user_id] = {
            "name": user.full_name,
            "username": user.username,
            "correct": 0,
            "total_time": 0.0
        }
    else:
        game["scores"][user_id]["name"] = user.full_name
        game["scores"][user_id]["username"] = user.username

    score = game["scores"][user_id]
    was_correct = bool(previous_option_ids) and previous_option_ids[0] == info["correct_id"]
    is_correct = bool(option_ids) and option_ids[0] == info["correct_id"]
    score["correct"] += int(is_correct) - int(was_correct)
    score["total_time"] += (elapsed if is_correct else 0.0) - (previous_elapsed if was_correct else 0.0)


# ================= CHIROYLI TABRIKNOMA (LEADERBOARD) =================
def format_duration(seconds: float) -> str:
    sec = int(round(seconds))
    mins = sec // 60
    rem_sec = sec % 60
    if mins > 0:
        return f"{mins} daq {rem_sec} son"
    return f"{rem_sec} son"


def format_user_mention(user_id: int, data: dict) -> str:
    if data.get("username"):
        return f"@{data['username']}"
    safe_name = data["name"].replace("<", "&lt;").replace(">", "&gt;")
    return f'<a href="tg://user?id={user_id}">{safe_name}</a>'


async def send_final_leaderboard(chat_id: int):
    game = active_games.get(chat_id)
    if not game:
        return

    test = game["test"]
    total_q = len(test["questions"])
    scores = game["scores"]

    if not scores:
        await bot.send_message(
            chat_id=chat_id,
            text=(
                f"🏁 <b>TEST YAKUNLANDI!</b>\n\n"
                f"📌 <b>Test:</b> {test['title']}\n"
                f"😔 Afsuski, ushbu testda hech kim ishtirok etmadi."
            )
        )
        active_games.pop(chat_id, None)
        return

    sorted_users = sorted(
        scores.items(),
        key=lambda item: (-item[1]["correct"], item[1]["total_time"])
    )

    top_medals = {
        1: "👑 <b>1-o‘rin:</b>",
        2: "🥈 <b>2-o‘rin:</b>",
        3: "🥉 <b>3-o‘rin:</b>",
        4: "🏅 <b>4-o‘rin:</b>"
    }

    lines = [
        "🏆 <b>TEST YAKUNLANDI! G‘OLIBLAR BILAN TANISHING!</b> 🎉\n",
        f"📌 <b>Test:</b> {test['title']}",
        f"❓ <b>Jami savollar:</b> {total_q} ta\n"
    ]

    for rank, (uid, udata) in enumerate(sorted_users, start=1):
        user_link = format_user_mention(uid, udata)
        time_str = format_duration(udata["total_time"])
        score_str = f"<b>{udata['correct']}/{total_q}</b> (⏱ {time_str})"

        if rank in top_medals:
            lines.append(f"{top_medals[rank]} {user_link} — {score_str}")
        else:
            if rank == 5:
                lines.append("\n📊 <b>Qolgan ishtirokchilar:</b>")
            lines.append(f"<b>{rank}.</b> {user_link} — {score_str}")

    lines.append("\n👏 <i>Barcha ishtirokchilarga rahmat! Keyingi testlarda omad!</i>")

    await bot.send_message(chat_id=chat_id, text="\n".join(lines))
    active_games.pop(chat_id, None)


from aiohttp import web

# ================= UPTIMEROBOT UCHUN VEB-SERVER =================
async def health_check(request):
    return web.Response(text="Bot 24/7 ishlamoqda!")

async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", 8080))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()

# ================= ISHGA TUSHIRISH =================
async def main():
    init_db()
    await start_web_server()
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
