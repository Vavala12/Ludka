import asyncio
import html
import json
import logging
import random
import sqlite3
import time
from aiogram import Bot, Dispatcher, F, types
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    PreCheckoutQuery,
)

# ================= НАСТРОЙКИ =================
TOKEN = "9260521237:AAEyUnyEHWTzP0RfB3MP3O8A0H9mzmqH94k"
ADMIN_ID = 7145865698

# Основной бесплатный чат (работает всегда без подписки)
FREE_CHAT_ID: int | None = -1005654195255

# Тарифы подписки для других чатов (списываются с баланса профиля в ⭐️, кроме ADMIN_ID)
SUBSCRIPTION_PLANS = {
    "7d": {"days": 7, "stars": 50, "title": "Подписка на 7 дней"},
    "30d": {"days": 30, "stars": 150, "title": "Подписка на 30 дней"},
}

# Лимиты произвольного пополнения баланса и благотворительности (в Telegram Stars / XTR)
MIN_TOPUP_STARS = 1
MAX_TOPUP_STARS = 100000
TOPUP_PRESETS = [50, 150, 300]
CHARITY_PRESETS = [50, 250, 1000]

MAX_ATTEMPTS = 1  # Строго 1 попытка открыть ячейку после 777
GIFT_CAPTION = "✨ Лучшая лудка @Ludka_RX 🎰"

# Актуальные gift_id проверяй через команду /gifts в личке с ботом
GIFT_IDS = {
    "🧸": "5170233102089322756",
    "🌹": "5168103777563050263",
    "🎁": "5170250947678437525",
}

# Стоимость подарков в ⭐️ (списывается с баланса владельца подписки платного чата, кроме ADMIN_ID)
GIFT_PRICES = {
    "🧸": 15,
    "🌹": 25,
    "🎁": 50,
}

PRIZE_TITLES = {
    "🎁": "Подарочный бокс",
    "🌹": "Роза",
    "🧸": "Плюшевый мишка",
    "💨": "Пустая ячейка",
}
# =============================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
bot = Bot(token=TOKEN)
dp = Dispatcher()

user_locks: dict[int, asyncio.Lock] = {}
chat_locks: dict[int, asyncio.Lock] = {}


class BuySubStates(StatesGroup):
    waiting_chat_id = State()
    waiting_topup_amount = State()
    waiting_charity_amount = State()


def is_admin(user_id: int | None) -> bool:
    return user_id is not None and int(user_id) == int(ADMIN_ID)


def get_user_lock(user_id: int) -> asyncio.Lock:
    if user_id not in user_locks:
        user_locks[user_id] = asyncio.Lock()
    return user_locks[user_id]


def get_chat_lock(chat_id: int) -> asyncio.Lock:
    if chat_id not in chat_locks:
        chat_locks[chat_id] = asyncio.Lock()
    return chat_locks[chat_id]


def format_user_html(user: types.User | None) -> str:
    if not user:
        return "<b>Игрок</b>"
    safe_name = html.escape(user.full_name or "Игрок")
    return f'<a href="tg://user?id={user.id}">{safe_name}</a>'


async def is_chat_admin_or_owner(chat_id: int, user_id: int) -> bool:
    if is_admin(user_id):
        return True
    try:
        member = await bot.get_chat_member(chat_id=chat_id, user_id=user_id)
        return member.status in ("creator", "administrator")
    except Exception as e:
        logging.warning(f"Не удалось проверить права в чате {chat_id} для {user_id}: {e}")
        return False


