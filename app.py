#!/usr/bin/env python3
# DOOZ IRAN
# Python 3.13
# python-telegram-bot==22.5
# aiohttp==3.13.2

import os
import json
import hmac
import hashlib
import random
import logging
import secrets
import asyncio
from urllib.parse import parse_qsl
from pathlib import Path
from datetime import datetime, timezone

from aiohttp import web
from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    WebAppInfo,
)
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("DOOZ-IRAN")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "795468583"))
DATA_FILE = Path(os.getenv("DATA_FILE", "/home/container/users_data.json"))

WEB_HOST = os.getenv("WEB_HOST", "0.0.0.0")
WEB_PORT = int(os.getenv("SERVER_PORT", "26848"))
WEB_APP_URL = os.getenv("WEB_APP_URL", "").strip()

DB = {
    "users": {},
    "settings": {"enabled": True},
    "next_order": 1,
    "blocked": [],
    "rooms": {},
    "games": {},
    "code_map": {},
    "next_code": 1,
}

GAMES: dict[str, dict] = {}
GAME_MSGS: dict[str, dict[int, int]] = {}
PENDING: dict[int, str] = {}
WS_CLIENTS: dict[str, set[web.WebSocketResponse]] = {}
DB_LOCK = asyncio.Lock()

WIN_LINES = [
    (0, 1, 2), (3, 4, 5), (6, 7, 8),
    (0, 3, 6), (1, 4, 7), (2, 5, 8),
    (0, 4, 8), (2, 4, 6),
]


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def key(uid: int | str) -> str:
    return str(uid)


