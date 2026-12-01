import asyncio
import json
import sqlite3
import uuid
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Optional
import aiohttp
from aiogram import Bot, Dispatcher, F, types
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import CommandStart, CommandObject, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    InlineQueryResultArticle,
    InputTextMessageContent,
    SwitchInlineQueryChosenChat,
    CopyTextButton,
)

# ================= SOZLAMALAR =================
def load_dotenv(path=".env"):
    if not os.path.isfile(path):
        return
    with open(path, "r", encoding="utf-8") as env_file:
        for line in env_file:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))
BOT_TOKEN = os.getenv("BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GOOGLE_SEARCH_API_KEY = os.getenv("GOOGLE_SEARCH_API_KEY")
GOOGLE_SEARCH_CX = os.getenv("GOOGLE_SEARCH_CX")
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN topilmadi. .env fayliga BOT_TOKEN ni yozing.")
if not GEMINI_API_KEY:
    raise RuntimeError("GEMINI_API_KEY .env fayliga yozilmagan.")

CHANNEL_ID = "@testlar_borr"
CHANNEL_URL = "https://t.me/testlar_borr"
DAILY_QUIZ_LIMIT = 4
UZBEKISTAN_TZ = timezone(timedelta(hours=5))
GEMINI_QUOTA_MESSAGE = (
    "⚠️ Gemini API kvotasi yoki so‘rovlar limiti tugagan. Birozdan keyin qayta urinib ko‘ring; "
    "muammo davom etsa, bot administratori Google AI Studio quota va billing sozlamalarini tekshirishi kerak."
)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# ================= BAZA VA XOTIRA =================
conn = sqlite3.connect("smart_quizzes.db")
cursor = conn.cursor()
cursor.execute("""
CREATE TABLE IF NOT EXISTS quizzes (
    test_id TEXT PRIMARY KEY,
    title TEXT,
    timer INTEGER,
    ad_type TEXT,
    ad_text TEXT,
    ad_photo TEXT,
    questions TEXT
)
""")
cursor.execute("""
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    full_name TEXT,
    username TEXT,
    first_seen TEXT,
    last_seen TEXT,
    private_starts INTEGER DEFAULT 0,
    quiz_answers INTEGER DEFAULT 0,
    quizzes_started INTEGER DEFAULT 0
)
""")
cursor.execute("""
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
)
""")
cursor.execute("""
CREATE TABLE IF NOT EXISTS daily_quiz_usage (
    user_id INTEGER NOT NULL,
    usage_date TEXT NOT NULL,
    quizzes_created INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, usage_date)
)
""")
conn.commit()

def utc_now() -> str:
    return __import__("datetime").datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")


def current_usage_date() -> str:
    return datetime.now(UZBEKISTAN_TZ).date().isoformat()


def daily_quiz_count(user_id: int, usage_date: Optional[str] = None) -> int:
    cursor.execute(
        "SELECT quizzes_created FROM daily_quiz_usage WHERE user_id=? AND usage_date=?",
        (user_id, usage_date or current_usage_date()),
    )
    row = cursor.fetchone()
    return row[0] if row else 0


def track_user(user: types.User, private_start: bool = False):
    now = utc_now()
    cursor.execute("SELECT user_id FROM users WHERE user_id=?", (user.id,))
    if cursor.fetchone():
        cursor.execute(
            "UPDATE users SET full_name=?, username=?, last_seen=?, private_starts=private_starts+? WHERE user_id=?",
            (
                user.full_name,
                user.username or "",
                now,
                1 if private_start else 0,
                user.id,
            ),
        )
    else:
        cursor.execute(
            "INSERT INTO users (user_id, full_name, username, first_seen, last_seen, private_starts) VALUES (?, ?, ?, ?, ?, ?)",
            (user.id, user.full_name, user.username or "", now, now, 1 if private_start else 0),
        )
    conn.commit()

# Guruhlardagi kutish xonalari (Lobby) va jonli ballar xotirasi
lobbies = {}       # {lobby_id: {"test_id": str, "users": {user_id: participant_info}, "started": bool}}
active_polls = {}  # {poll_id: {"session_id": str, "correct": int}}
sessions = {}      # {session_id: per-user scores, names, answers, and times}

# ================= HOLATLAR (FSM) =================
class QuizWizard(StatesGroup):
    waiting_topic = State()
    waiting_title = State()
    waiting_ad_choice = State()
    waiting_ad_content = State()
    waiting_timer = State()
    review_questions = State()

async def google_custom_search(query: str) -> str:
    if not GOOGLE_SEARCH_API_KEY or not GOOGLE_SEARCH_CX:
        return ""
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                "https://www.googleapis.com/customsearch/v1",
                params={
                    "key": GOOGLE_SEARCH_API_KEY,
                    "cx": GOOGLE_SEARCH_CX,
                    "q": query,
                    "num": 5,
                    "gl": "uz",
                    "lr": "lang_uz",
                },
                timeout=20,
            ) as resp:
                if resp.status != 200:
                    print("GOOGLE SEARCH XATOLIK:", resp.status)
                    return ""
                data = await resp.json()
        items = data.get("items", [])
        if not items:
            return "Google Search natijalari topilmadi."
        parts = ["Google Search natijalari (faqat tekshirish uchun):"]
        for item in items:
            title = str(item.get("title", "")).strip()
            snippet = str(item.get("snippet", "")).strip()
            link = str(item.get("link", "")).strip()
            if title or snippet:
                parts.append(f"- {title}\n  {snippet}\n  Manba: {link}")
        return "\n".join(parts)
    except Exception as e:
        print("GOOGLE SEARCH ULANISH XATOLIGI:", type(e).__name__, repr(e))
        return ""


