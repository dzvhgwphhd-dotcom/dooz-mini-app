import asyncio
import json
import os
import random
import time
from typing import Dict, List, Optional

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse

app = FastAPI(title="Iranian & Classic Games Mini App", version="2.3.2", redirect_slashes=False)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True, allow_methods=["*"], allow_headers=["*"])

STARTING_CHIPS = 20_000
GAMES: List[dict] = [
    {"id": "backgammon", "title": "تخته‌نرد", "icon": "🎲"},
    {"id": "pool8", "title": "بیلیارد ۸-بال", "icon": "🎱"},
    {"id": "chess", "title": "شطرنج", "icon": "♟️"},
    {"id": "hokm", "title": "حکم", "icon": "♠️"},
    {"id": "shelem", "title": "شلم", "icon": "🃏"},
    {"id": "poker", "title": "پوکر هولدم", "icon": "🪙"},
    {"id": "blackjack", "title": "بلک‌جک ۲۱", "icon": "🂡"},
    {"id": "ttt", "title": "دوز", "icon": "❌"},
    {"id": "rps", "title": "سنگ‌کاغذ‌قیچی", "icon": "✌️"},
]
VALID_GAME_IDS = {g["id"] for g in GAMES}
DB_PATH = os.environ.get("GAMES_DB_PATH", "games_state.json")
DB: dict = {"users": {}, "rooms": {}, "games": {}}
ROOM_SOCKETS: Dict[str, List[WebSocket]] = {}
DB_LOCK = asyncio.Lock()


def _save_db() -> None:
    try:
        tmp = DB_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"users": DB["users"], "rooms": DB["rooms"], "games": DB["games"]}, f, ensure_ascii=False)
        os.replace(tmp, DB_PATH)
    except Exception:
        pass