def save_db_unlocked() -> None:
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    temp = DATA_FILE.with_suffix(".tmp")
    with temp.open("w", encoding="utf-8") as f:
        json.dump(DB, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    temp.replace(DATA_FILE)


def load_db() -> None:
    if DATA_FILE.exists():
        with DATA_FILE.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            DB.update(data)

    for name, default in {
        "users": {},
        "settings": {"enabled": True},
        "next_order": 1,
        "blocked": [],
        "rooms": {},
        "games": {},
        "code_map": {},
        "next_code": 1,
    }.items():
        DB.setdefault(name, default)

    DB["settings"].setdefault("enabled", True)
    DB["code_map"] = {}

    admin_key = key(ADMIN_ID)
    max_order = 0

    for uid_str, user in DB["users"].items():
        user.setdefault("id", int(uid_str))
        user.setdefault("name", "بازیکن")
        user.setdefault("username", "")
        user.setdefault("score", 0)
        user.setdefault("wins", 0)
        user.setdefault("losses", 0)
        user.setdefault("draws", 0)
        user.setdefault("games", 0)
        user.setdefault("joined_at", now())
        user.setdefault("restricted", False)
        user.setdefault("banned", False)
        user.setdefault("referrals", 0)
        user.setdefault("referred_by", None)

        if uid_str == admin_key:
            user["order"] = 1
            user["code_num"] = 1
            user["code"] = "1"
        else:
            user.setdefault("order", int(user.get("code_num", 0)) or int(DB["next_order"]))
            if int(user["order"]) == 1:
                user["order"] = max(2, int(DB["next_order"]))
            user["code_num"] = int(user["order"])
            user["code"] = str(user["order"])

        user["id"] = int(user["id"])
        user["order"] = int(user["order"])
        max_order = max(max_order, user["order"])
        DB["code_map"][str(user["code"]).upper()] = uid_str

    DB["next_order"] = max(
        int(DB["next_order"]),
        max_order + 1,
        2 if admin_key in DB["users"] else 1,
    )
    DB["next_code"] = DB["next_order"]

    if not isinstance(DB["rooms"], dict):
        DB["rooms"] = {}
    if not isinstance(DB["games"], dict):
        DB["games"] = {}
    if not isinstance(DB["blocked"], list):
        DB["blocked"] = []

    GAMES.clear()
    for gid, game in DB["games"].items():
        if not game.get("ended"):
            GAMES[gid] = game

    save_db_unlocked()


def get_user(uid: int | str) -> dict | None:
    return DB["users"].get(key(uid))


async def ensure_user(tg) -> dict:
    async with DB_LOCK:
        uid = key(tg.id)
        is_owner = int(tg.id) == ADMIN_ID

        if uid not in DB["users"]:
            if is_owner:
                order = 1
            else:
                order = max(2, int(DB["next_order"]))
                while str(order) in DB["code_map"]:
                    order += 1
                DB["next_order"] = order + 1
                DB["next_code"] = DB["next_order"]

            code = str(order)
            user = {
                "id": tg.id,
                "code_num": order,
                "name": tg.full_name or "بازیکن",
                "username": tg.username or "",
                "score": 0,
                "wins": 0,
                "losses": 0,
                "draws": 0,
                "games": 0,
                "banned": False,
                "code": code,
                "order": order,
                "joined_at": now(),
                "restricted": False,
                "referrals": 0,
                "referred_by": None,
            }
            DB["users"][uid] = user
            DB["code_map"][code] = uid
        else:
            user = DB["users"][uid]
            user["name"] = tg.full_name or "بازیکن"
            user["username"] = tg.username or ""
            if is_owner:
                user["order"] = 1
                user["code_num"] = 1
                user["code"] = "1"
                DB["code_map"]["1"] = uid

        save_db_unlocked()
        return DB["users"][uid]


def is_admin(uid: int) -> bool:
    return int(uid) == ADMIN_ID


def is_blocked(uid: int) -> bool:
    user = get_user(uid)
    return (
        int(uid) in [int(x) for x in DB["blocked"]]
        or bool(user and (user.get("restricted") or user.get("banned")))
    )


def enabled() -> bool:
    return bool(DB["settings"].get("enabled", True))


def active_game(uid: int) -> bool:
    return any(
        not game.get("ended") and int(uid) in [int(x) for x in game["players"].values()]
        for game in GAMES.values()
    )


def verify_init_data(init_data: str) -> dict | None:
    if not init_data or not BOT_TOKEN:
        return None
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = pairs.pop("hash", None)
    if not received_hash:
        return None
    check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode("utf-8"), hashlib.sha256).digest()
    computed_hash = hmac.new(secret_key, check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(computed_hash, received_hash):
        return None
    user_raw = pairs.get("user")
    if not user_raw:
        return None
    try:
        return json.loads(user_raw)
    except Exception:
        return None


def main_keyboard(uid: int) -> InlineKeyboardMarkup:
    rows = []
    if WEB_APP_URL:
        rows.append([
            InlineKeyboardButton(
                "🚀 باز کردن مینی‌اپ نئونی",
                web_app=WebAppInfo(url=WEB_APP_URL),
            )
        ])
    rows.extend([
        [InlineKeyboardButton("🤖 بازی با هوش مصنوعی", callback_data="ai")],
        [
            InlineKeyboardButton("🌐 بازی آنلاین", callback_data="online"),
            InlineKeyboardButton("👤 پروفایل من", callback_data="profile"),
        ],
        [
            InlineKeyboardButton("🏆 رتبه‌بندی", callback_data="leaderboard"),
            InlineKeyboardButton("ℹ️ راهنما", callback_data="help"),
        ],
    ])
    if is_admin(uid):
        rows.append([InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin")])
    return InlineKeyboardMarkup(rows)


def back_keyboard(target: str = "home") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🔙 بازگشت", callback_data=target)]])


def winner(board: list[str]):
    for line in WIN_LINES:
        a, b, c = line
        if board[a] and board[a] == board[b] == board[c]:
            return board[a], line
    return None, None


def minimax(board: list[str], ai_turn: bool, depth: int = 0) -> int:
    w, _ = winner(board)
    if w == "O":
        return 10 - depth
    if w == "X":
        return depth - 10
    if all(board):
        return 0

    best = -100 if ai_turn else 100
    for i in range(9):
        if not board[i]:
            board[i] = "O" if ai_turn else "X"
            score = minimax(board, not ai_turn, depth + 1)
            board[i] = ""
            best = max(best, score) if ai_turn else min(best, score)
    return best


def ai_move(board: list[str]) -> int | None:
    if board.count("") == 9:
        return random.choice([0, 2, 4, 6, 8])
    best = -10000
    moves: list[int] = []
    for i in range(9):
        if not board[i]:
            board[i] = "O"
            score = minimax(board, False)
            board[i] = ""
            if score > best:
                best = score
                moves = [i]
            elif score == best:
                moves.append(i)
    return random.choice(moves) if moves else None


def board_keyboard(game: dict) -> InlineKeyboardMarkup:
    rows = []
    for r in range(3):
        row = []
        for c in range(3):
            i = r * 3 + c
            val = game["board"][i]
            mark = "🟥" if val == "X" else ("🟩" if val == "O" else "⬛")
            row.append(InlineKeyboardButton(mark, callback_data=f"move:{game['id']}:{i}"))
        rows.append(row)
    rows.append([InlineKeyboardButton("❌ خروج از بازی", callback_data=f"quit:{game['id']}")])
    return InlineKeyboardMarkup(rows)


def create_game(x_id: int, o_id: int, mode: str) -> dict:
    gid = secrets.token_hex(4).upper()
    game = {
        "id": gid,
        "mode": mode,
        "players": {"X": int(x_id), "O": int(o_id)},
        "board": [""] * 9,
        "turn": int(x_id),
        "ended": False,
        "stats_done": False,
        "created_at": now(),
        "result_text": "",
    }
    GAMES[gid] = game
    GAME_MSGS[gid] = {}
    if mode == "online":
        DB["games"][gid] = game
        save_db_unlocked()
    return game


def finish_stats(game: dict, result: str) -> None:
    if game.get("stats_done"):
        return
    game["stats_done"] = True

    x = get_user(game["players"]["X"])
    o = get_user(game["players"]["O"])
    if not x:
        return

    x["games"] += 1
    if game["mode"] == "ai":
        if result == "X":
            x["wins"] += 1
            x["score"] += 10
            game["result_text"] = "🏆 شما برنده شدید!"
        elif result == "O":
            x["losses"] += 1
            x["score"] = max(0, x["score"] - 3)
            game["result_text"] = "🤖 هوش مصنوعی برنده شد."
        else:
            x["draws"] += 1
            x["score"] += 2
            game["result_text"] = "🤝 بازی مساوی شد."
        save_db_unlocked()
        return

    if not o:
        return

    o["games"] += 1
    if result == "X":
        x["wins"] += 1
        x["score"] += 10
        o["losses"] += 1
        o["score"] = max(0, o["score"] - 3)
        game["result_text"] = f"🏆 {x['name']} برنده شد!"
    elif result == "O":
        o["wins"] += 1
        o["score"] += 10
        x["losses"] += 1
        x["score"] = max(0, x["score"] - 3)
        game["result_text"] = f"🏆 {o['name']} برنده شد!"
    else:
        x["draws"] += 1
        o["draws"] += 1
        x["score"] += 2
        o["score"] += 2
        game["result_text"] = "🤝 بازی مساوی شد."
    save_db_unlocked()


def status_text(game: dict) -> str:
    x = get_user(game["players"]["X"])
    o = get_user(game["players"]["O"])
    xn = x["name"] if x else "بازیکن 🟥"
    on = o["name"] if o else "هوش مصنوعی"

    if game["ended"]:
        return f"🎮 بازی تمام شد\n\n🟥 {xn}\n🟩 {on}\n\n{game['result_text']}"

    current = get_user(game["turn"])
    turn_name = current["name"] if current else "بازیکن"
    return f"🎮 بازی دوز ایران\n\n🟥 X: {xn}\n🟩 O: {on}\n\nنوبت: {turn_name}"


def game_payload(game: dict) -> dict:
    return {
        "type": "state",
        "game": {
            "id": game["id"],
            "board": game["board"],
            "turn": game["turn"],
            "players": game["players"],
            "ended": game["ended"],
            "result_text": game["result_text"],
        },
    }


async def ws_broadcast(gid: str, payload: dict) -> None:
    clients = WS_CLIENTS.get(gid, set())
    dead = set()
    for ws in clients:
        try:
            await ws.send_json(payload)
        except Exception:
            dead.add(ws)
    clients.difference_update(dead)


async def apply_move(gid: str, uid: int, pos: int) -> bool:
    async with DB_LOCK:
        game = GAMES.get(gid)
        if (
            not game
            or game.get("ended")
            or uid != game["turn"]
            or pos not in range(9)
            or game["board"][pos]
        ):
            return False

        mark = "X" if game["players"]["X"] == uid else "O"
        game["board"][pos] = mark
        w, _ = winner(game["board"])

        if w:
            game["ended"] = True
            finish_stats(game, w)
        elif all(game["board"]):
            game["ended"] = True
            finish_stats(game, "D")
        else:
            game["turn"] = game["players"]["O"] if mark == "X" else game["players"]["X"]

        if game["mode"] == "online":
            DB["games"][gid] = game
            save_db_unlocked()

    await ws_broadcast(gid, game_payload(game))
    return True


def home_text(user: dict) -> str:
    return (
        f"سلام {user['name']} 👋\n"
        "به ربات دوز ایران خوش آمدی.\n\n"
        f"کد بازیکن: #{user['code']}\n"
        f"شماره ثبت‌نام: {user['order']}"
    )


async def send_game(context: ContextTypes.DEFAULT_TYPE, game: dict) -> None:
    gid = game["id"]
    msg_map = GAME_MSGS.setdefault(gid, {})
    markup = board_keyboard(game) if not game["ended"] else back_keyboard()
    text = status_text(game)

    for player_id in game["players"].values():
        if player_id == -1:
            continue
        mid = msg_map.get(player_id)
        try:
            if mid:
                await context.bot.edit_message_text(
                    chat_id=player_id,
                    message_id=mid,
                    text=text,
                    reply_markup=markup,
                )
            else:
                sent = await context.bot.send_message(
                    chat_id=player_id,
                    text=text,
                    reply_markup=markup,
                )
                msg_map[player_id] = sent.message_id
        except Exception:
            try:
                sent = await context.bot.send_message(
                    chat_id=player_id,
                    text=text,
                    reply_markup=markup,
                )
                msg_map[player_id] = sent.message_id
            except Exception:
                log.exception("Game update failed")


async def join_room(uid: int, code: str, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    async with DB_LOCK:
        room = DB["rooms"].get(code)
        if not room:
            await update.message.reply_text("❌ کد اتاق معتبر نیست.")
            return
        host = int(room["host"])
        if host == uid:
            await update.message.reply_text("نمی‌توانی وارد اتاق خودت شوی.")
            return
        target = room.get("target")
        if target is not None and int(target) != uid:
            await update.message.reply_text("⛔ این اتاق مخصوص بازیکن دیگری است.")
            return
        if is_blocked(host) or is_blocked(uid):
            await update.message.reply_text("⛔ یکی از بازیکنان محدود شده است.")
            return
        if active_game(uid) or active_game(host):
            await update.message.reply_text("یکی از بازیکنان بازی فعال دارد.")
            return
        if not get_user(host):
            await update.message.reply_text("سازنده اتاق پیدا نشد.")
            return

        del DB["rooms"][code]
        game = create_game(host, uid, "online")
        save_db_unlocked()

    await update.message.reply_text("✅ وارد بازی شدی؛ شما 🟩 O هستی.")
    await send_game(context, game)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    tg = update.effective_user
    if not tg or not update.message:
        return
    if is_blocked(tg.id):
        await update.message.reply_text("⛔ دسترسی مسدود است.")
        return
    if not enabled() and not is_admin(tg.id):
        await update.message.reply_text("⏸ ربات موقتاً غیرفعال است.")
        return

    user = await ensure_user(tg)

    if context.args:
        arg = context.args[0]
        if arg.startswith("room_"):
            await join_room(tg.id, arg[5:], update, context)
            return
        if arg.startswith("ref_"):
            code = arg[4:].upper()
            ref_id = DB["code_map"].get(code)
            if ref_id and ref_id != key(tg.id) and not user.get("referred_by"):
                async with DB_LOCK:
                    user["referred_by"] = int(ref_id)
                    ref = get_user(int(ref_id))
                    if ref:
                        ref["referrals"] += 1
                        ref["score"] += 5
                    save_db_unlocked()

    await update.message.reply_text(home_text(user), reply_markup=main_keyboard(tg.id))


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "📘 راهنمای دوز ایران\n\n"
        "🤖 بازی هوش مصنوعی: بازی با کامپیوتر\n"
        "🌐 بازی آنلاین: بازی با دوست\n\n"
        "🟥 X شروع‌کننده است.\n"
        "سه علامت متوالی برنده است.\n"
        "مساوی: پر شدن صفحه بدون برنده."
    )


async def callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    uid = q.from_user.id
    data = q.data or ""
    await q.answer()

    if is_blocked(uid):
        await q.edit_message_text("⛔ دسترسی مسدود است.")
        return
    if not get_user(uid):
        await ensure_user(q.from_user)
    if not enabled() and not is_admin(uid):
        await q.answer("ربات غیرفعال است.", show_alert=True)
        return

    if data == "home":
        await q.edit_message_text(home_text(get_user(uid)), reply_markup=main_keyboard(uid))
        return
    if data == "help":
        await q.edit_message_text(
            "📘 در هر نوبت یک خانه خالی را انتخاب کن.\nسه علامت در یک ردیف، ستون یا قطر برنده است.",
            reply_markup=back_keyboard(),
        )
        return
    if data == "profile":
        u = get_user(uid)
        bot = await context.bot.get_me()
        link = f"https://t.me/{bot.username}?start=ref_{u['code']}"
        await q.edit_message_text(
            f"👤 {u['name']}\n\nکد: #{u['code']}\nامتیاز: {u['score']}\n"
            f"بازی‌ها: {u['games']}\nبرد: {u['wins']}\nباخت: {u['losses']}\n"
            f"مساوی: {u['draws']}\nدعوت‌ها: {u['referrals']}\n\nلینک دعوت:\n{link}",
            reply_markup=back_keyboard(),
        )
        return
    if data == "leaderboard":
        users = sorted(
            DB["users"].values(),
            key=lambda u: (u.get("score", 0), u.get("wins", 0)),
            reverse=True,
        )[:10]
        lines = ["🏆 ۱۰ بازیکن برتر\n"]
        for i, user in enumerate(users, 1):
            lines.append(f"{i}. {user['name']} (#{user['code']}) — {user['score']} امتیاز")
        await q.edit_message_text("\n".join(lines), reply_markup=back_keyboard())
        return
    if data == "ai":
        if active_game(uid):
            await q.answer("بازی فعال داری.", show_alert=True)
            return
        game = create_game(uid, -1, "ai")
        GAME_MSGS[game["id"]][uid] = q.message.message_id
        await q.edit_message_text(
            status_text(game),
            reply_markup=board_keyboard(game),
        )
        return
    if data == "online":
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ ساخت اتاق", callback_data="create_room")],
            [InlineKeyboardButton("🔑 ورود با کد", callback_data="enter_room")],
            [InlineKeyboardButton("👤 بازی با کد بازیکن", callback_data="player_code")],
            [InlineKeyboardButton("🔙 بازگشت", callback_data="home")],
        ])
        await q.edit_message_text("🌐 بازی آنلاین", reply_markup=kb)
        return
    if data == "create_room":
        if active_game(uid):
            await q.answer("بازی فعال داری.", show_alert=True)
            return
        async with DB_LOCK:
            code = str(random.randint(100000, 999999))
            while code in DB["rooms"]:
                code = str(random.randint(100000, 999999))
            DB["rooms"][code] = {"host": uid, "created_at": now()}
            save_db_unlocked()
        bot = await context.bot.get_me()
        link = f"https://t.me/{bot.username}?start=room_{code}"
        await q.edit_message_text(
            f"✅ اتاق ساخته شد.\n\nکد: {code}\n\nلینک:\n{link}",
            reply_markup=back_keyboard("online"),
        )
        return
    if data in ("enter_room", "player_code"):
        context.user_data["awaiting"] = data
        msg = "کد ۶ رقمی اتاق را ارسال کن." if data == "enter_room" else "کد بازیکن دوستت را ارسال کن."
        await q.edit_message_text(msg, reply_markup=back_keyboard("online"))
        return
    if data.startswith("inv_dec:"):
        code = data.split(":", 1)[1]
        async with DB_LOCK:
            room = DB["rooms"].pop(code, None)
            save_db_unlocked()
        await q.edit_message_text("❌ درخواست بازی رد شد.")
        if room:
            try:
                await context.bot.send_message(int(room["host"]), "❌ حریف درخواست بازی را رد کرد.")
            except Exception:
                pass
        return
    if data.startswith("inv_acc:"):
        code = data.split(":", 1)[1]
        async with DB_LOCK:
            room = DB["rooms"].get(code)
            if not room:
                await q.edit_message_text("❌ این دعوت منقضی شده است.")
                return
            host = int(room["host"])
            if active_game(uid) or active_game(host):
                await q.edit_message_text("⚠️ یکی از بازیکنان بازی فعال دارد.")
                return
            del DB["rooms"][code]
            game = create_game(host, uid, "online")
            save_db_unlocked()
        await q.edit_message_text("✅ بازی شروع شد؛ شما 🟩 O هستید.")
        await send_game(context, game)
        return
    if data.startswith("move:"):
        _, gid, pos_s = data.split(":")
        pos = int(pos_s)
        game = GAMES.get(gid)
        if not game or game["ended"] or uid not in game["players"].values():
            await q.answer("بازی فعال نیست.", show_alert=True)
            return
        if game["mode"] == "ai":
            if uid != game["turn"] or pos not in range(9) or game["board"][pos]:
                await q.answer("حرکت نامعتبر است.", show_alert=True)
                return
            game["board"][pos] = "X"
            w, _ = winner(game["board"])
            if w:
                game["ended"] = True
                finish_stats(game, w)
            elif all(game["board"]):
                game["ended"] = True
                finish_stats(game, "D")
            else:
                ai_pos = ai_move(game["board"])
                if ai_pos is not None:
                    game["board"][ai_pos] = "O"
                w, _ = winner(game["board"])
                if w:
                    game["ended"] = True
                    finish_stats(game, w)
                elif all(game["board"]):
                    game["ended"] = True
                    finish_stats(game, "D")
            await q.edit_message_text(
                status_text(game),
                reply_markup=board_keyboard(game) if not game["ended"] else back_keyboard(),
            )
        else:
            if await apply_move(gid, uid, pos):
                GAME_MSGS.setdefault(gid, {})[uid] = q.message.message_id
                await send_game(context, game)
            else:
                await q.answer("حرکت نامعتبر است.", show_alert=True)
        return
    if data.startswith("quit:"):
        gid = data.split(":")[1]
        game = GAMES.get(gid)
        if game and uid in game["players"].values():
            async with DB_LOCK:
                game["ended"] = True
                game["result_text"] = "بازی با خروج بازیکن متوقف شد."
                DB["games"][gid] = game
                save_db_unlocked()
            await send_game(context, game)
        await q.edit_message_text("از بازی خارج شدی.", reply_markup=main_keyboard(uid))
        return
    if data == "admin" and is_admin(uid):
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("📊 وضعیت", callback_data="admin_status")],
            [InlineKeyboardButton("🔄 روشن / خاموش", callback_data="admin_toggle")],
            [InlineKeyboardButton("➕ افزایش امتیاز", callback_data="admin_score")],
            [InlineKeyboardButton("♻️ صفر کردن آمار", callback_data="admin_reset")],
            [InlineKeyboardButton("🚫 محدودیت", callback_data="admin_restrict")],
            [InlineKeyboardButton("🔙 بازگشت", callback_data="home")],
        ])
        await q.edit_message_text("⚙️ پنل مدیریت", reply_markup=kb)
        return
    if data.startswith("admin_") and not is_admin(uid):
        return
    if data == "admin_status":
        await q.edit_message_text(
            f"کاربران: {len(DB['users'])}\nبازی‌های فعال: {sum(not g['ended'] for g in GAMES.values())}\nاتاق‌ها: {len(DB['rooms'])}",
            reply_markup=back_keyboard("admin"),
        )
        return
    if data == "admin_toggle":
        async with DB_LOCK:
            DB["settings"]["enabled"] = not enabled()
            save_db_unlocked()
        await q.edit_message_text(f"ربات {'روشن' if enabled() else 'خاموش'} شد.", reply_markup=back_keyboard("admin"))
        return
    if data in ("admin_score", "admin_reset", "admin_restrict"):
        PENDING[uid] = data
        prompts = {
            "admin_score": "شناسه تلگرام و مقدار امتیاز را بفرست.\nمثال: 123456789 10",
            "admin_reset": "شناسه عددی تلگرام را بفرست.",
            "admin_restrict": "شناسه عددی تلگرام را بفرست.",
        }
        await q.edit_message_text(prompts[data])


