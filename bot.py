import asyncio
from dataclasses import dataclass
import logging
import os
import time

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
import aiosqlite
from dotenv import load_dotenv
import contextlib  # faylning eng tepasidagi importlar qatoriga qo'shing
import os
from aiohttp import web

HEARTBEAT_CHAT_ID = 8351123366
HEARTBEAT_INTERVAL_SECONDS = 3600  # 1 soat


async def heartbeat_loop(bot: Bot) -> None:
    while True:
        await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)
        with contextlib.suppress(Exception):
            await bot.send_message(
                chat_id=HEARTBEAT_CHAT_ID,
                text="Men uhlab qolmadim",
            )

load_dotenv()

VIP_PLANS: dict[str, tuple[str, int, int]] = {
    "1d": ("1 kunlik", 1, 10_000),
    "2d": ("2 kunlik", 2, 15_000),
    "7d": ("7 kunlik", 7, 25_000),
}


# ================= CONFIG =================
def _parse_admin_ids(raw: str) -> set[int]:
    result: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if part.isdigit():
            result.add(int(part))
    return result


@dataclass(frozen=True)
class Config:
    bot_token: str
    admin_ids: set[int]
    card_number: str
    card_holder: str
    vip_channel_id: int | None
    vip_channel_link: str
    db_path: str


def load_config() -> Config:
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("BOT_TOKEN .env faylida ko'rsatilmagan!")

    admin_ids = _parse_admin_ids(os.getenv("ADMIN_IDS", ""))
    if not admin_ids:
        raise RuntimeError("ADMIN_IDS .env faylida kamida bitta admin ID bo'lishi kerak!")

    raw_channel = os.getenv("VIP_CHANNEL_ID", "").strip()
    vip_channel_id = int(raw_channel) if raw_channel.lstrip("-").isdigit() else None

    return Config(
        bot_token=token,
        admin_ids=admin_ids,
        card_number=os.getenv("CARD_NUMBER", "8600 0000 0000 0000").strip(),
        card_holder=os.getenv("CARD_HOLDER", "ADMIN").strip(),
        vip_channel_id=vip_channel_id,
        vip_channel_link=os.getenv("VIP_CHANNEL_LINK", "").strip(),
        db_path=os.getenv("DB_PATH", "bot_v2.db").strip(),
    )