def validate_generated_questions(questions) -> list:
    if not isinstance(questions, list) or not questions:
        return []

    validated = []
    seen_questions = set()
    for question in questions:
        if not isinstance(question, dict):
            return []

        text = question.get("q")
        options = question.get("options")
        correct = question.get("correct")
        explanation = question.get("explanation")
        source = question.get("source")

        if not isinstance(text, str) or not text.strip():
            return []
        if not isinstance(options, list) or len(options) != 4:
            return []
        if not all(isinstance(option, str) and option.strip() for option in options):
            return []
        if isinstance(correct, bool) or not isinstance(correct, int) or not (0 <= correct < 4):
            return []
        if len(set(option.strip().lower() for option in options)) != 4:
            return []

        normalized_text = text.strip()
        if normalized_text.lower() in seen_questions:
            continue
        seen_questions.add(normalized_text.lower())

        cleaned = {
            "q": normalized_text,
            "options": [option.strip() for option in options],
            "correct": correct,
        }
        if isinstance(explanation, str) and explanation.strip():
            cleaned["explanation"] = explanation.strip()
        if isinstance(source, str) and re.match(r"https?://", source.strip(), re.I):
            cleaned["source"] = source.strip()
        validated.append(cleaned)

    return validated


class GeminiQuotaExceeded(Exception):
    pass


async def generate_questions_ai(topic_prompt: str) -> list:
    search_context = await google_custom_search(topic_prompt)
    system_instruction = (
        "Sen professional test tuzuvchi ekspertsan. FAQAT tekshirilgan, ishonchli ma'lumotdan foydalan. "
        "Mavzu bo'yicha Google Search natijalari bilan Google Gemini grounding natijalardan tekshir. "
        "Javobi bir qiymatli bo'lgan va aniq faktga tayangan savollar tuz. "
        "Eskirgan, qarama-qarshi yoki isbotsiz ma'lumotlardan foydalanma. "
        "Foydalanuvchi sonini aytgan bo'lsa shu miqdorda, aytmasa 5 ta savol tuz. "
        "Variantlar o'zbek tilida bo'lsin, har bir savolda aynan 4 ta variant bo'lsin. "
        "Har bir savolda correct to'g'ri javob indeksini (0-3) ko'rsatsin. "
        "Har bir savol uchun qisqa explanation va ishonchli source URL qo'sh. "
        "Javobni FAQAT quyidagi JSON massiv formatida qaytar, markdown yoki qo'shimcha izoh yozma:\n"
        '[{"q":"Savol matni?","options":["Variant 1","Variant 2","Variant 3","Variant 4"],'
        '"correct":0,"explanation":"Qisqa asos","source":"https://isbotonchi-manzil.uz"}]'
    )
    payload = {
        "contents": [{
            "parts": [{
                "text": (
                    f"{system_instruction}\n\nMavzu: {topic_prompt}\n\n"
                    f"{search_context}"
                )
            }]
        }],
        "tools": [{"google_search": {}}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "temperature": 0.2
        }
    }
    model_names = (
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
        "gemini-3.8-flash",
    )
    attempted_requests = 0
    all_requests_quota_limited = True
    try:
        async with aiohttp.ClientSession() as session:
            for model_name in model_names:
                url = (
                    "https://generativelanguage.googleapis.com/v1beta/models/"
                    f"{model_name}:generateContent"
                )
                try:
                    async with session.post(
                        url,
                        params={"key": GEMINI_API_KEY},
                        json=payload,
                        timeout=60,
                    ) as resp:
                        attempted_requests += 1
                        if resp.status == 200:
                            all_requests_quota_limited = False
                            data = await resp.json()
                            candidate = data["candidates"][0]
                            raw_text = candidate["content"]["parts"][0]["text"]
                            raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text.strip())
                            questions = json.loads(raw_text)
                            validated = validate_generated_questions(questions)
                            if validated:
                                return validated
                            print("GEMINI JAVOBI YAROQSIZ:", model_name)
                            continue

                        if resp.status != 429:
                            all_requests_quota_limited = False
                        error_text = await resp.text()
                        print(
                            "GEMINI XATOLIK:",
                            model_name,
                            resp.status,
                            error_text[:2000],
                        )
                except (aiohttp.ClientError, asyncio.TimeoutError, KeyError, IndexError, json.JSONDecodeError) as e:
                    all_requests_quota_limited = False
                    print(
                        "GEMINI SO'ROV XATOLIGI:",
                        model_name,
                        type(e).__name__,
                    )
    except Exception as e:
        print("ULANISH XATOLIGI:", type(e).__name__, repr(e))
        all_requests_quota_limited = False
    if attempted_requests and all_requests_quota_limited:
        raise GeminiQuotaExceeded
    return []

# ================= OBUNANI TEKSHIRISH =================
async def check_sub(user_id: int) -> bool:
    member = await bot.get_chat_member(chat_id=CHANNEL_ID, user_id=user_id)
    return member.status in {"member", "administrator", "creator"} or (
        member.status == "restricted" and getattr(member, "is_member", False)
    )