async def text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    text = (update.message.text or "").strip()
    if is_blocked(uid):
        await update.message.reply_text("⛔ دسترسی مسدود است.")
        return

    if is_admin(uid) and uid in PENDING:
        action = PENDING.pop(uid)
        try:
            async with DB_LOCK:
                if action == "admin_score":
                    target_s, amount_s = text.split(maxsplit=1)
                    user = get_user(int(target_s))
                    if not user:
                        raise ValueError()
                    user["score"] = max(0, user["score"] + int(amount_s))
                elif action == "admin_reset":
                    user = get_user(int(text))
                    if not user:
                        raise ValueError()
                    for field in ("score", "wins", "losses", "draws", "games"):
                        user[field] = 0
                elif action == "admin_restrict":
                    target = int(text)
                    user = get_user(target)
                    if not user:
                        raise ValueError()
                    user["restricted"] = not user.get("restricted", False)
                    if user["restricted"] and target not in DB["blocked"]:
                        DB["blocked"].append(target)
                    elif not user["restricted"]:
                        DB["blocked"] = [x for x in DB["blocked"] if int(x) != target]
                save_db_unlocked()
            await update.message.reply_text("✅ عملیات انجام شد.")
        except Exception:
            await update.message.reply_text("❌ اطلاعات نامعتبر است.")
        return

    awaiting = context.user_data.get("awaiting")
    if awaiting == "enter_room":
        context.user_data.pop("awaiting", None)
        await join_room(uid, text, update, context)
        return
    if awaiting == "player_code":
        context.user_data.pop("awaiting", None)
        target_id = DB["code_map"].get(text.upper())
        if not target_id:
            await update.message.reply_text("❌ کد بازیکن پیدا نشد.")
            return
        target_id = int(target_id)
        if target_id == uid or active_game(uid) or active_game(target_id) or is_blocked(target_id):
            await update.message.reply_text("امکان ساخت درخواست وجود ندارد.")
            return
        async with DB_LOCK:
            code = str(random.randint(100000, 999999))
            while code in DB["rooms"]:
                code = str(random.randint(100000, 999999))
            DB["rooms"][code] = {"host": uid, "created_at": now(), "target": target_id}
            save_db_unlocked()
        await update.message.reply_text(f"درخواست بازی ساخته شد.\nکد اتاق: {code}")
        sender = get_user(uid)
        invite_kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ قبول بازی", callback_data=f"inv_acc:{code}"),
                InlineKeyboardButton("❌ رد کردن", callback_data=f"inv_dec:{code}"),
            ]
        ])
        try:
            await context.bot.send_message(
                target_id,
                f"🎮 درخواست بازی از طرف {sender['name']} (#{sender['code']})\nکد اتاق: {code}",
                reply_markup=invite_kb,
            )
        except Exception:
            await update.message.reply_text("بازیکن باید ابتدا ربات را فعال کند.")
        return

    if not get_user(uid):
        await ensure_user(update.effective_user)
    await update.message.reply_text("برای نمایش منوی اصلی /start را بزن.", reply_markup=main_keyboard(uid))


