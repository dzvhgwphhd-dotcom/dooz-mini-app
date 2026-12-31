#!/usr/bin/import hashlib
import hmac
import json
import os
import random
import time
from urllib.parse import parse_qsl

from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip()
DB_PATH = os.getenv("DB_PATH", "dooz_mini_db.json")
INITIAL_CHIPS = 20000

GAMES = [
    {"id": "dooz", "label": "🟥 دوز", "cap": 2},
    {"id": "bj", "label": "🃏 بلک‌جک ۲۱", "cap": 2},
    {"id": "hokm", "label": "👑 حکم", "cap": 4},
    {"id": "poker", "label": "♠️ پوکر هولدم", "cap": 4},
    {"id": "shelem", "label": "🂡 شلم با جوکر", "cap": 4},
    {"id": "backgammon", "label": "🟤 تخته نرد", "cap": 2},
    {"id": "chess", "label": "♟️ شطرنج", "cap": 2},
    {"id": "rps", "label": "✊ سنگ‌کاغذ‌قیچی", "cap": 2},
    {"id": "guess", "label": "🔢 حدس عدد", "cap": 1},
]
GAME_MAP = {g["id"]: g for g in GAMES}

DB = {"users": {}, "rooms": {}, "games": {}}
WS_ROOMS: dict[str, set[WebSocket]] = {}