async def send_subscription_prompt(chat_id: int, action: str, notice: Optional[str] = None):
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📢 Kanalga obuna bo‘lish", url=CHANNEL_URL)],
        [InlineKeyboardButton(text="✅ Obunani tekshirish", callback_data=f"subcheck:{action}")],
    ])
    await bot.send_message(
        chat_id,
        notice or (
            "🔒 Botdan foydalanish uchun avval @testlar_borr kanaliga obuna bo‘ling.\n"
            "Obuna bo‘lgach, «Obunani tekshirish» tugmasini bosing."
        ),
        reply_markup=keyboard,
    )


async def require_subscription(user_id: int, chat_id: int, action: str) -> bool:
    try:
        if await check_sub(user_id):
            return True
    except TelegramAPIError as exc:
        print("OBUNANI TEKSHIRISH XATOLIGI:", type(exc).__name__, repr(exc))
        await send_subscription_prompt(
            chat_id,
            action,
            "⚠️ Obuna holatini tekshirishda xatolik bo‘ldi. Kanalga obuna bo‘lib, qayta tekshiring.",
        )
        return False

    await send_subscription_prompt(chat_id, action)
    return False


def get_admin_ids() -> set[int]:
    ids = set()
    for value in (os.getenv("ADMIN_IDS", "") or "").split(","):
        value = value.strip()
        if value.isdigit():
            ids.add(int(value))
    cursor.execute("SELECT value FROM settings WHERE key='owner_id'")
    row = cursor.fetchone()
    if row:
        try:
            ids.add(int(row[0]))
        except ValueError:
            pass
    return ids


async def is_admin(user: types.User) -> bool:
    ids = get_admin_ids()
    if not ids:
        cursor.execute("SELECT value FROM settings WHERE key='owner_id'")
        if not cursor.fetchone():
            cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('owner_id', ?)", (str(user.id),))
            conn.commit()
            return True
    return user.id in ids


def increment_user_metric(user_id: int, metric: str):
    allowed = {"quiz_answers", "quizzes_started"}
    if metric not in allowed:
        return
    cursor.execute(
        f"UPDATE users SET {metric}=coalesce({metric}, 0)+1, last_seen=? WHERE user_id=?",
        (utc_now(), user_id),
    )
    conn.commit()


def admin_stats_text() -> str:
    total_users = cursor.execute("SELECT count(*) FROM users").fetchone()[0]
    online_users = cursor.execute(
        "SELECT count(*) FROM users WHERE datetime(last_seen) >= datetime('now', '-5 minute')"
    ).fetchone()[0]
    active_users = cursor.execute(
        "SELECT count(*) FROM users WHERE last_seen >= datetime('now', '-7 day')"
    ).fetchone()[0]
    total_quizzes = cursor.execute("SELECT count(*) FROM quizzes").fetchone()[0]
    quiz_answers = cursor.execute("SELECT coalesce(sum(quiz_answers), 0) FROM users").fetchone()[0]
    quiz_starts = cursor.execute("SELECT coalesce(sum(quizzes_started), 0) FROM users").fetchone()[0]
    return (
        "📊 <b>Admin panel</b>\n\n"
        f"🟢 Hozir onlayn: <b>{online_users}</b>\n"
        f"👥 Jami foydalanuvchilar: <b>{total_users}</b>\n"
        f"🟢 7 kunlik faol: <b>{active_users}</b>\n"
        f"📝 Tuzilgan testlar: <b>{total_quizzes}</b>\n"
        f"▶️ Boshlangan testlar: <b>{quiz_starts}</b>\n"
        f"✅ Berilgan javoblar: <b>{quiz_answers}</b>\n"
    )


@dp.message(Command("admin"))
async def admin_panel(message: types.Message):
    if message.chat.type != "private":
        return
    if not await is_admin(message.from_user):
        await message.answer("⛔️ Bu bo‘lim faqat administratorlar uchun.")
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Yangilash", callback_data="admin_refresh")]
    ])
    await message.answer(admin_stats_text(), reply_markup=kb, parse_mode="HTML")


@dp.callback_query(F.data == "admin_refresh")
async def refresh_admin_panel(callback: types.CallbackQuery):
    if not await is_admin(callback.from_user):
        await callback.answer("Ruxsat yo‘q!", show_alert=True)
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Yangilash", callback_data="admin_refresh")]
    ])
    try:
        await callback.message.edit_text(admin_stats_text(), reply_markup=kb, parse_mode="HTML")
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc):
            raise
        await callback.answer("Ma’lumotlar o‘zgarmagan!")
        return
    await callback.answer("Ma’lumot yangilandi!")

# ================= 1. START VA GURUHGA QO'SHISH =================
@dp.message(CommandStart())
async def cmd_start(message: types.Message, command: CommandObject, state: FSMContext):
    await state.clear()
    args = command.args
    if message.from_user:
        track_user(message.from_user, private_start=message.chat.type == "private")

    if not message.from_user:
        return

    if message.chat.type in ["group", "supergroup"]:
        if args and args.startswith("test_"):
            test_id = args.replace("test_", "")
            if not await require_subscription(message.from_user.id, message.chat.id, f"lobby:{test_id}"):
                return
            await create_group_lobby(message.chat.id, test_id)
        return

    if args and args.startswith("test_"):
        test_id = args.replace("test_", "")
        cursor.execute("SELECT test_id FROM quizzes WHERE test_id=?", (test_id,))
        if not cursor.fetchone():
            await message.answer("❌ Test topilmadi yoki havola eskirgan.")
            return
        if not await require_subscription(message.from_user.id, message.chat.id, f"card:{test_id}"):
            return
        await send_test_card(message.chat.id, test_id)
        return

    if not await require_subscription(message.from_user.id, message.chat.id, "home"):
        return
    await send_home(message.chat.id)