async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ دسترسی ندارید.")
        return
    await update.message.reply_text(
        "⚙️ پنل مدیریت",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("پنل مدیریت", callback_data="admin")]]),
    )


def json_err(msg: str, status: int = 400) -> web.Response:
    return web.json_response({"error": msg, "message": msg}, status=status)


def auth_user(request: web.Request) -> int | None:
    init_data = request.headers.get("X-Telegram-Init-Data") or request.query.get("initData", "")
    tg_user = verify_init_data(init_data)
    if not tg_user:
        return None
    uid = int(tg_user["id"])
    return None if is_blocked(uid) else uid


async def api_room_create(request: web.Request) -> web.Response:
    uid = auth_user(request)
    if not uid:
        return json_err("احراز هویت نامعتبر است.", 401)
    async with DB_LOCK:
        code = str(random.randint(100000, 999999))
        while code in DB["rooms"]:
            code = str(random.randint(100000, 999999))
        DB["rooms"][code] = {"host": uid, "created_at": now(), "game_id": None}
        save_db_unlocked()
    return web.json_response({"ok": True, "code": code})


async def api_room_status(request: web.Request) -> web.Response:
    uid = auth_user(request)
    if not uid:
        return json_err("احراز هویت نامعتبر است.", 401)
    code = request.match_info["code"]
    room = DB["rooms"].get(code)
    if room and room.get("game_id"):
        gid = room["game_id"]
        game = GAMES.get(gid) or DB["games"].get(gid)
        if game:
            mark = "X" if game["players"]["X"] == uid else "O"
            return web.json_response({
                "started": True,
                "game_id": gid,
                "you": mark,
                "game": game_payload(game)["game"],
            })
    return web.json_response({"started": False})