# ================= БАЗА ДАННЫХ =================
def init_db():
    with sqlite3.connect("casino.db") as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS active_games (
                user_id INTEGER PRIMARY KEY,
                chat_id INTEGER,
                board TEXT,
                opened TEXT,
                attempts INTEGER
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_profiles (
                user_id INTEGER PRIMARY KEY,
                balance INTEGER NOT NULL DEFAULT 0
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS chat_subscriptions (
                chat_id INTEGER PRIMARY KEY,
                owner_user_id INTEGER,
                plan_key TEXT,
                expires_at INTEGER NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS known_chats (
                chat_id INTEGER PRIMARY KEY,
                title TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS payments_log (
                telegram_charge_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                stars INTEGER NOT NULL,
                purpose TEXT NOT NULL DEFAULT 'topup',
                paid_at INTEGER NOT NULL
            )
        """)

        cols = [
            row[1]
            for row in conn.execute("PRAGMA table_info(chat_subscriptions)").fetchall()
        ]
        if "owner_user_id" not in cols:
            conn.execute("ALTER TABLE chat_subscriptions ADD COLUMN owner_user_id INTEGER")
        if "plan_key" not in cols:
            conn.execute("ALTER TABLE chat_subscriptions ADD COLUMN plan_key TEXT")

        pay_cols = [
            row[1]
            for row in conn.execute("PRAGMA table_info(payments_log)").fetchall()
        ]
        if "purpose" not in pay_cols:
            conn.execute(
                "ALTER TABLE payments_log ADD COLUMN purpose TEXT NOT NULL DEFAULT 'topup'"
            )


def ensure_user_profile(user_id: int):
    with sqlite3.connect("casino.db") as conn:
        conn.execute(
            "INSERT OR IGNORE INTO user_profiles (user_id, balance) VALUES (?, 0)",
            (int(user_id),),
        )


def get_user_balance(user_id: int) -> int:
    ensure_user_profile(user_id)
    with sqlite3.connect("casino.db") as conn:
        row = conn.execute(
            "SELECT balance FROM user_profiles WHERE user_id = ?",
            (int(user_id),),
        ).fetchone()
    return int(row[0]) if row else 0


def add_user_balance(user_id: int, amount: int) -> int:
    ensure_user_profile(user_id)
    with sqlite3.connect("casino.db") as conn:
        conn.execute(
            "UPDATE user_profiles SET balance = balance + ? WHERE user_id = ?",
            (int(amount), int(user_id)),
        )
        row = conn.execute(
            "SELECT balance FROM user_profiles WHERE user_id = ?",
            (int(user_id),),
        ).fetchone()
    return int(row[0]) if row else 0


def try_spend_user_balance(user_id: int, amount: int) -> tuple[bool, int]:
    """Атомарно списывает amount звёзд с баланса пользователя (кроме админа)."""
    if is_admin(user_id):
        return True, get_user_balance(user_id)

    ensure_user_profile(user_id)
    with sqlite3.connect("casino.db") as conn:
        cur = conn.execute(
            """
            UPDATE user_profiles
            SET balance = balance - ?
            WHERE user_id = ? AND balance >= ?
            """,
            (int(amount), int(user_id), int(amount)),
        )
        row = conn.execute(
            "SELECT balance FROM user_profiles WHERE user_id = ?",
            (int(user_id),),
        ).fetchone()
        new_bal = int(row[0]) if row else 0
        return cur.rowcount > 0, new_bal


def register_known_chat(chat: types.Chat):
    if chat.type in ("group", "supergroup", "channel"):
        title = chat.title or f"Чат {chat.id}"
        with sqlite3.connect("casino.db") as conn:
            conn.execute(
                """
                REPLACE INTO known_chats (chat_id, title, updated_at)
                VALUES (?, ?, ?)
                """,
                (chat.id, title, int(time.time())),
            )


def get_chat_title(chat_id: int) -> str:
    if FREE_CHAT_ID is not None and int(chat_id) == int(FREE_CHAT_ID):
        return "Бесплатный чат"
    with sqlite3.connect("casino.db") as conn:
        row = conn.execute(
            "SELECT title FROM known_chats WHERE chat_id = ?",
            (int(chat_id),),
        ).fetchone()
    return str(row[0]) if row else f"Чат {chat_id}"


def get_known_chats(limit: int = 8) -> list[tuple[int, str]]:
    with sqlite3.connect("casino.db") as conn:
        rows = conn.execute(
            """
            SELECT chat_id, title FROM known_chats
            ORDER BY updated_at DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [(int(r[0]), str(r[1])) for r in rows]


def save_game(user_id: int, chat_id: int, board: list, opened: list, attempts: int):
    with sqlite3.connect("casino.db") as conn:
        conn.execute(
            "REPLACE INTO active_games (user_id, chat_id, board, opened, attempts) VALUES (?, ?, ?, ?, ?)",
            (user_id, chat_id, json.dumps(board), json.dumps(opened), attempts),
        )


def get_game(user_id: int):
    with sqlite3.connect("casino.db") as conn:
        row = conn.execute(
            "SELECT chat_id, board, opened, attempts FROM active_games WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    if not row:
        return None
    return {
        "chat_id": row[0],
        "board": json.loads(row[1]),
        "opened": json.loads(row[2]),
        "attempts": row[3],
    }


def delete_game(user_id: int):
    with sqlite3.connect("casino.db") as conn:
        conn.execute("DELETE FROM active_games WHERE user_id = ?", (user_id,))


def get_subscription_info(chat_id: int) -> tuple[int | None, str | None, int]:
    """Возвращает (owner_user_id, plan_key, expires_at)."""
    with sqlite3.connect("casino.db") as conn:
        row = conn.execute(
            "SELECT owner_user_id, plan_key, expires_at FROM chat_subscriptions WHERE chat_id = ?",
            (int(chat_id),),
        ).fetchone()
    if not row:
        return None, None, 0
    owner_id = int(row[0]) if row[0] is not None else None
    plan_key = str(row[1]) if row[1] is not None else None
    expires_at = int(row[2])
    return owner_id, plan_key, expires_at


def get_subscription_expires_at(chat_id: int) -> int:
    _, _, exp = get_subscription_info(chat_id)
    return exp


def get_user_active_subscriptions(user_id: int) -> list[tuple[int, str, str | None, int]]:
    """Возвращает активные подписки, купленные пользователем: (chat_id, title, plan_key, expires_at)."""
    now = int(time.time())
    with sqlite3.connect("casino.db") as conn:
        rows = conn.execute(
            """
            SELECT s.chat_id, COALESCE(k.title, ''), s.plan_key, s.expires_at
            FROM chat_subscriptions s
            LEFT JOIN known_chats k ON s.chat_id = k.chat_id
            WHERE s.owner_user_id = ? AND s.expires_at > ?
            ORDER BY s.expires_at DESC
            """,
            (int(user_id), now),
        ).fetchall()

    result: list[tuple[int, str, str | None, int]] = []
    for cid, title, plan_key, exp in rows:
        clean_title = title or f"Чат {cid}"
        result.append((int(cid), clean_title, plan_key, int(exp)))
    return result


def is_chat_allowed(chat_id: int) -> bool:
    if FREE_CHAT_ID is not None and int(chat_id) == int(FREE_CHAT_ID):
        return True
    exp = get_subscription_expires_at(chat_id)
    now = int(time.time())
    return exp > now


def add_chat_subscription(
    chat_id: int, days: int, owner_user_id: int | None = None, plan_key: str | None = None
) -> int:
    now = int(time.time())
    existing_owner, existing_plan, current_exp = get_subscription_info(chat_id)
    resolved_owner = owner_user_id if owner_user_id is not None else existing_owner
    resolved_plan = plan_key if plan_key is not None else existing_plan
    base_time = current_exp if current_exp > now else now
    new_exp = base_time + days * 86400
    with sqlite3.connect("casino.db") as conn:
        conn.execute(
            """
            REPLACE INTO chat_subscriptions (chat_id, owner_user_id, plan_key, expires_at)
            VALUES (?, ?, ?, ?)
            """,
            (int(chat_id), resolved_owner, resolved_plan, int(new_exp)),
        )
    return new_exp


def record_payment_once(
    telegram_charge_id: str, user_id: int, stars: int, purpose: str = "topup"
) -> bool:
    with sqlite3.connect("casino.db") as conn:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO payments_log
            (telegram_charge_id, user_id, stars, purpose, paid_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (telegram_charge_id, user_id, stars, purpose, int(time.time())),
        )
        return cur.rowcount > 0


# ================= ИГРОВАЯ ЛОГИКА =================
def generate_board() -> list[str]:
    prizes = (
        ["🌹"] * 2
        + ["🎁"] * 2
        + ["🧸"] * 11
        + ["💨"] * 10
    )
    random.shuffle(prizes)
    return prizes


def build_keyboard(
    user_id: int, board: list[str], opened: list[int], attempts: int
) -> InlineKeyboardMarkup:
    keyboard = []
    for row in range(5):
        row_buttons = []
        for col in range(5):
            idx = row * 5 + col
            if idx in opened or attempts <= 0:
                text = board[idx]
            else:
                text = "❓"
            row_buttons.append(
                InlineKeyboardButton(text=text, callback_data=f"cell_{user_id}_{idx}")
            )
        keyboard.append(row_buttons)
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


async def send_real_gift_raw(user_id: int, prize_emoji: str) -> tuple[bool, str]:
    gift_id = GIFT_IDS.get(prize_emoji)
    if not gift_id:
        return False, "Ошибка конфигурации подарка."

    try:
        await bot.send_gift(
            user_id=user_id,
            gift_id=gift_id,
            text=GIFT_CAPTION,
        )
        return True, f"Подарок {prize_emoji} отправлен в профиль!"
    except TelegramBadRequest as e:
        logging.error(f"Ошибка send_gift для {user_id} ({prize_emoji}, {gift_id}): {e}")
        try:
            safe_err = html.escape(e.message)
            await bot.send_message(
                ADMIN_ID,
                f"⚠️ <b>Ошибка отправки подарка</b>\n"
                f"━━━━━━━━━━━━━━━\n"
                f"🎁 Приз: {prize_emoji} (<code>{gift_id}</code>)\n"
                f"👤 Игрок: <code>{user_id}</code>\n"
                f"📌 Причина: <code>{safe_err}</code>",
                parse_mode="HTML",
            )
        except Exception:
            pass
        return False, "Не удалось отправить (закрыты подарки в профиле или мало Stars)."
    except TelegramForbiddenError:
        return False, "Бот не может отправить подарок (нет диалога или бот заблокирован)."


async def send_gift_for_chat(
    winner_user_id: int, chat_id: int, prize_emoji: str
) -> tuple[bool, str]:
    """
    Для платных чатов списывает стоимость подарка с баланса владельца подписки.
    Для бесплатного чата и для подписки админа (ADMIN_ID) звёзды из профиля не списываются.
    """
    is_paid_chat = FREE_CHAT_ID is None or int(chat_id) != int(FREE_CHAT_ID)
    if not is_paid_chat:
        return await send_real_gift_raw(winner_user_id, prize_emoji)

    owner_id, _, exp = get_subscription_info(chat_id)
    now = int(time.time())
    if not owner_id or exp <= now:
        return False, "Подписка чата не привязана к владельцу или истекла."

    if is_admin(owner_id):
        return await send_real_gift_raw(winner_user_id, prize_emoji)

    gift_cost = int(GIFT_PRICES.get(prize_emoji, 0))
    async with get_user_lock(owner_id):
        spent, new_bal = try_spend_user_balance(owner_id, gift_cost)
        if not spent:
            chat_title = html.escape(get_chat_title(chat_id))
            try:
                await bot.send_message(
                    owner_id,
                    f"⚠️ <b>Недостаточно звёзд для выдачи подарка</b>\n"
                    f"━━━━━━━━━━━━━━━\n"
                    f"💬 Чат: <b>{chat_title}</b> (<code>{chat_id}</code>)\n"
                    f"🎁 Выигран подарок: {prize_emoji} (требуется <b>{gift_cost} ⭐️</b>)\n"
                    f"💰 Ваш баланс: <b>{new_bal} ⭐️</b>\n"
                    f"Пополните баланс в профиле (/profile), чтобы бот мог выдавать подарки в этом чате.",
                    reply_markup=build_profile_keyboard(owner_id),
                    parse_mode="HTML",
                )
            except Exception:
                pass
            return (
                False,
                f"У владельца подписки чата недостаточно звёзд ({new_bal}/{gift_cost} ⭐️) для выдачи подарка.",
            )

        ok, status_msg = await send_real_gift_raw(winner_user_id, prize_emoji)
        if not ok:
            add_user_balance(owner_id, gift_cost)
            return False, f"{status_msg} Средства ({gift_cost} ⭐️) возвращены владельцу чата."

        return True, f"{status_msg} (списано {gift_cost} ⭐️ с баланса владельца чата)"


async def send_stars_invoice(
    target_chat_id: int, stars_amount: int, purpose: str = "topup"
) -> None:
    if purpose == "charity":
        title = f"Благотворительность — {stars_amount} ⭐️"
        description = (
            f"Поддержка бота и пополнение на {stars_amount} ⭐️ "
            f"(звёзды зачисляются на баланс бота и профиль администратора)."
        )
        label = f"🤝 Благотворительность: +{stars_amount} ⭐️"
    else:
        title = f"Пополнение баланса на {stars_amount} ⭐️"
        description = (
            f"Зачисляет {stars_amount} ⭐️ на ваш баланс в профиле бота "
            f"для оплаты подписок и подарков в купленных чатах."
        )
        label = f"+{stars_amount} ⭐️ на баланс"

    await bot.send_invoice(
        chat_id=target_chat_id,
        title=title,
        description=description,
        payload=f"{purpose}:{stars_amount}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label=label, amount=stars_amount)],
    )


def format_sub_status(chat_id: int) -> str:
    if FREE_CHAT_ID is not None and int(chat_id) == int(FREE_CHAT_ID):
        return "💎 Тариф: <b>Бесплатный (основной чат)</b>"
    owner_id, _, exp = get_subscription_info(chat_id)
    now = int(time.time())
    if exp > now:
        days_left = max(1, (exp - now + 86399) // 86400)
        owner_line = f"\n👑 Владелец подписки: <code>{owner_id}</code>" if owner_id else ""
        return (
            f"✅ Подписка активна (осталось ~<b>{days_left} дн.</b>, до <code>{exp}</code>)"
            f"{owner_line}"
        )
    return f"❌ Подписка не активна (exp=<code>{exp}</code>, now=<code>{now}</code>)"


def render_profile_text(user: types.User) -> str:
    balance = get_user_balance(user.id)
    subs = get_user_active_subscriptions(user.id)
    now = int(time.time())

    lines = [
        "👤 <b>Профиль игрока</b>",
        "━━━━━━━━━━━━━━━",
        f"🙋 Пользователь: {format_user_html(user)} (<code>{user.id}</code>)",
        f"⭐️ Баланс профиля: <b>{balance} ⭐️</b>",
        "━━━━━━━━━━━━━━━",
        "🎟 <b>Активные подписки на чаты:</b>",
    ]

    if not subs:
        lines.append("• У вас пока нет активных подписок на чаты.")
    else:
        for cid, title, plan_key, exp in subs:
            days_left = max(1, (exp - now + 86399) // 86400)
            plan_name = SUBSCRIPTION_PLANS.get(plan_key or "", {}).get("title", "Подписка")
            safe_title = html.escape(title)
            billing_line = (
                "  └ Без списания с баланса"
                if is_admin(user.id)
                else "  └ Подарки в этом чате списываются с вашего баланса"
            )
            lines.append(
                f"• <b>{safe_title}</b> (<code>{cid}</code>)\n"
                f"  └ {plan_name} — осталось ~<b>{days_left} дн.</b>\n"
                f"{billing_line}"
            )

    if FREE_CHAT_ID is not None:
        lines.append(
            f"\nℹ️ Основной чат (<code>{FREE_CHAT_ID}</code>) доступен всем бесплатно."
        )

    return "\n".join(lines)


def build_back_keyboard(callback_data: str = "open_start_menu") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Назад", callback_data=callback_data)]
        ]
    )


def build_profile_keyboard(user_id: int | None = None) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="💳 Пополнить баланс",
                    callback_data="topup_menu",
                ),
                InlineKeyboardButton(
                    text="🤝 Благотворительность",
                    callback_data="charity_menu",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🎟 Купить 7 дн. (50 ⭐️)",
                    callback_data="buyplan_7d",
                ),
                InlineKeyboardButton(
                    text="🌟 Купить 30 дн. (150 ⭐️)",
                    callback_data="buyplan_30d",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ Назад",
                    callback_data="open_start_menu",
                )
            ],
        ]
    )


async def build_private_start_keyboard() -> InlineKeyboardMarkup:
    bot_info = await bot.get_me()
    username = bot_info.username or ""
    rows: list[list[InlineKeyboardButton]] = []
    if username:
        rows.append(
            [
                InlineKeyboardButton(
                    text="➕ Добавить бота в группу",
                    url=f"https://t.me/{username}?startgroup=true",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="👤 Мой профиль и баланс",
                callback_data="open_profile",
            ),
            InlineKeyboardButton(
                text="🤝 Благотворительность",
                callback_data="charity_menu",
            ),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="💳 Пополнить баланс",
                callback_data="topup_menu",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="🎟 7 дн. — 50 ⭐️",
                callback_data="buyplan_7d",
            ),
            InlineKeyboardButton(
                text="🌟 30 дн. — 150 ⭐️",
                callback_data="buyplan_30d",
            ),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def render_start_text() -> str:
    return (
        "🎰 <b>Казино 777 — бот для групповых чатов</b>\n"
        "━━━━━━━━━━━━━━━\n"
        "<b>Как подключить к своей группе:</b>\n"
        "1. Пополни баланс профиля на любую сумму и нажми <b>«Добавить бота в группу»</b>.\n"
        "2. Выдай боту право отправлять сообщения (и при необходимости напиши <code>/id</code> в чате, чтобы узнать его ID).\n"
        "3. Купи подписку на чат — подписка и подарки в этом чате списываются <b>с баланса твоего профиля</b>.\n"
        "4. Участники кидают 🎰 в чате — при <b>777</b> открывается 1 ячейка (2 розы, 2 подарка, 11 мишек, 10 пустых).\n\n"
        "<b>Тарифы подписки для чатов:</b>\n"
        "• <b>7 дней</b> — <b>50 ⭐️</b>\n"
        "• <b>30 дней</b> — <b>150 ⭐️</b>\n"
        "━━━━━━━━━━━━━━━\n"
        "Команды: /profile, /sub, /substatus, /id"
    )


async def purchase_subscription_from_balance(
    user_id: int,
    group_id: int,
    plan_key: str,
) -> tuple[bool, str, int]:
    """
    Активирует подписку чата.
    Для обычных пользователей списывает звёзды с их баланса профиля.
    Для ADMIN_ID звёзды с баланса профиля не списываются.
    """
    plan = SUBSCRIPTION_PLANS.get(plan_key)
    if not plan:
        return False, "Тариф не найден.", get_user_balance(user_id)

    price = int(plan["stars"])
    days = int(plan["days"])
    admin_mode = is_admin(user_id)

    async with get_user_lock(user_id):
        if admin_mode:
            spent, new_bal = True, get_user_balance(user_id)
        else:
            spent, new_bal = try_spend_user_balance(user_id, price)

        if not spent:
            return (
                False,
                f"Недостаточно звёзд на балансе: нужно <b>{price} ⭐️</b>, у вас <b>{new_bal} ⭐️</b>.\n"
                f"Нажмите <b>«Пополнить баланс»</b>, чтобы пополнить профиль.",
                new_bal,
            )

        try:
            async with get_chat_lock(group_id):
                new_exp = add_chat_subscription(
                    chat_id=group_id,
                    days=days,
                    owner_user_id=user_id,
                    plan_key=plan_key,
                )
        except Exception as e:
            logging.error(f"Ошибка активации подписки для {group_id}: {e}")
            if not admin_mode:
                refunded_bal = add_user_balance(user_id, price)
                return False, "Ошибка при активации подписки. Средства возвращены на баланс.", refunded_bal
            return False, "Ошибка при активации подписки.", new_bal

    days_total = max(1, (new_exp - int(time.time()) + 86399) // 86400)
    chat_title = html.escape(get_chat_title(group_id))

    try:
        await bot.send_message(
            group_id,
            f"🎉 <b>Подписка активирована!</b>\n"
            f"━━━━━━━━━━━━━━━\n"
            f"🎟 Тариф: <b>{plan['title']}</b> (+<b>{days} дн.</b>)\n"
            f"🎰 Теперь кидайте 🎰 — при выпадении <b>777</b> откроется ячейка с призом!",
            parse_mode="HTML",
        )
    except Exception:
        pass

    try:
        charge_note = "списано <b>0 ⭐️</b>" if admin_mode else f"списано <b>{price} ⭐️</b>"
        await bot.send_message(
            ADMIN_ID,
            f"⭐️ <b>Активация подписки</b>\n"
            f"━━━━━━━━━━━━━━━\n"
            f"👤 Инициатор: <code>{user_id}</code>\n"
            f"💬 Чат: {chat_title} (<code>{group_id}</code>)\n"
            f"🎟 Тариф: <b>{plan['title']}</b> — {charge_note}",
            parse_mode="HTML",
        )
    except Exception:
        pass

    billing_text = "списано <b>0 ⭐️</b>" if admin_mode else f"списано <b>{price} ⭐️</b>"
    msg = (
        f"✅ <b>Подписка оформлена!</b>\n"
        f"━━━━━━━━━━━━━━━\n"
        f"💬 Чат: <b>{chat_title}</b> (<code>{group_id}</code>)\n"
        f"🎟 Тариф: <b>{plan['title']}</b> ({billing_text})\n"
        f"📅 Активна ещё ~<b>{days_total} дн.</b>\n"
        f"💰 Баланс профиля: <b>{new_bal} ⭐️</b>"
    )
    return True, msg, new_bal


# ================= ОПЛАТА TELEGRAM STARS (XTR) =================
@dp.pre_checkout_query()
async def on_pre_checkout(pre_checkout_query: PreCheckoutQuery):
    logging.info(
        f"PreCheckout | user_id={pre_checkout_query.from_user.id} | "
        f"payload={pre_checkout_query.invoice_payload} | amount={pre_checkout_query.total_amount}"
    )
    await pre_checkout_query.answer(ok=True)


@dp.message(lambda message: message.successful_payment is not None)
async def on_successful_payment(message: types.Message):
    sp = message.successful_payment
    logging.info(
        f"SuccessfulPayment | user_id={message.from_user.id if message.from_user else None} | "
        f"payload={sp.invoice_payload if sp else None} | amount={sp.total_amount if sp else None}"
    )
    if not sp or not message.from_user:
        return

    payload = sp.invoice_payload or ""
    parts = payload.split(":", maxsplit=1)
    purpose = parts[0] if len(parts) == 2 else "topup"
    try:
        stars = int(parts[1]) if len(parts) == 2 else int(sp.total_amount)
    except ValueError:
        stars = int(sp.total_amount)

    is_new = record_payment_once(
        telegram_charge_id=sp.telegram_payment_charge_id,
        user_id=message.from_user.id,
        stars=stars,
        purpose=purpose,
    )
    if not is_new:
        return

    if purpose == "charity":
        new_admin_bal = add_user_balance(ADMIN_ID, stars)
        logging.info(
            f"CharityCredited | admin_id={ADMIN_ID} | stars={stars} | new_bal={new_admin_bal}"
        )
        await message.answer(
            f"🤝 <b>Спасибо за благотворительность!</b>\n"
            f"Зачислено <b>{stars} ⭐️</b> на баланс бота.",
            reply_markup=build_back_keyboard("open_start_menu"),
            parse_mode="HTML",
        )
        if message.from_user.id != ADMIN_ID:
            try:
                await bot.send_message(
                    ADMIN_ID,
                    f"🤝 <b>Новое пополнение через Благотворительность</b>\n"
                    f"━━━━━━━━━━━━━━━\n"
                    f"🙋 Отправитель: {format_user_html(message.from_user)} (<code>{message.from_user.id}</code>)\n"
                    f"⭐️ Сумма: <b>+{stars} ⭐️</b>\n"
                    f"💰 Баланс профиля админа: <b>{new_admin_bal} ⭐️</b>",
                    parse_mode="HTML",
                )
            except Exception:
                pass
    else:
        new_bal = add_user_balance(message.from_user.id, stars)
        logging.info(
            f"TopupCredited | user_id={message.from_user.id} | stars={stars} | new_bal={new_bal}"
        )
        await message.answer(
            f"✅ <b>Баланс пополнен на {stars} ⭐️!</b>\n"
            f"💰 Текущий баланс профиля: <b>{new_bal} ⭐️</b>",
            reply_markup=build_profile_keyboard(message.from_user.id),
            parse_mode="HTML",
        )


# ================= ОСНОВНЫЕ ХЭНДЛЕРЫ =================
@dp.message(CommandStart())
async def cmd_start(message: types.Message, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id if message.from_user else None
    if user_id:
        ensure_user_profile(user_id)
    if message.chat.type in ("group", "supergroup", "channel"):
        register_known_chat(message.chat)

    kb = await build_private_start_keyboard()
    await message.answer(
        render_start_text(),
        reply_markup=kb,
        parse_mode="HTML",
    )


@dp.callback_query(F.data == "open_start_menu")
async def on_open_start_menu(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    kb = await build_private_start_keyboard()
    await callback.message.answer(
        render_start_text(),
        reply_markup=kb,
        parse_mode="HTML",
    )
    await callback.answer()


@dp.message(Command("profile"))
async def cmd_profile(message: types.Message, state: FSMContext):
    await state.clear()
    if not message.from_user:
        return
    if message.chat.type != "private":
        await message.reply("👤 Откройте профиль в личных сообщениях с ботом: /profile")
        return

    await message.answer(
        render_profile_text(message.from_user),
        reply_markup=build_profile_keyboard(message.from_user.id),
        parse_mode="HTML",
    )


@dp.callback_query(F.data == "open_profile")
async def on_open_profile(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.answer(
        render_profile_text(callback.from_user),
        reply_markup=build_profile_keyboard(callback.from_user.id),
        parse_mode="HTML",
    )
    await callback.answer()


@dp.callback_query(F.data == "topup_menu")
async def on_topup_menu(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    bal = get_user_balance(callback.from_user.id)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"⭐️ +{TOPUP_PRESETS[0]}",
                    callback_data=f"do_topup_{TOPUP_PRESETS[0]}",
                ),
                InlineKeyboardButton(
                    text=f"🌟 +{TOPUP_PRESETS[1]}",
                    callback_data=f"do_topup_{TOPUP_PRESETS[1]}",
                ),
                InlineKeyboardButton(
                    text=f"💎 +{TOPUP_PRESETS[2]}",
                    callback_data=f"do_topup_{TOPUP_PRESETS[2]}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="✍️ Ввести любую сумму",
                    callback_data="custom_topup",
                )
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ Назад",
                    callback_data="open_profile",
                )
            ],
        ]
    )
    await callback.message.answer(
        f"💳 <b>Пополнение баланса профиля</b>\n"
        f"━━━━━━━━━━━━━━━\n"
        f"💰 Текущий баланс: <b>{bal} ⭐️</b>\n"
        f"Выберите быструю сумму или нажмите <b>«✍️ Ввести любую сумму»</b> "
        f"(от <code>{MIN_TOPUP_STARS}</code> до <code>{MAX_TOPUP_STARS}</code> ⭐️):",
        reply_markup=kb,
        parse_mode="HTML",
    )
    await callback.answer()


@dp.callback_query(F.data == "custom_topup")
async def on_custom_topup_prompt(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(BuySubStates.waiting_topup_amount)
    await callback.message.answer(
        f"✍️ Введите число — сколько ⭐️ зачислить на ваш баланс "
        f"(от <code>{MIN_TOPUP_STARS}</code> до <code>{MAX_TOPUP_STARS}</code>).\n"
        f"Например: <code>75</code>",
        reply_markup=build_back_keyboard("topup_menu"),
        parse_mode="HTML",
    )
    await callback.answer()


@dp.message(BuySubStates.waiting_topup_amount)
async def on_custom_topup_amount(message: types.Message, state: FSMContext):
    raw = (message.text or "").strip().lstrip("+")
    try:
        amount = int(raw)
    except ValueError:
        await message.reply(
            f"❌ Введите целое число от <code>{MIN_TOPUP_STARS}</code> до <code>{MAX_TOPUP_STARS}</code>.",
            reply_markup=build_back_keyboard("topup_menu"),
            parse_mode="HTML",
        )
        return

    if amount < MIN_TOPUP_STARS or amount > MAX_TOPUP_STARS:
        await message.reply(
            f"❌ Сумма должна быть от <code>{MIN_TOPUP_STARS}</code> до <code>{MAX_TOPUP_STARS}</code> ⭐️.",
            reply_markup=build_back_keyboard("topup_menu"),
            parse_mode="HTML",
        )
        return

    await state.clear()
    await send_stars_invoice(message.chat.id, amount, purpose="topup")


@dp.callback_query(F.data.startswith("do_topup_"))
async def on_do_topup(callback: types.CallbackQuery):
    raw_amount = callback.data.removeprefix("do_topup_")
    try:
        amount = int(raw_amount)
    except ValueError:
        await callback.answer("Некорректная сумма.", show_alert=True)
        return

    if amount < MIN_TOPUP_STARS or amount > MAX_TOPUP_STARS:
        await callback.answer("Сумма вне допустимого диапазона.", show_alert=True)
        return

    await send_stars_invoice(callback.message.chat.id, amount, purpose="topup")
    await callback.answer()


# ---------- БЛАГОТВОРИТЕЛЬНОСТЬ (ПОПОЛНЕНИЕ БОТА / ПРОФИЛЯ АДМИНА) ----------
@dp.callback_query(F.data == "charity_menu")
async def on_charity_menu(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"🤝 +{CHARITY_PRESETS[0]} ⭐️",
                    callback_data=f"do_charity_{CHARITY_PRESETS[0]}",
                ),
                InlineKeyboardButton(
                    text=f"💖 +{CHARITY_PRESETS[1]} ⭐️",
                    callback_data=f"do_charity_{CHARITY_PRESETS[1]}",
                ),
                InlineKeyboardButton(
                    text=f"👑 +{CHARITY_PRESETS[2]} ⭐️",
                    callback_data=f"do_charity_{CHARITY_PRESETS[2]}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="✍️ Своя сумма благотворительности",
                    callback_data="custom_charity",
                )
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ Назад",
                    callback_data="open_start_menu",
                )
            ],
        ]
    )
    await callback.message.answer(
        f"🤝 <b>Благотворительность</b>\n"
        f"━━━━━━━━━━━━━━━\n"
        f"Пополнение бота звёздами — звёзды зачисляются на баланс бота и профиль администратора.\n\n"
        f"Выберите сумму (от <code>{MIN_TOPUP_STARS}</code> до <code>{MAX_TOPUP_STARS}</code> ⭐️):",
        reply_markup=kb,
        parse_mode="HTML",
    )
    await callback.answer()


