```python
import csv
import io
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import telebot
from telebot import types

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TOKEN = os.environ.get("BOT_TOKEN", "")
DB_PATH = os.path.join(BASE_DIR, "tetyanka_expenses.db")
KYIV_TZ = ZoneInfo("Europe/Kyiv")

CATEGORIES = ["маркет", "побут", "аптека", "транспорт", "інше"]
CAT_DISPLAY = {
    "маркет": "Маркет",
    "побут": "Побут",
    "аптека": "Аптека",
    "транспорт": "Транспорт",
    "інше": "Інше",
}
CAT_EMOJI = {
    "маркет": "🛒",
    "побут": "🧼",
    "аптека": "💊",
    "транспорт": "🚌",
    "інше": "📦",
}
CAT_ALIASES = {
    "продукти": "маркет",
    "їжа": "маркет",
    "дорога": "транспорт",
    "аптеки": "аптека",
    "побутові": "побут",
}

DEFAULT_WEEKLY_LIMITS = {
    "маркет": 1700.0,
    "побут": 100.0,
    "аптека": 100.0,
    "транспорт": 200.0,
    "інше": 0.0,
}

DEFAULT_MANDATORY_BILLS = [
    ("Оренда", "🏠", 5000.0),
    ("Комунальні", "💡", 1921.0),
    ("Опалення", "🔥", 2500.0),
    ("Інтернет і телефон", "🌐", 790.0),
    ("Манікюр", "💅", 800.0),
    ("Кредитки", "💳", 400.0),
]

MANDATORY_ALIASES = {
    "оренда": "Оренда",
    "квартира": "Оренда",
    "комунальні": "Комунальні",
    "комуналка": "Комунальні",
    "опалення": "Опалення",
    "інтернет": "Інтернет і телефон",
    "телефон": "Інтернет і телефон",
    "манікюр": "Манікюр",
    "кредитки": "Кредитки",
    "кредит": "Кредитки",
}

MCC_MAP = {
    "транспорт": {4111, 4112, 4121, 4131, 4784, 5541, 5542, 7523},
    "маркет": {5311, 5331, 5399, 5411, 5422, 5441, 5451, 5462, 5499, 5811, 5812, 5814},
    "побут": {5977, 5712, 5722, 5200, 5251},
    "аптека": {5912, 8011, 8021, 8043, 8062, 8071, 8099},
}

BTN_EXPENSES = "💸 Витрати"
BTN_MANDATORY = "📌 Обов'язкові!"
BTN_SETTINGS = "⚙️ Налаштування"

bot = telebot.TeleBot(TOKEN, threaded=False)
user_states = {}


def now_kyiv() -> datetime:
    return datetime.now(KYIV_TZ).replace(tzinfo=None)


def current_week_bounds(dt: datetime | None = None):
    d = (dt or now_kyiv()).date()
    week_start = d - timedelta(days=d.weekday())
    week_end = week_start + timedelta(days=6)
    return week_start, week_end


def get_conn():
    return sqlite3.connect(DB_PATH)


def init_db():
    with get_conn() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_budget (
                user_id INTEGER PRIMARY KEY,
                total_budget REAL DEFAULT 0,
                total_spent REAL DEFAULT 0,
                cycle_start TEXT,
                bank_balance REAL DEFAULT 0,
                piggy_bank REAL DEFAULT 0,
                extra_budget REAL DEFAULT 0,
                last_monday_prompt TEXT DEFAULT ''
            )
        """)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(user_budget)").fetchall()]
        if "last_monday_prompt" not in cols:
            conn.execute("ALTER TABLE user_budget ADD COLUMN last_monday_prompt TEXT DEFAULT ''")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS categories (
                user_id INTEGER,
                name TEXT,
                budget REAL DEFAULT 0,
                spent REAL DEFAULT 0,
                PRIMARY KEY (user_id, name)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS mandatory_bills (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                name TEXT,
                emoji TEXT DEFAULT '📌',
                planned_amount REAL DEFAULT 0,
                paid_amount REAL DEFAULT 0,
                is_paid INTEGER DEFAULT 0,
                paid_at TEXT DEFAULT ''
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                category TEXT,
                amount REAL,
                note TEXT DEFAULT '',
                created_at TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS mono_seen (
                mono_id TEXT PRIMARY KEY
            )
        """)


def ensure_user(user_id: int):
    with get_conn() as conn:
        row = conn.execute(
            "SELECT user_id FROM user_budget WHERE user_id = ?", (user_id,)
        ).fetchone()
        if not row:
            week_start, _ = current_week_bounds()
            conn.execute(
                """INSERT INTO user_budget
                   (user_id, total_budget, total_spent, cycle_start, bank_balance, piggy_bank, extra_budget, last_monday_prompt)
                   VALUES (?, 0, 0, ?, 0, 0, 0, '')""",
                (user_id, week_start.isoformat()),
            )
        for cat in CATEGORIES:
            default_limit = DEFAULT_WEEKLY_LIMITS.get(cat, 0.0)
            conn.execute(
                "INSERT OR IGNORE INTO categories (user_id, name, budget, spent) VALUES (?, ?, ?, 0)",
                (user_id, cat, default_limit),
            )
        has_bills = conn.execute(
            "SELECT 1 FROM mandatory_bills WHERE user_id = ? LIMIT 1", (user_id,)
        ).fetchone()
        if not has_bills:
            for name, emoji, amount in DEFAULT_MANDATORY_BILLS:
                conn.execute(
                    """INSERT INTO mandatory_bills
                       (user_id, name, emoji, planned_amount, paid_amount, is_paid, paid_at)
                       VALUES (?, ?, ?, ?, 0, 0, '')""",
                    (user_id, name, emoji, amount),
                )
        sync_total_budget(conn, user_id)


def sync_total_budget(conn, user_id: int) -> float:
    cats_sum = conn.execute(
        "SELECT COALESCE(SUM(budget), 0) FROM categories WHERE user_id = ?",
        (user_id,),
    ).fetchone()[0]
    extra = conn.execute(
        "SELECT COALESCE(extra_budget, 0) FROM user_budget WHERE user_id = ?",
        (user_id,),
    ).fetchone()[0]
    total = cats_sum + extra
    conn.execute(
        "UPDATE user_budget SET total_budget = ? WHERE user_id = ?",
        (total, user_id),
    )
    return total


def sync_total_spent(conn, user_id: int) -> float:
    total = conn.execute(
        "SELECT COALESCE(SUM(spent), 0) FROM categories WHERE user_id = ?",
        (user_id,),
    ).fetchone()[0]
    conn.execute(
        "UPDATE user_budget SET total_spent = ? WHERE user_id = ?",
        (total, user_id),
    )
    return total


def detect_category_by_mcc(mcc: int, desc: str) -> str:
    d = desc.lower()
    if "аптека" in d or "apteka" in d:
        return "аптека"
    if any(w in d for w in ("атб", "сільпо", "silpo", "рукавичка", "близенько", "фора", "ашан", "metro", "novus")):
        return "маркет"
    if any(w in d for w in ("eva", "watsons", "prostor", "аврора")):
        return "побут"
    if any(w in d for w in ("uklon", "bolt", "uber", "укрзалізниця", "uz.gov", "leocard", "леокарт", "львівавтодор")):
        return "транспорт"
    for cat, codes in MCC_MAP.items():
        if mcc in codes:
            return cat
    return "інше"


def is_internal_mono_op(desc: str, amount_kop: int = 0) -> bool:
    d = desc.lower().strip()
    always_ignore = (
        "банку", "банки", "банці", "банкою",
        "дірява кишеня", "округлен", "свою картку", "власну картку",
        "чорну картку", "чорної картки", "білу картку", "білої картки",
        "на картку", "з картки", "між своїми",
        "єпідтрим", "валютну картку", "валютної картки",
        "поповнення картки", "поповнення готівкою",
        "cash-in", "банкомат",
    )
    if any(k in d for k in always_ignore):
        return True
    if amount_kop > 0:
        topup_terminals = ("термінал", "ibox", "easypay", "city24")
        if any(k in d for k in topup_terminals):
            return True
        if re.fullmatch(r"\d+(?:[.,]\d+)?%", d) or re.fullmatch(r"до\s+\d+\s*[₴]?", d):
            return True
    return False


def mono_fix_keyboard(tx_id: int, current_cat: str):
    ikb = types.InlineKeyboardMarkup(row_width=3)
    ikb.add(
        *[
            types.InlineKeyboardButton(f"{CAT_EMOJI[c]} {CAT_DISPLAY[c]}", callback_data=f"mfix:{tx_id}:{c}")
            for c in CATEGORIES if c != current_cat
        ]
    )
    ikb.add(types.InlineKeyboardButton("❌ Скасувати (не витрата)", callback_data=f"mdel:{tx_id}"))
    return ikb


def process_monobank_event(payload: dict):
    if payload.get("type") != "StatementItem":
        return
    item = payload.get("data", {}).get("statementItem", {})
    mono_id = item.get("id")
    amount_kop = item.get("amount", 0)
    if not mono_id or amount_kop == 0:
        return

    with get_conn() as conn:
        if conn.execute("SELECT 1 FROM mono_seen WHERE mono_id = ?", (mono_id,)).fetchone():
            return
        row = conn.execute("SELECT user_id FROM user_budget LIMIT 1").fetchone()
        if not row:
            return
        uid = row[0]
        conn.execute("INSERT INTO mono_seen (mono_id) VALUES (?)", (mono_id,))

        desc = (item.get("description") or "Monobank").strip()
        if is_internal_mono_op(desc, amount_kop):
            return

        uah = round(abs(amount_kop) / 100.0, 2)
        mcc = int(item.get("mcc") or 0)

        if amount_kop > 0:
            conn.execute(
                "UPDATE user_budget SET bank_balance = bank_balance + ? WHERE user_id = ?",
                (uah, uid),
            )
            bank_balance = conn.execute(
                "SELECT bank_balance FROM user_budget WHERE user_id = ?", (uid,)
            ).fetchone()[0]
            ikb = types.InlineKeyboardMarkup()
            ikb.add(types.InlineKeyboardButton("❌ Не додавати в банк", callback_data=f"mbdel:{uah}"))
            bot.send_message(
                uid,
                f"💳 Monobank: +{uah:.2f} грн ({desc})\n"
                f"🏦 Зараховано в банк. Баланс банку: {bank_balance:.2f} грн",
                reply_markup=ikb,
            )
            return

        cat = detect_category_by_mcc(mcc, desc)
        conn.execute(
            "UPDATE categories SET spent = spent + ? WHERE user_id = ? AND name = ?",
            (uah, uid, cat),
        )
        conn.execute(
            "UPDATE user_budget SET bank_balance = bank_balance - ? WHERE user_id = ?",
            (uah, uid),
        )
        sync_total_spent(conn, uid)
        cur = conn.execute(
            "INSERT INTO transactions (user_id, category, amount, note, created_at) VALUES (?, ?, ?, ?, ?)",
            (uid, cat, uah, desc, now_kyiv().isoformat()),
        )
        tx_id = cur.lastrowid

        cat_budget, cat_spent = conn.execute(
            "SELECT budget, spent FROM categories WHERE user_id = ? AND name = ?",
            (uid, cat),
        ).fetchone()
        total_budget, total_spent, bank_balance = conn.execute(
            "SELECT total_budget, total_spent, bank_balance FROM user_budget WHERE user_id = ?",
            (uid,),
        ).fetchone()

    cat_left = cat_budget - cat_spent
    total_left = total_budget - total_spent
    emoji = CAT_EMOJI.get(cat, "📦")
    msg = (
        f"💳 Monobank: -{uah:.2f} грн ({desc})\n"
        f"{emoji} Категорія: {CAT_DISPLAY[cat]} (залишок: {cat_left:.2f} грн)\n"
        f"💰 Тижневий бюджет: {total_left:.2f} грн | 🏦 Банк: {bank_balance:.2f} грн"
    )
    if cat_left < 0 or total_left < 0:
        msg += "\n⚠️ Увага: ліміт перевищено!"

    bot.send_message(uid, msg, reply_markup=mono_fix_keyboard(tx_id, cat))


def main_keyboard():
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.row(BTN_EXPENSES)
    kb.row(BTN_MANDATORY, BTN_SETTINGS)
    return kb


def faq_text() -> str:
    return (
        "❓ *Інструкція до бота*\n\n"
        "*💸 Витрати (тижневий бюджет):*\n"
        "• `250 маркет атб` або `маркет 250` — записати витрату\n"
        "• Кнопка `💸 Витрати` → обери категорію (`Маркет`, `Побут`, `Аптека`, `Транспорт`, `Інше`)\n\n"
        "*📌 Обов'язкові платежі (не входять у тижневий бюджет):*\n"
        "• Кнопка `📌 Обов'язкові!` → тап по платежу позначає його оплаченим і списує з банку\n"
        "• `1850 комунальні` — оплатити обов'язковий платіж фактичною сумою\n\n"
        "*💵 Надходження та скарбничка:*\n"
        "• `+200 маркет` — додати до тижневого ліміту категорії\n"
        "• `+5000 банк` — поповнити баланс банку\n"
        "• `+100 скарбничка` — відкласти з тижневого бюджету у скарбничку\n"
        "• `100 скарбничка-маркет` — зняти зі скарбнички в категорію\n"
        "• `100 маркет-скарбничка` — перекласти з категорії у скарбничку\n\n"
        "*🔀 Перерозподіл між категоріями:*\n"
        "• `100 транспорт-маркет` — перенести *ліміт* з транспорту в маркет\n"
        "• `50 маркет+побут` — перенести *вже витрачену суму* з маркету в побут\n\n"
        "*📅 Щотижневий цикл:*\n"
        "• Тиждень триває з понеділка по неділю\n"
        "• Щопонеділка о 08:00 бот питає, чи починати новий цикл (залишок можна відкласти в скарбничку)"
    )


