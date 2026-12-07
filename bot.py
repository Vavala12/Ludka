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

# Тарифы подписки для других чатов (в Telegram Stars / XTR)
SUBSCRIPTION_PLANS = {
    "7d": {"days": 7, "stars": 50, "title": "Подписка на 7 дней"},
    "30d": {"days": 30, "stars": 150, "title": "Подписка на 30 дней"},
}

MAX_ATTEMPTS = 1  # Строго 1 попытка открыть ячейку после 777
GIFT_CAPTION = "✨ Лучшая лудка @Ludka_RX 🎰"

# Актуальные gift_id проверяй через команду /gifts в личке с ботом
GIFT_IDS = {
    "🧸": "5170233102089322756",
    "🌹": "5168103777563050263",
    "🎁": "5170250947678437525",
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
    if user_id == ADMIN_ID:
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
            CREATE TABLE IF NOT EXISTS chat_subscriptions (
                chat_id INTEGER PRIMARY KEY,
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
                chat_id INTEGER NOT NULL,
                plan_key TEXT NOT NULL,
                stars INTEGER NOT NULL,
                paid_at INTEGER NOT NULL
            )
        """)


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


def get_subscription_expires_at(chat_id: int) -> int:
    with sqlite3.connect("casino.db") as conn:
        row = conn.execute(
            "SELECT expires_at FROM chat_subscriptions WHERE chat_id = ?",
            (int(chat_id),),
        ).fetchone()
    return int(row[0]) if row else 0


def is_chat_allowed(chat_id: int) -> bool:
    if FREE_CHAT_ID is not None and int(chat_id) == int(FREE_CHAT_ID):
        return True
    exp = get_subscription_expires_at(chat_id)
    now = int(time.time())
    allowed = exp > now
    logging.info(
        f"SubCheck | chat_id={chat_id} | expires_at={exp} | now={now} | allowed={allowed}"
    )
    return allowed


def add_chat_subscription(chat_id: int, days: int) -> int:
    now = int(time.time())
    current_exp = get_subscription_expires_at(chat_id)
    base_time = current_exp if current_exp > now else now
    new_exp = base_time + days * 86400
    with sqlite3.connect("casino.db") as conn:
        conn.execute(
            "REPLACE INTO chat_subscriptions (chat_id, expires_at) VALUES (?, ?)",
            (int(chat_id), int(new_exp)),
        )
    logging.info(f"SubAdded | chat_id={chat_id} | days={days} | new_exp={new_exp}")
    return new_exp


def record_payment_once(
    telegram_charge_id: str, user_id: int, chat_id: int, plan_key: str, stars: int
) -> bool:
    with sqlite3.connect("casino.db") as conn:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO payments_log
            (telegram_charge_id, user_id, chat_id, plan_key, stars, paid_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (telegram_charge_id, user_id, int(chat_id), plan_key, stars, int(time.time())),
        )
        return cur.rowcount > 0


# ================= ИГРОВАЯ ЛОГИКА =================
def generate_board() -> list[str]:
    """Генерирует 25 ячеек (2 подарка, 2 роз, 11 мишек, 10 пустых)"""
    prizes = (
        ["🎁"] * 2
        + ["🌹"] * 2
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


async def send_real_gift(user_id: int, prize_emoji: str) -> tuple[bool, str]:
    """Отправляет реальный Telegram Gift строго по gift_id выбранного приза"""
    gift_id = GIFT_IDS.get(prize_emoji)
    if not gift_id:
        return False, "Ошибка конфигурации подарка."

    logging.info(f"GiftAttempt | user_id={user_id} | prize={prize_emoji} | gift_id={gift_id}")
    try:
        await bot.send_gift(
            user_id=user_id,
            gift_id=gift_id,
            text=GIFT_CAPTION,
        )
        logging.info(f"GiftSuccess | user_id={user_id} | prize={prize_emoji} | gift_id={gift_id}")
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


async def send_subscription_invoice(
    target_chat_id: int, target_group_id: int, plan_key: str
) -> None:
    plan = SUBSCRIPTION_PLANS[plan_key]
    await bot.send_invoice(
        chat_id=target_chat_id,
        title=f"{plan['title']} для чата",
        description=(
            f"Активирует работу бота 777 с призами в чате ID {target_group_id} "
            f"на {plan['days']} дн."
        ),
        payload=f"sub:{target_group_id}:{plan_key}",
        provider_token="",  # Для оплаты звёздами (XTR) токен провайдера пустой
        currency="XTR",
        prices=[LabeledPrice(label=plan["title"], amount=plan["stars"])],
    )


def format_sub_status(chat_id: int) -> str:
    if FREE_CHAT_ID is not None and int(chat_id) == int(FREE_CHAT_ID):
        return "💎 Тариф: <b>Бесплатный (основной чат)</b>"
    exp = get_subscription_expires_at(chat_id)
    now = int(time.time())
    if exp > now:
        days_left = max(1, (exp - now + 86399) // 86400)
        return f"✅ Подписка активна (осталось ~<b>{days_left} дн.</b>, до <code>{exp}</code>)"
    return f"❌ Подписка не активна (exp=<code>{exp}</code>, now=<code>{now}</code>)"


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
                text="⭐️ Купить 7 дней — 50 звёзд",
                callback_data="buyplan_7d",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="🌟 Купить 30 дней — 150 звёзд",
                callback_data="buyplan_30d",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ================= ХЭНДЛЕРЫ =================
@dp.message(CommandStart())
async def cmd_start(message: types.Message, state: FSMContext):
    await state.clear()
    if message.chat.type in ("group", "supergroup", "channel"):
        register_known_chat(message.chat)

    args = (message.text or "").split(maxsplit=1)
    if len(args) == 2 and args[1].startswith("sub_"):
        parts = args[1].split("_")
        if len(parts) == 3:
            try:
                group_id = int(parts[1])
                plan_key = parts[2]
            except ValueError:
                group_id = 0
                plan_key = ""

            if group_id != 0 and plan_key in SUBSCRIPTION_PLANS:
                await send_subscription_invoice(message.chat.id, group_id, plan_key)
                return

    kb = await build_private_start_keyboard()
    await message.answer(
        "🎰 <b>Казино 777 — бот для групповых чатов</b>\n"
        "━━━━━━━━━━━━━━━\n"
        "<b>Как подключить к своей группе:</b>\n"
        "1. Нажми кнопку <b>«Добавить бота в группу»</b> и выбери чат.\n"
        "2. Выдай боту право отправлять сообщения (и при необходимости напиши <code>/id</code> в чате, чтобы узнать его ID).\n"
        "3. Участники кидают 🎰 — при выпадении <b>777</b> открывается 1 ячейка с призом.\n\n"
        "<b>Тарифы подписки для чатов:</b>\n"
        "• <b>7 дней</b> — <b>50 ⭐️</b>\n"
        "• <b>30 дней</b> — <b>150 ⭐️</b>\n"
        "━━━━━━━━━━━━━━━\n"
        "Выбери действие ниже:",
        reply_markup=kb,
        parse_mode="HTML",
    )


@dp.callback_query(F.data.startswith("buyplan_"))
async def on_buy_plan_click(callback: types.CallbackQuery, state: FSMContext):
    plan_key = callback.data.split("_", maxsplit=1)[1]
    plan = SUBSCRIPTION_PLANS.get(plan_key)
    if not plan:
        await callback.answer("Тариф не найден.", show_alert=True)
        return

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

    await state.set_state(BuySubStates.waiting_chat_id)
    await state.update_data(plan_key=plan_key)

    await callback.message.answer(
        f"💳 <b>{plan['title']} ({plan['stars']} ⭐️)</b>\n"
        f"━━━━━━━━━━━━━━━\n"
        f"Выбери чат из списка ниже или отправь в ответ его <b>Chat ID</b> (например, <code>-1001234567890</code>).\n"
        f"<i>Совет: также можно написать <code>/sub</code> прямо внутри нужного чата (доступно админу или владельцу).</i>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        parse_mode="HTML",
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("paychat_"))
async def on_pay_known_chat(callback: types.CallbackQuery, state: FSMContext):
    _, plan_key, cid_str = callback.data.split("_", maxsplit=2)
    try:
        group_id = int(cid_str)
    except ValueError:
        await callback.answer("Неверный ID чата.", show_alert=True)
        return

    if plan_key not in SUBSCRIPTION_PLANS:
        await callback.answer("Неверный тариф.", show_alert=True)
        return

    await state.clear()
    await send_subscription_invoice(callback.message.chat.id, group_id, plan_key)
    await callback.answer()


@dp.callback_query(F.data.startswith("manualchat_"))
async def on_manual_chat_prompt(callback: types.CallbackQuery, state: FSMContext):
    plan_key = callback.data.split("_", maxsplit=1)[1]
    if plan_key not in SUBSCRIPTION_PLANS:
        await callback.answer("Неверный тариф.", show_alert=True)
        return

    await state.set_state(BuySubStates.waiting_chat_id)
    await state.update_data(plan_key=plan_key)
    await callback.message.answer(
        "✍️ Отправь числовой <b>Chat ID</b> группы (начинается с <code>-100...</code>).",
        parse_mode="HTML",
    )
    await callback.answer()


@dp.message(BuySubStates.waiting_chat_id)
async def on_manual_chat_id_input(message: types.Message, state: FSMContext):
    data = await state.get_data()
    plan_key = data.get("plan_key", "")
    if plan_key not in SUBSCRIPTION_PLANS:
        await state.clear()
        return

    raw = (message.text or "").strip()
    try:
        group_id = int(raw)
    except ValueError:
        await message.reply(
            "❌ Введи корректный числовой ID чата (например, <code>-1001234567890</code>) или нажми /start для отмены.",
            parse_mode="HTML",
        )
        return

    if group_id == 0:
        await message.reply("❌ ID чата не может быть равен 0.")
        return

    await state.clear()
    await send_subscription_invoice(message.chat.id, group_id, plan_key)


@dp.message(Command("sub", "subscribe"))
async def cmd_sub(message: types.Message):
    if message.chat.type in ("group", "supergroup", "channel"):
        register_known_chat(message.chat)

    chat_id = message.chat.id
    status = format_sub_status(chat_id)

    if message.chat.type == "private":
        kb = await build_private_start_keyboard()
        await message.answer(
            "🎟 <b>Подписка для чатов</b>\n"
            "━━━━━━━━━━━━━━━\n"
            "• <b>7 дней</b> — <b>50 ⭐️</b>\n"
            "• <b>30 дней</b> — <b>150 ⭐️</b>\n"
            "Нажми кнопку тарифа ниже и укажи ID чата:",
            reply_markup=kb,
            parse_mode="HTML",
        )
        return

    if not message.from_user or not await is_chat_admin_or_owner(chat_id, message.from_user.id):
        await message.reply(
            "⛔ <b>Доступ ограничен</b>\n"
            "━━━━━━━━━━━━━━━\n"
            "Открывать меню тарифов подписки может только <b>администратор</b> или <b>владелец</b> чата/канала.",
            parse_mode="HTML",
        )
        return

    bot_info = await bot.get_me()
    username = bot_info.username or ""
    url_7d = f"https://t.me/{username}?start=sub_{chat_id}_7d"
    url_30d = f"https://t.me/{username}?start=sub_{chat_id}_30d"

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⭐️ 7 дней — 50 звёзд", url=url_7d)],
            [InlineKeyboardButton(text="🌟 30 дней — 150 звёзд", url=url_30d)],
        ]
    )

    await message.reply(
        f"🎟 <b>Подписка чата</b>\n"
        f"━━━━━━━━━━━━━━━\n"
        f"💬 Chat ID: <code>{chat_id}</code>\n"
        f"{status}\n"
        f"━━━━━━━━━━━━━━━\n"
        f"Выбери тариф — откроется счёт на оплату звёздами в личке с ботом:",
        reply_markup=kb,
        parse_mode="HTML",
    )


@dp.message(Command("substatus"))
async def cmd_substatus(message: types.Message):
    parts = (message.text or "").split(maxsplit=1)
    target_chat_id = message.chat.id
    if len(parts) == 2:
        try:
            target_chat_id = int(parts[1].strip())
        except ValueError:
            await message.reply(
                "❌ Укажи числовой Chat ID, например: <code>/substatus -1001234567890</code>",
                parse_mode="HTML",
            )
            return

    status = format_sub_status(target_chat_id)
    allowed = is_chat_allowed(target_chat_id)
    await message.reply(
        f"🔎 <b>Диагностика подписки</b>\n"
        f"━━━━━━━━━━━━━━━\n"
        f"💬 Chat ID: <code>{target_chat_id}</code>\n"
        f"🔓 Доступ разрешён: <b>{'Да' if allowed else 'Нет'}</b>\n"
        f"{status}",
        parse_mode="HTML",
    )


@dp.pre_checkout_query()
async def on_pre_checkout(pre_checkout_query: PreCheckoutQuery):
    payload = pre_checkout_query.invoice_payload or ""
    parts = payload.split(":")
    if len(parts) == 3 and parts[0] == "sub":
        try:
            group_id = int(parts[1])
            plan_key = parts[2]
        except ValueError:
            await pre_checkout_query.answer(ok=False, error_message="Некорректный счёт.")
            return

        plan = SUBSCRIPTION_PLANS.get(plan_key)
        if (
            group_id != 0
            and plan
            and pre_checkout_query.currency == "XTR"
            and pre_checkout_query.total_amount == plan["stars"]
        ):
            await pre_checkout_query.answer(ok=True)
            return

    await pre_checkout_query.answer(
        ok=False, error_message="Этот тариф больше недоступен."
    )


@dp.message(F.successful_payment)
async def on_successful_payment(message: types.Message):
    payment = message.successful_payment
    if not payment or not message.from_user:
        return

    parts = (payment.invoice_payload or "").split(":")
    if len(parts) != 3 or parts[0] != "sub":
        return

    try:
        group_id = int(parts[1])
        plan_key = parts[2]
    except ValueError:
        return

    plan = SUBSCRIPTION_PLANS.get(plan_key)
    if not plan:
        return

    is_new = record_payment_once(
        telegram_charge_id=payment.telegram_payment_charge_id,
        user_id=message.from_user.id,
        chat_id=group_id,
        plan_key=plan_key,
        stars=payment.total_amount,
    )
    if not is_new:
        return

    async with get_chat_lock(group_id):
        new_exp = add_chat_subscription(group_id, plan["days"])

    days_total = max(1, (new_exp - int(time.time()) + 86399) // 86400)
    await message.answer(
        f"✅ <b>Оплата прошла успешно!</b>\n"
        f"━━━━━━━━━━━━━━━\n"
        f"💬 Чат: <code>{group_id}</code>\n"
        f"🎟 Тариф: <b>{plan['title']}</b> ({plan['stars']} ⭐️)\n"
        f"📅 Подписка активна ещё ~<b>{days_total} дн.</b> (до <code>{new_exp}</code>)",
        parse_mode="HTML",
    )

    try:
        await bot.send_message(
            group_id,
            f"🎉 <b>Подписка активирована!</b>\n"
            f"━━━━━━━━━━━━━━━\n"
            f"🎟 Добавлено: <b>{plan['days']} дн.</b>\n"
            f"🎰 Теперь кидайте 🎰 — при выпадении <b>777</b> откроется ячейка с призом!",
            parse_mode="HTML",
        )
    except Exception:
        pass

    try:
        payer = format_user_html(message.from_user)
        await bot.send_message(
            ADMIN_ID,
            f"⭐️ <b>Новая оплата подписки</b>\n"
            f"━━━━━━━━━━━━━━━\n"
            f"👤 Покупатель: {payer} (<code>{message.from_user.id}</code>)\n"
            f"💬 Чат: <code>{group_id}</code>\n"
            f"🎟 Тариф: <b>{plan['title']}</b> — <b>{payment.total_amount} ⭐️</b>",
            parse_mode="HTML",
        )
    except Exception:
        pass


@dp.message(Command("id"))
async def cmd_id(message: types.Message):
    """Показывает ID текущего чата, пользователя и статус подписки"""
    if message.chat.type in ("group", "supergroup", "channel"):
        register_known_chat(message.chat)

    user_id = message.from_user.id if message.from_user else None
    status = format_sub_status(message.chat.id)
    await message.reply(
        f"🪪 <b>Информация о чате</b>\n"
        f"━━━━━━━━━━━━━━━\n"
        f"💬 <b>Chat ID:</b> <code>{message.chat.id}</code>\n"
        f"👤 <b>User ID:</b> <code>{user_id}</code>\n"
        f"{status}",
        parse_mode="HTML",
    )


@dp.message(Command("gifts"))
async def cmd_gifts(message: types.Message):
    """Служебная команда только для админа: показывает актуальные gift_id"""
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return

    available = await bot.get_available_gifts()
    lines = [
        "🎁 <b>Доступные подарки Telegram</b>",
        "━━━━━━━━━━━━━━━",
    ]
    for gift in available.gifts:
        emoji = gift.sticker.emoji if gift.sticker else "❓"
        lines.append(f"{emoji} <code>{gift.id}</code> — <b>{gift.star_count} ⭐️</b>")

    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(F.dice & (F.dice.emoji == "🎰"))
async def on_user_casino_dice(message: types.Message):
    if message.chat.type in ("group", "supergroup", "channel"):
        register_known_chat(message.chat)

    user = message.from_user
    logging.info(
        f"Dice | chat_id={message.chat.id} | user_id={user.id if user else None} | "
        f"emoji={message.dice.emoji} | value={message.dice.value} | forward={message.forward_origin is not None}"
    )

    if not is_chat_allowed(message.chat.id):
        await message.reply(
            "🔒 <b>У этого чата нет активной подписки</b>\n"
            "━━━━━━━━━━━━━━━\n"
            "• <b>7 дней</b> — <b>50 ⭐️</b>\n"
            "• <b>30 дней</b> — <b>150 ⭐️</b>\n"
            "Напиши <code>/sub</code> (для админа/владельца) или перейди в личку к боту через <code>/start</code>.",
            parse_mode="HTML",
        )
        return

    if message.forward_origin is not None:
        return

    if not user or user.is_bot:
        return

    user_id = user.id

    async with get_user_lock(user_id):
        if get_game(user_id):
            await message.reply(
                "⏳ <b>Бонус уже активен</b>\n"
                "Сначала выбери 1 ячейку на открытом поле выше 👆",
                parse_mode="HTML",
            )
            return

        value = message.dice.value

        # В Telegram casino dice значение 64 соответствует 777
        if value == 64:
            board = generate_board()
            save_game(user_id, message.chat.id, board, [], MAX_ATTEMPTS)

            mention = format_user_html(user)
            safe_caption = html.escape(GIFT_CAPTION)
            await message.reply(
                f"🎰🔥 <b>ДЖЕКПОТ 777!</b> 🔥🎰\n"
                f"━━━━━━━━━━━━━━━\n"
                f"🏆 Победитель: {mention}\n"
                f"🎯 Попыток: <b>{MAX_ATTEMPTS}</b> (можно открыть только 1 ячейку)\n"
                f"💌 Подпись подарка: <i>{safe_caption}</i>\n"
                f"━━━━━━━━━━━━━━━\n"
                f"👇 Выбери 1 ячейку на поле:",
                reply_markup=build_keyboard(user_id, board, [], MAX_ATTEMPTS),
                parse_mode="HTML",
            )


@dp.callback_query(F.data.startswith("cell_"))
async def on_cell_click(callback: types.CallbackQuery):
    parts = callback.data.split("_")
    if len(parts) != 3:
        return

    try:
        owner_id = int(parts[1])
        idx = int(parts[2])
    except ValueError:
        return

    clicker_id = callback.from_user.id

    if clicker_id != owner_id:
        await callback.answer(
            "Это поле другого игрока! Выбей 777 на 🎰 сам.",
            show_alert=True,
        )
        return

    async with get_user_lock(owner_id):
        game = get_game(owner_id)
        if not game or game["attempts"] <= 0:
            await callback.answer("Попытка уже использована — игра завершена!", show_alert=True)
            return

        if idx < 0 or idx >= 25 or idx in game["opened"]:
            await callback.answer("Эта ячейка уже открыта!")
            return

        # Используем единственную попытку и сразу закрываем игру
        game["opened"].append(idx)
        game["attempts"] = 0
        prize = game["board"][idx]
        delete_game(owner_id)

        prize_label = PRIZE_TITLES.get(prize, "Приз")
        delivery_block = ""
        if prize in GIFT_IDS:
            ok, status_msg = await send_real_gift(owner_id, prize)
            icon = "✅" if ok else "⚠️"
            delivery_block = f"\n{icon} <b>Статус:</b> {html.escape(status_msg)}"

        mention = format_user_html(callback.from_user)
        row_num = idx // 5 + 1
        col_num = idx % 5 + 1

        if prize != "💨":
            result_line = f"🎁 <b>Выигрыш:</b> {prize} — <b>{prize_label}</b>"
        else:
            result_line = f"💨 <b>Результат:</b> {prize_label} — повезёт в следующий раз!"

        text = (
            f"✨ <b>Итог бонусной игры</b> ✨\n"
            f"━━━━━━━━━━━━━━━\n"
            f"👤 Игрок: {mention}\n"
            f"📍 Ячейка: <b>ряд {row_num}, столбец {col_num}</b>\n"
            f"{result_line}{delivery_block}\n"
            f"━━━━━━━━━━━━━━━\n"
            f"🏁 Попытка потрачена, раунд завершён. Кидай 🎰 для нового спина!"
        )

        try:
            await callback.message.edit_text(
                text,
                reply_markup=build_keyboard(owner_id, game["board"], game["opened"], 0),
                parse_mode="HTML",
            )
        except TelegramBadRequest as e:
            logging.warning(f"Не удалось обновить сообщение с ячейками: {e}")

        await callback.answer()


async def main():
    init_db()
    logging.info("Бот запущен и ожидает броски 🎰...")
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())