async def send_home(chat_id: int):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Yangi test tuzish (AI)", callback_data="new_quiz")]
    ])
    await bot.send_message(
        chat_id,
        "👋 <b>Assalomu alaykum! Aqlli Quiz-test tuzuvchi botga xush kelibsiz!</b>\n\n"
        "Mavzu yozing, sarlavha va reklama qo‘shing. Tayyor testni botning o‘zida yechishingiz "
        "yoki guruhga tashlab do‘stlaringiz bilan bellashishingiz mumkin!",
        reply_markup=kb,
        parse_mode="HTML"
    )

# ================= TEST TUZISH BOSQICHLARI =================
@dp.callback_query(F.data == "new_quiz")
async def start_wizard(callback: types.CallbackQuery, state: FSMContext):
    if not await require_subscription(callback.from_user.id, callback.message.chat.id, "newquiz"):
        await callback.answer()
        return
    await begin_quiz_wizard(callback.message, state, callback.from_user.id)
    await callback.answer()


async def begin_quiz_wizard(message: types.Message, state: FSMContext, user_id: int):
    if user_id in get_admin_ids():
        limit_notice = "👑 Administratorlar uchun kunlik test limiti yo‘q."
    else:
        remaining = DAILY_QUIZ_LIMIT - daily_quiz_count(user_id)
        if remaining <= 0:
            await message.answer("⛔️ Bugun 4 ta test limitiga yetdingiz. Ertaga qayta urinib ko‘ring.")
            return
        limit_notice = f"📊 Bugun yana {remaining} ta test tuzishingiz mumkin."

    await state.set_state(QuizWizard.waiting_topic)
    await message.answer(
        "📝 <b>1-qadam: Mavzu va yo‘nalishni yozing</b>\n\n"
        "Masalan: <i>«Ona tili imlo qoidalari bo‘yicha 5 ta qiyin test»</i>\n\n"
        f"{limit_notice}",
        parse_mode="HTML"
    )

@dp.message(QuizWizard.waiting_topic)
async def process_topic(message: types.Message, state: FSMContext):
    wait_msg = await message.answer("⏳ <b>AI savollar tuzmoqda, biroz kuting...</b>", parse_mode="HTML")
    try:
        questions = await generate_questions_ai(message.text)
    except GeminiQuotaExceeded:
        await wait_msg.delete()
        await message.answer(GEMINI_QUOTA_MESSAGE)
        return
    await wait_msg.delete()

    if not questions:
        await message.answer("❌ Savol tuzishda xatolik yuz berdi. Mavzuni boshqacharoq yozing:")
        return

    await state.update_data(topic=message.text, questions=questions)
    await state.set_state(QuizWizard.waiting_title)
    await message.answer(
        f"✅ <b>{len(questions)} ta savol tayyor!</b>\n\n"
        "✍️ <b>2-qadam:</b> Test uchun <b>sarlavha</b> yozib yuboring:",
        parse_mode="HTML"
    )

@dp.message(QuizWizard.waiting_title)
async def process_title(message: types.Message, state: FSMContext):
    await state.update_data(title=message.text.strip())
    await state.set_state(QuizWizard.waiting_ad_choice)

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔗 Link / Matn qo‘yish", callback_data="ad_text")],
        [InlineKeyboardButton(text="🖼 Rasm + Matn qo‘yish", callback_data="ad_photo")],
        [InlineKeyboardButton(text="⏭ Reklama qo‘ymaslik", callback_data="ad_none")]
    ])
    await message.answer(
        "📢 <b>3-qadam: Test orasiga reklama joylaysizmi?</b>\n\n"
        "Har bir savol o‘rtasida sizning reklamangiz ko‘rinadi:",
        reply_markup=kb,
        parse_mode="HTML"
    )

@dp.callback_query(QuizWizard.waiting_ad_choice, F.data.startswith("ad_"))
async def process_ad_choice(callback: types.CallbackQuery, state: FSMContext):
    choice = callback.data
    if choice == "ad_none":
        await state.update_data(ad_type="none", ad_text="", ad_photo="")
        await ask_timer(callback.message, state)
    elif choice == "ad_text":
        await state.update_data(ad_type="text")
        await state.set_state(QuizWizard.waiting_ad_content)
        await callback.message.answer("🔗 Reklama matni va havolasini (link) yuboring:")
    elif choice == "ad_photo":
        await state.update_data(ad_type="photo")
        await state.set_state(QuizWizard.waiting_ad_content)
        await callback.message.answer("🖼 Reklama rasmini (ostiga matn va link yozib) yuboring:")
    await callback.answer()

@dp.message(QuizWizard.waiting_ad_content)
async def process_ad_content(message: types.Message, state: FSMContext):
    data = await state.get_data()
    if data.get("ad_type") == "photo":
        if not message.photo:
            await message.answer("❗️ Iltimos, rasm yuboring:")
            return
        await state.update_data(ad_photo=message.photo[-1].file_id, ad_text=message.caption or "")
    else:
        await state.update_data(ad_text=message.text or "", ad_photo="")
    await ask_timer(message, state)