@dp.callback_query(F.data == "custom_charity")
async def on_custom_charity_prompt(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(BuySubStates.waiting_charity_amount)
    await callback.message.answer(
        f"🤝 Введите сумму благотворительности в ⭐️ "
        f"(от <code>{MIN_TOPUP_STARS}</code> до <code>{MAX_TOPUP_STARS}</code>).\n"
        f"Например: <code>200</code>",
        reply_markup=build_back_keyboard("charity_menu"),
        parse_mode="HTML",
    )
    await callback.answer()


@dp.message(BuySubStates.waiting_charity_amount)
async def on_custom_charity_amount(message: types.Message, state: FSMContext):
    raw = (message.text or "").strip().lstrip("+")
    try:
        amount = int(raw)
    except ValueError:
        await message.reply(
            f"❌ Введите целое число от <code>{MIN_TOPUP_STARS}</code> до <code>{MAX_TOPUP_STARS}</code>.",
            reply_markup=build_back_keyboard("charity_menu"),
            parse_mode="HTML",
        )
        return

    if amount < MIN_TOPUP_STARS or amount > MAX_TOPUP_STARS:
        await message.reply(
            f"❌ Сумма должна быть от <code>{MIN_TOPUP_STARS}</code> до <code>{MAX_TOPUP_STARS}</code> ⭐️.",
            reply_markup=build_back_keyboard("charity_menu"),
            parse_mode="HTML",
        )
        return

    await state.clear()
    await send_stars_invoice(message.chat.id, amount, purpose="charity")


@dp.callback_query(F.data.startswith("do_charity_"))
async def on_do_charity(callback: types.CallbackQuery):
    raw_amount = callback.data.removeprefix("do_charity_")
    try:
        amount = int(raw_amount)
    except ValueError:
        await callback.answer("Некорректная сумма.", show_alert=True)
        return

    if amount < MIN_TOPUP_STARS or amount > MAX_TOPUP_STARS:
        await callback.answer("Сумма вне допустимого диапазона.", show_alert=True)
        return

    await send_stars_invoice(callback.message.chat.id, amount, purpose="charity")
    await callback.answer()


# ---------- ПОКУПКА ПОДПИСКИ ----------
@dp.callback_query(F.data.startswith("buyplan_"))
async def on_buy_plan_click(callback: types.CallbackQuery, state: FSMContext):
    plan_key = callback.data.split("_", maxsplit=1)[1]
    plan = SUBSCRIPTION_PLANS.get(plan_key)
    if not plan:
        await callback.answer("Тариф не найден.", show_alert=True)
        return

    user_id = callback.from_user.id
    admin_mode = is_admin(user_id)
    bal = get_user_balance(user_id)
    known = [
        (cid, title)
        for cid, title in get_known_chats()
        if FREE_CHAT_ID is None or cid != FREE_CHAT_ID
    ]

    buttons: list[list[InlineKeyboardButton]] = []
    for cid, title in known[:5]:
        safe_title = title[:24]
        buttons.append(
            [
                InlineKeyboardButton(
                    text=f"💬 {safe_title} ({cid})",
                    callback_data=f"paychat_{plan_key}_{cid}",
                )
            ]
        )
    buttons.append(
        [
            InlineKeyboardButton(
                text="✍️ Ввести ID чата вручную",
                callback_data=f"manualchat_{plan_key}",
            )
        ]
    )
    if not admin_mode and bal < plan["stars"]:
        buttons.append(
            [
                InlineKeyboardButton(
                    text="💳 Пополнить баланс",
                    callback_data="topup_menu",
                )
            ]
        )
    buttons.append(
        [
            InlineKeyboardButton(
                text="⬅️ Назад",
                callback_data="open_start_menu",
            )
        ]
    )

    await state.set_state(BuySubStates.waiting_chat_id)
    await state.update_data(plan_key=plan_key)

    pay_note = "" if admin_mode else "Оплата спишется с вашего баланса в профиле."

    await callback.message.answer(
        f"🎟 <b>{plan['title']} ({plan['stars']} ⭐️)</b>\n"
        f"━━━━━━━━━━━━━━━\n"
        f"💰 Ваш баланс: <b>{bal} ⭐️</b>\n"
        f"Выберите чат из списка или отправьте числовой <b>Chat ID</b> (например, <code>-1001234567890</code>).\n"
        f"{pay_note}",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        parse_mode="HTML",
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("manualchat_"))
async def on_manual_chat_prompt(callback: types.CallbackQuery, state: FSMContext):
    plan_key = callback.data.removeprefix("manualchat_")
    await state.set_state(BuySubStates.waiting_chat_id)
    await state.update_data(plan_key=plan_key)
    await callback.message.answer(
        "✍️ Отправьте числовой <b>Chat ID</b> группы/супергруппы (например, <code>-1001234567890</code>).\n"
        "Узнать его можно командой <code>/id</code> в самом чате.",
        reply_markup=build_back_keyboard(f"buyplan_{plan_key}"),
        parse_mode="HTML",
    )
    await callback.answer()


@dp.message(BuySubStates.waiting_chat_id)
async def on_manual_chat_id(message: types.Message, state: FSMContext):
    if not message.from_user:
        return
    data = await state.get_data()
    plan_key = data.get("plan_key", "7d")
    raw_id = (message.text or "").strip()
    try:
        group_id = int(raw_id)
    except ValueError:
        await message.reply(
            "❌ Некорректный ID чата. Введите число, например <code>-1001234567890</code>.",
            reply_markup=build_back_keyboard(f"buyplan_{plan_key}"),
            parse_mode="HTML",
        )
        return

    await state.clear()

    if not await is_chat_admin_or_owner(group_id, message.from_user.id):
        await message.reply(
            "❌ Вы не являетесь администратором/владельцем этого чата или бот не имеет доступа к чату.",
            reply_markup=build_back_keyboard(f"buyplan_{plan_key}"),
        )
        return

    _, msg, _ = await purchase_subscription_from_balance(
        message.from_user.id, group_id, plan_key
    )
    await message.answer(msg, reply_markup=build_back_keyboard("open_start_menu"), parse_mode="HTML")


@dp.callback_query(F.data.startswith("paychat_"))
async def on_pay_known_chat(callback: types.CallbackQuery, state: FSMContext):
    _, plan_key, cid_str = callback.data.split("_", maxsplit=2)
    try:
        group_id = int(cid_str)
    except ValueError:
        await callback.answer("Неверный ID чата.", show_alert=True)
        return

    await state.clear()
    if not await is_chat_admin_or_owner(group_id, callback.from_user.id):
        await callback.answer(
            "Вы не являетесь админом этого чата.", show_alert=True
        )
        return

    _, msg, _ = await purchase_subscription_from_balance(
        callback.from_user.id, group_id, plan_key
    )
    await callback.message.answer(msg, reply_markup=build_back_keyboard("open_start_menu"), parse_mode="HTML")
    await callback.answer()


# ---------- СЛУЖЕБНЫЕ КОМАНДЫ И ИГРА ----------
@dp.message(Command("id"))
async def cmd_id(message: types.Message):
    if message.chat.type in ("group", "supergroup", "channel"):
        register_known_chat(message.chat)
    await message.reply(
        f"💬 Chat ID: <code>{message.chat.id}</code>\n"
        f"👤 User ID: <code>{message.from_user.id if message.from_user else 0}</code>",
        parse_mode="HTML",
    )


@dp.message(Command("substatus"))
async def cmd_substatus(message: types.Message):
    if message.chat.type in ("group", "supergroup", "channel"):
        register_known_chat(message.chat)
    await message.reply(format_sub_status(message.chat.id), parse_mode="HTML")


@dp.message(Command("sub"))
async def cmd_sub(message: types.Message):
    if message.chat.type in ("group", "supergroup", "channel"):
        register_known_chat(message.chat)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🎟 7 дн. — 50 ⭐️",
                    callback_data=f"paychat_7d_{message.chat.id}",
                ),
                InlineKeyboardButton(
                    text="🌟 30 дн. — 150 ⭐️",
                    callback_data=f"paychat_30d_{message.chat.id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🤝 Благотворительность",
                    callback_data="charity_menu",
                )
            ],
        ]
    )
    await message.reply(
        f"{format_sub_status(message.chat.id)}\n\nВыберите тариф для этого чата:",
        reply_markup=kb,
        parse_mode="HTML",
    )