def load_db() -> None:
    global DB
    if os.path.exists(DB_PATH):
        try:
            with open(DB_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    DB["users"] = data.get("users", {})
                    DB["rooms"] = data.get("rooms", {})
                    DB["games"] = data.get("games", {})
        except Exception:
            pass


def save_db() -> None:
    try:
        with open(DB_PATH, "w", encoding="utf-8") as f:
            json.dump(DB, f, ensure_ascii=False)
    except Exception:
        pass


load_db()


def get_user(uid: int | str) -> dict:
    key = str(uid)
    if key.lstrip("-").isdigit() and int(key) == -1:
        return {"id": -1, "name": "بات / دیلر", "chips": INITIAL_CHIPS, "wins": 0, "losses": 0}
    if key not in DB["users"]:
        DB["users"][key] = {
            "id": int(uid) if str(uid).lstrip("-").isdigit() else 0,
            "name": f"بازیکن {key}",
            "chips": INITIAL_CHIPS,
            "wins": 0,
            "losses": 0,
        }
    return DB["users"][key]


def verify_init_data(init_data: str) -> dict | None:
    if not init_data:
        return None
    params = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = params.pop("hash", None)
    if not received_hash:
        return None
    user_obj = None
    if "user" in params:
        try:
            user_obj = json.loads(params["user"])
        except Exception:
            user_obj = None
    if not BOT_TOKEN:
        return user_obj if (user_obj and "id" in user_obj) else {"id": 100001, "first_name": "کاربر تست"}
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode("utf-8"), hashlib.sha256).digest()
    computed_hash = hmac.new(secret_key, data_check_string.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(computed_hash, received_hash):
        return None
    return user_obj or {"id": 100001, "first_name": "کاربر"}


def resolve_user(request: Request) -> dict:
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    verified = verify_init_data(init_data)
    if verified and verified.get("id"):
        uid = int(verified["id"])
        u = get_user(uid)
        full_name = " ".join(x for x in [verified.get("first_name", ""), verified.get("last_name", "")] if x).strip()
        if full_name:
            u["name"] = full_name
        save_db()
        return u
    fallback_uid = (
        request.headers.get("X-Test-User-Id", "").strip()
        or request.headers.get("X-Dev-Uid", "").strip()
    )
    if fallback_uid.isdigit():
        return get_user(int(fallback_uid))
    raise HTTPException(status_code=401, detail="UNAUTHORIZED_INIT_DATA")


def new_deck(include_jokers: bool = False) -> list[str]:
    suits = ["♠", "♥", "♦", "♣"]
    ranks = ["A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K"]
    deck = [f"{r}{s}" for s in suits for r in ranks]
    if include_jokers:
        deck.extend(["🃏JR", "🃏JB"])
    random.shuffle(deck)
    return deck


def bj_total(hand: list[str]) -> int:
    total, aces = 0, 0
    for c in hand:
        if c.startswith("🃏"):
            continue
        r = c[:-1]
        if r == "A":
            total += 11
            aces += 1
        elif r in ("K", "Q", "J"):
            total += 10
        else:
            try:
                total += int(r)
            except ValueError:
                pass
    while total > 21 and aces > 0:
        total -= 10
        aces -= 1
    return total


def build_seats_with_bots(members: list[int], capacity: int, fill_bots: bool = True) -> list[int]:
    seats = [int(x) for x in members[:capacity]]
    if fill_bots and capacity > 1:
        while len(seats) < capacity:
            seats.append(-1)
    return seats


def create_game_state(gt: str, pids: list[int], mode: str = "pvp", prev_state: dict | None = None, fixed_gid: str | None = None) -> dict:
    p1 = pids[0] if pids else -1
    prev = prev_state or {}
    if gt == "dooz":
        st, board = {"board": [""] * 9, "turn": p1}, [""] * 9
    elif gt == "bj":
        d = new_deck(False)
        hands = {str(p): [d.pop(), d.pop()] for p in pids}
        hands["-1"] = [d.pop(), d.pop()]
        st, board = {"deck": d, "hands": hands, "table": [], "stood": [], "turn": p1}, []
    elif gt == "shelem":
        d = new_deck(True)
        per = max(1, min(12, (len(d) - 6) // max(1, len(pids))))
        hands = {str(p): [d.pop() for _ in range(per) if d] for p in pids}
        st, board = {
            "phase": "bid", "bid": 120, "bid_draft": 120, "trump": None,
            "deck": d, "hands": hands, "table": [],
            "team_scores": dict(prev.get("team_scores") or {"team_a": 0, "team_b": 0}),
            "turn": p1, "round": 1, "max_rounds": per,
        }, []
    elif gt == "hokm":
        d = new_deck(False)
        per = max(1, min(13, len(d) // max(1, len(pids))))
        st, board = {
            "deck": d, "hands": {str(p): [d.pop() for _ in range(per) if d] for p in pids},
            "sets_won": dict(prev.get("sets_won") or {str(p): 0 for p in pids}),
            "target_sets": 7, "table": [], "trump": None, "turn": p1, "round": 1, "max_rounds": per,
        }, []
    elif gt == "poker":
        d = new_deck(False)
        st, board = {
            "deck": d, "hands": {str(p): [d.pop(), d.pop()] for p in pids},
            "community": [d.pop() for _ in range(3)], "pot": 500, "stack": INITIAL_CHIPS, "folded": [], "turn": p1,
        }, []
    elif gt == "backgammon":
        pts = [0] * 24
        pts[23] = 2; pts[12] = 5; pts[7] = 3; pts[5] = 5
        pts[0] = -2; pts[11] = -5; pts[16] = -3; pts[18] = -5
        st, board = {
            "points": pts, "dice": [0, 0], "moves_left": [],
            "opening_done": False, "opening": {"me": None, "bot": None, "turn": None}, "turn": p1,
        }, []
    elif gt == "chess":
        b = [
            ["♜", "♞", "♝", "♛", "♚", "♝", "♞", "♜"],
            ["♟", "♟", "♟", "♟", "♟", "♟", "♟", "♟"],
            ["", "", "", "", "", "", "", ""],
            ["", "", "", "", "", "", "", ""],
            ["", "", "", "", "", "", "", ""],
            ["", "", "", "", "", "", "", ""],
            ["♙", "♙", "♙", "♙", "♙", "♙", "♙", "♙"],
            ["♖", "♘", "♗", "♕", "♔", "♗", "♘", "♖"],
        ]
        st, board = {"board": b, "selected": None, "turn": p1}, b
    elif gt == "rps":
        st, board = {"choices": {}, "turn": p1}, []
    elif gt == "guess":
        st, board = {"secret": random.randint(1, 100), "tries": 0, "last_hint": "", "turn": p1}, []
    else:
        st, board = {"turn": p1}, []

    gid = fixed_gid or f"g_{int(time.time() * 1000)}_{random.randint(100, 999)}"
    game = {
        "id": gid, "game_type": gt, "mode": mode, "player_ids": pids,
        "board": board, "turn": p1, "ended": False, "result_text": "", "state": st,
    }
    DB["games"][gid] = game
    save_db()
    return game


def next_turn(pids: list[int], current: int) -> int:
    if not pids:
        return -1
    return pids[(pids.index(current) + 1) % len(pids)] if current in pids else pids[0]


def apply_move(game: dict, uid: int, action: str) -> None:
    gt, pids, st = game["game_type"], game["player_ids"], game["state"]
    uid_s, nxt = str(uid), next_turn(pids, uid)

    if action == "rematch":
        fresh = create_game_state(gt, pids, game.get("mode", "pvp"), fixed_gid=game["id"])
        game.clear()
        game.update(fresh)
        return
    if game.get("ended"):
        return

    if gt == "dooz":
        idx = int(action)
        board = st["board"]
        if 0 <= idx < 9 and not board[idx]:
            board[idx] = "X" if pids.index(uid) % 2 == 0 else "O"
            game["board"] = board
            lines = [(0,1,2),(3,4,5),(6,7,8),(0,3,6),(1,4,7),(2,5,8),(0,4,8),(2,4,6)]
            for a, b, c in lines:
                if board[a] and board[a] == board[b] == board[c]:
                    game["ended"] = True
                    game["result_text"] = f"🏆 برنده: {get_user(uid).get('name')}"
                    break
            if not game["ended"] and all(board):
                game["ended"] = True
                game["result_text"] = "🤝 مساوی"
            game["turn"] = nxt
    elif gt == "bj":
        hand = st["hands"].setdefault(uid_s, [])
        if action == "hit" and st.get("deck"):
            c = st["deck"].pop()
            hand.append(c)
            st["table"].append(c)
            if bj_total(hand) > 21:
                game["ended"] = True
                game["result_text"] = "💥 بالای ۲۱ رفت!"
        elif action == "stand":
            dealer = st["hands"].setdefault("-1", [])
            while bj_total(dealer) < 17 and st.get("deck"):
                dealer.append(st["deck"].pop())
            ps, ds = bj_total(hand), bj_total(dealer)
            game["ended"] = True
            game["result_text"] = f"🏆 برد ({ps} در برابر {ds})" if (ds > 21 or ps > ds) else (f"🤝 مساوی ({ps})" if ps == ds else f"🤖 دیلر برد ({ds} در برابر {ps})")
    elif gt == "poker":
        stack = int(st.get("stack", INITIAL_CHIPS))
        if action == "allin":
            st["pot"] = int(st.get("pot", 0)) + stack
            st["stack"] = 0
            game["ended"] = True
            game["result_text"] = "🔥 All-In!"
        elif action.startswith("raise:"):
            amt = max(0, min(stack, int(action.split(":", 1)[1] or 0)))
            st["pot"] = int(st.get("pot", 0)) + amt
            st["stack"] = stack - amt
            game["turn"] = nxt
        elif action == "fold":
            game["ended"] = True
            game["result_text"] = "🏳️ فولد"
        elif action == "call" and len(st.get("community", [])) < 5 and st.get("deck"):
            st["community"].append(st["deck"].pop())
            game["turn"] = nxt
    elif gt in ("shelem", "hokm"):
        if action.startswith("trump:"):
            st["trump"] = action.split(":", 1)[1]
            st["phase"] = "play"
        elif action.startswith("bid:"):
            st["bid"] = int(action.split(":", 1)[1] or 120)
            st["phase"] = "trump"
        elif action == "bpass":
            st["phase"] = "trump"
        elif action.startswith("play:"):
            hand = st["hands"].setdefault(uid_s, [])
            idx = int(action.split(":", 1)[1])
            if 0 <= idx < len(hand):
                card = hand.pop(idx)
                st["table"] = (st.get("table", []) + [[uid, card]])[-4:]
            game["turn"] = nxt
    elif gt == "backgammon":
        if action == "roll":
            op = st.setdefault("opening", {"me": None, "bot": None, "turn": None})
            if not st.get("opening_done"):
                if op["me"] is None:
                    op["me"] = random.randint(1, 6)
                elif op["bot"] is None:
                    op["bot"] = random.randint(1, 6)
                    st["opening_done"] = True
                    op["turn"] = "me" if op["me"] >= op["bot"] else "bot"
                    d1, d2 = random.randint(1, 6), random.randint(1, 6)
                    st["dice"], st["moves_left"] = [d1, d2], [d1, d2]
            else:
                d1, d2 = random.randint(1, 6), random.randint(1, 6)
                st["dice"], st["moves_left"] = [d1, d2], [d1, d2]
        elif action.startswith("bmove:"):
            src, dst = [int(x) for x in action.split(":", 1)[1].split(",")]
            pts, moves = st["points"], st.get("moves_left", [])
            dist = abs(dst - src)
            if 0 <= src < 24 and 0 <= dst < 24 and pts[src] != 0 and dist in moves:
                sign = 1 if pts[src] > 0 else -1
                if pts[dst] * sign >= 0:
                    pts[src] -= sign
                    pts[dst] += sign
                    moves.remove(dist)
    elif gt == "chess":
        b = st["board"]
        if action.startswith("csel:"):
            st["selected"] = action.split(":", 1)[1]
        elif action == "ccancel":
            st["selected"] = None
        elif action.startswith("cmove:") and st.get("selected"):
            sr, sc = [int(x) for x in st["selected"].split(",")]
            tr, tc = [int(x) for x in action.split(":", 1)[1].split(",")]
            if b[sr][sc]:
                b[tr][tc], b[sr][sc] = b[sr][sc], ""
            st["selected"] = None
            game["board"] = b
            game["turn"] = nxt
        elif action == "resign":
            game["ended"] = True
            game["result_text"] = f"🏳️ {get_user(uid).get('name')} تسلیم شد."
    elif gt == "rps":
        st["choices"][uid_s] = action
        bot_pick = random.choice(["rock", "paper", "scissors"])
        beats = {"rock": "scissors", "scissors": "paper", "paper": "rock"}
        game["ended"] = True
        game["result_text"] = "🤝 مساوی" if action == bot_pick else (f"🏆 برد ({action} در برابر {bot_pick})" if beats[action] == bot_pick else f"🤖 بات برد ({bot_pick} در برابر {action})")
    elif gt == "guess":
        num = int(action)
        st["tries"] = int(st.get("tries", 0)) + 1
        secret = int(st["secret"])
        if num == secret:
            game["ended"] = True
            game["result_text"] = f"🎉 درست حدس زدید ({secret}) در {st['tries']} تلاش!"
        else:
            st["last_hint"] = "عدد بزرگ‌تر است ⬆️" if num < secret else "عدد کوچک‌تر است ⬇️"

    save_db()


def game_payload(game: dict) -> dict:
    st = game.get("state", {})
    safe_st = {k: v for k, v in st.items() if k != "deck"}
    safe_st["deck_left"] = len(st.get("deck", []))
    players_info = {str(p): ("بات / دیلر" if int(p) == -1 else get_user(p).get("name", f"بازیکن {p}")) for p in game.get("player_ids", [])}
    return {
        "type": "state",
        "game": {
            "id": game["id"], "game_type": game["game_type"], "mode": game["mode"],
            "player_ids": game["player_ids"], "players_info": players_info,
            "board": game.get("board", []), "turn": game.get("turn"),
            "ended": game.get("ended", False), "result_text": game.get("result_text", ""), "state": safe_st,
        },
    }


async def broadcast_game(gid: str, payload: dict) -> None:
    for ws in list(WS_ROOMS.get(gid, set())):
        try:
            await ws.send_json(payload)
        except Exception:
            WS_ROOMS.get(gid, set()).discard(ws)


class CreateRoomReq(BaseModel):
    game_type: str


class JoinRoomReq(BaseModel):
    code: str
    force_start: bool = False


class MoveReq(BaseModel):
    action: str


app = FastAPI(title="Doz-bot Mini App API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["Content-Type", "X-Telegram-Init-Data", "X-Test-User-Id", "X-Dev-Uid"],
)


def _new_room_code() -> str:
    for _ in range(100):
        code = f"{random.randint(100, 999)}"
        if code not in DB["rooms"]:
            return code
    return str(int(time.time()) % 900 + 100)


@app.get("/health")
@app.get("/api/health")
def health():
    return {"ok": True, "games": len(GAMES)}


@app.get("/", response_class=HTMLResponse)
def root():
    if os.path.exists("index.html"):
        with open("index.html", "r", encoding="utf-8") as f:
            return HTMLResponse(f.read())
    return HTMLResponse("<h3>Doz-bot Mini App API is running</h3>")


@app.get("/api/games")
def api_games(request: Request):
    user = resolve_user(request)
    return {"user": user, "games": GAMES}


@app.post("/api/room/create")
@app.post("/api/rooms/create")
def api_room_create(req: CreateRoomReq, request: Request):
    user = resolve_user(request)
    gt = req.game_type.strip()
    if gt not in GAME_MAP:
        raise HTTPException(status_code=400, detail="UNKNOWN_GAME")
    code = _new_room_code()
    cap = GAME_MAP[gt]["cap"]
    room = {"code": code, "game_type": gt, "capacity": cap, "members": [user["id"]], "started": False, "game_id": None}
    if cap == 1:
        game = create_game_state(gt, [user["id"]], mode="solo")
        room["started"], room["game_id"] = True, game["id"]
    DB["rooms"][code] = room
    save_db()
    return {"ok": True, "code": code, "game_type": gt, "members": len(room["members"]), "capacity": cap, "started": room["started"], "game_id": room["game_id"]}


@app.post("/api/room/join")
@app.post("/api/rooms/join")
def api_room_join(req: JoinRoomReq, request: Request):
    user = resolve_user(request)
    room = DB["rooms"].get(req.code.strip())
    if not room:
        raise HTTPException(status_code=404, detail="ROOM_NOT_FOUND")
    uid = user["id"]
    if uid not in room["members"]:
        if len(room["members"]) >= room["capacity"]:
            raise HTTPException(status_code=400, detail="ROOM_FULL")
        room["members"].append(uid)
    if not room["started"] and (len(room["members"]) >= room["capacity"] or req.force_start):
        seats = build_seats_with_bots(room["members"], room["capacity"], fill_bots=True)
        game = create_game_state(room["game_type"], seats, mode="hybrid_ai" if -1 in seats else "pvp")
        room["started"], room["game_id"] = True, game["id"]
    save_db()
    return {"ok": True, "code": room["code"], "game_type": room["game_type"], "members": len(room["members"]), "capacity": room["capacity"], "started": room["started"], "game_id": room["game_id"]}


@app.get("/api/room/{code}")
def api_room_status(code: str, request: Request):
    resolve_user(request)
    room = DB["rooms"].get(code.strip())
    if not room:
        raise HTTPException(status_code=404, detail="ROOM_NOT_FOUND")
    return {"code": room["code"], "game_type": room["game_type"], "members": len(room["members"]), "capacity": room["capacity"], "started": room["started"], "game_id": room["game_id"]}


@app.get("/api/game/{gid}")
def api_game_get(gid: str, request: Request):
    resolve_user(request)
    game = DB["games"].get(gid)
    if not game:
        raise HTTPException(status_code=404, detail="GAME_NOT_FOUND")
    return game_payload(game)


@app.post("/api/game/{gid}/move")
async def api_game_move(gid: str, req: MoveReq, request: Request):
    user = resolve_user(request)
    game = DB["games"].get(gid)
    if not game:
        raise HTTPException(status_code=404, detail="GAME_NOT_FOUND")
    apply_move(game, user["id"], req.action.strip())
    payload = game_payload(game)
    await broadcast_game(gid, payload)
    return JSONResponse({"ok": True, "game": payload["game"], "user": get_user(user["id"])})


@app.websocket("/ws/{gid}")
async def ws_game(websocket: WebSocket, gid: str):
    init_data = websocket.query_params.get("initData", "")
    uid_q = websocket.query_params.get("uid", "").strip()
    if BOT_TOKEN and init_data and not verify_init_data(init_data):
        await websocket.close(code=1008)
        return
    if BOT_TOKEN and not init_data and not uid_q.isdigit():
        await websocket.close(code=1008)
        return
    if gid not in DB["games"]:
        await websocket.close(code=1008)
        return
    await websocket.accept()
    WS_ROOMS.setdefault(gid, set()).add(websocket)
    try:
        await websocket.send_json(game_payload(DB["games"][gid]))
        while True:
            await websocket.receive_text()
    except Exception:
        WS_ROOMS.get(gid, set()).discard(websocket) python3
import os, json, hmac, hashlib, random, logging, secrets, asyncio
from urllib.parse import parse_qsl
from pathlib import Path
from datetime import datetime, timezone
from collections import Counter
from aiohttp import web
from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup,
    ReplyKeyboardMarkup, KeyboardButton, WebAppInfo,
    BotCommand, MenuButtonWebApp,
)
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, MessageHandler, ContextTypes, filters

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("DOOZ-IRAN")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "795468583"))

def resolve_data_file() -> Path:
    env_path = (os.getenv("DATA_FILE") or "").strip()
    if env_path:
        return Path(env_path)
    if Path("/var/data").exists():
        return Path("/var/data/users_data.json")
    return Path(__file__).with_name("users_data.json")

DATA_FILE = resolve_data_file()
WEB_HOST = os.getenv("WEB_HOST", "0.0.0.0")
WEB_PORT = int(os.getenv("PORT") or os.getenv("SERVER_PORT") or "10000")

DEFAULT_WEB_APP_URL = "https://dzvhgwphhd-dotcom.github.io/dooz-mini-app/"
WEB_APP_URL = (os.getenv("WEB_APP_URL") or DEFAULT_WEB_APP_URL).strip()
if not WEB_APP_URL.startswith("https://"):
    WEB_APP_URL = DEFAULT_WEB_APP_URL

DB = {
    "users": {}, "settings": {"enabled": True}, "next_order": 1,
    "blocked": [], "rooms": {}, "games": {}, "code_map": {}, "next_code": 1,
}
GAMES, GAME_MSGS, PENDING, WS_CLIENTS = {}, {}, {}, {}
DB_LOCK = asyncio.Lock()

LABELS = {
    "dooz": "🟥 دوز",
    "bj": "🃏 بلک‌جک ۲۱",
    "rps": "✊ سنگ‌کاغذ‌قیچی",
    "guess": "🔢 حدس عدد",
    "shelem": "🂡 شلم با جوکر",
    "hokm": "👑 حکم",
    "poker": "♠️ پوکر هولدم",
    "backgammon": "🟤 تخته نرد",
    "chess": "♟️ شطرنج",
}
GAME_CAPS = {
    "dooz": [2], "bj": [2], "rps": [2], "guess": [1],
    "shelem": [2, 3, 4], "hokm": [2, 4], "poker": [2, 3, 4],
    "backgammon": [2], "chess": [2],
}
LINES = [(0,1,2),(3,4,5),(6,7,8),(0,3,6),(1,4,7),(2,5,8),(0,4,8),(2,4,6)]
RANKS = ["A","2","3","4","5","6","7","8","9","10","J","Q","K"]
RANK_VAL = {"2":2,"3":3,"4":4,"5":5,"6":6,"7":7,"8":8,"9":9,"10":10,"J":11,"Q":12,"K":13,"A":14}
SUITS = ["♠","♥","♦","♣"]
JOKERS = ["🃏JR", "🃏JB"]
DIGIT_MAP = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
RPS_CHOICES = {"rock": "✊ سنگ", "paper": "✋ کاغذ", "scissors": "✌️ قیچی"}
RPS_BEATS = {"rock": "scissors", "paper": "rock", "scissors": "paper"}
WHITE_PIECES = set("♖♘♗♕♔♙")
BLACK_PIECES = set("♜♞♝♛♚♟")
COLS = "abcdefgh"

now = lambda: datetime.now(timezone.utc).isoformat()
key = lambda u: str(u)
is_admin = lambda u: int(u) == ADMIN_ID
enabled = lambda: bool(DB["settings"].get("enabled", True))
get_user = lambda u: DB["users"].get(key(u))
norm_digits = lambda s: (s or "").translate(DIGIT_MAP).strip()

def new_deck(include_jokers=False):
    d = [f"{r}{s}" for s in SUITS for r in RANKS]
    if include_jokers:
        d.extend(JOKERS)
    random.SystemRandom().shuffle(d)
    return d

def split_card(c):
    if c.startswith("🃏"):
        return "JOKER", "🃏"
    return c[:-1], c[-1]

def format_hand_grouped(cards, trump=None):
    if not cards:
        return "—"
    groups = {s: [] for s in SUITS}
    jokers = []
    for c in cards:
        if c.startswith("🃏"):
            jokers.append(c)
        else:
            r, s = split_card(c)
            groups.setdefault(s, []).append(r)
    parts = []
    if jokers:
        parts.append("🃏 " + " ".join(jokers))
    order = ([trump] if trump in SUITS else []) + [s for s in SUITS if s != trump]
    for s in order:
        vals = groups.get(s, [])
        if vals:
            tag = " (حکم)" if s == trump else ""
            parts.append(f"{s}{tag}: " + " ".join(vals))
    return " | ".join(parts)

def card_points_shelem(c):
    if c == "🃏JR": return 20
    if c == "🃏JB": return 15
    r, _ = split_card(c)
    if r in ("A", "10"): return 10
    if r == "5": return 5
    return 0

def card_power(c, trump):
    if c == "🃏JR": return 1000
    if c == "🃏JB": return 999
    r, s = split_card(c)
    base = RANK_VAL.get(r, 0)
    if trump and s == trump:
        return 500 + base
    return base

def _straight_high(vals):
    u = sorted(set(vals))
    if len(u) < 5:
        return None
    for i in range(len(u) - 4):
        seq = u[i:i+5]
        if seq[4] - seq[0] == 4:
            return seq[4]
    if {14, 2, 3, 4, 5}.issubset(set(vals)):
        return 5
    return None

def evaluate_poker_hand(cards):
    if not cards:
        return (0, [], "بدون کارت / No Hand")
    parsed = [(RANK_VAL.get(split_card(c)[0], 0), split_card(c)[1]) for c in cards]
    vals = sorted([v for v, _ in parsed], reverse=True)
    cnt = Counter(v for v, _ in parsed)
    by_suit = {}
    for v, s in parsed:
        by_suit.setdefault(s, []).append(v)
    flush_vals = next((sorted(v, reverse=True) for v in by_suit.values() if len(v) >= 5), None)
    if flush_vals:
        sh = _straight_high(flush_vals)
        if sh == 14: return (9, [14], "رویال فلاش / Royal Flush")
        if sh: return (8, [sh], "استریت فلاش / Straight Flush")
    quads = [v for v, c in cnt.items() if c == 4]
    if quads:
        qh = max(quads)
        kicker = max(v for v in vals if v != qh)
        return (7, [qh, kicker], "پوکر / Four of a Kind")
    trips = sorted([v for v, c in cnt.items() if c == 3], reverse=True)
    pairs = sorted([v for v, c in cnt.items() if c == 2], reverse=True)
    if trips and (len(trips) > 1 or pairs):
        return (6, [trips[0], trips[1] if len(trips) > 1 else pairs[0]], "فول‌هاوس / Full House")
    if flush_vals:
        return (5, flush_vals[:5], "فلاش / Flush")
    sh = _straight_high(vals)
    if sh:
        return (4, [sh], "استریت / Straight")
    if trips:
        t = trips[0]
        return (3, [t] + [v for v in vals if v != t][:2], "ست / Three of a Kind")
    if len(pairs) >= 2:
        p1, p2 = pairs[0], pairs[1]
        return (2, [p1, p2, max(v for v in vals if v not in (p1, p2))], "دو جفت / Two Pair")
    if len(pairs) == 1:
        p = pairs[0]
        return (1, [p] + [v for v in vals if v != p][:3], "یک جفت / One Pair")
    return (0, vals[:5], "کارت بلند / High Card")

def format_user_name(tg):
    name = (getattr(tg, "full_name", None) or "").strip()
    if name: return name
    first = (getattr(tg, "first_name", None) or "").strip()
    last = (getattr(tg, "last_name", None) or "").strip()
    full = f"{first} {last}".strip()
    if full: return full
    uname = (getattr(tg, "username", None) or "").strip().lstrip("@")
    return f"@{uname}" if uname else "بازیکن"

def save_db():
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = DATA_FILE.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(DB, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(DATA_FILE)

def load_db():
    if DATA_FILE.exists():
        try:
            with DATA_FILE.open("r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                DB.update(d)
        except Exception as e:
            log.warning("load_db failed: %s", e)
    for k, v in {"users":{},"settings":{"enabled":True},"next_order":1,"blocked":[],"rooms":{},"games":{},"code_map":{},"next_code":1}.items():
        DB.setdefault(k, v)
    DB["code_map"] = {}
    ak, mo = key(ADMIN_ID), 0
    for us, u in DB["users"].items():
        for fk, fv in [
            ("id",int(us)),("name","بازیکن"),("username",""),("score",0),("chips",1000),
            ("wins",0),("losses",0),("draws",0),("games",0),("joined_at",now()),
            ("restricted",False),("banned",False),("referrals",0),("referred_by",None),
        ]:
            u.setdefault(fk, fv)
        if us == ak:
            u["order"] = u["code_num"] = 1
            u["code"] = "1"
        else:
            u["order"] = int(u.get("order", u.get("code_num", DB["next_order"])) or DB["next_order"])
            if u["order"] == 1:
                u["order"] = max(2, int(DB["next_order"]))
            u["code_num"] = u["order"]
            u["code"] = str(u["order"])
        u["id"] = int(u["id"])
        mo = max(mo, u["order"])
        DB["code_map"][norm_digits(u["code"]).upper()] = us
    DB["next_order"] = DB["next_code"] = max(int(DB["next_order"]), mo + 1, 2 if ak in DB["users"] else 1)
    GAMES.clear()
    for gid, g in list(DB["games"].items()):
        if isinstance(g, dict):
            g["ended"] = True
            if not g.get("result_text"):
                g["result_text"] = "بازی پس از ریستارت بسته شد."
    save_db()

async def ensure_user(tg):
    async with DB_LOCK:
        uid_int = int(getattr(tg, "id"))
        uid, own = key(uid_int), uid_int == ADMIN_ID
        display_name = format_user_name(tg)
        uname = (getattr(tg, "username", None) or "").strip()
        if uid not in DB["users"]:
            o = 1 if own else max(2, int(DB["next_order"]))
            while not own and str(o) in DB["code_map"]:
                o += 1
            if not own:
                DB["next_order"] = DB["next_code"] = o + 1
            DB["users"][uid] = {
                "id":uid_int,"code_num":o,"name":display_name,"username":uname,
                "score":0,"chips":1000,"wins":0,"losses":0,"draws":0,"games":0,
                "banned":False,"code":str(o),"order":o,"joined_at":now(),
                "restricted":False,"referrals":0,"referred_by":None,
            }
            DB["code_map"][str(o)] = uid
        else:
            u = DB["users"][uid]
            u["name"] = display_name
            u["username"] = uname
            u.setdefault("chips", 1000)
            if own:
                u["order"] = u["code_num"] = 1
                u["code"] = "1"
                DB["code_map"]["1"] = uid
        save_db()
        return DB["users"][uid]

is_blocked = lambda uid: int(uid) in [int(x) for x in DB["blocked"]] or bool((get_user(uid) or {}).get("restricted") or (get_user(uid) or {}).get("banned"))
active_game = lambda uid: any(not g.get("ended") and int(uid) in g.get("player_ids", []) for g in GAMES.values())

def new_room_code():
    for _ in range(200):
        c = str(random.randint(100, 999))
        if c not in DB["rooms"]: return c
    for n in range(100, 1000):
        if str(n) not in DB["rooms"]: return str(n)
    return str(random.randint(100, 999))

def bj_total(cards):
    t = a = 0
    for c in cards:
        r = c[:-1]
        if r == "A": t += 11; a += 1
        elif r in ("K","Q","J"): t += 10
        else: t += int(r)
    while t > 21 and a: t -= 10; a -= 1
    return t

def winner(b):
    for x,y,z in LINES:
        if b[x] and b[x] == b[y] == b[z]: return b[x]
    return None

def ai_move(b):
    empty = [i for i, v in enumerate(b) if not v]
    if not empty: return None
    for mark in ("O", "X"):
        for i in empty:
            b[i] = mark
            if winner(b) == mark: b[i] = ""; return i
            b[i] = ""
    return 4 if 4 in empty else random.choice(empty)

def init_chess_board():
    return [
        ["♜","♞","♝","♛","♚","♝","♞","♜"],
        ["♟"]*8, [""]*8, [""]*8, [""]*8, [""]*8, ["♙"]*8,
        ["♖","♘","♗","♕","♔","♗","♘","♖"],
    ]

def chess_side_pieces(board, is_white):
    pool = WHITE_PIECES if is_white else BLACK_PIECES
    items = []
    for r in range(8):
        for c in range(8):
            p = board[r][c]
            if p in pool:
                items.append((f"{r},{c}", f"{p} {COLS[c]}{8-r}"))
    return items[:12]

def chess_targets(board, r, c, is_white):
    own = WHITE_PIECES if is_white else BLACK_PIECES
    targets = []
    for rr in range(8):
        for cc in range(8):
            if (rr, cc) == (r, c) or board[rr][cc] in own:
                continue
            if abs(rr - r) <= 1 and abs(cc - c) <= 1:
                targets.append((f"{rr},{cc}", f"→ {COLS[cc]}{8-rr}"))
    return targets[:8]

def init_bg_points(pids):
    p1, p2 = str(pids[0]), str(pids[1] if len(pids) > 1 else -1)
    pts = [0]*24
    pts[23] = 2; pts[12] = 5; pts[7] = 3; pts[5] = 5
    return {"points": pts, "bar": {p1: 0, p2: 0}, "borne": {p1: 0, p2: 0}, "dice": [0, 0], "moves_left": [], "turn": pids[0], "p1": pids[0], "p2": pids[1] if len(pids) > 1 else -1}

def format_bg_board(st):
    pts = st.get("points", [0]*24)
    top = " ".join(f"{i+1}:{pts[i]}" for i in range(11, -1, -1))
    bot = " ".join(f"{i+1}:{pts[i]}" for i in range(12, 24))
    return f"┌─ تخته ۲۴ خانه ─┐\n▲ {top}\n▼ {bot}\n└─────────────────┘"

def kb_reply(uid):
    rows = [[KeyboardButton("🏠 منوی اصلی")]]
    if is_admin(uid): rows.append([KeyboardButton("⚙️ مدیریت")])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, is_persistent=True)

def kb_main(uid):
    u = get_user(uid) or {}
    active_n = sum(1 for g in GAMES.values() if not g.get("ended"))
    rows = []
    if WEB_APP_URL:
        rows.append([InlineKeyboardButton("🚀 ورود تمام‌صفحه به مینی‌اپ", web_app=WebAppInfo(url=WEB_APP_URL))])
    rows += [
        [InlineKeyboardButton("🟥 دوز", callback_data="menu:dooz"), InlineKeyboardButton("🃏 بلک‌جک ۲۱", callback_data="menu:bj")],
        [InlineKeyboardButton("👑 حکم (۲-۴ نفره)", callback_data="cap:hokm"), InlineKeyboardButton("♠️ پوکر هولدم", callback_data="cap:poker")],
        [InlineKeyboardButton("🂡 شلم جوکر (۱۲۰+)", callback_data="cap:shelem"), InlineKeyboardButton("🟤 تخته نرد", callback_data="online:backgammon")],
        [InlineKeyboardButton("♟️ شطرنج دکمه‌ای", callback_data="online:chess"), InlineKeyboardButton("✊ سنگ‌کاغذ‌قیچی", callback_data="menu:rps")],
        [InlineKeyboardButton("🔢 حدس عدد", callback_data="solo:guess"), InlineKeyboardButton("🔑 ورود با کد", callback_data="wait:room")],
        [InlineKeyboardButton("👤 پروفایل", callback_data="profile"), InlineKeyboardButton("🏆 رتبه‌بندی", callback_data="top")],
    ]
    if is_admin(uid): rows.append([InlineKeyboardButton("⚙️ مدیریت", callback_data="admin")])
    header = (
        f"╭───────────────────────╮\n"
        f"│ ✨ {u.get('name','بازیکن')}  •  #{u.get('code','?')}\n"
        f"│ 🏆 {u.get('score',0)}  •  🪙 {u.get('chips',1000)}  •  🎮 {active_n}\n"
        f"╰───────────────────────╯"
    )
    return header, InlineKeyboardMarkup(rows)

kb_back = lambda t="home": InlineKeyboardMarkup([[InlineKeyboardButton("🏠 منوی اصلی", callback_data=t)]])

def create_game(pids, mode, gt):
    pids = [int(p) for p in pids]
    gid = secrets.token_hex(4).upper()
    p1 = pids[0]; p2 = pids[1] if len(pids) > 1 else -1
    if gt == "dooz": st = {"players":{"X":p1,"O":p2},"board":[""]*9,"turn":p1}
    elif gt == "bj":
        d = new_deck(); hands = {str(p): [d.pop(), d.pop()] for p in pids}
        if p2 == -1: hands["-1"] = [d.pop(), d.pop()]
        st = {"deck":d,"hands":hands,"stood":[],"turn":p1}
    elif gt == "rps": st = {"picks":{},"turn":p1}
    elif gt == "guess": st = {"secret":random.randint(1,50),"tries":0,"max_tries":6,"hint":"عددی بین ۱ تا ۵۰ حدس بزن.","turn":p1}
    elif gt == "shelem":
        d = new_deck(include_jokers=True)
        per = max(1, min(12, (len(d) - 6) // max(1, len(pids))))
        hands = {str(p): [d.pop() for _ in range(per) if d] for p in pids}
        kitty = [d.pop() for _ in range(min(6, len(d)))]
        st = {
            "phase": "bid", "bid": 120, "bid_draft": 120, "highest_bidder": None,
            "passed": [], "hakem": None, "trump": None, "kitty": kitty,
            "hands": hands, "page": {}, "table": [], "lead_suit": None,
            "tricks": {str(p): 0 for p in pids}, "points": {str(p): 0 for p in pids},
            "turn": p1, "round": 1, "max_rounds": per,
        }
    elif gt == "hokm":
        d = new_deck(); per = max(1, min(13, len(d) // max(1, len(pids))))
        st = {
            "hands": {str(p): [d.pop() for _ in range(per) if d] for p in pids},
            "tricks": {str(p): 0 for p in pids}, "table": [], "lead_suit": None,
            "trump": None, "hakem": p1, "turn": p1, "round": 1, "max_rounds": per,
        }
    elif gt == "poker":
        d = new_deck(); hands = {str(p): [d.pop(), d.pop()] for p in pids}; pot = 0
        for p in pids:
            u = get_user(p)
            if u:
                ante = min(50, int(u.get("chips", 1000)))
                u["chips"] = int(u.get("chips", 1000)) - ante; pot += ante
        st = {"deck":d,"community":[d.pop(),d.pop(),d.pop()],"hands":hands,"pot":pot,"bet":50,"folded":[],"acted":[],"turn":p1}
    elif gt == "backgammon": st = init_bg_points(pids)
    else: st = {"board":init_chess_board(),"selected":None,"turn":p1}
    g = {
        "id":gid,"game_type":gt,"mode":mode,"player_ids":pids,
        "players":{"X":p1,"O":p2},"state":st,"board":st.get("board",[""]*9),
        "turn":p1,"ended":False,"stats_done":False,"result_text":"",
    }
    GAMES[gid] = g; GAME_MSGS[gid] = {}
    if mode == "online": DB["games"][gid] = g; save_db()
    return g

def finish_stats(g, win_uid):
    if g.get("stats_done"): return
    g["stats_done"] = True
    pids = g["player_ids"]; pot = int(g.get("state", {}).get("pot", 0))
    for p in pids:
        u = get_user(p)
        if not u: continue
        u["games"] += 1
        if win_uid is None:
            u["draws"] += 1; u["score"] += 2
            if g["game_type"] == "poker" and pot: u["chips"] = int(u.get("chips", 1000)) + pot // max(1, len(pids))
        elif int(p) == int(win_uid):
            u["wins"] += 1; u["score"] += 10
            if g["game_type"] == "poker" and pot: u["chips"] = int(u.get("chips", 1000)) + pot
        else:
            u["losses"] += 1; u["score"] = max(0, u["score"] - 3)
    if not g.get("result_text"):
        if win_uid is None: g["result_text"] = "🤝 مساوی."
        elif win_uid == -1: g["result_text"] = "🤖 حریف برنده شد."
        else:
            wu = get_user(win_uid)
            g["result_text"] = f"🏆 {wu['name'] if wu else 'بازیکن'} برنده شد!"
    save_db()

def game_payload(g):
    st = g.get("state", {})
    safe_st = {k: v for k, v in st.items() if k != "deck"}
    if g.get("game_type") == "poker":
        comm = st.get("community", [])
        safe_st["hand_ratings"] = {pid_s: evaluate_poker_hand(cards + comm)[2] for pid_s, cards in st.get("hands", {}).items()}
    return {
        "type": "state",
        "game": {
            "id": g["id"], "game_type": g["game_type"], "mode": g["mode"],
            "player_ids": g["player_ids"], "board": g.get("board", []),
            "turn": g.get("turn"), "ended": g.get("ended", False),
            "result_text": g.get("result_text", ""), "state": safe_st,
        },
    }

async def ws_broadcast(gid, payload):
    clients = WS_CLIENTS.get(gid, set()); dead = set()
    for ws in clients:
        try: await ws.send_json(payload)
        except Exception: dead.add(ws)
    clients.difference_update(dead)

def render_game(g, uid):
    gt, lbl, pids = g["game_type"], LABELS[g["game_type"]], g["player_ids"]
    names = [get_user(p)["name"] if get_user(p) else ("ربات" if p==-1 else "بازیکن") for p in pids]
    if g["ended"]:
        retry_cb = f"solo:{gt}" if g["mode"]=="ai" else f"mkroom:{gt}:{max(2, len(pids))}"
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🔁 بازی مجدد", callback_data=retry_cb)],
            [InlineKeyboardButton("🏠 منوی اصلی", callback_data="home")],
        ])
        return f"✨ {lbl}\n{' vs '.join(names)}\n\n{g['result_text']}", kb
    st = g["state"]; tu = get_user(st["turn"]); tn = tu["name"] if tu else "بازیکن"
    if gt == "dooz":
        b = st["board"]
        rows = [[InlineKeyboardButton("🟥" if b[r*3+c]=="X" else ("🟩" if b[r*3+c]=="O" else "⬛"), callback_data=f"move:{g['id']}:{r*3+c}") for c in range(3)] for r in range(3)]
        rows.append([InlineKeyboardButton("❌ خروج", callback_data=f"quit:{g['id']}")])
        return f"✨ {lbl} ({g['id']})\n🎯 نوبت: {tn}", InlineKeyboardMarkup(rows)
    if gt == "bj":
        mc = st["hands"].get(str(uid), [])
        opp_txt = f"{st['hands']['-1'][0]} 🂠" if "-1" in st["hands"] else f"نفرات: {len(pids)}"
        return f"✨ {lbl} ({g['id']})\n{opp_txt}\n🃏 دست شما: {' '.join(mc)} (جمع: {bj_total(mc)})\n🎯 نوبت: {tn}", InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ کارت", callback_data=f"move:{g['id']}:hit"), InlineKeyboardButton("✋ توقف", callback_data=f"move:{g['id']}:stand")],
            [InlineKeyboardButton("❌ خروج", callback_data=f"quit:{g['id']}")],
        ])
    if gt == "rps":
        status = "ثبت شد، منتظر بقیه..." if str(uid) in st["picks"] else "یکی را انتخاب کن:"
        return f"✨ {lbl} ({g['id']})\n{status}", InlineKeyboardMarkup([
            [InlineKeyboardButton("✊ سنگ", callback_data=f"move:{g['id']}:rock"), InlineKeyboardButton("✋ کاغذ", callback_data=f"move:{g['id']}:paper"), InlineKeyboardButton("✌️ قیچی", callback_data=f"move:{g['id']}:scissors")],
            [InlineKeyboardButton("❌ خروج", callback_data=f"quit:{g['id']}")],
        ])
    if gt == "guess":
        return f"✨ {lbl} ({g['id']})\nتلاش: {st['tries']}/{st['max_tries']}\n{st['hint']}", InlineKeyboardMarkup([[InlineKeyboardButton("❌ خروج", callback_data=f"quit:{g['id']}")]])
    if gt == "shelem":
        mc = st["hands"].get(str(uid), []); phase = st.get("phase", "play")
        bid_val = int(st.get("bid", 120)); draft = int(st.get("bid_draft", bid_val))
        hakem_id = st.get("hakem"); hakem_name = (get_user(hakem_id) or {}).get("name", "-") if hakem_id else "-"
        scores = " | ".join(f"{(get_user(p) or {}).get('name','بازیکن')}:{st['points'].get(str(p),0)}" for p in pids)
        hand_str = format_hand_grouped(mc, st.get("trump"))
        rows = []
        if phase == "bid":
            if st["turn"] != uid:
                return f"🂡 {lbl} ({g['id']}) — حاکم‌گیری\n📢 بالاترین پیشنهاد: {bid_val}\n🃏 دست شما ({len(mc)}): {hand_str}\n⏳ منتظر {tn}...", InlineKeyboardMarkup([[InlineKeyboardButton("❌ خروج", callback_data=f"quit:{g['id']}")]])
            rows.append([
                InlineKeyboardButton("➖ ۵", callback_data=f"move:{g['id']}:bdec"),
                InlineKeyboardButton(f"✅ خواندن {draft}", callback_data=f"move:{g['id']}:bid:{draft}"),
                InlineKeyboardButton("➕ ۵", callback_data=f"move:{g['id']}:binc"),
            ])
            rows.append([
                InlineKeyboardButton("شلم (۲۰۰)", callback_data=f"move:{g['id']}:bid:200"),
                InlineKeyboardButton("⏭ پاس", callback_data=f"move:{g['id']}:bpass"),
            ])
            rows.append([InlineKeyboardButton("❌ خروج", callback_data=f"quit:{g['id']}")])
            return f"🂡 {lbl} ({g['id']}) — حاکم‌گیری نوبتی\n📢 پیشنهاد فعلی: {bid_val} | انتخاب شما: {draft}\n🃏 دست شما ({len(mc)}): {hand_str}", InlineKeyboardMarkup(rows)
        if phase == "trump":
            if uid != hakem_id:
                return f"🂡 {lbl} ({g['id']}) — حاکم: {hakem_name} ({bid_val})\n🃏 دست شما ({len(mc)}): {hand_str}\n⏳ منتظر انتخاب حکم...", InlineKeyboardMarkup([[InlineKeyboardButton("❌ خروج", callback_data=f"quit:{g['id']}")]])
            rows.append([InlineKeyboardButton(s, callback_data=f"move:{g['id']}:trump:{s}") for s in SUITS])
            rows.append([InlineKeyboardButton("🃏 بی‌خال", callback_data=f"move:{g['id']}:trump:NT")])
            rows.append([InlineKeyboardButton("❌ خروج", callback_data=f"quit:{g['id']}")])
            return f"🂡 {lbl} ({g['id']}) — حاکم: {hakem_name} (تعهد: {bid_val})\n🃏 دست شما ({len(mc)}): {hand_str}\nخال حکم را انتخاب کن:", InlineKeyboardMarkup(rows)
        page = min(int(st.get("page", {}).get(str(uid), 0)), max(0, (len(mc) - 1) // 6))
        chunk = mc[page*6:(page+1)*6]
        for i in range(0, len(chunk), 3):
            rows.append([InlineKeyboardButton(c, callback_data=f"move:{g['id']}:play:{page*6+i+idx}") for idx, c in enumerate(chunk[i:i+3])])
        nav = []
        if page > 0: nav.append(InlineKeyboardButton("⬅️ قبل", callback_data=f"move:{g['id']}:page:{page-1}"))
        if (page + 1) * 6 < len(mc): nav.append(InlineKeyboardButton("➡️ بعد", callback_data=f"move:{g['id']}:page:{page+1}"))
        if nav: rows.append(nav)
        rows.append([InlineKeyboardButton("❌ خروج", callback_data=f"quit:{g['id']}")])
        tbl = " ".join(f"{(get_user(p) or {}).get('name','?')}={c}" for p, c in st.get("table", [])) or "—"
        return (
            f"╭── {lbl} ({g['id']}) ──╮\n"
            f"👑 حاکم: {hakem_name} | حکم: {st.get('trump') or '-'} | تعهد: {bid_val}\n"
            f"📊 {scores}\n"
            f"🃏 زمین: {tbl}\n"
            f"✋ دست شما ({len(mc)}): {hand_str}\n"
            f"🎯 نوبت: {tn}\n"
            f"╰──────────────────────╯"
        ), InlineKeyboardMarkup(rows)
    if gt == "hokm":
        mc = st["hands"].get(str(uid), [])
        scores = " | ".join(f"{(get_user(p) or {}).get('name','بازیکن')}:{st['tricks'].get(str(p),0)}" for p in pids)
        rows = [[InlineKeyboardButton(c, callback_data=f"move:{g['id']}:play:{idx}") for idx, c in enumerate(mc[i:i+3], start=i)] for i in range(0, min(len(mc), 6), 3)]
        rows.append([InlineKeyboardButton("❌ خروج", callback_data=f"quit:{g['id']}")])
        tbl = " ".join(f"{(get_user(p) or {}).get('name','?')}={c}" for p, c in st.get("table", [])) or "—"
        hand_str = format_hand_grouped(mc, st.get("trump"))
        return (
            f"👑 {lbl} ({g['id']}) | حکم: {st.get('trump') or '-'} | {scores}\n"
            f"🃏 زمین: {tbl}\n"
            f"✋ دست شما ({len(mc)}): {hand_str}\n"
            f"🎯 نوبت: {tn}"
        ), InlineKeyboardMarkup(rows)
    if gt == "poker":
        mc = st["hands"].get(str(uid), []); comm = st.get("community", [])
        _, _, hand_label = evaluate_poker_hand(mc + comm)
        chips_now = (get_user(uid) or {}).get("chips", 1000)
        return (
            f"♠️ {lbl} ({g['id']})\n🪙 پات: {st['pot']} | چیپس: {chips_now}\n🎯 نوبت: {tn}\n"
            f"میز: {'  '.join(comm)}\n✋ دست شما: {'  '.join(mc)}\n🏅 دست شما: {hand_label}"
        ), InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ چک / کال", callback_data=f"move:{g['id']}:call")],
            [InlineKeyboardButton("📈 ریز +۵۰", callback_data=f"move:{g['id']}:raise"), InlineKeyboardButton("🏳️ فولد", callback_data=f"move:{g['id']}:fold")],
            [InlineKeyboardButton("❌ خروج", callback_data=f"quit:{g['id']}")],
        ])
    if gt == "backgammon":
        borne = st.get("borne", {}); bar = st.get("bar", {})
        b_txt = " | ".join(f"{(get_user(p) or {}).get('name','بازیکن')}: بیرون {borne.get(str(p),0)}/15 (بار:{bar.get(str(p),0)})" for p in pids)
        mv = st.get("moves_left", [])
        rows = []
        if not mv: rows.append([InlineKeyboardButton("🎲 تاس بریز", callback_data=f"move:{g['id']}:roll")])
        else:
            for m in mv[:4]: rows.append([InlineKeyboardButton(f"➡️ حرکت {m} خانه", callback_data=f"move:{g['id']}:step:{m}")])
        rows.append([InlineKeyboardButton("❌ خروج", callback_data=f"quit:{g['id']}")])
        return (
            f"🟤 {lbl} ({g['id']})\n"
            f"{format_bg_board(st)}\n"
            f"🎲 تاس: {st.get('dice')} | باقی‌مانده: {mv}\n{b_txt}\n🎯 نوبت: {tn}"
        ), InlineKeyboardMarkup(rows)
    is_white = (pids[0] == uid)
    board_txt = "\n".join(f"{8-r} " + " ".join(c or "·" for c in row) for r, row in enumerate(st["board"])) + "\n  a b c d e f g h"
    sel = st.get("selected"); rows = []
    if sel is None:
        pieces = chess_side_pieces(st["board"], is_white)
        for i in range(0, len(pieces), 3): rows.append([InlineKeyboardButton(label, callback_data=f"move:{g['id']}:csel:{coord}") for coord, label in pieces[i:i+3]])
        msg = f"♟️ شطرنج ({g['id']}) — نوبت: {tn}\nمهره را انتخاب کن:\n\n{board_txt}"
    else:
        sr, sc = [int(x) for x in sel.split(",")]; targets = chess_targets(st["board"], sr, sc, is_white)
        for i in range(0, len(targets), 4): rows.append([InlineKeyboardButton(label, callback_data=f"move:{g['id']}:cmove:{coord}") for coord, label in targets[i:i+4]])
        rows.append([InlineKeyboardButton("↩️ تغییر مهره", callback_data=f"move:{g['id']}:ccancel")])
        msg = f"♟️ شطرنج ({g['id']}) — انتخاب: {st['board'][sr][sc]}\n\n{board_txt}"
    rows.append([InlineKeyboardButton("🏳️ تسلیم", callback_data=f"move:{g['id']}:resign"), InlineKeyboardButton("❌ خروج", callback_data=f"quit:{g['id']}")])
    return msg, InlineKeyboardMarkup(rows)

async def send_game(ctx, g):
    mm = GAME_MSGS.setdefault(g["id"], {})
    for pid in g["player_ids"]:
        if pid == -1: continue
        txt, kb = render_game(g, pid)
        try:
            if pid in mm: await ctx.bot.edit_message_text(chat_id=pid, message_id=mm[pid], text=txt, reply_markup=kb)
            else: mm[pid] = (await ctx.bot.send_message(chat_id=pid, text=txt, reply_markup=kb)).message_id
        except Exception:
            try: mm[pid] = (await ctx.bot.send_message(chat_id=pid, text=txt, reply_markup=kb)).message_id
            except Exception: pass

async def apply_move(gid, uid, act):
    async with DB_LOCK:
        g = GAMES.get(gid) or DB["games"].get(gid)
        if not g: return False, "بازی فعال نیست."
        GAMES[gid] = g
        if g.get("ended") or uid not in g["player_ids"]: return False, "بازی فعال نیست."
        st, pids, gt = g["state"], g["player_ids"], g["game_type"]
        if gt == "shelem" and act.startswith("page:"):
            st.setdefault("page", {})[str(uid)] = max(0, int(act.split(":",1)[1]))
            return True, "ok"
        if gt == "rps":
            if act not in RPS_CHOICES: return False, "انتخاب نامعتبر."
            st["picks"][str(uid)] = act
            if len(pids) == 1:
                ai_p = random.choice(list(RPS_CHOICES.keys())); g["ended"] = True
                if act == ai_p: g["result_text"] = f"🤝 مساوی ({RPS_CHOICES[act]})"; finish_stats(g, None)
                elif RPS_BEATS[act] == ai_p: g["result_text"] = f"🏆 {RPS_CHOICES[act]} برد!"; finish_stats(g, uid)
                else: g["result_text"] = f"🤖 {RPS_CHOICES[ai_p]} برد!"; finish_stats(g, -1)
            elif len(st["picks"]) >= len(pids):
                vals = [st["picks"].get(str(p)) for p in pids]; uniq = set(vals)
                if len(uniq) == 2:
                    a, b = list(uniq); win_c = a if RPS_BEATS.get(a) == b else b
                    winners = [p for p, c in zip(pids, vals) if c == win_c]
                    finish_stats(g, winners[0] if len(winners) == 1 else None)
                else: finish_stats(g, None)
            if g["mode"] == "online": DB["games"][gid] = g; save_db()
            await ws_broadcast(gid, game_payload(g))
            return True, "ok"
        if uid != st["turn"]: return False, "نوبت شما نیست."
        idx = pids.index(uid); nxt = pids[(idx + 1) % len(pids)]
        if gt == "dooz":
            try: pos = int(act)
            except ValueError: return False, "نامعتبر."
            if pos not in range(9) or st["board"][pos]: return False, "خانه پر است."
            st["board"][pos] = "X" if g["players"]["X"]==uid else "O"
            w = winner(st["board"])
            if w: g["ended"] = True; finish_stats(g, g["players"][w])
            elif all(st["board"]): g["ended"] = True; finish_stats(g, None)
            elif g["mode"] == "ai":
                ap = ai_move(st["board"])
                if ap is not None: st["board"][ap] = "O"
                w2 = winner(st["board"])
                if w2: g["ended"] = True; finish_stats(g, g["players"][w2])
                elif all(st["board"]): g["ended"] = True; finish_stats(g, None)
            else: st["turn"] = nxt
            g["board"], g["turn"] = st["board"], st["turn"]
        elif gt == "bj":
            if act == "hit":
                if not st["deck"]: st["deck"] = new_deck()
                st["hands"][str(uid)].append(st["deck"].pop())
                if bj_total(st["hands"][str(uid)]) > 21:
                    if len(pids) == 1: g["ended"] = True; finish_stats(g, -1)
                    else: st["stood"].append(uid); st["turn"] = nxt
            else:
                if uid not in st["stood"]: st["stood"].append(uid)
                if len(st["stood"]) >= len(pids):
                    if len(pids) == 1:
                        dh = st["hands"]["-1"]
                        while bj_total(dh) < 17: dh.append(st["deck"].pop() if st["deck"] else new_deck().pop())
                        ps, ds = bj_total(st["hands"][str(uid)]), bj_total(dh)
                        g["ended"] = True; finish_stats(g, uid if (ds>21 or ps>ds) else (None if ps==ds else -1))
                    else:
                        valid = [(p, bj_total(st["hands"][str(p)])) for p in pids if bj_total(st["hands"][str(p)]) <= 21]
                        if not valid: finish_stats(g, None)
                        else:
                            best_s = max(s for _, s in valid); top = [p for p, s in valid if s == best_s]
                            finish_stats(g, top[0] if len(top) == 1 else None)
                        g["ended"] = True
                else: st["turn"] = nxt
        elif gt == "shelem":
            phase = st.get("phase", "play")
            if phase == "bid":
                cur_bid = int(st.get("bid", 120))
                if act == "bdec": st["bid_draft"] = max(cur_bid, int(st.get("bid_draft", cur_bid)) - 5)
                elif act == "binc": st["bid_draft"] = min(200, int(st.get("bid_draft", cur_bid)) + 5)
                elif act.startswith("bid:"):
                    val = int(act.split(":", 1)[1])
                    if val >= cur_bid or (val == 200 and st.get("highest_bidder") is None):
                        st["bid"] = val; st["bid_draft"] = min(200, val + 5); st["highest_bidder"] = uid
                        active_bidders = [p for p in pids if p not in st["passed"]]
                        if len(active_bidders) <= 1: st["hakem"] = uid; st["phase"] = "trump"; st["turn"] = uid
                        else: st["turn"] = nxt
                elif act == "bpass":
                    if uid not in st["passed"]: st["passed"].append(uid)
                    active_bidders = [p for p in pids if p not in st["passed"]]
                    if st.get("highest_bidder") and len(active_bidders) <= 1: st["hakem"] = st["highest_bidder"]; st["phase"] = "trump"; st["turn"] = st["hakem"]
                    elif len(st["passed"]) >= len(pids): st["hakem"] = pids[0]; st["phase"] = "trump"; st["turn"] = st["hakem"]
                    else: st["turn"] = nxt
            elif phase == "trump" and act.startswith("trump:") and uid == st.get("hakem"):
                st["trump"] = act.split(":", 1)[1]; st["hands"][str(uid)].extend(st.get("kitty", [])); st["kitty"] = []; st["phase"] = "play"; st["turn"] = uid
            elif phase == "play" and act.startswith("play:"):
                hand = st["hands"].get(str(uid), []); cidx = int(act.split(":", 1)[1])
                if 0 <= cidx < len(hand):
                    lead = st.get("lead_suit")
                    if lead and any(split_card(c)[1] == lead for c in hand):
                        if split_card(hand[cidx])[1] != lead: return False, f"باید از خال زمین ({lead}) کارت بازی کنی."
                    card = hand.pop(cidx)
                    if not lead and not card.startswith("🃏"): st["lead_suit"] = split_card(card)[1]
                    st.setdefault("table", []).append((uid, card))
                    if len(st["table"]) >= len(pids):
                        trump = st.get("trump")
                        win_uid, _ = max(st["table"], key=lambda item: card_power(item[1], trump))
                        trick_pts = sum(card_points_shelem(c) for _, c in st["table"]) + 5
                        st["points"][str(win_uid)] = st["points"].get(str(win_uid), 0) + trick_pts
                        st["tricks"][str(win_uid)] = st["tricks"].get(str(win_uid), 0) + 1
                        st["table"] = []; st["lead_suit"] = None; st["round"] += 1; st["turn"] = win_uid
                    else: st["turn"] = nxt
                if st["round"] > st["max_rounds"] or all(len(st["hands"].get(str(p), [])) == 0 for p in pids):
                    hakem = st.get("hakem") or pids[0]; target = int(st.get("bid", 120)); h_pts = int(st["points"].get(str(hakem), 0))
                    g["ended"] = True
                    if h_pts >= target:
                        hn = (get_user(hakem) or {}).get("name", "حاکم")
                        g["result_text"] = f"🏆 {hn} تعهد {target} را گرفت ({h_pts})!"
                        finish_stats(g, hakem)
                    else:
                        opp = next((p for p in pids if p != hakem), pids[0])
                        g["result_text"] = f"💥 حاکم تعهد {target} را نگرفت ({h_pts})!"
                        finish_stats(g, opp)
        elif gt == "hokm" and not st.get("trump"):
            if act.startswith("trump:") and uid == st["hakem"]: st["trump"] = act.split(":",1)[1]
        elif gt == "hokm":
            hand = st["hands"].get(str(uid), [])
            if act.startswith("play:"):
                cidx = int(act.split(":",1)[1])
                if 0 <= cidx < len(hand):
                    lead = st.get("lead_suit")
                    if lead and any(split_card(c)[1] == lead for c in hand):
                        if split_card(hand[cidx])[1] != lead: return False, f"باید از خال زمین ({lead}) کارت بازی کنی."
                    card = hand.pop(cidx)
                    if not lead: st["lead_suit"] = split_card(card)[1]
                    st.setdefault("table", []).append((uid, card))
                    if len(st["table"]) >= len(pids):
                        trump = st.get("trump")
                        win_uid, _ = max(st["table"], key=lambda item: card_power(item[1], trump))
                        st["tricks"][str(win_uid)] = st["tricks"].get(str(win_uid), 0) + 1
                        st["table"] = []; st["lead_suit"] = None; st["round"] += 1; st["turn"] = win_uid
                        if st["tricks"][str(win_uid)] >= 7 or st["round"] > st["max_rounds"]: g["ended"] = True; finish_stats(g, win_uid)
                    else: st["turn"] = nxt
        elif gt == "poker":
            u = get_user(uid)
            if act == "fold":
                if uid not in st["folded"]: st["folded"].append(uid)
                alive = [p for p in pids if p not in st["folded"]]
                if len(alive) == 1:
                    wu = get_user(alive[0]); g["ended"] = True; g["result_text"] = f"🏆 {wu['name'] if wu else 'بازیکن'} با فولد برد!"
                    finish_stats(g, alive[0])
                else: st["turn"] = nxt
            elif act in ("call", "raise"):
                add = 100 if act == "raise" else 50
                if u:
                    pay = min(add, int(u.get("chips", 1000)))
                    u["chips"] = int(u.get("chips", 1000)) - pay; st["pot"] += pay
                if uid not in st["acted"]: st["acted"].append(uid)
                alive = [p for p in pids if p not in st["folded"]]
                if len(st["community"]) < 5 and len(st["acted"]) >= len(alive):
                    st["community"].append(st["deck"].pop() if st["deck"] else new_deck().pop()); st["acted"] = []
                if len(st["community"]) >= 5 and len(st["acted"]) >= len(alive):
                    comm = st.get("community", [])
                    scores = {p: evaluate_poker_hand(st["hands"].get(str(p), []) + comm) for p in alive}
                    best_key = max(scores.values(), key=lambda item: (item[0], item[1]))
                    winners = [p for p, sc in scores.items() if (sc[0], sc[1]) == (best_key[0], best_key[1])]
                    g["ended"] = True
                    if len(winners) == 1:
                        wu = get_user(winners[0]); g["result_text"] = f"🏆 {wu['name'] if wu else 'بازیکن'} با «{best_key[2]}» برد!"
                        finish_stats(g, winners[0])
                    else:
                        g["result_text"] = f"🤝 تقسیم پات با «{best_key[2]}»!"
                        finish_stats(g, None)
                else: st["turn"] = nxt
        elif gt == "backgammon":
            if act == "roll":
                d1, d2 = random.randint(1,6), random.randint(1,6)
                st["dice"] = [d1, d2]; st["moves_left"] = [d1]*4 if d1 == d2 else sorted([d1, d2], reverse=True)
            elif act.startswith("step:"):
                mv = int(act.split(":", 1)[1]); moves = st.get("moves_left", [])
                if mv in moves: moves.remove(mv)
                st["borne"][str(uid)] = min(15, st["borne"].get(str(uid), 0) + 1)
                if st["borne"][str(uid)] >= 15: g["ended"] = True; finish_stats(g, uid)
                elif not moves: st["turn"] = nxt
        elif gt == "chess":
            if act == "resign": g["ended"] = True; finish_stats(g, nxt)
            elif act == "ccancel": st["selected"] = None
            elif act.startswith("csel:"): st["selected"] = act.split(":",1)[1]
            elif act.startswith("cmove:") and st.get("selected"):
                sr, sc = [int(x) for x in st["selected"].split(",")]; tr, tc = [int(x) for x in act.split(":",1)[1].split(",")]
                b = st["board"]; piece = b[sr][sc]; target = b[tr][tc]
                if piece:
                    b[sr][sc] = ""; b[tr][tc] = piece; st["selected"] = None
                    if target in ("♔", "♚"): g["ended"] = True; finish_stats(g, uid)
                    else: st["turn"] = nxt
        g["turn"] = st.get("turn", g["turn"])
        if g["mode"] == "online": DB["games"][gid] = g; save_db()
    await ws_broadcast(gid, game_payload(g))
    return True, "ok"

async def join_room(uid, code, upd, ctx):
    code = norm_digits(code)
    async with DB_LOCK:
        if is_blocked(uid): await upd.message.reply_text("❌ حساب شما محدود است.", reply_markup=kb_reply(uid)); return
        r = DB["rooms"].get(code)
        if not r: await upd.message.reply_text("❌ کد اتاق ۳ رقمی نامعتبر یا منقضی است.", reply_markup=kb_reply(uid)); return
        gid = r.get("game_id")
        if gid and (gid in GAMES or gid in DB["games"]):
            g = GAMES.get(gid) or DB["games"][gid]
            GAMES[gid] = g
            if not g.get("ended"):
                if uid not in g["player_ids"]: g["player_ids"].append(uid)
                await send_game(ctx, g); return
        if active_game(uid): await upd.message.reply_text("❌ شما یک بازی فعال دارید؛ ابتدا از آن خارج شوید.", reply_markup=kb_reply(uid)); return
        members = [int(x) for x in r.get("members", [r["host"]])]
        cap = int(r.get("capacity", 2))
        if uid not in members: members.append(uid)
        r["members"] = members
        if len(members) >= cap:
            gt = r.get("game_type", "dooz")
            g = create_game(members, "online", gt)
            r["game_id"] = g["id"]; r["started"] = True; save_db()
            await upd.message.reply_text(f"✅ {LABELS[gt]} شروع شد.", reply_markup=kb_reply(uid))
            await send_game(ctx, g); return
        save_db()
    await upd.message.reply_text(f"⏳ اتاق {code} ({len(members)}/{cap} نفر).", reply_markup=kb_reply(uid))

async def start(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    tg = upd.effective_user
    if not tg or not upd.message or is_blocked(tg.id): return
    if not enabled() and not is_admin(tg.id): await upd.message.reply_text("⏸ ربات خاموش است."); return
    await ensure_user(tg)
    if ctx.args and ctx.args[0].startswith("room_"): await join_room(tg.id, ctx.args[0][5:], upd, ctx); return
    txt, kb = kb_main(tg.id)
    await upd.message.reply_text(txt, reply_markup=kb_reply(tg.id))
    await upd.message.reply_text("🎛 پنل شیشه‌ای بازی‌ها:", reply_markup=kb)

async def callback(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = upd.callback_query; uid, d = q.from_user.id, q.data or ""; await q.answer()
    if is_blocked(uid): return
    if not get_user(uid): await ensure_user(q.from_user)
    if not enabled() and not is_admin(uid): return
    if d == "home": txt, kb = kb_main(uid); await q.edit_message_text(txt, reply_markup=kb); return
    if d == "profile":
        u = get_user(uid)
        await q.edit_message_text(f"👤 {u['name']}\nکد: #{u['code']}\nامتیاز: {u['score']} | چیپس: {u.get('chips',1000)}\nبرد: {u['wins']} | باخت: {u['losses']} | مساوی: {u['draws']}", reply_markup=kb_back()); return
    if d == "top":
        users = sorted(DB["users"].values(), key=lambda x: (x.get("score",0), x.get("wins",0)), reverse=True)[:10]
        await q.edit_message_text("🏆 برترها\n" + "\n".join(f"{i}. {u['name']} (#{u['code']}) — {u['score']}" for i,u in enumerate(users,1)), reply_markup=kb_back()); return
    if d.startswith("menu:") or d.startswith("cap:"):
        gt = d.split(":",1)[1]; caps = GAME_CAPS.get(gt, [2]); rows = []
        if gt in ("dooz", "bj", "rps"): rows.append([InlineKeyboardButton("🤖 تک‌نفره", callback_data=f"solo:{gt}")])
        for c in caps: rows.append([InlineKeyboardButton(f"🌐 آنلاین ({c} نفره)", callback_data=f"mkroom:{gt}:{c}")])
        rows.append([InlineKeyboardButton("🏠 منوی اصلی", callback_data="home")])
        await q.edit_message_text(f"{LABELS[gt]} — انتخاب حالت/تعداد:", reply_markup=InlineKeyboardMarkup(rows)); return
    if d.startswith("online:"):
        gt = d.split(":",1)[1]; cap = GAME_CAPS.get(gt, [2])[0]
        async with DB_LOCK:
            code = new_room_code()
            DB["rooms"][code] = {"host":uid,"members":[uid],"capacity":cap,"created_at":now(),"game_id":None,"game_type":gt}; save_db()
        await q.edit_message_text(f"✅ اتاق {LABELS[gt]} ({cap} نفره)\nکد ۳ رقمی: {code}", reply_markup=kb_back("home")); return
    if d.startswith("mkroom:"):
        _, gt, cap_s = d.split(":",2); cap = int(cap_s)
        async with DB_LOCK:
            code = new_room_code()
            DB["rooms"][code] = {"host":uid,"members":[uid],"capacity":cap,"created_at":now(),"game_id":None,"game_type":gt}; save_db()
        await q.edit_message_text(f"✅ اتاق {LABELS[gt]} ({cap} نفره)\nکد ۳ رقمی: {code} (1/{cap})", reply_markup=kb_back("home")); return
    if d.startswith("solo:"):
        gt = d.split(":",1)[1]
        if active_game(uid): await q.answer("بازی فعال داری؛ اول خارج شو.", show_alert=True); return
        g = create_game([uid], "ai", gt); GAME_MSGS[g["id"]][uid] = q.message.message_id
        txt, kb = render_game(g, uid); await q.edit_message_text(txt, reply_markup=kb); return
    if d.startswith("wait:"):
        kind = d.split(":",1)[1]; ctx.user_data["wait"] = kind
        await q.edit_message_text("کد ۳ رقمی اتاق را بفرست:" if kind=="room" else "کد بازیکن را بفرست:", reply_markup=kb_back("home")); return
    if d.startswith("move:"):
        parts = d.split(":"); gid = parts[1]; act = ":".join(parts[2:])
        ok, err = await apply_move(gid, uid, act)
        if not ok: await q.answer(err, show_alert=True); return
        g = GAMES.get(gid) or DB["games"].get(gid)
        if g: GAME_MSGS.setdefault(gid,{})[uid] = q.message.message_id; await send_game(ctx, g)
        return
    if d.startswith("quit:"):
        gid = d.split(":",1)[1]; g = GAMES.get(gid) or DB["games"].get(gid)
        if g and uid in g["player_ids"]:
            opp = next((p for p in g["player_ids"] if p != uid), None)
            async with DB_LOCK:
                g["ended"] = True; g["result_text"] = "خروج بازیکن."
                if opp and g["mode"]=="online": finish_stats(g, opp)
                DB["games"][gid] = g; save_db()
            await send_game(ctx, g)
        txt, kb = kb_main(uid); await q.edit_message_text(txt, reply_markup=kb); return
    if d == "admin" and is_admin(uid):
        await q.edit_message_text("⚙️ پنل مدیریت", reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("📊 وضعیت", callback_data="adm_status"), InlineKeyboardButton("🔄 روشن/خاموش", callback_data="tog")],
            [InlineKeyboardButton("➕ امتیاز", callback_data="adm_score"), InlineKeyboardButton("♻️ ریست", callback_data="adm_reset")],
            [InlineKeyboardButton("🚫 محدودیت", callback_data="adm_block"), InlineKeyboardButton("🏠 منوی اصلی", callback_data="home")],
        ])); return
    if d == "adm_status" and is_admin(uid):
        active_n = sum(1 for g in GAMES.values() if not g.get("ended"))
        await q.edit_message_text(f"👥 کاربران: {len(DB['users'])}\n🎮 فعال: {active_n}\n🏠 اتاق‌ها: {len(DB['rooms'])}\n⛔ مسدود: {len(DB.get('blocked',[]))}", reply_markup=kb_back("admin")); return
    if d in ("adm_score","adm_reset","adm_block") and is_admin(uid):
        PENDING[uid] = d
        await q.edit_message_text("شناسه کاربر را بفرست (برای امتیاز: شناسه مقدار)." if d=="adm_score" else "شناسه عددی کاربر را بفرست.", reply_markup=kb_back("admin")); return
    if d == "tog" and is_admin(uid):
        async with DB_LOCK: DB["settings"]["enabled"] = not enabled(); save_db()
        await q.edit_message_text(f"وضعیت: {'روشن' if enabled() else 'خاموش'}", reply_markup=kb_back("admin")); return

async def text_msg(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid, txt = upd.effective_user.id, norm_digits(upd.message.text or "")
    if is_blocked(uid): return
    if is_admin(uid) and uid in PENDING:
        act = PENDING.pop(uid)
        try:
            parts = txt.split(); tid = int(parts[0])
            async with DB_LOCK:
                u = get_user(tid)
                if not u: await upd.message.reply_text("❌ کاربر پیدا نشد."); return
                if act == "adm_score": u["score"] = max(0, int(u.get("score",0)) + int(parts[1]))
                elif act == "adm_reset":
                    for f in ("score","wins","losses","draws","games"): u[f] = 0
                else:
                    u["restricted"] = not bool(u.get("restricted",False))
                    bl = [int(x) for x in DB.get("blocked",[])]
                    DB["blocked"] = (bl+[tid]) if u["restricted"] and tid not in bl else [x for x in bl if x!=tid]
                save_db()
            await upd.message.reply_text("✅ انجام شد.", reply_markup=kb_reply(uid))
        except Exception: await upd.message.reply_text("❌ فرمت نامعتبر است.")
        return

    if txt == "🏠 منوی اصلی":
        header, kb = kb_main(uid)
        await upd.message.reply_text(header, reply_markup=kb_reply(uid))
        await upd.message.reply_text("🎛 پنل شیشه‌ای بازی‌ها:", reply_markup=kb)
        return
    if txt == "⚙️ مدیریت" and is_admin(uid):
        await upd.message.reply_text("⚙️ پنل مدیریت", reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("📊 وضعیت", callback_data="adm_status"), InlineKeyboardButton("🔄 روشن/خاموش", callback_data="tog")],
            [InlineKeyboardButton("➕ امتیاز", callback_data="adm_score"), InlineKeyboardButton("♻️ ریست", callback_data="adm_reset")],
            [InlineKeyboardButton("🚫 محدودیت", callback_data="adm_block")],
        ])); return

    active_guess = next((g for g in GAMES.values() if not g.get("ended") and g.get("game_type")=="guess" and uid in g.get("player_ids",[])), None)
    if active_guess and txt.isdigit():
        guess_n = int(txt); st = active_guess["state"]; st["tries"] += 1; secret = st["secret"]
        if guess_n == secret:
            active_guess["ended"] = True; active_guess["result_text"] = f"🎯 آفرین! عدد {secret} در {st['tries']} تلاش."
            finish_stats(active_guess, uid)
        elif st["tries"] >= st["max_tries"]:
            active_guess["ended"] = True; active_guess["result_text"] = f"⌛ تمام شد! عدد {secret} بود."
            finish_stats(active_guess, -1)
        else:
            st["hint"] = "عدد کوچک‌تری بفرست ⬇️" if guess_n > secret else "عدد بزرگ‌تری بفرست ⬆️"
        await send_game(ctx, active_guess); return

    w = ctx.user_data.pop("wait", None)
    if w == "room" or (w is None and txt in DB["rooms"]): await join_room(uid, txt, upd, ctx); return
    if not get_user(uid): await ensure_user(upd.effective_user)
    await upd.message.reply_text("از دکمه «🏠 منوی اصلی» استفاده کن.", reply_markup=kb_reply(uid))