async def ask_timer(message: types.Message, state: FSMContext):
    await state.set_state(QuizWizard.waiting_timer)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="⏱ 10 soniya", callback_data="time_10"),
            InlineKeyboardButton(text="⏱ 15 soniya", callback_data="time_15"),
        ],
        [
            InlineKeyboardButton(text="⏱ 20 soniya", callback_data="time_20"),
            InlineKeyboardButton(text="⏱ 30 soniya", callback_data="time_30"),
        ]
    ])
    await message.answer(
        "⏱ <b>4-qadam: Har bir savol uchun vaqt belgilang</b> (yoki raqamda yozing):",
        reply_markup=kb,
        parse_mode="HTML"
    )

@dp.callback_query(QuizWizard.waiting_timer, F.data.startswith("time_"))
async def process_timer_btn(callback: types.CallbackQuery, state: FSMContext):
    await state.update_data(timer=int(callback.data.replace("time_", "")))
    await show_review(callback.message, state)
    await callback.answer()

@dp.message(QuizWizard.waiting_timer)
async def process_timer_text(message: types.Message, state: FSMContext):
    if not message.text.isdigit() or not (5 <= int(message.text) <= 300):
        await message.answer("❗️ 5 dan 300 gacha son kiriting:")
        return
    await state.update_data(timer=int(message.text))
    await show_review(message, state)

async def show_review(message: types.Message, state: FSMContext):
    await state.set_state(QuizWizard.review_questions)
    data = await state.get_data()
    questions = data["questions"]

    preview_text = f"📋 <b>Sarlavha:</b> {data['title']}\n⏱ <b>Vaqt:</b> {data['timer']} soniya\n\n"
    for idx, q in enumerate(questions, 1):
        preview_text += f"<b>{idx}. {q['q']}</b>\n"
        for option_idx, option in enumerate(q["options"]):
            marker = "✅" if option_idx == q["correct"] else "▫️"
            preview_text += f"{marker} {chr(65 + option_idx)}. {option}\n"
        if q.get("explanation"):
            preview_text += f"ℹ️ {q['explanation']}\n"
        if q.get("source"):
            preview_text += f"🔗 Manba: {q['source']}\n"
        preview_text += "\n"

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Savollar yoqmadi, o‘zgartirish", callback_data="regen_questions")],
        [InlineKeyboardButton(text="✅ Tasdiqlash va tayyorlash", callback_data="confirm_quiz")]
    ])
    await message.answer(preview_text[:4000], reply_markup=kb, parse_mode="HTML")

@dp.callback_query(QuizWizard.review_questions, F.data == "regen_questions")
async def regenerate_questions(callback: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    await callback.message.edit_text("🔄 <b>Yangi savollar tuzilmoqda...</b>", parse_mode="HTML")
    try:
        new_questions = await generate_questions_ai(data["topic"] + " (avvalgi savollardan boshqacha yangi variantlar tuz)")
    except GeminiQuotaExceeded:
        await callback.message.answer(GEMINI_QUOTA_MESSAGE)
        await show_review(callback.message, state)
        await callback.answer()
        return
    if new_questions:
        await state.update_data(questions=new_questions)
    else:
        await callback.message.answer("❌ Yangi savollarni tasdiqlangan manbalardan topilmadi. Mavzuni aniqroq yozib, qayta urinib ko‘ring.")
    await show_review(callback.message, state)
    await callback.answer()

@dp.callback_query(QuizWizard.review_questions, F.data == "confirm_quiz")
async def save_and_finish(callback: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    test_id = str(uuid.uuid4())[:8]
    user_id = callback.from_user.id
    is_admin_user = user_id in get_admin_ids()
    usage_date = current_usage_date()

    cursor.execute("BEGIN IMMEDIATE")
    if not is_admin_user and daily_quiz_count(user_id, usage_date) >= DAILY_QUIZ_LIMIT:
        conn.rollback()
        await callback.answer(
            "Bugun 4 ta test limitiga yetdingiz. Ertaga qayta urinib ko‘ring.",
            show_alert=True,
        )
        return

    cursor.execute(
        "INSERT INTO quizzes VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            test_id,
            data["title"],
            data["timer"],
            data.get("ad_type", "none"),
            data.get("ad_text", ""),
            data.get("ad_photo", ""),
            json.dumps(data["questions"], ensure_ascii=False),
        )
    )
    if not is_admin_user:
        cursor.execute(
            """
            INSERT INTO daily_quiz_usage (user_id, usage_date, quizzes_created)
            VALUES (?, ?, 1)
            ON CONFLICT(user_id, usage_date)
            DO UPDATE SET quizzes_created=quizzes_created + 1
            """,
            (user_id, usage_date),
        )
    conn.commit()
    await state.clear()
    await callback.message.delete()
    await send_test_card(callback.message.chat.id, test_id)
    await callback.answer("Test tayyor!")

# ================= TAYYOR KARTOCHKA (SHAXSIY CHAT UCHUN) =================
async def send_test_card(chat_id: int, test_id: str):
    cursor.execute("SELECT title, timer, questions FROM quizzes WHERE test_id=?", (test_id,))
    row = cursor.fetchone()
    if not row:
        await bot.send_message(chat_id, "❌ Test topilmadi.")
        return

    title, timer, q_json = row
    questions = json.loads(q_json)
    bot_username = (await bot.get_me()).username
    deep_link = f"https://t.me/{bot_username}?start=test_{test_id}"

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="▶️ Bu testni boshlash", callback_data=f"solo_{test_id}")],
        [InlineKeyboardButton(text="👥 Guruhda testni boshlash", url=f"https://t.me/{bot_username}?startgroup=test_{test_id}")],
        [InlineKeyboardButton(
            text="📤 Kanal/guruhga ulashish",
            switch_inline_query_chosen_chat=SwitchInlineQueryChosenChat(
                query=f"test_{test_id}",
                allow_user_chats=True,
                allow_group_chats=True,
                allow_channel_chats=True,
            ),
        )],
        [InlineKeyboardButton(text="🔗 Test havolasini nusxalash", copy_text=CopyTextButton(text=deep_link))],
    ])

    text = (
        f"🎲 <b>{title}</b>\n\n"
        f"🖊 Savollar soni: <b>{len(questions)} ta</b>\n"
        f"⏱ Har bir savolga vaqt: <b>{timer} soniya</b>\n"
        f"📢 Kanalimiz: @testlar_borr\n\n"
        f"<i>Testni boshlash yoki guruhga tashlash uchun tugmani bosing 👇</i>\n"
        f"<code>{deep_link}</code>"
    )
    await bot.send_message(chat_id, text, reply_markup=kb, parse_mode="HTML")