def parse_amount(text: str):
    try:
        val = float(text.strip().replace(",", "."))
        return val if val > 0 else None
    except ValueError:
        return None


def progress_bar(spent: float, budget: float, width: int = 8) -> str:
    if budget <= 0:
        return "░" * width
    pct = max(0, min(100, int((spent / budget) * 100)))
    filled = min(width, round((spent / budget) * width))
    return f"{'█' * filled}{'░' * (width - filled)} {pct}%"


def apply_expense(user_id: int, category: str, amount: float, note: str = ""):
    with get_conn() as conn:
        conn.execute(
            "UPDATE categories SET spent = spent + ? WHERE user_id = ? AND name = ?",
            (amount, user_id, category),
        )
        conn.execute(
            "UPDATE user_budget SET bank_balance = bank_balance - ? WHERE user_id = ?",
            (amount, user_id),
        )
        sync_total_spent(conn, user_id)
        conn.execute(
            "INSERT INTO transactions (user_id, category, amount, note, created_at) VALUES (?, ?, ?, ?, ?)",
            (user_id, category, amount, note, now_kyiv().isoformat()),
        )
        cat_budget, cat_spent = conn.execute(
            "SELECT budget, spent FROM categories WHERE user_id = ? AND name = ?",
            (user_id, category),
        ).fetchone()
        total_budget, total_spent, bank_balance = conn.execute(
            "SELECT total_budget, total_spent, bank_balance FROM user_budget WHERE user_id = ?",
            (user_id,),
        ).fetchone()

    cat_left = cat_budget - cat_spent
    total_left = total_budget - total_spent
    emoji = CAT_EMOJI.get(category, "📦")
    disp = CAT_DISPLAY.get(category, category)
    note_str = f" — {note}" if note else ""

    reply = (
        f"✅ Списано {amount:.2f} грн ({emoji} {disp}{note_str})\n"
        f"{emoji} Залишок «{disp}»: {cat_left:.2f} грн\n"
        f"💰 Тижневий бюджет: {total_left:.2f} / {total_budget:.2f} грн\n"
        f"🏦 Банк: {bank_balance:.2f} грн"
    )
    if cat_left < 0 or total_left < 0:
        reply += "\n⚠️ Увага: ліміт перевищено!"
    return reply


def apply_transfer(user_id: int, from_cat: str, to_cat: str, amount: float) -> str:
    if from_cat == to_cat:
        return "⚠️ Не можна перевести кошти в ту саму категорію."

    with get_conn() as conn:
        from_budget = conn.execute(
            "SELECT budget FROM categories WHERE user_id = ? AND name = ?",
            (user_id, from_cat),
        ).fetchone()[0]
        if from_budget < amount:
            return f"⚠️ У «{CAT_EMOJI[from_cat]} {CAT_DISPLAY[from_cat]}» ліміт лише {from_budget:.2f} грн — не вистачає для переказу."

        conn.execute(
            "UPDATE categories SET budget = budget - ? WHERE user_id = ? AND name = ?",
            (amount, user_id, from_cat),
        )
        conn.execute(
            "UPDATE categories SET budget = budget + ? WHERE user_id = ? AND name = ?",
            (amount, user_id, to_cat),
        )
        sync_total_budget(conn, user_id)

        new_from_b, new_from_s = conn.execute(
            "SELECT budget, spent FROM categories WHERE user_id = ? AND name = ?",
            (user_id, from_cat),
        ).fetchone()
        new_to_b, new_to_s = conn.execute(
            "SELECT budget, spent FROM categories WHERE user_id = ? AND name = ?",
            (user_id, to_cat),
        ).fetchone()

    return (
        f"🔀 Переведено {amount:.2f} грн: {CAT_EMOJI[from_cat]} {CAT_DISPLAY[from_cat]} → {CAT_EMOJI[to_cat]} {CAT_DISPLAY[to_cat]}\n"
        f"{CAT_EMOJI[from_cat]} {CAT_DISPLAY[from_cat]}: залишок {new_from_b - new_from_s:.2f} / {new_from_b:.2f} грн\n"
        f"{CAT_EMOJI[to_cat]} {CAT_DISPLAY[to_cat]}: залишок {new_to_b - new_to_s:.2f} / {new_to_b:.2f} грн"
    )