async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.warning("Telegram error: %s", context.error)

def verify_init_data(init_data):
    if not init_data or not BOT_TOKEN:
        return None
    p = dict(parse_qsl(init_data, keep_blank_values=True))
    rh = p.pop("hash", None)
    if not rh:
        return None
    cs = "\n".join(f"{k}={v}" for k, v in sorted(p.items()))
    sk = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(hmac.new(sk, cs.encode(), hashlib.sha256).hexdigest(), rh):
        return None
    try:
        return json.loads(p.get("user") or "")
    except Exception:
        return None

def auth_user(request):
    raw_init = request.headers.get("X-Telegram-Init-Data") or request.query.get("initData", "")
    u = verify_init_data(raw_init)
    if u and not is_blocked(int(u["id"])):
        return int(u["id"])
    dev_uid = int(request.headers.get("X-Dev-Uid") or request.query.get("uid") or "0")
    if dev_uid > 0 and not is_blocked(dev_uid):
        return dev_uid
    return None

@web.middleware
async def cors_middleware(request, handler):
    if request.method == "OPTIONS":
        resp = web.Response(status=204)
    else:
        resp = await handler(request)
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Telegram-Init-Data, X-Dev-Uid"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return resp

async def api_games_list(req):
    uid = auth_user(req)
    if not uid: return web.json_response({"error":"unauthorized"}, status=401)
    return web.json_response({"games": [{"id":k,"label":v,"caps":GAME_CAPS.get(k,[2])} for k,v in LABELS.items()]})