# ================= GURUH UCHUN KUTISH XONASI =================
async def create_group_lobby(chat_id: int, test_id: str):
    cursor.execute("SELECT title, timer, questions FROM quizzes WHERE test_id=?", (test_id,))
    row = cursor.fetchone()
    if not row:
        await bot.send_message(chat_id, "❌ Test topilmadi.")
        return

    title, timer, q_json = row
    questions = json.loads(q_json)
    lobby_id = str(uuid.uuid4())[:8]
    lobbies[lobby_id] = {
        "test_id": test_id,
        "users": {},
        "starting": False,
        "started": False,
    }

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🙋 Qatnashaman (0)", callback_data=f"ready_{lobby_id}")]
    ])

    text = (
        f"🎲 <b>Guruh bellashuvi: {title}</b>\n\n"
        f"🖊 Savollar: <b>{len(questions)} ta</b> | ⏱ Vaqt: <b>{timer} soniya</b>\n"
        f"📢 Kanal: @testlar_borr\n\n"
        f"⏳ <i>«Qatnashaman» tugmasini bosing. Birinchi odam bosgach, boshqalar qo‘shilishi uchun 5 soniya beriladi.</i>"
    )
    await bot.send_message(chat_id, text, reply_markup=kb, parse_mode="HTML")


def participant_info(user: types.User) -> dict:
    return {"full_name": user.full_name, "username": user.username or ""}


def participant_label(full_name: str, username: str) -> str:
    return f"@{username}" if username else full_name


def calculate_score(user_answers: dict) -> int:
    return sum(1 for answer in user_answers.values() if answer["correct"])


@dp.callback_query(F.data.startswith("ready_"))
async def handle_group_ready(callback: types.CallbackQuery):
    lobby_id = callback.data.replace("ready_", "")
    lobby = lobbies.get(lobby_id)

    if not lobby or lobby["started"]:
        await callback.answer("Bu test allaqachon boshlangan yoki yakunlangan!", show_alert=True)
        return

    if not await require_subscription(
        callback.from_user.id,
        callback.message.chat.id,
        f"ready:{lobby_id}:{callback.message.message_id}",
    ):
        await callback.answer()
        return

    await callback.answer()
    await register_group_ready(
        callback.message.chat.id,
        callback.message.message_id,
        callback.from_user,
        lobby_id,
    )


async def register_group_ready(chat_id: int, message_id: int, user: types.User, lobby_id: str):
    lobby = lobbies.get(lobby_id)
    if not lobby or lobby["started"]:
        await bot.send_message(chat_id, "Bu test allaqachon boshlangan yoki yakunlangan.")
        return
    if user.id in lobby["users"]:
        await bot.send_message(chat_id, f"{participant_label(user.full_name, user.username or '')}, siz allaqachon ro‘yxatdasiz.")
        return

    lobby["users"][user.id] = participant_info(user)
    track_user(user)
    increment_user_metric(user.id, "quizzes_started")
    should_start = not lobby["starting"]
    lobby["starting"] = True
    participant_count = len(lobby["users"])
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=f"🙋 Qatnashaman ({participant_count})",
            callback_data=f"ready_{lobby_id}",
        )]
    ])
    await bot.edit_message_text(
        chat_id=chat_id,
        message_id=message_id,
        text=(
            f"🔥 <b>{participant_count} ishtirokchi qatnashadi.</b>\n\n"
            f"🚀 <b>Test boshlanishidan oldin boshqalar ham tugmani bosishi mumkin.</b>"
        ),
        reply_markup=keyboard,
        parse_mode="HTML",
    )
    if not should_start:
        return

    await asyncio.sleep(5)
    lobby["started"] = True
    await execute_quiz(
        chat_id,
        lobby["test_id"],
        is_group=True,
        participants=lobby["users"].copy(),
    )