def apply_spent_transfer(user_id: int, from_cat: str, to_cat: str, amount: float) -> str:
    if from_cat == to_cat:
        return "⚠️ Не можна перенести витрату в ту саму категорію."

    with get_conn() as conn:
        from_spent = conn.execute(
            "SELECT spent FROM categories WHERE user_id = ? AND name = ?",
            (user_id, from_cat),
        ).fetchone()[0]
        if from_spent < amount:
            return f"⚠️ У «{CAT_EMOJI[from_cat]} {CAT_DISPLAY[from_cat]}» витрачено лише {from_spent:.2f} грн — не можна перенести {amount:.2f} грн."

        conn.execute(
            "UPDATE categories SET spent = spent - ? WHERE user_id = ? AND name = ?",
            (amount, user_id, from_cat),
        )
        conn.execute(
            "UPDATE categories SET spent = spent + ? WHERE user_id = ? AND name = ?",
            (amount, user_id, to_cat),
        )
        sync_total_spent(conn, user_id)

        new_from_b, new_from_s = conn.execute(
            "SELECT budget, spent FROM categories WHERE user_id = ? AND name = ?",
            (user_id, from_cat),
        ).fetchone()
        new_to_b, new_to_s = conn.execute(
            "SELECT budget, spent FROM categories WHERE user_id = ? AND name = ?",
            (user_id, to_cat),
        ).fetchone()

    return (
        f"🔄 Перенесено витрату {amount:.2f} грн: {CAT_EMOJI[from_cat]} {CAT_DISPLAY[from_cat]} → {CAT_EMOJI[to_cat]} {CAT_DISPLAY[to_cat]}\n"
        f"{CAT_EMOJI[from_cat]} {CAT_DISPLAY[from_cat]}: витрачено {new_from_s:.2f}, залишок {new_from_b - new_from_s:.2f} / {new_from_b:.2f} грн\n"
        f"{CAT_EMOJI[to_cat]} {CAT_DISPLAY[to_cat]}: витрачено {new_to_s:.2f}, залишок {new_to_b - new_to_s:.2f} / {new_to_b:.2f} грн"
    )


def apply_piggy_to_cat(user_id: int, cat: str, amount: float) -> str:
    with get_conn() as conn:
        piggy = conn.execute(
            "SELECT COALESCE(piggy_bank, 0) FROM user_budget WHERE user_id = ?",
            (user_id,),
        ).fetchone()[0]
        if piggy < amount:
            return f"⚠️ У скарбничці лише {piggy:.2f} грн — не вистачає для зняття {amount:.2f} грн."

        conn.execute(
            "UPDATE user_budget SET piggy_bank = piggy_bank - ? WHERE user_id = ?",
            (amount, user_id),
        )
        conn.execute(
            "UPDATE categories SET budget = budget + ? WHERE user_id = ? AND name = ?",
            (amount, user_id, cat),
        )
        total_budget = sync_total_budget(conn, user_id)
        total_spent, new_piggy = conn.execute(
            "SELECT total_spent, piggy_bank FROM user_budget WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        cat_b, cat_s = conn.execute(
            "SELECT budget, spent FROM categories WHERE user_id = ? AND name = ?",
            (user_id, cat),
        ).fetchone()

    total_left = total_budget - total_spent
    emoji = CAT_EMOJI[cat]
    disp = CAT_DISPLAY[cat]
    return (
        f"🪙 Знято {amount:.2f} грн зі скарбнички → {emoji} {disp}\n"
        f"{emoji} {disp}: залишок {cat_b - cat_s:.2f} / {cat_b:.2f} грн\n"
        f"💰 Тижневий бюджет: {total_left:.2f} / {total_budget:.2f} грн\n"
        f"🪙 Скарбничка: {new_piggy:.2f} грн"
    )


def apply_cat_to_piggy(user_id: int, cat: str, amount: float) -> str:
    with get_conn() as conn:
        cat_b, cat_s = conn.execute(
            "SELECT budget, spent FROM categories WHERE user_id = ? AND name = ?",
            (user_id, cat),
        ).fetchone()
        cat_left = cat_b - cat_s
        if cat_left < amount:
            return f"⚠️ У «{CAT_EMOJI[cat]} {CAT_DISPLAY[cat]}» залишок лише {cat_left:.2f} грн — не можна відкласти {amount:.2f} грн."

        conn.execute(
            "UPDATE categories SET budget = budget - ? WHERE user_id = ? AND name = ?",
            (amount, user_id, cat),
        )
        conn.execute(
            "UPDATE user_budget SET piggy_bank = COALESCE(piggy_bank, 0) + ? WHERE user_id = ?",
            (amount, user_id),
        )
        total_budget = sync_total_budget(conn, user_id)
        total_spent, new_piggy = conn.execute(
            "SELECT total_spent, piggy_bank FROM user_budget WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        new_b, new_s = conn.execute(
            "SELECT budget, spent FROM categories WHERE user_id = ? AND name = ?",
            (user_id, cat),
        ).fetchone()

    total_left = total_budget - total_spent
    emoji = CAT_EMOJI[cat]
    disp = CAT_DISPLAY[cat]
    return (
        f"🪙 Відкладено {amount:.2f} грн з «{emoji} {disp}» у скарбничку\n"
        f"{emoji} {disp}: залишок {new_b - new_s:.2f} / {new_b:.2f} грн\n"
        f"💰 Тижневий бюджет: {total_left:.2f} / {total_budget:.2f} грн\n"
        f"🪙 Скарбничка: {new_piggy:.2f} грн"
    )