@dp.message(Command("gifts"))
async def cmd_gifts(message: types.Message):
    if not message.from_user or not is_admin(message.from_user.id):
        return
    try:
        gifts_list = await bot.get_available_gifts()
        lines = ["🎁 <b>Доступные подарки Telegram:</b>"]
        for g in gifts_list.gifts[:25]:
            sticker_emoji = g.sticker.emoji if g.sticker else "🎁"
            lines.append(f"• {sticker_emoji} — <code>{g.id}</code> ({g.star_count} ⭐️)")
        await message.answer("\n".join(lines), parse_mode="HTML")
    except Exception as e:
        await message.answer(f"Ошибка получения подарков: <code>{html.escape(str(e))}</code>", parse_mode="HTML")


@dp.message(F.dice)
async def on_dice(message: types.Message):
    if message.chat.type not in ("group", "supergroup"):
        return

    register_known_chat(message.chat)

    if not message.from_user or not message.dice:
        return
    if message.dice.emoji != "🎰":
        return

    if not is_chat_allowed(message.chat.id):
        await message.reply(
            "❌ В этом чате нет активной подписки. Оформите подписку через /sub или в личке у бота."
        )
        return

    if message.dice.value != 64:
        return

    user_id = message.from_user.id
    board = generate_board()
    opened: list[int] = []
    save_game(user_id, message.chat.id, board, opened, MAX_ATTEMPTS)

    await message.reply(
        f"🎰 <b>777!</b> {format_user_html(message.from_user)}, выберите 1 ячейку на поле (попыток: <b>{MAX_ATTEMPTS}</b>):",
        reply_markup=build_keyboard(user_id, board, opened, MAX_ATTEMPTS),
        parse_mode="HTML",
    )