# ================= SHAXSIY CHATDA DARHOL BOSHLASH =================
@dp.callback_query(F.data.startswith("solo_"))
async def handle_solo_start(callback: types.CallbackQuery):
    test_id = callback.data.replace("solo_", "")
    if not await require_subscription(
        callback.from_user.id,
        callback.message.chat.id,
        f"solo:{test_id}",
    ):
        await callback.answer()
        return
    await callback.answer("Test boshlandi!")
    await start_solo_quiz(callback.message.chat.id, callback.from_user, test_id)


async def start_solo_quiz(chat_id: int, user: types.User, test_id: str):
    track_user(user)
    increment_user_metric(user.id, "quizzes_started")
    await execute_quiz(
        chat_id,
        test_id,
        is_group=False,
        participants={user.id: participant_info(user)},
    )


@dp.callback_query(F.data.startswith("subcheck:"))
async def confirm_subscription(callback: types.CallbackQuery, state: FSMContext):
    action = callback.data.split(":", 1)[1]
    parts = action.split(":")
    route = parts[0]
    valid_action = (
        (route == "home" and len(parts) == 1)
        or (route in {"newquiz", "card", "lobby", "solo"} and len(parts) == 2)
        or (route == "ready" and len(parts) == 3 and parts[2].isdigit())
    )
    if not valid_action:
        await callback.answer("Amalni aniqlab bo‘lmadi. Iltimos, qaytadan boshlang.", show_alert=True)
        return

    try:
        subscribed = await check_sub(callback.from_user.id)
    except TelegramAPIError as exc:
        print("OBUNANI QAYTA TEKSHIRISH XATOLIGI:", type(exc).__name__, repr(exc))
        await callback.answer("Obuna holatini tekshirib bo‘lmadi. Birozdan so‘ng qayta urinib ko‘ring.", show_alert=True)
        return

    if not subscribed:
        await callback.answer("Kanalga obuna aniqlanmadi. Obuna bo‘lib, yana tekshiring.", show_alert=True)
        return

    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("✅ Obuna tasdiqlandi!")

    if route == "home":
        await send_home(callback.message.chat.id)
    elif route == "newquiz":
        await begin_quiz_wizard(callback.message, state, callback.from_user.id)
    elif route == "card":
        await send_test_card(callback.message.chat.id, parts[1])
    elif route == "lobby":
        await create_group_lobby(callback.message.chat.id, parts[1])
    elif route == "solo":
        await start_solo_quiz(callback.message.chat.id, callback.from_user, parts[1])
    elif route == "ready":
        await register_group_ready(
            callback.message.chat.id,
            int(parts[2]),
            callback.from_user,
            parts[1],
        )

# ================= UMUMIY TEST YURITISH VA REYTING =================
async def execute_quiz(
    chat_id: int,
    test_id: str,
    is_group: bool,
    participants: Optional[dict] = None,
):
    cursor.execute("SELECT title, timer, ad_type, ad_text, ad_photo, questions FROM quizzes WHERE test_id=?", (test_id,))
    row = cursor.fetchone()
    if not row:
        return

    title, timer, ad_type, ad_text, ad_photo, q_json = row
    questions = json.loads(q_json)

    session_id = str(uuid.uuid4())[:8]
    participants = participants or {}
    sessions[session_id] = {
        "scores": {user_id: 0 for user_id in participants},
        "names": {user_id: info["full_name"] for user_id, info in participants.items()},
        "usernames": {user_id: info["username"] for user_id, info in participants.items()},
        "answers": {user_id: {} for user_id in participants},
        "elapsed": {},
    }

    for index, q in enumerate(questions, 1):
        # Har bir savol orasida reklama
        if index > 1 and ad_type != "none":
            if ad_type == "photo" and ad_photo:
                await bot.send_photo(chat_id, photo=ad_photo, caption=ad_text)
            elif ad_type == "text" and ad_text:
                await bot.send_message(chat_id, ad_text)
            await asyncio.sleep(2)

        try:
            poll_msg = await bot.send_poll(
                chat_id=chat_id,
                question=f"[{index}/{len(questions)}] {q['q']}"[:300],
                options=[opt[:100] for opt in q["options"]],
                type="quiz",
                correct_option_id=q["correct"],
                open_period=timer,
                is_anonymous=False,
                explanation=f"Kanalimiz: @testlar_borr"
            )
        except TelegramBadRequest as exc:
            if "send polls" in str(exc).lower():
                await bot.send_message(
                    chat_id,
                    "❌ <b>Test boshlanmadi:</b> botga guruhda <b>Poll/Survey (so‘rovnoma)</b> yuborish ruxsatini bering.",
                    parse_mode="HTML",
                )
            else:
                await bot.send_message(chat_id, f"❌ Testni boshlashda xatolik: {exc}")
            sessions.pop(session_id, None)
            return
        active_polls[poll_msg.poll.id] = {
            "session_id": session_id,
            "correct": q["correct"],
            "question_index": index,
            "question": q["q"],
            "options": q["options"],
            "started_at": time.monotonic(),
            "answering_users": set(),
        }
        await asyncio.sleep(timer + 1)
        active_polls.pop(poll_msg.poll.id, None)

    # Yakuniy natija va reyting
    sess = sessions.pop(session_id, None)
    if not sess:
        return

    for user_id in sess["scores"]:
        sess["scores"][user_id] = calculate_score(sess["answers"].get(user_id, {}))

    sorted_users = sorted(
        sess["scores"].items(),
        key=lambda item: (
            -item[1],
            sess["elapsed"].get(item[0], float("inf")),
            participant_label(
                sess["names"].get(item[0], "Ishtirokchi"),
                sess["usernames"].get(item[0], ""),
            ).casefold(),
        ),
    )
    lines = [f"🏁 «{title}» testi yakunlandi!"]
    if not sorted_users:
        lines.extend(["", "Hech kim testda qatnashmadi."])
    else:
        lines.extend(["", f"{len(questions)} ta savolga javob berildi", ""])
        medals = {1: "🥇", 2: "🥈", 3: "🥉"}
        for rank, (user_id, score) in enumerate(sorted_users, start=1):
            participant = participant_label(
                sess["names"].get(user_id, "Ishtirokchi"),
                sess["usernames"].get(user_id, ""),
            )
            elapsed = sess["elapsed"].get(user_id)
            if elapsed is None:
                time_text = "javob berilmadi"
            elif elapsed >= 60:
                minutes, seconds = divmod(round(elapsed), 60)
                time_text = f"{minutes} daqiqa {seconds} soniya"
            else:
                time_text = f"{elapsed:.1f} soniya"
            rank_label = medals.get(rank, f"{rank}.")
            lines.append(
                f"{rank_label} {participant} - {score} ({time_text})"
            )
        lines.extend(["", "🏆 G‘oliblarni tabriklaymiz!"])

    lines.extend(["", "📢 Ko‘proq testlar: @testlar_borr"])
    await send_result_lines(chat_id, lines)