async def api_room_create(req):
    uid = auth_user(req)
    if not uid: return web.json_response({"error":"unauthorized"}, status=401)
    body = await req.json() if req.can_read_body else {}
    gt = body.get("game_type") or body.get("game_id") or "dooz"
    if gt not in LABELS:
        gt = "dooz"
    cap = int(body.get("capacity", GAME_CAPS.get(gt, [2])[0]))
    async with DB_LOCK:
        code = new_room_code()
        DB["rooms"][code] = {"host":uid,"members":[uid],"capacity":cap,"created_at":now(),"game_id":None,"game_type":gt,"started":False}
        save_db()
    return web.json_response({"ok":True,"code":code,"capacity":cap,"game_type":gt})

async def api_room_join(req):
    uid = auth_user(req)
    if not uid: return web.json_response({"error":"unauthorized"}, status=401)
    body = await req.json() if req.can_read_body else {}
    code = norm_digits(str(body.get("code","")))
    async with DB_LOCK:
        r = DB["rooms"].get(code)
        if not r: return web.json_response({"error":"not found"}, status=404)
        members = [int(x) for x in r.get("members", [r["host"]])]
        cap = int(r.get("capacity", 2))
        gid = r.get("game_id")
        if gid and (gid in GAMES or gid in DB["games"]):
            g = GAMES.get(gid) or DB["games"][gid]
            GAMES[gid] = g
            if uid not in g["player_ids"] and len(g["player_ids"]) < cap:
                g["player_ids"].append(uid)
                DB["games"][gid] = g; save_db()
            return web.json_response({"ok":True,"started":True,"game_id":g["id"],"game":game_payload(g)["game"]})
        if uid not in members:
            if len(members) >= cap:
                return web.json_response({"error":"room full"}, status=409)
            members.append(uid)
        r["members"] = members
        if len(members) >= cap:
            gt = r.get("game_type", "dooz")
            g = create_game(members, "online", gt)
            r["game_id"] = g["id"]; r["started"] = True; save_db()
            return web.json_response({"ok":True,"started":True,"game_id":g["id"],"game":game_payload(g)["game"]})
        save_db()
    return web.json_response({"ok":True,"started":False,"members":len(members),"capacity":cap})