def _load_db() -> None:
    if not os.path.exists(DB_PATH):
        return
    try:
        with open(DB_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            DB["users"] = data.get("users", {})
            DB["rooms"] = data.get("rooms", {})
            DB["games"] = data.get("games", {})
    except Exception:
        pass


_load_db()


def ensure_user(uid: int, name: Optional[str] = None) -> dict:
    k = str(uid)
    clean_name = " ".join(str(name or "").split()).strip()[:40] or f"کاربر {uid}"
    user = DB["users"].get(k)
    if not user:
        user = {"uid": uid, "name": clean_name, "chips": STARTING_CHIPS, "wins": 0, "losses": 0, "draws": 0}
        DB["users"][k] = user
    elif name:
        user["name"] = clean_name
    return user


def max_players_for_game(game_id: str) -> int:
    return 4 if game_id in ("hokm", "shelem") else (1 if game_id == "blackjack" else 2)


def generate_room_code() -> str:
    used = set(DB["rooms"].keys())
    free = [str(c) for c in range(10, 100) if str(c) not in used]
    return random.choice(free) if free else str(random.randint(100, 999))


def init_state(game_id: str, pids: List[int], uid: int) -> dict:
    p1, p2 = pids[0], pids[1] if len(pids) > 1 else -1
    if game_id == "ttt":
        return {"board": [""] * 9, "marks": {str(p1): "X", str(p2): "O"}}
    if game_id == "chess":
        back = ["r", "n", "b", "q", "k", "b", "n", "r"]
        return {"board": [[c.upper() for c in back], ["P"] * 8, *["" for _ in range(4)], ["p"] * 8, back[:]]}
    if game_id == "backgammon":
        pts = [0] * 24
        pts[0], pts[5], pts[7], pts[11], pts[12], pts[16], pts[18], pts[23] = 2, -5, -3, 5, -5, 3, 5, -2
        return {"points": pts, "dice": [0, 0], "moves_left": []}
    if game_id == "blackjack":
        return {"player": ["AS", "9H"], "dealer": ["KD", "7C"], "shoe": ["2C"] * 40, "bet": 200}
    if game_id == "poker":
        return {"pot": 100, "community": [], "hands": {str(uid): ["AS", "KS"]}}
    if game_id == "hokm":
        return {"trump": None, "hands": [["AS", "KH", "QD", "JC"]], "trick": []}
    if game_id == "shelem":
        return {"highest_bid": 0, "hands": [["AS", "KH", "QD", "JC"]]}
    if game_id == "pool8":
        return {"balls": list(range(16))}
    return {"choices": {}, "revealed": False}


def apply_move(game: dict, uid: int, action: str) -> None:
    gid = game["game_id"]
    st = game["state"]
    pids = game["player_ids"]
    p1, p2 = pids[0], pids[1] if len(pids) > 1 else -1
    if action == "rematch":
        game["state"] = init_state(gid, pids, uid)
        game["turn"], game["ended"], game["result_text"] = p1, False, ""
        return
    if gid == "ttt" and action.startswith("cell:"):
        idx = int(action.split(":", 1)[1])
        if 0 <= idx < 9 and not st["board"][idx]:
            st["board"][idx] = st["marks"].get(str(uid), "X")
            game["turn"] = p2 if (uid == p1 and p2 != -1) else p1
    elif gid == "rps" and action in ("rock", "paper", "scissors"):
        st["choices"][str(uid)] = action
        st["revealed"] = True
        game["ended"] = True
        game["result_text"] = f"انتخاب شما: {action}"
    elif gid == "backgammon" and action == "roll":
        d1, d2 = random.randint(1, 6), random.randint(1, 6)
        st["dice"] = [d1, d2]
        st["moves_left"] = [d1, d1, d2, d2] if d1 == d2 else [d1, d2]
    elif gid == "blackjack" and action in ("hit", "stand", "next_round"):
        game["ended"] = action == "stand"
        game["result_text"] = "دست تمام شد" if action == "stand" else "کارت جدید"
    elif gid == "chess" and action.startswith("cmove:"):
        _, sc, tr, tc = [int(x) for x in action.split(":", 1)[1].split(",")[:4]]
        b = st["board"]
        b[tr][tc], b[0][sc] = b[0][sc], ""


async def broadcast_room(code: str) -> None:
    room = DB["rooms"].get(code)
    if not room:
        return
    game = DB["games"].get(room.get("game_gid", ""))
    for ws in list(ROOM_SOCKETS.get(code, [])):
        try:
            await ws.send_json({"type": "state", "room": room, "game": game})
        except Exception:
            pass


@app.get("/api/games")
async def api_games():
    return {"games": GAMES, "starting_chips": STARTING_CHIPS}


@app.get("/api/user/{uid}")
async def api_user(uid: int, name: Optional[str] = None):
    async with DB_LOCK:
        user = ensure_user(uid, name)
        _save_db()
    return {"ok": True, "user": user}


@app.api_route("/api/register", methods=["GET", "POST"])
async def api_register(req: Request):
    uid = 0
    name = None
    if req.method == "POST":
        try:
            data = await req.json()
            uid = int(data.get("uid", 0) or 0)
            name = data.get("name")
        except Exception:
            pass
    async with DB_LOCK:
        user = ensure_user(uid or 1, name)
        _save_db()
    return {"ok": True, "user": user}


@app.post("/api/rooms/create")
async def api_create_room(req: Request):
    data = await req.json()
    uid = int(data.get("uid", 0) or 0) or 1
    game_id = data.get("game_id", "rps")
    if game_id not in VALID_GAME_IDS:
        return JSONResponse({"ok": False, "error": "بازی نامعتبر است."}, status_code=400)
    async with DB_LOCK:
        user = ensure_user(uid, data.get("name"))
        code = generate_room_code()
        needed = max_players_for_game(game_id)
        pids = [uid] + [-1] * (needed - 1)
        gid = f"{game_id}_{int(time.time() * 1000)}_{random.randint(10, 99)}"
        game = {"gid": gid, "game_id": game_id, "room_code": code, "player_ids": pids, "turn": uid, "ended": False, "result_text": "", "state": init_state(game_id, pids, uid)}
        room = {"code": code, "game_id": game_id, "game_gid": gid, "host_uid": uid, "players": [uid]}
        DB["games"][gid] = game
        DB["rooms"][code] = room
        _save_db()
    return {"ok": True, "user": user, "room": room, "game": game}


@app.post("/api/rooms/join")
async def api_join_room(req: Request):
    data = await req.json()
    uid = int(data.get("uid", 0) or 0) or 1
    code = str(data.get("code", "")).strip()
    async with DB_LOCK:
        user = ensure_user(uid, data.get("name"))
        room = DB["rooms"].get(code)
        if not room:
            return JSONResponse({"ok": False, "error": "اتاق پیدا نشد."}, status_code=404)
        if uid not in room["players"]:
            room["players"].append(uid)
        game = DB["games"].get(room.get("game_gid", ""))
        _save_db()
    await broadcast_room(code)
    return {"ok": True, "user": user, "room": room, "game": game}


@app.post("/api/move")
async def api_move(req: Request):
    data = await req.json()
    uid = int(data.get("uid", 0) or 0) or 1
    game = DB["games"].get(data.get("gid", ""))
    if not game:
        return JSONResponse({"ok": False, "error": "بازی پیدا نشد."}, status_code=404)
    async with DB_LOCK:
        apply_move(game, uid, data.get("action", ""))
        _save_db()
    if game.get("room_code"):
        await broadcast_room(game["room_code"])
    return {"ok": True, "game": game}


@app.websocket("/ws/{room_code}/{uid}")
async def ws_room(websocket: WebSocket, room_code: str, uid: int):
    await websocket.accept()
    ROOM_SOCKETS.setdefault(room_code, []).append(websocket)
    try:
        await broadcast_room(room_code)
        while True:
            msg = json.loads(await websocket.receive_text())
            if msg.get("type") == "move":
                game = DB["games"].get(msg.get("gid", ""))
                if game:
                    async with DB_LOCK:
                        apply_move(game, uid, msg.get("action", ""))
                        _save_db()
                    await broadcast_room(room_code)
    except WebSocketDisconnect:
        pass
    finally:
        lst = ROOM_SOCKETS.get(room_code, [])
        if websocket in lst:
            lst.remove(websocket)


@app.get("/", response_class=HTMLResponse)
async def root():
    path = os.path.join(os.path.dirname(__file__), "index.html")
    headers = {"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"}
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return HTMLResponse(f.read(), headers=headers)
    return HTMLResponse("<h3>index.html یافت نشد.</h3>", headers=headers)