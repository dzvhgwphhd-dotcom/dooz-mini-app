import json
import os
import random
import time
from typing import Dict, List, Optional

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

app = FastAPI(title="Games Mini App Base", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

STARTING_CHIPS = 20_000

GAMES: List[dict] = [
    {"id": "pool8", "title": "بیلیارد", "max_p": 2, "icon": "🎱"},
    {"id": "ttt", "title": "دوز", "max_p": 2, "icon": "❌"},
    {"id": "rps", "title": "سنگ کاغذ قیچی", "max_p": 2, "icon": "✌️"},
    {"id": "hokm", "title": "حکم", "max_p": 4, "icon": "♠️"},
    {"id": "shelem", "title": "شلم", "max_p": 4, "icon": "🃏"},
    {"id": "blackjack", "title": "۲۱بلک جک", "max_p": 5, "icon": "🂡"},
    {"id": "poker", "title": "پوکر", "max_p": 5, "icon": "🪙"},
    {"id": "backgammon", "title": "تخته نرد", "max_p": 2, "icon": "🎲"},
    {"id": "chess", "title": "شطرنج", "max_p": 2, "icon": "♟️"},
]
VALID_GAME_IDS = {g["id"] for g in GAMES}
GAME_CAP = {g["id"]: g["max_p"] for g in GAMES}

USERS: Dict[str, dict] = {}
ROOMS: Dict[str, dict] = {}
GAMES_DB: Dict[str, dict] = {}
SOCKETS: Dict[str, List[WebSocket]] = {}


class CreateRoomReq(BaseModel):
    uid: int = 1
    name: Optional[str] = None
    game_id: str


class JoinRoomReq(BaseModel):
    uid: int = 1
    name: Optional[str] = None
    code: str


class MoveReq(BaseModel):
    uid: int = 1
    gid: str
    action: str


def ensure_user(uid: int, name: Optional[str] = None) -> dict:
    key = str(uid)
    user = USERS.get(key)
    if not user:
        user = {
            "uid": uid,
            "name": (name or f"کاربر {uid}").strip()[:40],
            "chips": STARTING_CHIPS,
            "wins": 0,
            "losses": 0,
            "draws": 0,
        }
        USERS[key] = user
    elif name:
        user["name"] = name.strip()[:40]
    return user


def is_bot(uid: int) -> bool:
    return uid < 0


def build_seats(game_id: str, humans: List[int]) -> List[int]:
    cap = GAME_CAP.get(game_id, 2)
    seats = [u for u in humans if not is_bot(u)][:cap]
    bot_i = 1
    while len(seats) < cap:
        seats.append(-bot_i)
        bot_i += 1
    return seats


def players_info(seats: List[int]) -> dict:
    info = {}
    for uid in seats:
        if is_bot(uid):
            info[str(uid)] = {"uid": uid, "name": f"ربات {abs(uid)}", "chips": STARTING_CHIPS, "is_bot": True}
        else:
            u = ensure_user(uid)
            info[str(uid)] = {"uid": uid, "name": u["name"], "chips": u["chips"], "is_bot": False}
    return info


def gen_code() -> str:
    free = [str(c) for c in range(10, 100) if str(c) not in ROOMS]
    if free:
        return random.choice(free)
    oldest = next(iter(ROOMS.keys()))
    ROOMS.pop(oldest, None)
    return oldest


def init_state(game_id: str, seats: List[int]) -> dict:
    if game_id == "ttt":
        return {"board": [""] * 9, "win_line": []}
    if game_id == "rps":
        return {"choices": {}, "round_num": 1}
    if game_id == "chess":
        back = ["r", "n", "b", "q", "k", "b", "n", "r"]
        board = [[c.upper() for c in back], ["P"] * 8, [""] * 8, [""] * 8, [""] * 8, [""] * 8, ["p"] * 8, back[:]]
        return {"board": board}
    if game_id == "backgammon":
        pts = [0] * 24
        pts[0], pts[5], pts[7], pts[11], pts[12], pts[16], pts[18], pts[23] = 2, -5, -3, 5, -5, 3, 5, -2
        return {"points": pts, "dice": [0, 0], "bar": {"cream": 0, "brown": 0}}
    if game_id == "blackjack":
        return {"dealer": ["AS", "9H"], "hands": {str(seats[0]): ["10S", "KH"]}, "shoe": [1] * 180, "bet": 200}
    if game_id == "poker":
        return {"community": [], "hands": {str(seats[0]): ["AS", "KS"]}, "stage": "preflop", "pot": 200}
    if game_id == "hokm":
        return {"hands": [["AS", "KH", "QD"] for _ in range(4)], "trump": None, "phase": "choose_trump", "trick": [], "set_scores": [0, 0]}
    if game_id == "shelem":
        return {"hands": [["AS", "KH", "QD"] for _ in range(4)], "phase": "bid", "highest_bid": 100, "trump": None, "trick": []}
    return {"balls": [{"id": i, "pocketed": False} for i in range(16)], "ball_in_hand": True, "foul": ""}


def make_game(game_id: str, room_code: str, humans: List[int]) -> dict:
    seats = build_seats(game_id, humans)
    gid = f"{game_id}_{int(time.time() * 1000)}_{random.randint(10, 99)}"
    game = {
        "gid": gid,
        "game_id": game_id,
        "room_code": room_code,
        "player_ids": seats,
        "players_info": players_info(seats),
        "turn": seats[0],
        "ended": False,
        "result_text": "",
        "state": init_state(game_id, seats),
    }
    GAMES_DB[gid] = game
    return game


def apply_move(game: dict, uid: int, action: str) -> None:
    gid_type = game["game_id"]
    st = game["state"]
    pids = game["player_ids"]
    if action == "rematch":
        game["state"] = init_state(gid_type, pids)
        game["ended"] = False
        game["result_text"] = ""
        game["turn"] = pids[0]
        return
    if gid_type == "ttt" and action.startswith("cell:"):
        idx = int(action.split(":", 1)[1])
        if 0 <= idx < 9 and not st["board"][idx]:
            st["board"][idx] = "X" if uid == pids[0] else "O"
            game["turn"] = pids[1] if game["turn"] == pids[0] and len(pids) > 1 else pids[0]
    elif gid_type == "rps" and action in ("rock", "paper", "scissors"):
        st["choices"][str(uid)] = action
        game["result_text"] = f"انتخاب ثبت شد: {action}"
    elif gid_type == "backgammon" and action == "roll":
        st["dice"] = [random.randint(1, 6), random.randint(1, 6)]
    elif gid_type == "chess" and action == "resign":
        game["ended"] = True
        game["result_text"] = "تسلیم ثبت شد."
    else:
        game["result_text"] = f"حرکت ثبت شد: {action}"


async def broadcast(code: str) -> None:
    room = ROOMS.get(code)
    if not room:
        return
    game = GAMES_DB.get(room.get("game_gid", ""))
    for ws in list(SOCKETS.get(code, [])):
        try:
            await ws.send_json({"type": "state", "room": room, "game": game})
        except Exception:
            pass


@app.get("/api/health")
async def health():
    return {"ok": True, "version": "1.0.0"}


@app.get("/api/games")
async def games_list():
    return {"games": GAMES, "starting_chips": STARTING_CHIPS}


@app.get("/api/user/{uid}")
async def get_user(uid: int, name: Optional[str] = None):
    return {"ok": True, "user": ensure_user(uid, name)}


@app.post("/api/rooms/create")
async def create_room(req: CreateRoomReq):
    if req.game_id not in VALID_GAME_IDS:
        return JSONResponse({"ok": False, "error": "بازی نامعتبر است."}, status_code=400)
    user = ensure_user(req.uid, req.name)
    code = gen_code()
    game = make_game(req.game_id, code, [req.uid])
    room = {
        "code": code,
        "game_id": req.game_id,
        "game_gid": game["gid"],
        "host_uid": req.uid,
        "players": [req.uid],
        "max_players": GAME_CAP[req.game_id],
    }
    ROOMS[code] = room
    return {"ok": True, "user": user, "room": room, "suggested_code": code, "game": game}


@app.post("/api/rooms/join")
async def join_room(req: JoinRoomReq):
    code = req.code.strip()
    if not (code.isdigit() and len(code) == 2):
        return JSONResponse({"ok": False, "error": "کد اتاق باید دو رقمی باشد."}, status_code=400)
    room = ROOMS.get(code)
    if not room:
        return JSONResponse({"ok": False, "error": "اتاق پیدا نشد."}, status_code=404)
    user = ensure_user(req.uid, req.name)
    if req.uid not in room["players"] and len(room["players"]) < room["max_players"]:
        room["players"].append(req.uid)
    game = GAMES_DB.get(room["game_gid"])
    if game:
        seats = build_seats(room["game_id"], room["players"])
        game["player_ids"] = seats
        game["players_info"] = players_info(seats)
        if game["turn"] not in seats:
            game["turn"] = seats[0]
    await broadcast(code)
    return {"ok": True, "user": user, "room": room, "game": game}


@app.post("/api/move")
async def move(req: MoveReq):
    game = GAMES_DB.get(req.gid)
    if not game:
        return JSONResponse({"ok": False, "error": "بازی پیدا نشد."}, status_code=404)
    apply_move(game, req.uid, req.action)
    if game.get("room_code"):
        await broadcast(game["room_code"])
    return {"ok": True, "user": ensure_user(req.uid), "game": game}


@app.websocket("/ws/{room_code}/{uid}")
async def ws_endpoint(websocket: WebSocket, room_code: str, uid: int):
    await websocket.accept()
    SOCKETS.setdefault(room_code, []).append(websocket)
    try:
        await broadcast(room_code)
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            if msg.get("type") == "move":
                game = GAMES_DB.get(msg.get("gid", ""))
                if game:
                    apply_move(game, uid, msg.get("action", ""))
                    await broadcast(room_code)
    except WebSocketDisconnect:
        pass
    finally:
        lst = SOCKETS.get(room_code, [])
        if websocket in lst:
            lst.remove(websocket)


@app.get("/", response_class=HTMLResponse)
async def serve_index():
    path = os.path.join(os.path.dirname(__file__), "index.html")
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return HTMLResponse(f.read())
    return HTMLResponse("<h3>index.html یافت نشد</h3>")