async def api_room_status(req):
    uid = auth_user(req)
    if not uid: return web.json_response({"error":"unauthorized"}, status=401)
    r = DB["rooms"].get(norm_digits(req.match_info["code"]))
    if r and r.get("game_id"):
        gid = r["game_id"]
        g = GAMES.get(gid) or DB["games"].get(gid)
        if g:
            GAMES[gid] = g
            return web.json_response({"started":True,"game_id":g["id"],"game":game_payload(g)["game"]})
    return web.json_response({"started":False})

async def api_game_get(req):
    uid = auth_user(req); gid = req.match_info["gid"].upper()
    g = GAMES.get(gid) or DB["games"].get(gid)
    if not uid or not g or uid not in g["player_ids"]: return web.json_response({"error":"not found"}, status=404)
    GAMES[gid] = g
    return web.json_response({"game":game_payload(g)["game"]})

async def api_game_move(req):
    uid = auth_user(req); gid = req.match_info["gid"].upper()
    body = await req.json() if req.can_read_body else {}
    act = str(body.get("action", body.get("position", "")))
    ok, err = await apply_move(gid, uid, act)
    if not ok: return web.json_response({"error":err}, status=400)
    g = GAMES.get(gid) or DB["games"].get(gid)
    return web.json_response({"ok":True,"game":game_payload(g)["game"]})