async def api_room_join(request: web.Request) -> web.Response:
    uid = auth_user(request)
    if not uid:
        return json_err("احراز هویت نامعتبر است.", 401)
    body = await request.json()
    code = str(body.get("code", "")).strip()
    async with DB_LOCK:
        room = DB["rooms"].get(code)
        if not room:
            return json_err("اتاق پیدا نشد.", 404)
        host = int(room["host"])
        if host == uid:
            return json_err("نمی‌توانی وارد اتاق خودت شوی.", 400)
        target = room.get("target")
        if target is not None and int(target) != uid:
            return json_err("این اتاق مخصوص بازیکن دیگری است.", 403)
        game = create_game(host, uid, "online")
        room["game_id"] = game["id"]
        save_db_unlocked()
    return web.json_response({
        "ok": True,
        "game_id": game["id"],
        "mark": "O",
        "game": game_payload(game)["game"],
    })


async def api_game_get(request: web.Request) -> web.Response:
    uid = auth_user(request)
    if not uid:
        return json_err("احراز هویت نامعتبر است.", 401)
    gid = request.match_info["gid"].upper()
    game = GAMES.get(gid) or DB["games"].get(gid)
    if not game or uid not in game["players"].values():
        return json_err("بازی پیدا نشد.", 404)
    return web.json_response({"game": game_payload(game)["game"]})