# ================= DATABASE =================
class Database:
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path

    async def init(self) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    full_name TEXT,
                    is_vip INTEGER NOT NULL DEFAULT 0,
                    vip_expires_at INTEGER,
                    created_at INTEGER NOT NULL
                )
                """
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS episodes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT NOT NULL UNIQUE,
                    season INTEGER NOT NULL,
                    episode INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL,
                    badge TEXT NOT NULL DEFAULT '⚡',
                    file_id TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                )
                """
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS payment_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    plan_key TEXT NOT NULL,
                    receipt_file_id TEXT NOT NULL,
                    receipt_type TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    admin_id INTEGER,
                    created_at INTEGER NOT NULL,
                    reviewed_at INTEGER
                )
                """
            )
            await db.commit()

    async def upsert_user(self, user_id: int, username: str | None, full_name: str) -> None:
        now = int(time.time())
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO users (user_id, username, full_name, is_vip, created_at)
                VALUES (?, ?, ?, 0, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username = excluded.username,
                    full_name = excluded.full_name
                """,
                (user_id, username, full_name, now),
            )
            await db.commit()

    async def get_vip_status(self, user_id: int) -> tuple[bool, int | None]:
        now = int(time.time())
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT is_vip, vip_expires_at FROM users WHERE user_id = ?",
                (user_id,),
            ) as cur:
                row = await cur.fetchone()
                if not row:
                    return False, None
                is_vip, expires_at = int(row[0]), row[1]
                if is_vip == 1 and expires_at is not None and expires_at <= now:
                    await db.execute(
                        "UPDATE users SET is_vip = 0, vip_expires_at = NULL WHERE user_id = ?",
                        (user_id,),
                    )
                    await db.commit()
                    return False, None
                return bool(is_vip == 1), expires_at

    async def grant_vip_days(self, user_id: int, days: int) -> int:
        now = int(time.time())
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT is_vip, vip_expires_at FROM users WHERE user_id = ?",
                (user_id,),
            ) as cur:
                row = await cur.fetchone()
            base = now
            if row and int(row[0]) == 1 and row[1] and int(row[1]) > now:
                base = int(row[1])
            expires_at = base + days * 86400
            await db.execute(
                """
                INSERT INTO users (user_id, is_vip, vip_expires_at, created_at)
                VALUES (?, 1, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    is_vip = 1,
                    vip_expires_at = excluded.vip_expires_at
                """,
                (user_id, expires_at, now),
            )
            await db.commit()
            return expires_at

    async def revoke_vip(self, user_id: int) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "UPDATE users SET is_vip = 0, vip_expires_at = NULL WHERE user_id = ?",
                (user_id,),
            )
            await db.commit()

    async def add_or_update_episode(
        self,
        code: str,
        season: int,
        episode: int,
        title: str,
        description: str,
        badge: str,
        file_id: str,
    ) -> None:
        now = int(time.time())
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO episodes (code, season, episode, title, description, badge, file_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(code) DO UPDATE SET
                    season = excluded.season,
                    episode = excluded.episode,
                    title = excluded.title,
                    description = excluded.description,
                    badge = excluded.badge,
                    file_id = excluded.file_id
                """,
                (code.strip().lower(), season, episode, title, description, badge, file_id, now),
            )
            await db.commit()

    async def list_seasons(self) -> list[int]:
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute("SELECT DISTINCT season FROM episodes ORDER BY season ASC") as cur:
                return [int(r[0]) for r in await cur.fetchall()]

    async def list_episodes(self, season: int) -> list[tuple[int, str, int, str, str]]:
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT id, code, episode, title, badge FROM episodes WHERE season = ? ORDER BY episode ASC",
                (season,),
            ) as cur:
                return list(await cur.fetchall())

    async def get_episode_by_id(self, episode_id: int) -> tuple | None:
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT id, code, season, episode, title, description, badge, file_id FROM episodes WHERE id = ?",
                (episode_id,),
            ) as cur:
                return await cur.fetchone()

    async def get_episode_by_code(self, code: str) -> tuple | None:
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT id, code, season, episode, title, description, badge, file_id FROM episodes WHERE code = ?",
                (code.strip().lower(),),
            ) as cur:
                return await cur.fetchone()

    async def create_payment_request(
        self,
        user_id: int,
        plan_key: str,
        file_id: str,
        receipt_type: str,
    ) -> int:
        now = int(time.time())
        async with aiosqlite.connect(self.db_path) as db:
            cur = await db.execute(
                """
                INSERT INTO payment_requests (user_id, plan_key, receipt_file_id, receipt_type, status, created_at)
                VALUES (?, ?, ?, ?, 'pending', ?)
                """,
                (user_id, plan_key, file_id, receipt_type, now),
            )
            await db.commit()
            return int(cur.lastrowid)

    async def get_payment_request(self, req_id: int) -> tuple | None:
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT id, user_id, plan_key, receipt_file_id, receipt_type, status FROM payment_requests WHERE id = ?",
                (req_id,),
            ) as cur:
                return await cur.fetchone()

    async def review_payment_request(self, req_id: int, status: str, admin_id: int) -> None:
        now = int(time.time())
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                UPDATE payment_requests
                SET status = ?, admin_id = ?, reviewed_at = ?
                WHERE id = ?
                """,
                (status, admin_id, now, req_id),
            )
            await db.commit()

    async def all_user_ids(self) -> list[int]:
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute("SELECT user_id FROM users") as cur:
                return [int(r[0]) for r in await cur.fetchall()]

    async def stats(self) -> tuple[int, int, int, int]:
        now = int(time.time())
        async with aiosqlite.connect(self.db_path) as db:
            users_cnt = (await (await db.execute("SELECT COUNT(*) FROM users")).fetchone())[0]
            vip_cnt = (
                await (
                    await db.execute(
                        "SELECT COUNT(*) FROM users WHERE is_vip = 1 AND (vip_expires_at IS NULL OR vip_expires_at > ?)",
                        (now,),
                    )
                ).fetchone()
            )[0]
            ep_cnt = (await (await db.execute("SELECT COUNT(*) FROM episodes")).fetchone())[0]
            pend_cnt = (
                await (await db.execute("SELECT COUNT(*) FROM payment_requests WHERE status = 'pending'")).fetchone()
            )[0]
            return users_cnt, vip_cnt, ep_cnt, pend_cnt