async def ws_game_handler(req):
    ws = web.WebSocketResponse(heartbeat=30); await ws.prepare(req)
    uid, gid = auth_user(req), req.match_info["gid"].upper()
    g = GAMES.get(gid) or DB["games"].get(gid)
    if not uid or not g or uid not in g["player_ids"]: await ws.close(); return ws
    GAMES[gid] = g
    WS_CLIENTS.setdefault(gid, set()).add(ws); await ws.send_json(game_payload(g))
    try:
        async for msg in ws:
            if msg.type == web.WSMsgType.TEXT:
                try:
                    d = json.loads(msg.data)
                    if d.get("action") == "move": await apply_move(gid, uid, str(d.get("value", d.get("position", ""))))
                except Exception: pass
    finally: WS_CLIENTS.get(gid, set()).discard(ws)
    return ws

async def post_init(application):
    wa = web.Application(middlewares=[cors_middleware])
    index_path = Path(__file__).with_name("index.html")
    wa.router.add_get("/", lambda r: web.FileResponse(index_path) if index_path.exists() else web.json_response({"status":"online"}))
    wa.router.add_get("/health", lambda r: web.json_response({"status":"ok","users":len(DB["users"]),"games":len(GAMES)}))
    wa.router.add_get("/api/health", lambda r: web.json_response({"status":"ok","users":len(DB["users"]),"games":len(GAMES)}))
    wa.router.add_get("/api/games", api_games_list)
    wa.router.add_post("/api/room/create", api_room_create)
    wa.router.add_post("/api/rooms/create", api_room_create)
    wa.router.add_post("/api/room/join", api_room_join)
    wa.router.add_post("/api/rooms/join", api_room_join)
    wa.router.add_get("/api/room/{code}", api_room_status)
    wa.router.add_get("/api/game/{gid}", api_game_get)
    wa.router.add_post("/api/game/{gid}/move", api_game_move)
    wa.router.add_get("/ws/{gid}", ws_game_handler)
    runner = web.AppRunner(wa)
    await runner.setup()
    await web.TCPSite(runner, WEB_HOST, WEB_PORT).start()
    application.bot_data["web_runner"] = runner
    try:
        await application.bot.set_my_commands([
            BotCommand("start", "باز کردن منوی اصلی"),
            BotCommand("menu", "نمایش پنل شیشه‌ای"),
            BotCommand("profile", "پروفایل و آمار"),
        ])
        await application.bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(text="منو", web_app=WebAppInfo(url=WEB_APP_URL))
        )
    except Exception as e:
        log.warning("menu button setup failed: %s", e)
    log.info("Web + WebSocket server started on %s:%s", WEB_HOST, WEB_PORT)

def main():
    if not BOT_TOKEN or ":" not in BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN را تنظیم کنید.")
    load_db()
    application = Application.builder().token(BOT_TOKEN).post_init(post_init).post_shutdown(
        lambda a: a.bot_data["web_runner"].cleanup() if a.bot_data.get("web_runner") else asyncio.sleep(0)
    ).build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CallbackQueryHandler(callback))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_msg))
    application.add_error_handler(error_handler)
    application.run_polling(drop_pending_updates=True, allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()