async def send_result_lines(chat_id: int, lines: list[str]):
    chunks = []
    current = ""
    for line in lines:
        candidate = f"{current}\n{line}" if current else line
        if len(candidate.encode("utf-16-le")) // 2 > 3500 and current:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)

    for chunk in chunks:
        await bot.send_message(chat_id, chunk)

# ================= JAVOBLARNI SANASH (POLL ANSWER) =================
@dp.poll_answer()
async def handle_poll_answer(poll_answer: types.PollAnswer):
    poll_info = active_polls.get(poll_answer.poll_id)
    if not poll_info:
        return

    session_id = poll_info["session_id"]
    sess = sessions.get(session_id)
    if not sess:
        return
    if not poll_answer.option_ids:
        return

    user = poll_answer.user
    selected_option = poll_answer.option_ids[0]
    if not 0 <= selected_option < len(poll_info["options"]):
        return
    if user.id in poll_info["answering_users"]:
        return

    await record_poll_answer(user, poll_info, selected_option)


async def record_poll_answer(
    user: types.User,
    poll_info: dict,
    selected_option: int,
):
    session_id = poll_info["session_id"]
    sess = sessions.get(session_id)
    if not sess or user.id in poll_info["answering_users"]:
        return
    if not 0 <= selected_option < len(poll_info["options"]):
        return

    poll_info["answering_users"].add(user.id)
    track_user(user)
    sess["names"][user.id] = user.full_name
    sess["usernames"][user.id] = user.username or ""
    sess["scores"].setdefault(user.id, 0)
    sess["answers"].setdefault(user.id, {})[poll_info["question_index"]] = {
        "selected": poll_info["options"][selected_option],
        "correct_option": poll_info["options"][poll_info["correct"]],
        "correct": selected_option == poll_info["correct"],
    }
    response_time = time.monotonic() - poll_info["started_at"]
    sess["elapsed"][user.id] = sess["elapsed"].get(user.id, 0) + max(0, response_time)
    increment_user_metric(user.id, "quiz_answers")

    if selected_option == poll_info["correct"]:
        sess["scores"][user.id] += 1

# ================= ULASHISH (INLINE MODE) =================
@dp.inline_query()
async def inline_share(inline_query: types.InlineQuery):
    query = inline_query.query.strip()
    track_user(inline_query.from_user)
    if query.startswith("test_"):
        test_id = query.replace("test_", "")
        cursor.execute("SELECT title, timer, questions FROM quizzes WHERE test_id=?", (test_id,))
        row = cursor.fetchone()
        if row:
            title, timer, q_json = row
            questions = json.loads(q_json)
            bot_username = (await bot.get_me()).username
            deep_link = f"https://t.me/{bot_username}?start=test_{test_id}"
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="▶️ Bu testni boshlash", url=deep_link)],
                [InlineKeyboardButton(text="👥 Guruhda testni boshlash", url=f"https://t.me/{bot_username}?startgroup=test_{test_id}")],
            ])
            result = InlineQueryResultArticle(
                id=test_id,
                title=f"🎲 {title}",
                description=f"🖊 {len(questions)} ta savol | ⏱ Har biri {timer} soniya",
                url=deep_link,
                hide_url=False,
                input_message_content=InputTextMessageContent(
                    message_text=(
                        f"🎲 <b>{title}</b>\n\n"
                        f"🖊 Savollar soni: <b>{len(questions)} ta</b>\n"
                        f"⏱ Har bir savolga vaqt: <b>{timer} soniya</b>\n"
                        f"📢 Kanalimiz: @testlar_borr\n\n"
                        f"<i>Testni boshlash yoki guruhga tashlash uchun tugmani bosing 👇</i>\n"
                        f"{deep_link}"
                    ),
                    parse_mode="HTML",
                ),
                reply_markup=kb
            )
            await inline_query.answer([result], cache_time=1)

from aiohttp import web

async def handle_ping(request):
    return web.Response(text="Bot 24/7 ishlayapti!")

async def main():
    app = web.Application()
    app.router.add_get("/", handle_ping)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 8080))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()

    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())