# ================= STATES =================
class ReceiptStates(StatesGroup):
    waiting_receipt = State()


class AddEpisodeStates(StatesGroup):
    waiting_code = State()
    waiting_season = State()
    waiting_episode = State()
    waiting_badge = State()
    waiting_title = State()
    waiting_description = State()
    waiting_video = State()


class BroadcastStates(StatesGroup):
    waiting_message = State()


# ================= KEYBOARDS =================
def main_menu_kb(is_vip: bool) -> ReplyKeyboardMarkup:
    vip_btn = KeyboardButton(text="👑 VIP holatim") if is_vip else KeyboardButton(text="💎 VIP sotib olish")
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="⚡ Harry Potter fasllar"), vip_btn],
            [KeyboardButton(text="🔢 Kod orqali video"), KeyboardButton(text="ℹ️ Yordam")],
        ],
        resize_keyboard=True,
    )


def admin_panel_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🎬 Video qo'shish"), KeyboardButton(text="📊 Statistika")],
            [KeyboardButton(text="📢 Xabar yuborish"), KeyboardButton(text="⬅️ Foydalanuvchi menyusi")],
        ],
        resize_keyboard=True,
    )


def vip_plans_inline_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💎 1 kunlik — 10 000 so'm", callback_data="plan:1d")],
            [InlineKeyboardButton(text="🔥 2 kunlik — 15 000 so'm", callback_data="plan:2d")],
            [InlineKeyboardButton(text="👑 7 kunlik — 25 000 so'm", callback_data="plan:7d")],
        ]
    )


def seasons_inline_kb(seasons: list[int]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    palette = ["🟥", "🟨", "🟩", "🟦", "🟪"]
    for idx, s in enumerate(seasons):
        icon = palette[idx % len(palette)]
        row.append(InlineKeyboardButton(text=f"{icon} Harry Potter {s}-fasl", callback_data=f"season:{s}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def episodes_inline_kb(season: int, episodes: list[tuple[int, str, int, str, str]]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for ep_id, code, ep_num, title, badge in episodes:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{badge} Harry Potter {season}-fasl {ep_num}-qism · {title} [{code}]",
                    callback_data=f"ep:{ep_id}",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="⬅️ Fasllarga qaytish", callback_data="seasons:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def payment_review_kb(req_id: int, user_id: int, plan_key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Ruxsat berish (VIP)",
                    callback_data=f"pay:approve:{req_id}:{user_id}:{plan_key}",
                ),
                InlineKeyboardButton(
                    text="❌ Rad etish",
                    callback_data=f"pay:reject:{req_id}:{user_id}:{plan_key}",
                ),
            ]
        ]
    )


# ================= HANDLERS =================
router = Router()


def is_admin(user_id: int, config: Config) -> bool:
    return user_id in config.admin_ids


def format_remaining(expires_at: int | None) -> str:
    if expires_at is None:
        return "Cheksiz"
    rem = max(0, expires_at - int(time.time()))
    days = rem // 86400
    hours = (rem % 86400) // 3600
    return f"{days} kun {hours} soat"


async def send_vip_offer(message: Message, config: Config, reason: str | None = None) -> None:
    prefix = f"{reason}\n\n" if reason else ""
    text = (
        f"{prefix}"
        "✨ <b>VIP OBUNA TARIFLARI</b> ✨\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "• <b>1 kunlik:</b> <code>10 000 so'm</code>\n"
        "• <b>2 kunlik:</b> <code>15 000 so'm</code>\n"
        "• <b>7 kunlik:</b> <code>25 000 so'm</code>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "💳 <b>Karta:</b> <code>{card}</code>\n"
        "👤 <b>Egasi:</b> <b>{holder}</b>\n\n"
        "Quyidan kerakli tarifni tanlang — so'ng chek yuborasiz:"
    ).format(card=config.card_number, holder=config.card_holder)
    await message.answer(text, reply_markup=vip_plans_inline_kb())