def apply_piggy_deposit(user_id: int, amount: float) -> str:
    with get_conn() as conn:
        total_budget, total_spent = conn.execute(
            "SELECT total_budget, total_spent FROM user_budget WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        total_left = total_budget - total_spent
        if total_left < amount:
            return f"⚠️ У поточному тижневому бюджеті залишилось лише {total_left:.2f} грн — не вистачає, щоб відкласти {amount:.2f} грн."

        conn.execute(
            "UPDATE user_budget SET piggy_bank = COALESCE(piggy_bank, 0) + ?, extra_budget = COALESCE(extra_budget, 0) - ? WHERE user_id = ?",
            (amount, amount, user_id),
        )
        new_total = sync_total_budget(conn, user_id)
        new_piggy = conn.execute(
            "SELECT piggy_bank FROM user_budget WHERE user_id = ?",
            (user_id,),
        ).fetchone()[0]

    new_left = new_total - total_spent
    return (
        f"🪙 Відкладено +{amount:.2f} грн з тижневого бюджету у скарбничку\n"
        f"💰 Тижневий бюджет: {new_left:.2f} / {new_total:.2f} грн\n"
        f"🪙 Скарбничка: {new_piggy:.2f} грн"
    )


def build_cycle_confirm_markup(left: float):
    ikb = types.InlineKeyboardMarkup(row_width=1)
    if left > 0:
        ikb.add(
            types.InlineKeyboardButton(
                f"🪙 Так, відкласти {left:.2f} грн у скарбничку",
                callback_data="cycle:piggy",
            ),
            types.InlineKeyboardButton(
                "🔄 Так, просто обнулити витрати",
                callback_data="cycle:zero",
            ),
            types.InlineKeyboardButton(
                "➡️ Ні, залишити поточний цикл",
                callback_data="cycle:keep",
            ),
        )
    else:
        ikb.add(
            types.InlineKeyboardButton(
                "🔄 Так, почати новий цикл (обнулити витрати)",
                callback_data="cycle:zero",
            ),
            types.InlineKeyboardButton(
                "➡️ Ні, залишити поточний цикл",
                callback_data="cycle:keep",
            ),
        )
    return ikb


def apply_new_weekly_cycle(user_id: int, action_type: str) -> str:
    week_start, week_end = current_week_bounds()
    dates_str = f"{week_start.strftime('%d.%m')} – {week_end.strftime('%d.%m')}"

    if action_type == "keep":
        return f"➡️ Поточний цикл збережено ({dates_str})."

    with get_conn() as conn:
        total_budget, total_spent = conn.execute(
            "SELECT total_budget, total_spent FROM user_budget WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        left = max(0.0, total_budget - total_spent)

        if action_type == "piggy" and left > 0:
            conn.execute(
                """UPDATE user_budget
                   SET piggy_bank = COALESCE(piggy_bank, 0) + ?, total_spent = 0, extra_budget = 0, cycle_start = ?
                   WHERE user_id = ?""",
                (left, week_start.isoformat(), user_id),
            )
            prefix = f"🪙 {left:.2f} грн відкладено у скарбничку!\n"
        else:
            conn.execute(
                """UPDATE user_budget
                   SET total_spent = 0, extra_budget = 0, cycle_start = ?
                   WHERE user_id = ?""",
                (week_start.isoformat(), user_id),
            )
            prefix = "🔄 Витрати тижня обнулено.\n"

        conn.execute("UPDATE categories SET spent = 0 WHERE user_id = ?", (user_id,))
        total = sync_total_budget(conn, user_id)

    return (
        f"{prefix}"
        f"📅 Новий тижневий цикл: {dates_str}\n"
        f"💰 Тижневий бюджет: {total:.2f} грн"
    )


def render_mandatory_view(user_id: int):
    with get_conn() as conn:
        bills = conn.execute(
            "SELECT id, name, emoji, planned_amount, paid_amount, is_paid FROM mandatory_bills WHERE user_id = ? ORDER BY id",
            (user_id,),
        ).fetchall()
        bank_balance = conn.execute(
            "SELECT bank_balance FROM user_budget WHERE user_id = ?", (user_id,)
        ).fetchone()[0] or 0

    total_planned = sum(b[3] for b in bills)
    total_paid = sum(b[4] if b[5] else 0 for b in bills)
    remaining_to_pay = sum(b[3] for b in bills if not b[5])
    paid_count = sum(1 for b in bills if b[5])

    month_names = [
        "", "Січень", "Лютий", "Березень", "Квітень", "Травень", "Червень",
        "Липень", "Серпень", "Вересень", "Жовтень", "Листопад", "Грудень",
    ]
    now = now_kyiv()
    month_label = f"{month_names[now.month]} {now.year}"

    lines = [
        f"📌 Обов'язкові платежі ({month_label})",
        f"✅ Оплачено: {paid_count} з {len(bills)} ({total_paid:.0f} / {total_planned:.0f} грн)",
        f"⏳ Ще до оплати: {remaining_to_pay:.0f} грн",
        f"🏦 Банк: {bank_balance:.2f} грн",
        "_(Не входять у тижневий бюджет; при оплаті списуються з банку)_\n",
    ]

    ikb = types.InlineKeyboardMarkup(row_width=1)
    for bill_id, name, emoji, planned, paid, is_paid in bills:
        if is_paid:
            status_line = f"✅ {emoji} {name}: {paid:.0f} грн (план {planned:.0f})"
            btn_text = f"✅ {emoji} {name} — {paid:.0f} грн"
        else:
            status_line = f"⬜ {emoji} {name}: {planned:.0f} грн"
            btn_text = f"⬜ Оплатити: {emoji} {name} ({planned:.0f} грн)"
        lines.append(status_line)
        ikb.add(types.InlineKeyboardButton(btn_text, callback_data=f"mbill:{bill_id}"))

    ikb.row(
        types.InlineKeyboardButton("➕ Додати платіж", callback_data="madd"),
        types.InlineKeyboardButton("🔄 Новий місяць", callback_data="mreset_ask"),
    )
    return "\n".join(lines), ikb


def pay_mandatory_bill(user_id: int, bill_id: int, custom_amount: float | None = None):
    with get_conn() as conn:
        row = conn.execute(
            "SELECT name, emoji, planned_amount, paid_amount, is_paid FROM mandatory_bills WHERE id = ? AND user_id = ?",
            (bill_id, user_id),
        ).fetchone()
        if not row:
            return None
        name, emoji, planned, old_paid, is_paid = row
        amount = custom_amount if custom_amount is not None else planned

        if is_paid:
            diff = amount - old_paid
            conn.execute(
                "UPDATE user_budget SET bank_balance = bank_balance - ? WHERE user_id = ?",
                (diff, user_id),
            )
        else:
            conn.execute(
                "UPDATE user_budget SET bank_balance = bank_balance - ? WHERE user_id = ?",
                (amount, user_id),
            )

        conn.execute(
            "UPDATE mandatory_bills SET is_paid = 1, paid_amount = ?, paid_at = ? WHERE id = ?",
            (amount, now_kyiv().isoformat(), bill_id),
        )
        bank_balance = conn.execute(
            "SELECT bank_balance FROM user_budget WHERE user_id = ?", (user_id,)
        ).fetchone()[0]
    return f"✅ Оплачено: {emoji} {name} — {amount:.2f} грн\n🏦 Банк: {bank_balance:.2f} грн"


def monday_scheduler_loop():
    while True:
        try:
            now = now_kyiv()
            if now.weekday() == 0 and now.hour == 8 and now.minute < 15:
                today_str = now.date().isoformat()
                with get_conn() as conn:
                    users = conn.execute(
                        "SELECT user_id, total_budget, total_spent, last_monday_prompt FROM user_budget"
                    ).fetchall()
                week_start, week_end = current_week_bounds(now)
                dates_str = f"{week_start.strftime('%d.%m')} – {week_end.strftime('%d.%m')}"

                for uid, total_budget, total_spent, last_prompt in users:
                    if last_prompt == today_str:
                        continue
                    left = total_budget - total_spent
                    try:
                        bot.send_message(
                            uid,
                            f"🌅 Доброго ранку! Починається новий тиждень ({dates_str}).\n"
                            f"Залишок попереднього тижня: {left:.2f} грн.\n\n"
                            "Почати новий цикл?",
                            reply_markup=build_cycle_confirm_markup(left),
                        )
                        with get_conn() as conn:
                            conn.execute(
                                "UPDATE user_budget SET last_monday_prompt = ? WHERE user_id = ?",
                                (today_str, uid),
                            )
                    except Exception as e:
                        print(f"[MONDAY_PROMPT] failed for {uid}: {e}", flush=True)
        except Exception as e:
            print(f"[SCHEDULER] error: {e}", flush=True)
        time.sleep(30)


@bot.message_handler(commands=["faq"])
def cmd_faq(message):
    ensure_user(message.from_user.id)
    bot.send_message(message.chat.id, faq_text(), parse_mode="Markdown")


@bot.message_handler(commands=["start", "help"])
def cmd_start(message):
    ensure_user(message.from_user.id)
    user_states.pop(message.from_user.id, None)
    bot.send_message(
        message.chat.id,
        "Привіт! Твій тижневий бюджет готовий.\n\n"
        "Швидкі команди текстом:\n"
        "• `250 маркет атб` — витрата з тижневого бюджету\n"
        "• `1850 комунальні` — оплата обов'язкового платежу\n"
        "• `+200 маркет` або `+5000 банк` — надходження\n"
        "• `+100 скарбничка` / `100 скарбничка-маркет` — скарбничка\n"
        "• `100 транспорт-маркет` — переказ ліміту між категоріями",
        parse_mode="Markdown",
        reply_markup=main_keyboard(),
    )


@bot.message_handler(func=lambda m: m.text == BTN_EXPENSES)
def btn_expenses(message):
    uid = message.from_user.id
    ensure_user(uid)
    user_states.pop(uid, None)

    with get_conn() as conn:
        total_budget, total_spent, bank_balance, piggy_bank = conn.execute(
            """SELECT total_budget, total_spent, bank_balance, piggy_bank
               FROM user_budget WHERE user_id = ?""",
            (uid,),
        ).fetchone()
        cats = conn.execute(
            "SELECT name, budget, spent FROM categories WHERE user_id = ?",
            (uid,),
        ).fetchall()

    bank_balance = bank_balance or 0
    piggy_bank = piggy_bank or 0
    cat_map = {name: (budget, spent) for name, budget, spent in cats}

    now = now_kyiv()
    today = now.date()
    week_start, week_end = current_week_bounds(now)
    days_left_in_week = max(1, (week_end - today).days + 1)
    total_left = total_budget - total_spent

    if total_left >= 0:
        daily_approx = total_left / days_left_in_week
        daily_line = f"📆 Орієнтовно на день: {daily_approx:.0f} грн (залишилось {days_left_in_week} дн.)"
    else:
        daily_line = f"📆 Орієнтовно на день: 0 грн (перевитрата {abs(total_left):.0f} грн)"

    lines = [
        f"📅 Тиждень: {week_start.strftime('%d.%m')} – {week_end.strftime('%d.%m')}",
        f"💰 Тижневий бюджет: {total_left:.2f} / {total_budget:.2f} грн",
        daily_line,
        f"🏦 Банк: {bank_balance:.2f} грн",
        f"🪙 Скарбничка: {piggy_bank:.2f} грн\n",
        "📂 Категорії:",
    ]
    for cat in CATEGORIES:
        b, s = cat_map.get(cat, (0, 0))
        bar = progress_bar(s, b)
        lines.append(f"{CAT_EMOJI[cat]} {CAT_DISPLAY[cat]}: {b - s:.2f} / {b:.2f} грн  [{bar}]")

    ikb = types.InlineKeyboardMarkup(row_width=3)
    ikb.add(
        *[
            types.InlineKeyboardButton(f"{CAT_EMOJI[c]} {CAT_DISPLAY[c]}", callback_data=f"exp:{c}")
            for c in CATEGORIES
        ]
    )
    bot.send_message(message.chat.id, "\n".join(lines), reply_markup=ikb)


@bot.message_handler(func=lambda m: m.text == BTN_MANDATORY)
def btn_mandatory(message):
    uid = message.from_user.id
    ensure_user(uid)
    user_states.pop(uid, None)
    text, ikb = render_mandatory_view(uid)
    bot.send_message(message.chat.id, text, parse_mode="Markdown", reply_markup=ikb)


@bot.message_handler(func=lambda m: m.text == BTN_SETTINGS)
def btn_settings(message):
    uid = message.from_user.id
    ensure_user(uid)
    user_states.pop(uid, None)

    ikb = types.InlineKeyboardMarkup(row_width=2)
    ikb.add(
        types.InlineKeyboardButton("📜 Історія витрат", callback_data="menu:history"),
        types.InlineKeyboardButton("💰 Тижневий бюджет", callback_data="menu:budget"),
        types.InlineKeyboardButton("🏦 Банк (зарплата)", callback_data="menu:bank"),
        types.InlineKeyboardButton("💵 Надходження", callback_data="menu:income"),
        types.InlineKeyboardButton("🔀 Перерозподіл", callback_data="menu:transfer"),
        types.InlineKeyboardButton("🔄 Новий тиждень", callback_data="menu:new_week"),
        types.InlineKeyboardButton("📤 Експорт CSV", callback_data="menu:export"),
        types.InlineKeyboardButton("❓ FAQ", callback_data="menu:faq"),
    )
    bot.send_message(message.chat.id, "⚙️ Налаштування бота:", reply_markup=ikb)


@bot.callback_query_handler(func=lambda call: True)
def handle_callbacks(call):
    uid = call.from_user.id
    ensure_user(uid)
    data = call.data

    if data.startswith("mfix:"):
        _, tx_id_s, new_cat = data.split(":", 2)
        tx_id = int(tx_id_s)
        with get_conn() as conn:
            tx = conn.execute(
                "SELECT category, amount, note FROM transactions WHERE id = ? AND user_id = ?",
                (tx_id, uid),
            ).fetchone()
            if not tx:
                bot.answer_callback_query(call.id, "Запис не знайдено")
                return
            old_cat, amount, desc = tx
            if old_cat != new_cat:
                conn.execute(
                    "UPDATE categories SET spent = MAX(0, spent - ?) WHERE user_id = ? AND name = ?",
                    (amount, uid, old_cat),
                )
                conn.execute(
                    "UPDATE categories SET spent = spent + ? WHERE user_id = ? AND name = ?",
                    (amount, uid, new_cat),
                )
                conn.execute("UPDATE transactions SET category = ? WHERE id = ?", (new_cat, tx_id))
                sync_total_spent(conn, uid)

            cat_budget, cat_spent = conn.execute(
                "SELECT budget, spent FROM categories WHERE user_id = ? AND name = ?",
                (uid, new_cat),
            ).fetchone()
            total_budget, total_spent, bank_balance = conn.execute(
                "SELECT total_budget, total_spent, bank_balance FROM user_budget WHERE user_id = ?",
                (uid,),
            ).fetchone()

        cat_left = cat_budget - cat_spent
        total_left = total_budget - total_spent
        emoji = CAT_EMOJI.get(new_cat, "📦")
        bot.answer_callback_query(call.id, f"Змінено на «{CAT_DISPLAY[new_cat]}»")
        bot.edit_message_text(
            f"💳 Monobank: -{amount:.2f} грн ({desc})\n"
            f"{emoji} Категорія: {CAT_DISPLAY[new_cat]} (залишок: {cat_left:.2f} грн)\n"
            f"💰 Тижневий бюджет: {total_left:.2f} грн | 🏦 Банк: {bank_balance:.2f} грн",
            call.message.chat.id,
            call.message.message_id,
            reply_markup=mono_fix_keyboard(tx_id, new_cat),
        )
        return

    elif data.startswith("mdel:"):
        tx_id = int(data.split(":", 1)[1])
        with get_conn() as conn:
            tx = conn.execute(
                "SELECT category, amount, note FROM transactions WHERE id = ? AND user_id = ?",
                (tx_id, uid),
            ).fetchone()
            if not tx:
                bot.answer_callback_query(call.id, "Уже скасовано")
                return
            cat, amount, desc = tx
            conn.execute("DELETE FROM transactions WHERE id = ?", (tx_id,))
            conn.execute(
                "UPDATE categories SET spent = MAX(0, spent - ?) WHERE user_id = ? AND name = ?",
                (amount, uid, cat),
            )
            conn.execute(
                "UPDATE user_budget SET bank_balance = bank_balance + ? WHERE user_id = ?",
                (amount, uid),
            )
            sync_total_spent(conn, uid)
        bot.answer_callback_query(call.id, "Скасовано")
        bot.edit_message_text(
            f"❌ Операцію Monobank (-{amount:.2f} грн, {desc}) скасовано.",
            call.message.chat.id,
            call.message.message_id,
        )
        return

    elif data.startswith("mbdel:"):
        uah = float(data.split(":", 1)[1])
        with get_conn() as conn:
            conn.execute(
                "UPDATE user_budget SET bank_balance = bank_balance - ? WHERE user_id = ?",
                (uah, uid),
            )
        bot.answer_callback_query(call.id, "Скасовано")
        bot.edit_message_text(
            f"❌ Зарахування +{uah:.2f} грн прибрано з банку.",
            call.message.chat.id,
            call.message.message_id,
        )
        return

    elif data.startswith("mbill:"):
        bill_id = int(data.split(":", 1)[1])
        with get_conn() as conn:
            row = conn.execute(
                "SELECT name, emoji, planned_amount, paid_amount, is_paid FROM mandatory_bills WHERE id = ? AND user_id = ?",
                (bill_id, uid),
            ).fetchone()
        if not row:
            bot.answer_callback_query(call.id, "Платіж не знайдено")
            return
        name, emoji, planned, paid, is_paid = row
        if not is_paid:
            pay_mandatory_bill(uid, bill_id)
            bot.answer_callback_query(call.id, f"Оплачено: {name}")
            text, ikb = render_mandatory_view(uid)
            bot.edit_message_text(text, call.message.chat.id, call.message.message_id, parse_mode="Markdown", reply_markup=ikb)
        else:
            ikb = types.InlineKeyboardMarkup(row_width=1)
            ikb.add(
                types.InlineKeyboardButton("↩️ Скасувати оплату (повернути в банк)", callback_data=f"munpay:{bill_id}"),
                types.InlineKeyboardButton("✏️ Вказати іншу фактичну суму", callback_data=f"mpay_custom:{bill_id}"),
                types.InlineKeyboardButton("⚙️ Змінити плановий ліміт", callback_data=f"mplan:{bill_id}"),
                types.InlineKeyboardButton("🗑 Видалити платіж", callback_data=f"mdel_bill:{bill_id}"),
                types.InlineKeyboardButton("⬅️ Назад до списку", callback_data="mback"),
            )
            bot.answer_callback_query(call.id)
            bot.edit_message_text(
                f"{emoji} *{name}*\n"
                f"Статус: ✅ Оплачено {paid:.2f} грн (план: {planned:.2f} грн)\n\nОбери дію:",
                call.message.chat.id,
                call.message.message_id,
                parse_mode="Markdown",
                reply_markup=ikb,
            )
        return

    elif data == "mback":
        bot.answer_callback_query(call.id)
        text, ikb = render_mandatory_view(uid)
        bot.edit_message_text(text, call.message.chat.id, call.message.message_id, parse_mode="Markdown", reply_markup=ikb)
        return

    elif data.startswith("munpay:"):
        bill_id = int(data.split(":", 1)[1])
        with get_conn() as conn:
            row = conn.execute(
                "SELECT paid_amount, is_paid FROM mandatory_bills WHERE id = ? AND user_id = ?",
                (bill_id, uid),
            ).fetchone()
            if row and row[1]:
                conn.execute(
                    "UPDATE user_budget SET bank_balance = bank_balance + ? WHERE user_id = ?",
                    (row[0], uid),
                )
                conn.execute(
                    "UPDATE mandatory_bills SET is_paid = 0, paid_amount = 0, paid_at = '' WHERE id = ?",
                    (bill_id,),
                )
        bot.answer_callback_query(call.id, "Оплату скасовано")
        text, ikb = render_mandatory_view(uid)
        bot.edit_message_text(text, call.message.chat.id, call.message.message_id, parse_mode="Markdown", reply_markup=ikb)
        return

    elif data.startswith("mpay_custom:"):
        bill_id = int(data.split(":", 1)[1])
        user_states[uid] = {"action": "wait_bill_custom_pay", "bill_id": bill_id}
        bot.answer_callback_query(call.id)
        bot.send_message(call.message.chat.id, "Введи фактичну суму оплати (грн):")
        return

    elif data.startswith("mplan:"):
        bill_id = int(data.split(":", 1)[1])
        user_states[uid] = {"action": "wait_bill_plan", "bill_id": bill_id}
        bot.answer_callback_query(call.id)
        bot.send_message(call.message.chat.id, "Введи новий плановий ліміт для цього платежу (грн):")
        return

    elif data.startswith("mdel_bill:"):
        bill_id = int(data.split(":", 1)[1])
        with get_conn() as conn:
            conn.execute("DELETE FROM mandatory_bills WHERE id = ? AND user_id = ?", (bill_id, uid))
        bot.answer_callback_query(call.id, "Платіж видалено")
        text, ikb = render_mandatory_view(uid)
        bot.edit_message_text(text, call.message.chat.id, call.message.message_id, parse_mode="Markdown", reply_markup=ikb)
        return

    elif data == "madd":
        user_states[uid] = {"action": "wait_new_bill"}
        bot.answer_callback_query(call.id)
        bot.send_message(
            call.message.chat.id,
            "Введи назву і планову суму нового обов'язкового платежу, наприклад:\n`Спортзал 1200`",
            parse_mode="Markdown",
        )
        return

    elif data == "mreset_ask":
        ikb = types.InlineKeyboardMarkup(row_width=2)
        ikb.add(
            types.InlineKeyboardButton("✅ Так, скинути на новий місяць", callback_data="mreset_do"),
            types.InlineKeyboardButton("❌ Скасувати", callback_data="mback"),
        )
        bot.answer_callback_query(call.id)
        bot.edit_message_text(
            "🔄 Скинути всі галочки обов'язкових платежів для нового місяця?\n_(Базові суми збережуться)_",
            call.message.chat.id,
            call.message.message_id,
            parse_mode="Markdown",
            reply_markup=ikb,
        )
        return

    elif data == "mreset_do":
        with get_conn() as conn:
            conn.execute(
                "UPDATE mandatory_bills SET is_paid = 0, paid_amount = 0, paid_at = '' WHERE user_id = ?",
                (uid,),
            )
        bot.answer_callback_query(call.id, "Оновлено для нового місяця!")
        text, ikb = render_mandatory_view(uid)
        bot.edit_message_text(text, call.message.chat.id, call.message.message_id, parse_mode="Markdown", reply_markup=ikb)
        return

    elif data == "menu:history":
        with get_conn() as conn:
            rows = conn.execute(
                "SELECT category, amount, note, created_at FROM transactions WHERE user_id = ? ORDER BY id DESC LIMIT 12",
                (uid,),
            ).fetchall()
        bot.answer_callback_query(call.id)
        if not rows:
            bot.send_message(call.message.chat.id, "📜 Історія витрат поки порожня.")
            return
        lines = ["📜 Останні витрати:"]
        for cat, amount, note, created_at in rows:
            dt = datetime.fromisoformat(created_at).strftime("%d.%m %H:%M")
            emoji = CAT_EMOJI.get(cat, "📦")
            disp = CAT_DISPLAY.get(cat, cat)
            note_str = f" ({note})" if note else ""
            lines.append(f"• {dt} — {emoji} {disp}: {amount:.2f} грн{note_str}")
        ikb = types.InlineKeyboardMarkup()
        ikb.add(types.InlineKeyboardButton("↩️ Скасувати останню витрату", callback_data="undo:last"))
        bot.send_message(call.message.chat.id, "\n".join(lines), reply_markup=ikb)

    elif data == "menu:budget":
        with get_conn() as conn:
            total_budget = conn.execute(
                "SELECT total_budget FROM user_budget WHERE user_id = ?", (uid,)
            ).fetchone()[0]
        ikb = types.InlineKeyboardMarkup(row_width=2)
        ikb.add(*[types.InlineKeyboardButton(f"{CAT_EMOJI[c]} {CAT_DISPLAY[c]}", callback_data=f"setb:{c}") for c in CATEGORIES])
        bot.answer_callback_query(call.id)
        bot.send_message(
            call.message.chat.id,
            f"💰 Тижневий бюджет автоматично рахується з категорій (зараз: {total_budget:.2f} грн).\n"
            "Обери категорію, щоб змінити її тижневий ліміт:",
            reply_markup=ikb,
        )

    elif data == "menu:income":
        ikb = types.InlineKeyboardMarkup(row_width=2)
        ikb.add(types.InlineKeyboardButton("🏦 У банк (зарплата)", callback_data="bank:add"))
        ikb.add(*[types.InlineKeyboardButton(f"{CAT_EMOJI[c]} +{CAT_DISPLAY[c]}", callback_data=f"inc:{c}") for c in CATEGORIES])
        bot.answer_callback_query(call.id)
        bot.send_message(call.message.chat.id, "💵 Куди додати надходження?", reply_markup=ikb)

    elif data == "menu:transfer":
        ikb = types.InlineKeyboardMarkup(row_width=2)
        ikb.add(*[types.InlineKeyboardButton(f"{CAT_EMOJI[c]} {CAT_DISPLAY[c]}", callback_data=f"tfrom:{c}") for c in CATEGORIES])
        bot.answer_callback_query(call.id)
        bot.send_message(call.message.chat.id, "🔀 З якої категорії перевести кошти?", reply_markup=ikb)

    elif data.startswith("tfrom:"):
        from_cat = data.split(":", 1)[1]
        ikb = types.InlineKeyboardMarkup(row_width=2)
        ikb.add(
            *[
                types.InlineKeyboardButton(f"{CAT_EMOJI[c]} {CAT_DISPLAY[c]}", callback_data=f"tto:{from_cat}:{c}")
                for c in CATEGORIES if c != from_cat
            ]
        )
        bot.answer_callback_query(call.id)
        bot.send_message(
            call.message.chat.id,
            f"🔀 Куди перевести кошти з «{CAT_EMOJI[from_cat]} {CAT_DISPLAY[from_cat]}»?",
            reply_markup=ikb,
        )

    elif data.startswith("tto:"):
        _, from_cat, to_cat = data.split(":", 2)
        with get_conn() as conn:
            b, s = conn.execute(
                "SELECT budget, spent FROM categories WHERE user_id = ? AND name = ?",
                (uid, from_cat),
            ).fetchone()
        user_states[uid] = {"action": "wait_transfer_amount", "from_cat": from_cat, "to_cat": to_cat}
        bot.answer_callback_query(call.id)
        bot.send_message(
            call.message.chat.id,
            f"🔀 Переказ: {CAT_EMOJI[from_cat]} {CAT_DISPLAY[from_cat]} → {CAT_EMOJI[to_cat]} {CAT_DISPLAY[to_cat]}\n"
            f"Ліміт «{CAT_DISPLAY[from_cat]}»: {b:.2f} грн (залишок: {b - s:.2f} грн)\n"
            "Введи суму переказу (грн):",
        )

    elif data == "menu:bank":
        with get_conn() as conn:
            bank_balance = conn.execute(
                "SELECT bank_balance FROM user_budget WHERE user_id = ?", (uid,)
            ).fetchone()[0] or 0
        ikb = types.InlineKeyboardMarkup(row_width=1)
        ikb.add(
            types.InlineKeyboardButton("➕ Додати зарплату / надходження", callback_data="bank:add"),
            types.InlineKeyboardButton("✏️ Задати точний залишок у банку", callback_data="bank:set"),
        )
        bot.answer_callback_query(call.id)
        bot.send_message(
            call.message.chat.id,
            f"🏦 Поточний баланс банку: {bank_balance:.2f} грн\nОбери дію:",
            reply_markup=ikb,
        )

    elif data == "bank:add":
        user_states[uid] = {"action": "wait_bank_add"}
        bot.answer_callback_query(call.id)
        bot.send_message(call.message.chat.id, "🏦 Введи суму зарплати/надходження в банк (грн):")

    elif data == "bank:set":
        user_states[uid] = {"action": "wait_bank_set"}
        bot.answer_callback_query(call.id)
        bot.send_message(call.message.chat.id, "🏦 Введи точний поточний баланс банку (грн):")

    elif data.startswith("inc:"):
        cat = data.split(":", 1)[1]
        user_states[uid] = {"action": "wait_cat_income", "category": cat}
        bot.answer_callback_query(call.id)
        bot.send_message(
            call.message.chat.id,
            f"💵 Скільки додати до ліміту «{CAT_EMOJI[cat]} {CAT_DISPLAY[cat]}»? (грн)",
        )

    elif data == "menu:new_week":
        with get_conn() as conn:
            total_budget, total_spent = conn.execute(
                "SELECT total_budget, total_spent FROM user_budget WHERE user_id = ?",
                (uid,),
            ).fetchone()
        left = total_budget - total_spent
        week_start, week_end = current_week_bounds()
        bot.answer_callback_query(call.id)
        bot.send_message(
            call.message.chat.id,
            f"🔄 Запуск нового тижневого циклу ({week_start.strftime('%d.%m')} – {week_end.strftime('%d.%m')})\n"
            f"Витрачено: {total_spent:.2f} / {total_budget:.2f} грн\n"
            f"Залишок: {left:.2f} грн\n\n"
            "Почати новий цикл?",
            reply_markup=build_cycle_confirm_markup(left),
        )

    elif data.startswith("cycle:"):
        action_type = data.split(":", 1)[1]
        msg = apply_new_weekly_cycle(uid, action_type)
        bot.answer_callback_query(call.id, "Готово!")
        bot.edit_message_text(msg, call.message.chat.id, call.message.message_id)

    elif data == "menu:faq":
        bot.answer_callback_query(call.id)
        bot.send_message(call.message.chat.id, faq_text(), parse_mode="Markdown")

    elif data == "menu:export":
        with get_conn() as conn:
            rows = conn.execute(
                "SELECT created_at, category, amount, note FROM transactions WHERE user_id = ? ORDER BY id DESC",
                (uid,),
            ).fetchall()
        bot.answer_callback_query(call.id)
        if not rows:
            bot.send_message(call.message.chat.id, "Поки немає витрат для експорту.")
            return

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["Дата", "Категорія", "Сума (грн)", "Нотатка"])
        for created_at, cat, amount, note in rows:
            writer.writerow([created_at[:16].replace("T", " "), CAT_DISPLAY.get(cat, cat), f"{amount:.2f}", note])

        bio = io.BytesIO(buf.getvalue().encode("utf-8-sig"))
        bio.name = f"budget_{now_kyiv().strftime('%Y-%m-%d')}.csv"
        bot.send_document(call.message.chat.id, bio, caption="📤 Експорт твоїх витрат")

    elif data == "undo:last":
        with get_conn() as conn:
            last = conn.execute(
                "SELECT id, category, amount, note FROM transactions WHERE user_id = ? ORDER BY id DESC LIMIT 1",
                (uid,),
            ).fetchone()
            if not last:
                bot.answer_callback_query(call.id, "Немає чого скасовувати")
                return
            tx_id, cat, amount, note = last
            conn.execute("DELETE FROM transactions WHERE id = ?", (tx_id,))
            conn.execute(
                "UPDATE categories SET spent = MAX(0, spent - ?) WHERE user_id = ? AND name = ?",
                (amount, uid, cat),
            )
            conn.execute(
                "UPDATE user_budget SET bank_balance = bank_balance + ? WHERE user_id = ?",
                (amount, uid),
            )
            sync_total_spent(conn, uid)
        bot.answer_callback_query(call.id, "Скасовано!")
        note_str = f" ({note})" if note else ""
        bot.edit_message_text(
            f"↩️ Скасовано останню витрату: {CAT_EMOJI.get(cat, '📦')} {CAT_DISPLAY.get(cat, cat)} — {amount:.2f} грн{note_str}",
            call.message.chat.id,
            call.message.message_id,
        )

    elif data.startswith("exp:"):
        cat = data.split(":", 1)[1]
        user_states[uid] = {"action": "wait_expense_amount", "category": cat}
        bot.answer_callback_query(call.id)
        bot.send_message(
            call.message.chat.id,
            f"{CAT_EMOJI.get(cat, '📦')} Скільки витратили на «{CAT_DISPLAY.get(cat, cat)}»? (введи число або «число нотатка»)",
        )

    elif data.startswith("setb:"):
        target = data.split(":", 1)[1]
        user_states[uid] = {"action": "wait_budget_amount", "target": target}
        bot.answer_callback_query(call.id)
        bot.send_message(
            call.message.chat.id,
            f"Введи тижневий ліміт для «{CAT_EMOJI[target]} {CAT_DISPLAY[target]}» (грн):",
        )


@bot.message_handler(func=lambda m: bool(m.text))
def handle_text(message):
    uid = message.from_user.id
    ensure_user(uid)
    text = message.text.strip()
    state = user_states.get(uid)

    if state:
        action = state["action"]

        if action == "wait_new_bill":
            m_nb = re.match(r"^(.+?)\s+(\d+(?:[.,]\d+)?)$", text)
            if not m_nb:
                bot.reply_to(message, "Введи назву і суму через пробіл, наприклад: `Спортзал 1200`", parse_mode="Markdown")
                return
            name = m_nb.group(1).strip()
            amount = parse_amount(m_nb.group(2))
            if amount is None:
                bot.reply_to(message, "Сума має бути більшою за 0.")
                return
            user_states.pop(uid, None)
            with get_conn() as conn:
                conn.execute(
                    "INSERT INTO mandatory_bills (user_id, name, emoji, planned_amount, paid_amount, is_paid, paid_at) VALUES (?, ?, '📌', ?, 0, 0, '')",
                    (uid, name, amount),
                )
            view_text, ikb = render_mandatory_view(uid)
            bot.send_message(message.chat.id, f"✅ Додано «{name} — {amount:.0f} грн»", reply_markup=main_keyboard())
            bot.send_message(message.chat.id, view_text, parse_mode="Markdown", reply_markup=ikb)
            return

        if action == "wait_expense_amount":
            parts = text.split(maxsplit=1)
            amount = parse_amount(parts[0])
            if amount is None:
                bot.reply_to(message, "Введи коректне число більше за 0, наприклад: 250 або 250 атб")
                return
            note = parts[1].strip() if len(parts) > 1 else ""
            user_states.pop(uid, None)
            bot.reply_to(message, apply_expense(uid, state["category"], amount, note), reply_markup=main_keyboard())
            return

        if action == "wait_bank_set":
            try:
                val = float(text.replace(",", "."))
            except ValueError:
                bot.reply_to(message, "Введи коректне число, наприклад: 15000")
                return
            user_states.pop(uid, None)
            with get_conn() as conn:
                conn.execute("UPDATE user_budget SET bank_balance = ? WHERE user_id = ?", (val, uid))
            bot.reply_to(message, f"🏦 Баланс банку оновлено: {val:.2f} грн", reply_markup=main_keyboard())
            return

        amount = parse_amount(text)
        if amount is None:
            bot.reply_to(message, "Введи коректне число більше за 0, наприклад: 250")
            return

        user_states.pop(uid, None)

        if action == "wait_bill_custom_pay":
            reply = pay_mandatory_bill(uid, state["bill_id"], amount)
            bot.reply_to(message, reply or "Платіж не знайдено.", reply_markup=main_keyboard())
            return

        if action == "wait_bill_plan":
            with get_conn() as conn:
                conn.execute(
                    "UPDATE mandatory_bills SET planned_amount = ? WHERE id = ? AND user_id = ?",
                    (amount, state["bill_id"], uid),
                )
            bot.reply_to(message, f"✏️ Плановий ліміт оновлено: {amount:.2f} грн", reply_markup=main_keyboard())
            return

        if action == "wait_transfer_amount":
            reply = apply_transfer(uid, state["from_cat"], state["to_cat"], amount)
            bot.reply_to(message, reply, reply_markup=main_keyboard())
            return

        if action == "wait_cat_income":
            cat = state["category"]
            with get_conn() as conn:
                conn.execute(
                    "UPDATE categories SET budget = budget + ? WHERE user_id = ? AND name = ?",
                    (amount, uid, cat),
                )
                total = sync_total_budget(conn, uid)
            bot.reply_to(
                message,
                f"💵 Додано +{amount:.2f} грн до «{CAT_EMOJI[cat]} {CAT_DISPLAY[cat]}».\n"
                f"💰 Новий тижневий бюджет: {total:.2f} грн",
                reply_markup=main_keyboard(),
            )
            return

        if action == "wait_bank_add":
            with get_conn() as conn:
                conn.execute(
                    "UPDATE user_budget SET bank_balance = bank_balance + ? WHERE user_id = ?",
                    (amount, uid),
                )
                bank_balance = conn.execute(
                    "SELECT bank_balance FROM user_budget WHERE user_id = ?", (uid,)
                ).fetchone()[0]
            bot.reply_to(
                message,
                f"🏦 Зараховано {amount:.2f} грн у банк.\nПоточний баланс банку: {bank_balance:.2f} грн",
                reply_markup=main_keyboard(),
            )
            return

        if action == "wait_budget_amount":
            target = state["target"]
            with get_conn() as conn:
                conn.execute(
                    "UPDATE categories SET budget = ? WHERE user_id = ? AND name = ?",
                    (amount, uid, target),
                )
                total = sync_total_budget(conn, uid)
            bot.reply_to(
                message,
                f"{CAT_EMOJI[target]} Тижневий ліміт для «{CAT_DISPLAY[target]}» встановлено: {amount:.2f} грн\n"
                f"💰 Тижневий бюджет тепер: {total:.2f} грн",
                reply_markup=main_keyboard(),
            )
            return

    m_plus = re.match(r"^\+\s*(\d+(?:[.,]\d+)?)\s+(\S+)$", text)
    if m_plus:
        amount = parse_amount(m_plus.group(1))
        target = m_plus.group(2).strip().lower()
        if amount is None:
            bot.reply_to(message, "Сума має бути більшою за 0.")
            return
        if target == "банк":
            with get_conn() as conn:
                conn.execute(
                    "UPDATE user_budget SET bank_balance = bank_balance + ? WHERE user_id = ?",
                    (amount, uid),
                )
                bank_balance = conn.execute(
                    "SELECT bank_balance FROM user_budget WHERE user_id = ?", (uid,)
                ).fetchone()[0]
            bot.reply_to(
                message,
                f"🏦 Зараховано +{amount:.2f} грн у банк.\nПоточний баланс банку: {bank_balance:.2f} грн",
                reply_markup=main_keyboard(),
            )
            return
        if target == "скарбничка":
            bot.reply_to(message, apply_piggy_deposit(uid, amount), reply_markup=main_keyboard())
            return
        target = CAT_ALIASES.get(target, target)
        if target not in CATEGORIES:
            bot.reply_to(
                message,
                f"Невідома категорія «{target}».\nДоступні: {', '.join(CAT_DISPLAY[c] for c in CATEGORIES)}, банк, скарбничка",
            )
            return
        with get_conn() as conn:
            conn.execute(
                "UPDATE categories SET budget = budget + ? WHERE user_id = ? AND name = ?",
                (amount, uid, target),
            )
            total = sync_total_budget(conn, uid)
        bot.reply_to(
            message,
            f"💵 Додано +{amount:.2f} грн до «{CAT_EMOJI[target]} {CAT_DISPLAY[target]}».\n"
            f"💰 Новий тижневий бюджет: {total:.2f} грн",
            reply_markup=main_keyboard(),
        )
        return

    m_spent_tr = re.match(r"^(\d+(?:[.,]\d+)?)\s+(\S+?)\s*\+\s*(\S+)$", text)
    if m_spent_tr:
        amount = parse_amount(m_spent_tr.group(1))
        from_cat = CAT_ALIASES.get(m_spent_tr.group(2).strip().lower(), m_spent_tr.group(2).strip().lower())
        to_cat = CAT_ALIASES.get(m_spent_tr.group(3).strip().lower(), m_spent_tr.group(3).strip().lower())
        if amount is None:
            bot.reply_to(message, "Сума має бути більшою за 0.")
            return
        if from_cat not in CATEGORIES or to_cat not in CATEGORIES:
            bot.reply_to(
                message,
                f"Перевір назви категорій.\nДоступні: {', '.join(CAT_DISPLAY[c] for c in CATEGORIES)}",
            )
            return
        bot.reply_to(message, apply_spent_transfer(uid, from_cat, to_cat, amount), reply_markup=main_keyboard())
        return

    m_tr = re.match(r"^(\d+(?:[.,]\d+)?)\s+(\S+?)\s*-\s*(\S+)$", text)
    if m_tr:
        amount = parse_amount(m_tr.group(1))
        from_cat = CAT_ALIASES.get(m_tr.group(2).strip().lower(), m_tr.group(2).strip().lower())
        to_cat = CAT_ALIASES.get(m_tr.group(3).strip().lower(), m_tr.group(3).strip().lower())
        if amount is None:
            bot.reply_to(message, "Сума має бути більшою за 0.")
            return
        if from_cat == "скарбничка":
            if to_cat not in CATEGORIES:
                bot.reply_to(message, f"Невідома категорія «{to_cat}».")
                return
            bot.reply_to(message, apply_piggy_to_cat(uid, to_cat, amount), reply_markup=main_keyboard())
            return
        if to_cat == "скарбничка":
            if from_cat not in CATEGORIES:
                bot.reply_to(message, f"Невідома категорія «{from_cat}».")
                return
            bot.reply_to(message, apply_cat_to_piggy(uid, from_cat, amount), reply_markup=main_keyboard())
            return
        if from_cat not in CATEGORIES or to_cat not in CATEGORIES:
            bot.reply_to(
                message,
                f"Перевір назви категорій.\nДоступні: {', '.join(CAT_DISPLAY[c] for c in CATEGORIES)}",
            )
            return
        bot.reply_to(message, apply_transfer(uid, from_cat, to_cat, amount), reply_markup=main_keyboard())
        return

    m1 = re.match(r"^(\d+(?:[.,]\d+)?)\s+(\S+)(?:\s+(.+))?$", text)
    m2 = re.match(r"^(\S+)\s+(\d+(?:[.,]\d+)?)(?:\s+(.+))?$", text)

    if m1:
        amount = parse_amount(m1.group(1))
        cat_input = m1.group(2).strip().lower()
        note = (m1.group(3) or "").strip()
    elif m2:
        cat_input = m2.group(1).strip().lower()
        amount = parse_amount(m2.group(2))
        note = (m2.group(3) or "").strip()
    else:
        bot.reply_to(
            message,
            "Обери дію на панелі або напиши:\n• 250 маркет атб\n• 1850 комунальні\n• +200 маркет / +5000 банк\n• +100 скарбничка / 100 скарбничка-маркет\n• 100 транспорт-маркет",
            reply_markup=main_keyboard(),
        )
        return

    if amount is None:
        bot.reply_to(message, "Сума має бути більшою за 0.")
        return

    if cat_input == "скарбничка":
        bot.reply_to(
            message,
            "Вкажи категорію, куди зняти зі скарбнички, наприклад:\n`100 скарбничка-маркет`",
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
        return

    if cat_input in MANDATORY_ALIASES:
        bill_name = MANDATORY_ALIASES[cat_input]
        with get_conn() as conn:
            bill_row = conn.execute(
                "SELECT id FROM mandatory_bills WHERE user_id = ? AND LOWER(name) = LOWER(?)",
                (uid, bill_name),
            ).fetchone()
        if bill_row:
            reply = pay_mandatory_bill(uid, bill_row[0], amount)
            bot.reply_to(message, reply, reply_markup=main_keyboard())
            return

    cat_input = CAT_ALIASES.get(cat_input, cat_input)

    if cat_input not in CATEGORIES:
        bot.reply_to(
            message,
            f"Невідома категорія «{cat_input}».\nДоступні: {', '.join(CAT_DISPLAY[c] for c in CATEGORIES)}, або обов'язкові платежі.",
        )
        return

    bot.reply_to(message, apply_expense(uid, cat_input, amount, note), reply_markup=main_keyboard())


if __name__ == "__main__":
    init_db()
    threading.Thread(target=monday_scheduler_loop, daemon=True).start()
    bot.infinity_polling(timeout=60, long_polling_timeout=60)
```