async def api_game_move(request: web.Request) -> web.Response:
    uid = auth_user(request)
    if not uid:
        return json_err("احراز هویت نامعتبر است.", 401)
    gid = request.match_info["gid"].upper()
    body = await request.json()
    pos = int(body.get("position", -1))
    ok = await apply_move(gid, uid, pos)
    if not ok:
        return json_err("حرکت نامعتبر است.", 400)
    game = GAMES.get(gid) or DB["games"].get(gid)
    return web.json_response({"ok": True, "game": game_payload(game)["game"]})


async def ws_game_handler(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)
    gid = request.match_info["gid"].upper()
    uid = auth_user(request)
    game = GAMES.get(gid) or DB["games"].get(gid)
    if not uid or not game or uid not in game["players"].values():
        await ws.send_json({"type": "error", "message": "دسترسی غیرمجاز."})
        await ws.close()
        return ws

    clients = WS_CLIENTS.setdefault(gid, set())
    clients.add(ws)
    await ws.send_json(game_payload(game))
    try:
        async for msg in ws:
            if msg.type == web.WSMsgType.TEXT:
                try:
                    data = json.loads(msg.data)
                    if data.get("action") == "move":
                        await apply_move(gid, uid, int(data.get("position", -1)))
                except Exception:
                    pass
    finally:
        clients.discard(ws)
    return ws