async def build_channel_invite_text(bot: Bot, config: Config, user_id: int) -> str:
    if config.vip_channel_id:
        try:
            link = await bot.create_chat_invite_link(
                chat_id=config.vip_channel_id,
                member_limit=1,
                name=f"VIP_{user_id}",
            )
            return f"\n🔗 <b>VIP kanal havolasi:</b> {link.invite_link}"
        except Exception:
            pass
    if config.vip_channel_link:
        return f"\n🔗 <b>VIP kanal havolasi:</b> {config.vip_channel_link}"
    return ""


@router.message(CommandStart())
async def cmd_start(message: Message, db: Database, config: Config, state: FSMContext) -> None:
    await state.clear()
    user = message.from_user
    await db.upsert_user(user.id, user.username, user.full_name)
    vip, expires_at = await db.get_vip_status(user.id)
    has_access = vip or is_admin(user.id, config)

    greeting = (
        "⚡ <b>HARRY POTTER VIP KINOZAL</b> ⚡\n"
        "🟥🟨🟩🟦🟪 <i>Kod va fasl bo'yicha VIP platforma</i>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"Salom, <b>{user.full_name}</b>!\n"
    )

    if has_access:
        rem_text = "Admin (cheksiz)" if is_admin(user.id, config) else format_remaining(expires_at)
        await message.answer(
            greeting + f"✅ VIP faol (qolgan vaqt: <b>{rem_text}</b>). Kod (masalan: <code>10</code>) yuboring yoki fasl tanlang.",
            reply_markup=main_menu_kb(is_vip=True),
        )
        seasons = await db.list_seasons()
        if seasons:
            await message.answer("🎞 <b>Faslni tanlang:</b>", reply_markup=seasons_inline_kb(seasons))
    else:
        await message.answer(
            greeting + "🔒 Video kodlarini ochish uchun <b>VIP sotib oling</b>!",
            reply_markup=main_menu_kb(is_vip=False),
        )
        await send_vip_offer(message, config)


@router.message(Command("grant_vip"))
async def cmd_grant_vip(message: Message, db: Database, config: Config) -> None:
    if not is_admin(message.from_user.id, config):
        return
    parts = (message.text or "").split()
    if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
        await message.answer("Ishlatish: <code>/grant_vip USER_ID KUN</code> (masalan: <code>/grant_vip 123456 7</code>)")
        return
    target_id, days = int(parts[1]), int(parts[2])
    expires_at = await db.grant_vip_days(target_id, days)
    await message.answer(f"✅ <code>{target_id}</code> ga {days} kunlik VIP berildi ({format_remaining(expires_at)}).")


@router.message(Command("revoke_vip"))
async def cmd_revoke_vip(message: Message, db: Database, config: Config) -> None:
    if not is_admin(message.from_user.id, config):
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Ishlatish: <code>/revoke_vip USER_ID</code>")
        return
    target_id = int(parts[1])
    await db.revoke_vip(target_id)
    await message.answer(f"❌ <code>{target_id}</code> dan VIP olib tashlandi.")


@router.message(F.text.casefold().contains("poter"))
async def open_admin_panel(message: Message, config: Config, state: FSMContext) -> None:
    if not is_admin(message.from_user.id, config):
        return
    await state.clear()
    await message.answer(
        "🛠 <b>ADMIN PANEL</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "• <b>🎬 Video qo'shish</b> — kod (masalan: <code>10</code>), fasl, qism, belgi, nom, tavsif, video\n"
        "• <b>📊 Statistika</b> — foydalanuvchilar, faol VIP, videolar, kutilayotgan cheklar\n"
        "• <b>📢 Xabar yuborish</b> — barcha foydalanuvchilarga xabar",
        reply_markup=admin_panel_kb(),
    )


@router.message(F.text == "⬅️ Foydalanuvchi menyusi")
async def back_to_user_menu(message: Message, db: Database, config: Config, state: FSMContext) -> None:
    await state.clear()
    vip, _ = await db.get_vip_status(message.from_user.id)
    await message.answer("🏠 Asosiy menyu:", reply_markup=main_menu_kb(is_vip=vip or is_admin(message.from_user.id, config)))