@dp.callback_query(F.data.startswith("cell_"))
async def on_cell_click(callback: types.CallbackQuery):
    parts = callback.data.split("_")
    if len(parts) != 3:
        await callback.answer()
        return

    owner_id = int(parts[1])
    idx = int(parts[2])

    if callback.from_user.id != owner_id:
        await callback.answer("Это не ваше игровое поле!", show_alert=True)
        return

    async with get_user_lock(owner_id):
        game = get_game(owner_id)
        if not game or game["attempts"] <= 0:
            await callback.answer("Игра уже завершена.", show_alert=True)
            return

        board: list[str] = game["board"]
        opened: list[int] = game["opened"]
        attempts: int = game["attempts"]
        chat_id: int = game["chat_id"]

        if idx in opened or idx < 0 or idx >= len(board):
            await callback.answer("Эта ячейка уже открыта.")
            return

        opened.append(idx)
        attempts -= 1
        delete_game(owner_id)

        prize = board[idx]
        prize_name = PRIZE_TITLES.get(prize, prize)

        if prize in GIFT_IDS:
            _, gift_status = await send_gift_for_chat(owner_id, chat_id, prize)
            result_line = f"🎉 Вы открыли {prize} (<b>{prize_name}</b>)! {html.escape(gift_status)}"
        else:
            result_line = f"💨 Вы открыли {prize} (<b>{prize_name}</b>)."

        await callback.message.edit_text(
            f"🎰 Результат {format_user_html(callback.from_user)}:\n{result_line}",
            reply_markup=build_keyboard(owner_id, board, opened, 0),
            parse_mode="HTML",
        )
        await callback.answer(f"{prize} {prize_name}")


async def main():
    init_db()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