async def index_handler(request: web.Request) -> web.Response:
    html_path = Path(__file__).with_name("index.html")
    if html_path.exists():
        return web.FileResponse(html_path)
    return web.json_response({"name": "DOOZ IRAN", "status": "online"})


async def health_handler(request: web.Request) -> web.Response:
    return web.json_response({
        "status": "ok",
        "users": len(DB["users"]),
        "games": len(GAMES),
        "rooms": len(DB["rooms"]),
    })


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("UNHANDLED ERROR", exc_info=context.error)


async def post_init(application: Application) -> None:
    web_app = web.Application()
    web_app.router.add_get("/", index_handler)
    web_app.router.add_get("/health", health_handler)
    web_app.router.add_post("/api/room/create", api_room_create)
    web_app.router.add_get("/api/room/{code}", api_room_status)
    web_app.router.add_post("/api/room/join", api_room_join)
    web_app.router.add_get("/api/game/{gid}", api_game_get)
    web_app.router.add_post("/api/game/{gid}/move", api_game_move)
    web_app.router.add_get("/ws/{gid}", ws_game_handler)

    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, WEB_HOST, WEB_PORT)
    await site.start()
    application.bot_data["web_runner"] = runner
    log.info("Web + WebSocket server started on %s:%s", WEB_HOST, WEB_PORT)


async def post_shutdown(application: Application) -> None:
    runner = application.bot_data.get("web_runner")
    if runner:
        await runner.cleanup()


def main() -> None:
    if not BOT_TOKEN or ":" not in BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN را در متغیرهای محیطی تنظیم کنید.")
    load_db()

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CallbackQueryHandler(callback))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_message))
    app.add_error_handler(error_handler)

    app.run_polling(drop_pending_updates=False, allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()