@router.message(F.text == "📊 Statistika")
async def admin_stats(message: Message, db: Database, config: Config) -> None:
    if not is_admin(message.from_user.id, config):
        return
    users_cnt, vip_cnt, ep_cnt, pend_cnt = await db.stats()
    await message.answer(
        "📊 <b>BOT STATISTIKASI</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 Foydalanuvchilar: <b>{users_cnt}</b>\n"
        f"👑 Faol VIP: <b>{vip_cnt}</b>\n"
        f"🎬 Videolar (kodlar): <b>{ep_cnt}</b>\n"
        f"🧾 Kutilayotgan cheklar: <b>{pend_cnt}</b>"
    )


# --- Admin: Broadcast ---
@router.message(F.text == "📢 Xabar yuborish")
async def broadcast_start(message: Message, config: Config, state: FSMContext) -> None:
    if not is_admin(message.from_user.id, config):
        return
    await state.set_state(BroadcastStates.waiting_message)
    await message.answer("📢 Barcha foydalanuvchilarga yuboriladigan matnni kiriting:")


@router.message(BroadcastStates.waiting_message)
async def broadcast_send(message: Message, db: Database, state: FSMContext) -> None:
    text = message.text or ""
    await state.clear()
    if not text.strip():
        await message.answer("❌ Bo'sh xabar yuborilmaydi.", reply_markup=admin_panel_kb())
        return
    user_ids = await db.all_user_ids()
    sent = 0
    for uid in user_ids:
        try:
            await message.bot.send_message(uid, text)
            sent += 1
        except Exception:
            pass
    await message.answer(f"✅ Xabar {sent}/{len(user_ids)} foydalanuvchiga yuborildi.", reply_markup=admin_panel_kb())


# --- Admin: Add Episode Flow ---
@router.message(F.text == "🎬 Video qo'shish")
async def add_ep_start(message: Message, config: Config, state: FSMContext) -> None:
    if not is_admin(message.from_user.id, config):
        return
    await state.set_state(AddEpisodeStates.waiting_code)
    await message.answer("1️⃣ Video <b>kodini</b> kiriting (masalan: <code>10</code>):")


@router.message(AddEpisodeStates.waiting_code)
async def add_ep_code(message: Message, state: FSMContext) -> None:
    code = (message.text or "").strip().lower()
    if not code:
        await message.answer("❌ Kod bo'sh bo'lmasligi kerak.")
        return
    await state.update_data(code=code)
    await state.set_state(AddEpisodeStates.waiting_season)
    await message.answer("2️⃣ <b>Fasl raqamini</b> kiriting (masalan: <code>1</code>):")


@router.message(AddEpisodeStates.waiting_season)
async def add_ep_season(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if not raw.isdigit() or int(raw) < 1:
        await message.answer("❌ Musbat son kiriting.")
        return
    await state.update_data(season=int(raw))
    await state.set_state(AddEpisodeStates.waiting_episode)
    await message.answer("3️⃣ <b>Qism raqamini</b> kiriting (masalan: <code>1</code>):")


@router.message(AddEpisodeStates.waiting_episode)
async def add_ep_episode(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    if not raw.isdigit() or int(raw) < 1:
        await message.answer("❌ Musbat son kiriting.")
        return
    await state.update_data(episode=int(raw))
    await state.set_state(AddEpisodeStates.waiting_badge)
    await message.answer("4️⃣ <b>Rangli belgi (emoji)</b> yuboring (masalan: 🟥, 🟨, 🟩, 🟦, ⚡):")


@router.message(AddEpisodeStates.waiting_badge)
async def add_ep_badge(message: Message, state: FSMContext) -> None:
    badge = (message.text or "").strip()[:8] or "⚡"
    await state.update_data(badge=badge)
    await state.set_state(AddEpisodeStates.waiting_title)
    await message.answer("5️⃣ Video <b>nomini</b> yozing:")


@router.message(AddEpisodeStates.waiting_title)
async def add_ep_title(message: Message, state: FSMContext) -> None:
    title = (message.text or "").strip()
    if not title:
        await message.answer("❌ Nom bo'sh bo'lmasligi kerak.")
        return
    await state.update_data(title=title)
    await state.set_state(AddEpisodeStates.waiting_description)
    await message.answer("6️⃣ Video <b>tavsifini</b> yozing:")


@router.message(AddEpisodeStates.waiting_description)
async def add_ep_desc(message: Message, state: FSMContext) -> None:
    desc = (message.text or "").strip()
    if not desc:
        await message.answer("❌ Tavsif bo'sh bo'lmasligi kerak.")
        return
    await state.update_data(description=desc)
    await state.set_state(AddEpisodeStates.waiting_video)
    await message.answer("7️⃣ Endi <b>videoni</b> yuboring:")


@router.message(AddEpisodeStates.waiting_video, F.video)
async def add_ep_video(message: Message, db: Database, state: FSMContext) -> None:
    data = await state.get_data()
    await db.add_or_update_episode(
        code=data["code"],
        season=data["season"],
        episode=data["episode"],
        title=data["title"],
        description=data["description"],
        badge=data["badge"],
        file_id=message.video.file_id,
    )
    await state.clear()
    await message.answer(
        "✅ <b>Video saqlandi!</b>\n"
        f"🔢 Kod: <code>{data['code']}</code>\n"
        f"{data['badge']} <b>Harry Potter {data['season']}-fasl {data['episode']}-qism · {data['title']}</b>",
        reply_markup=admin_panel_kb(),
    )


@router.message(AddEpisodeStates.waiting_video)
async def add_ep_video_invalid(message: Message) -> None:
    await message.answer("❌ Iltimos, faqat <b>video</b> fayl yuboring.")


# --- User Menu ---
@router.message(F.text == "💎 VIP sotib olish")
async def menu_vip_buy(message: Message, config: Config) -> None:
    await send_vip_offer(message, config)


@router.message(F.text == "👑 VIP holatim")
async def menu_vip_status(message: Message, db: Database, config: Config) -> None:
    if is_admin(message.from_user.id, config):
        await message.answer("👑 Sizda <b>Admin VIP</b> (cheksiz) faol.")
        return
    vip, expires_at = await db.get_vip_status(message.from_user.id)
    if vip:
        await message.answer(f"👑 VIP faol! Qolgan vaqt: <b>{format_remaining(expires_at)}</b>.")
    else:
        await send_vip_offer(message, config, reason="🔒 VIP muddati tugagan yoki faol emas.")


@router.message(F.text == "🔢 Kod orqali video")
async def menu_code_prompt(message: Message) -> None:
    await message.answer("🔢 Video kodini yuboring (masalan: <code>10</code>).")


@router.message(F.text == "ℹ️ Yordam")
async def menu_help(message: Message, config: Config) -> None:
    await message.answer(
        "ℹ️ <b>YORDAM</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "• 1 kunlik — 10 000 so'm\n"
        "• 2 kunlik — 15 000 so'm\n"
        "• 7 kunlik — 25 000 so'm\n"
        f"• Karta: <code>{config.card_number}</code> ({config.card_holder})\n"
        "• Kod yuborish: masalan <code>10</code>"
    )


@router.message(F.text == "⚡ Harry Potter fasllar")
async def menu_seasons(message: Message, db: Database, config: Config) -> None:
    vip, _ = await db.get_vip_status(message.from_user.id)
    if not (vip or is_admin(message.from_user.id, config)):
        await send_vip_offer(message, config, reason="🔒 Fasllarni ko'rish uchun VIP sotib oling!")
        return
    seasons = await db.list_seasons()
    if not seasons:
        await message.answer("ℹ️ Hozircha videolar qo'shilmagan.")
        return
    await message.answer("🎞 <b>Harry Potter fasllari:</b>", reply_markup=seasons_inline_kb(seasons))


# --- Plan Selection & Receipt ---
@router.callback_query(F.data.startswith("plan:"))
async def cb_select_plan(call: CallbackQuery, config: Config, state: FSMContext) -> None:
    plan_key = call.data.split(":")[1]
    plan = VIP_PLANS.get(plan_key)
    if not plan:
        await call.answer("Noto'g'ri tarif.", show_alert=True)
        return
    label, _, price = plan
    await state.update_data(plan_key=plan_key)
    await state.set_state(ReceiptStates.waiting_receipt)
    await call.answer()
    await call.message.answer(
        f"💳 <b>{label} VIP ({price:,} so'm)</b>\n"
        f"Karta: <code>{config.card_number}</code> ({config.card_holder})\n\n"
        "To'lov cheki (rasm yoki fayl)ni shu yerga yuboring:"
    )


@router.message(ReceiptStates.waiting_receipt, F.photo | F.document)
async def receive_receipt(message: Message, db: Database, config: Config, state: FSMContext) -> None:
    data = await state.get_data()
    plan_key = data.get("plan_key", "1d")
    label, _, price = VIP_PLANS.get(plan_key, VIP_PLANS["1d"])

    if message.photo:
        file_id = message.photo[-1].file_id
        receipt_type = "photo"
    else:
        file_id = message.document.file_id
        receipt_type = "document"

    user = message.from_user
    req_id = await db.create_payment_request(user.id, plan_key, file_id, receipt_type)
    await state.clear()

    await message.answer(
        f"✅ <b>Chek #{req_id} qabul qilindi!</b>\n"
        f"📦 Tarif: <b>{label} ({price:,} so'm)</b>\n"
        "⏳ Admin tekshirib, tasdiqlagach sizga kanal havolasi yuboriladi."
    )

    caption = (
        f"🧾 <b>YANGI VIP CHEK #{req_id}</b>\n"
        f"👤 {user.full_name} (<code>{user.id}</code>) @{user.username or 'yoq'}\n"
        f"📦 Tarif: <b>{label} — {price:,} so'm</b>"
    )
    kb = payment_review_kb(req_id, user.id, plan_key)
    for admin_id in config.admin_ids:
        try:
            if receipt_type == "photo":
                await message.bot.send_photo(admin_id, file_id, caption=caption, reply_markup=kb)
            else:
                await message.bot.send_document(admin_id, file_id, caption=caption, reply_markup=kb)
        except Exception:
            pass


@router.message(ReceiptStates.waiting_receipt)
async def receipt_invalid(message: Message) -> None:
    await message.answer("❌ Iltimos, chekni <b>rasm</b> yoki <b>fayl</b> ko'rinishida yuboring.")


@router.callback_query(F.data.startswith("pay:"))
async def cb_review_payment(call: CallbackQuery, db: Database, config: Config) -> None:
    if not is_admin(call.from_user.id, config):
        await call.answer("Faqat admin uchun!", show_alert=True)
        return

    _, action, req_id_str, user_id_str, plan_key = call.data.split(":")
    req_id = int(req_id_str)
    target_user_id = int(user_id_str)

    req = await db.get_payment_request(req_id)
    if not req or req[5] != "pending":
        await call.answer("Bu chek allaqachon ko'rib chiqilgan.", show_alert=True)
        return

    if action == "approve":
        label, days, _ = VIP_PLANS.get(plan_key, VIP_PLANS["1d"])
        expires_at = await db.grant_vip_days(target_user_id, days)
        await db.review_payment_request(req_id, "approved", call.from_user.id)
        await call.answer("VIP tasdiqlandi!", show_alert=True)
        await call.message.edit_caption(
            caption=(call.message.caption or "") + f"\n\n✅ <b>TASDIQLANDI ({label})</b>"
        )
        invite_text = await build_channel_invite_text(call.bot, config, target_user_id)
        try:
            await call.bot.send_message(
                target_user_id,
                "🎉 <b>Sizni admin qabul qildi!</b>\n"
                f"👑 Tarif: <b>{label}</b> (amal qilish: <b>{format_remaining(expires_at)}</b>)"
                f"{invite_text}\n\n"
                "Endi video kodini (masalan: <code>10</code>) yuboring yoki fasl tanlang.",
                reply_markup=main_menu_kb(is_vip=True),
            )
        except Exception:
            pass
    else:
        await db.review_payment_request(req_id, "rejected", call.from_user.id)
        await call.answer("Rad etildi.", show_alert=True)
        await call.message.edit_caption(
            caption=(call.message.caption or "") + "\n\n❌ <b>RAD ETILDI</b>"
        )
        try:
            await call.bot.send_message(
                target_user_id,
                "❌ <b>Chek rad etildi.</b> Qayta tekshirib, to'g'ri chek yuboring.",
            )
        except Exception:
            pass


# --- Seasons & Episodes ---
@router.callback_query(F.data == "seasons:back")
async def cb_seasons_back(call: CallbackQuery, db: Database, config: Config) -> None:
    vip, _ = await db.get_vip_status(call.from_user.id)
    if not (vip or is_admin(call.from_user.id, config)):
        await call.answer("VIP sotib oling!", show_alert=True)
        return
    await call.answer()
    seasons = await db.list_seasons()
    await call.message.edit_text("🎞 <b>Harry Potter fasllari:</b>", reply_markup=seasons_inline_kb(seasons))


@router.callback_query(F.data.startswith("season:"))
async def cb_season_select(call: CallbackQuery, db: Database, config: Config) -> None:
    vip, _ = await db.get_vip_status(call.from_user.id)
    if not (vip or is_admin(call.from_user.id, config)):
        await call.answer("VIP sotib oling!", show_alert=True)
        await send_vip_offer(call.message, config)
        return
    await call.answer()
    season = int(call.data.split(":")[1])
    episodes = await db.list_episodes(season)
    if not episodes:
        await call.message.edit_text(f"ℹ️ {season}-faslda qismlar yo'q.")
        return
    await call.message.edit_text(
        f"⚡ <b>Harry Potter {season}-fasl</b> — qismni tanlang:",
        reply_markup=episodes_inline_kb(season, episodes),
    )


@router.callback_query(F.data.startswith("ep:"))
async def cb_episode_play(call: CallbackQuery, db: Database, config: Config) -> None:
    vip, _ = await db.get_vip_status(call.from_user.id)
    if not (vip or is_admin(call.from_user.id, config)):
        await call.answer("VIP sotib oling!", show_alert=True)
        await send_vip_offer(call.message, config)
        return
    ep = await db.get_episode_by_id(int(call.data.split(":")[1]))
    if not ep:
        await call.answer("Video topilmadi.", show_alert=True)
        return
    await call.answer()
    _, code, season, episode, title, description, badge, file_id = ep
    await call.message.answer_video(
        video=file_id,
        caption=(
            f"{badge} <b>Harry Potter {season}-fasl {episode}-qism</b>\n"
            f"🎬 <b>Nom:</b> {title} [<code>{code}</code>]\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"📝 {description}"
        ),
    )


# --- Code Lookup (must stay last) ---
@router.message(F.text)
async def lookup_by_code(message: Message, db: Database, config: Config) -> None:
    code = (message.text or "").strip().lower()
    if not code or code.startswith("/"):
        return

    vip, _ = await db.get_vip_status(message.from_user.id)
    if not (vip or is_admin(message.from_user.id, config)):
        await send_vip_offer(
            message,
            config,
            reason=f"🔒 <code>{code}</code> kodli videoni ko'rish uchun <b>VIP sotib oling</b>!",
        )
        return

    ep = await db.get_episode_by_code(code)
    if not ep:
        await message.answer(f"❌ <code>{code}</code> kodi bo'yicha video topilmadi.")
        return

    _, ep_code, season, episode, title, description, badge, file_id = ep
    await message.answer_video(
        video=file_id,
        caption=(
            f"{badge} <b>Harry Potter {season}-fasl {episode}-qism</b>\n"
            f"🎬 <b>Nom:</b> {title} [<code>{ep_code}</code>]\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"📝 {description}"
        ),
    )
async def start_web_server() -> web.AppRunner:
    app = web.Application()
    base_dir = os.path.dirname(os.path.abspath(__file__))

    async def index(_request):
        return web.FileResponse(os.path.join(base_dir, "index.html"))

    async def style(_request):
        return web.FileResponse(os.path.join(base_dir, "style.css"))

    app.router.add_get("/", index)
    app.router.add_get("/style.css", style)

    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 8080))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    logging.info(f"Web server {port}-portda ishga tushdi")
    return runner


# ============= MAIN =============
# ============= MAIN =============
async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
    config = load_config()

    db = Database(config.db_path)
    await db.init()

    bot = Bot(
        token=config.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    runner = await start_web_server()
    heartbeat_task = asyncio.create_task(heartbeat_loop(bot))
    try:
        await dp.start_polling(bot, db=db, config=config)
    finally:
        heartbeat_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat_task
        await runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())