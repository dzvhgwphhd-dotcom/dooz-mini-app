import asyncio
import json
import os
import random
import re
import time
from typing import Dict, List, Optional, Tuple

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse

app = FastAPI(
    title="Iranian & Classic Games Mini App",
    version="2.2.2",
    redirect_slashes=False,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def debug_405_middleware(request: Request, call_next):
    response = await call_next(request)
    if response.status_code == 405:
        allow_hdr = response.headers.get("allow", "")
        print(
            f"[405 DEBUG] method={request.method} path={request.url.path} "
            f"allow={allow_hdr} host={request.headers.get('host')}"
        )
        return JSONResponse(
            status_code=405,
            headers={"Allow": allow_hdr or "POST, OPTIONS"},
            content={
                "ok": False,
                "error": f"405 روی {request.method} {request.url.path}",
                "allow": allow_hdr,
            },
        )
    return response


STARTING_CHIPS = 20_000
TARGET_BG_MATCH_POINTS = 5
TARGET_HOKM_SETS = 7
TARGET_SHELEM_SCORE = 1200

GAMES: List[dict] = [
    {"id": "backgammon", "title": "تخته‌نرد", "mode": "2p", "icon": "🎲", "cat": "board"},
    {"id": "pool8", "title": "بیلیارد ۸-بال", "mode": "2p", "icon": "🎱", "cat": "arcade"},
    {"id": "chess", "title": "شطرنج", "mode": "2p", "icon": "♟️", "cat": "board"},
    {"id": "hokm", "title": "حکم", "mode": "4p", "icon": "♠️", "cat": "card"},
    {"id": "shelem", "title": "شلم", "mode": "4p", "icon": "🃏", "cat": "card"},
    {"id": "poker", "title": "پوکر هولدم", "mode": "multi", "icon": "🪙", "cat": "card"},
    {"id": "blackjack", "title": "بلک‌جک ۲۱", "mode": "solo_table", "icon": "🂡", "cat": "card"},
    {"id": "ttt", "title": "دوز", "mode": "2p", "icon": "❌", "cat": "board"},
    {"id": "rps", "title": "سنگ‌کاغذ‌قیچی", "mode": "2p", "icon": "✌️", "cat": "arcade"},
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
            json.dump(
                {
                    "users": DB["users"],
                    "rooms": {k: {kk: vv for kk, vv in v.items() if kk != "sockets"} for k, v in DB["rooms"].items()},
                    "games": DB["games"],
                },
                f,
                ensure_ascii=False,
            )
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

_EMOJI_PATTERN = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF]+",
    flags=re.UNICODE,
)
_LETTER_PATTERN = re.compile(r"[\u0600-\u06FFa-zA-Z]")
_ALLOWED_BODY_PATTERN = re.compile(r"^[\u0600-\u06FFa-zA-Z\s\u200c]+$")


def validate_username(name: str) -> Tuple[bool, str, str]:
    if not isinstance(name, str):
        return False, "نام معتبر نیست.", ""
    raw = name.strip()
    if not raw:
        return False, "ثبت نام کاربر اجباری است.", ""
    trailing_emojis = ""
    body = raw
    m = re.search(r"([\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\s\u200c]+)$", raw)
    if m:
        tail = m.group(1)
        if _EMOJI_PATTERN.search(tail):
            if _LETTER_PATTERN.search(tail):
                return False, "ایموجی فقط در انتهای نام مجاز است.", ""
            trailing_emojis = "".join(_EMOJI_PATTERN.findall(tail))
            body = raw[: m.start(1)].strip()
    if _EMOJI_PATTERN.search(body):
        return False, "ایموجی فقط در انتهای نام مجاز است.", ""
    body = re.sub(r"\s+", " ", body).strip()
    if not _ALLOWED_BODY_PATTERN.match(body):
        return False, "فقط حروف فارسی یا انگلیسی مجاز است.", ""
    letter_count = len(_LETTER_PATTERN.findall(body))
    if letter_count < 3 or letter_count > 30:
        return False, "طول نام باید بین ۳ تا ۳۰ حرف باشد.", ""
    clean_name = f"{body} {trailing_emojis}".strip() if trailing_emojis else body
    return True, "", clean_name


def ensure_user(uid: int, name: Optional[str] = None) -> dict:
    u_key = str(uid)
    user = DB["users"].get(u_key)
    if not user:
        user = {"uid": uid, "name": "", "chips": STARTING_CHIPS, "wins": 0, "losses": 0, "draws": 0}
        DB["users"][u_key] = user
    if name:
        ok, _, clean = validate_username(name)
        if ok:
            user["name"] = clean
    return user


def get_user_display_name(uid: int, game: Optional[dict] = None) -> str:
    if uid == -1:
        return "بات"
    if game and isinstance(game.get("players_info"), dict):
        info = game["players_info"].get(str(uid))
        if info and info.get("name"):
            return info["name"]
    u = DB["users"].get(str(uid))
    return u["name"] if (u and u.get("name")) else f"بازیکن {uid}"


def generate_two_digit_room_code() -> str:
    used = set(DB["rooms"].keys())
    candidates = [str(c) for c in range(10, 100) if str(c) not in used]
    if not candidates:
        raise ValueError("ظرفیت کدهای اتاق دو رقمی پر است.")
    return random.choice(candidates)


def max_players_for_game(game_id: str) -> int:
    return 4 if game_id in ("hokm", "shelem") else (1 if game_id == "blackjack" else 2)


SUITS = ["S", "H", "D", "C"]
RANKS = ["2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K", "A"]
RANK_VAL = {r: i + 2 for i, r in enumerate(RANKS)}


def make_deck(decks: int = 1, include_jokers: bool = False) -> List[str]:
    cards: List[str] = []
    for _ in range(decks):
        for s in SUITS:
            for r in RANKS:
                cards.append(f"{r}{s}")
        if include_jokers:
            cards.extend(["JOKER_BIG", "JOKER_SMALL"])
    random.shuffle(cards)
    return cards


def card_suit(card: str) -> str:
    return "JOKER" if card.startswith("JOKER") else card[-1]


def card_rank(card: str) -> str:
    return card if card.startswith("JOKER") else card[:-1]


def finish_stats(game: dict, winner_uid: Optional[int], draw: bool = False) -> None:
    pids = [p for p in game.get("player_ids", []) if p != -1]
    if draw:
        for pid in pids:
            ensure_user(pid)["draws"] += 1
        return
    if winner_uid is not None and winner_uid != -1:
        ensure_user(winner_uid)["wins"] += 1
        for pid in pids:
            if pid != winner_uid:
                ensure_user(pid)["losses"] += 1


def init_backgammon_state(p1: int, p2: int = -1, match_scores: Optional[dict] = None) -> dict:
    pts = [0] * 24
    pts[0], pts[5], pts[7], pts[11], pts[12], pts[16], pts[18], pts[23] = 2, -5, -3, 5, -5, 3, 5, -2
    scores = dict(match_scores or {str(p1): 0, str(p2): 0})
    scores.setdefault(str(p1), 0)
    scores.setdefault(str(p2), 0)
    return {
        "points": pts,
        "bar": {"cream": 0, "brown": 0},
        "borne_off": {"cream": 0, "brown": 0},
        "dice": [0, 0],
        "moves_left": [],
        "opening_done": False,
        "opening": {"p1": None, "p2": None, "starter": None},
        "colors": {str(p1): "cream", str(p2): "brown"},
        "match_scores": scores,
        "target_points": TARGET_BG_MATCH_POINTS,
        "turn": p1,
    }


def apply_backgammon_move(game: dict, uid: int, action: str) -> None:
    pids, st = game["player_ids"], game["state"]
    p1, p2 = pids[0], pids[1] if len(pids) > 1 else -1
    if action in ("new_match", "rematch"):
        game["state"] = init_backgammon_state(p1, p2, {str(p1): 0, str(p2): 0})
        game["turn"], game["ended"], game["result_text"] = p1, False, ""
        return
    if action == "roll" and not st.get("moves_left"):
        d1, d2 = random.randint(1, 6), random.randint(1, 6)
        st["dice"] = [d1, d2]
        st["moves_left"] = [d1, d1, d2, d2] if d1 == d2 else [d1, d2]


def init_pool8_state(p1: int, p2: int = -1) -> dict:
    balls = [{"id": 0, "group": "cue", "pocketed": False}]
    for b in range(1, 16):
        balls.append({"id": b, "group": "eight" if b == 8 else ("solids" if b < 8 else "stripes"), "pocketed": False})
    return {"balls": balls, "groups": {str(p1): None, str(p2): None}, "break_done": False, "ball_in_hand": True}


def apply_pool8_move(game: dict, uid: int, action: str) -> None:
    pids = game["player_ids"]
    p1, p2 = pids[0], pids[1] if len(pids) > 1 else -1
    if action == "rematch":
        game["state"] = init_pool8_state(p1, p2)
        game["turn"], game["ended"], game["result_text"] = p1, False, ""


def init_chess_state(p1: int, p2: int = -1) -> dict:
    back = ["r", "n", "b", "q", "k", "b", "n", "r"]
    board = [[c.upper() for c in back], ["P"] * 8, [""] * 8, [""] * 8, [""] * 8, [""] * 8, ["p"] * 8, back[:]]
    return {"board": board, "colors": {str(p1): "w", str(p2): "b"}, "status": "در جریان"}


def apply_chess_move(game: dict, uid: int, action: str) -> None:
    pids, st = game["player_ids"], game["state"]
    p1, p2 = pids[0], pids[1] if len(pids) > 1 else -1
    if action == "rematch":
        game["state"] = init_chess_state(p1, p2)
        game["turn"], game["ended"], game["result_text"] = p1, False, ""
        return
    if action.startswith("cmove:"):
        _, sc, tr, tc = [int(x) for x in action.split(":", 1)[1].split(",")[:4]]
        board = st["board"]
        sr = 0
        board[tr][tc], board[sr][sc] = board[sr][sc], ""
        game["turn"] = p2 if (uid == p1 and p2 != -1) else p1


def init_hokm_state(pids: List[int]) -> dict:
    deck = make_deck(1, include_jokers=False)
    return {"hands": [sorted(deck[i * 13 : (i + 1) * 13]) for i in range(4)], "trump": None, "phase": "choose_trump", "trick": [], "tricks": [0, 0], "set_scores": [0, 0]}


def apply_hokm_move(game: dict, uid: int, action: str) -> None:
    pids, st = game["player_ids"], game["state"]
    seat = pids.index(uid) if uid in pids else 0
    if action == "rematch":
        game["state"] = init_hokm_state(pids)
        game["turn"], game["ended"], game["result_text"] = pids[0], False, ""
    elif action.startswith("trump:"):
        st["trump"], st["phase"] = action.split(":", 1)[1], "play"
    elif action.startswith("play:") and st["hands"][seat]:
        c = action.split(":", 1)[1]
        if c in st["hands"][seat]:
            st["hands"][seat].remove(c)
            st["trick"].append({"seat": seat, "card": c})


def init_shelem_state(pids: List[int]) -> dict:
    deck = make_deck(1, include_jokers=True)
    return {"hands": [sorted(deck[i * 12 : (i + 1) * 12]) for i in range(4)], "kitty": deck[48:54], "phase": "bid", "highest_bid": 0, "bidder_seat": None, "total_scores": [0, 0]}


def apply_shelem_move(game: dict, uid: int, action: str) -> None:
    pids, st = game["player_ids"], game["state"]
    seat = pids.index(uid) if uid in pids else 0
    if action == "rematch":
        game["state"] = init_shelem_state(pids)
        game["turn"], game["ended"], game["result_text"] = pids[0], False, ""
    elif action.startswith("bid:"):
        st["highest_bid"], st["bidder_seat"], st["phase"] = int(action.split(":", 1)[1]), seat, "trump"
    elif action.startswith("trump:"):
        st["phase"] = "play"
    elif action.startswith("play:") and st["hands"][seat]:
        c = action.split(":", 1)[1]
        if c in st["hands"][seat]:
            st["hands"][seat].remove(c)


def init_poker_state(pids: List[int]) -> dict:
    deck = make_deck(1, include_jokers=False)
    stacks, hands = {}, {}
    for pid in pids:
        if pid != -1:
            u = ensure_user(pid)
            take = min(u["chips"], 2000)
            u["chips"] -= take
            stacks[str(pid)] = take
            hands[str(pid)] = [deck.pop(), deck.pop()]
    return {"deck": deck, "community": [], "stage": "preflop", "pot": 100, "stacks": stacks, "hands": hands}


def apply_poker_move(game: dict, uid: int, action: str) -> None:
    pids, st = [p for p in game["player_ids"] if p != -1], game["state"]
    if action == "rematch":
        for k, v in st.get("stacks", {}).items():
            if k.isdigit():
                ensure_user(int(k))["chips"] += v
        game["state"] = init_poker_state(pids)
        game["turn"], game["ended"], game["result_text"] = pids[0], False, ""


def init_blackjack_state(uid: int, shoe: Optional[List[str]] = None) -> dict:
    s = shoe if (shoe and len(shoe) >= 8) else make_deck(4, include_jokers=False)
    return {"shoe": s, "player": [s.pop(), s.pop()], "dealer": [s.pop(), s.pop()], "bet": 200}


def apply_blackjack_move(game: dict, uid: int, action: str) -> None:
    st, u = game["state"], ensure_user(uid)
    if action in ("next_round", "rematch"):
        game["state"] = init_blackjack_state(uid, shoe=st.get("shoe"))
        game["ended"], game["result_text"] = False, ""
    elif action == "hit" and st["shoe"]:
        st["player"].append(st["shoe"].pop())
    elif action == "stand":
        u["chips"] += st["bet"]
        game["ended"] = True
        game["result_text"] = f"🏆 پایان دست برای {get_user_display_name(uid, game)}"


def init_ttt_state(p1: int, p2: int = -1) -> dict:
    return {"board": [""] * 9, "marks": {str(p1): "X", str(p2): "O"}}


def apply_ttt_move(game: dict, uid: int, action: str) -> None:
    pids, st = game["player_ids"], game["state"]
    p1, p2 = pids[0], pids[1] if len(pids) > 1 else -1
    if action == "rematch":
        game["state"] = init_ttt_state(p1, p2)
        game["turn"], game["ended"], game["result_text"] = p1, False, ""
    elif action.startswith("cell:"):
        idx = int(action.split(":", 1)[1])
        if 0 <= idx < 9 and not st["board"][idx]:
            st["board"][idx] = st["marks"].get(str(uid), "X")
            game["turn"] = p2 if (uid == p1 and p2 != -1) else p1


def init_rps_state(p1: int, p2: int = -1) -> dict:
    return {"choices": {}, "revealed": False, "round_num": 1}


def apply_rps_move(game: dict, uid: int, action: str) -> None:
    pids, st = game["player_ids"], game["state"]
    p1, p2 = pids[0], pids[1] if len(pids) > 1 else -1
    if action == "rematch":
        st["choices"], st["revealed"] = {}, False
        game["ended"], game["result_text"] = False, ""
    elif action in ("rock", "paper", "scissors"):
        st["choices"][str(uid)] = action
        if p2 == -1:
            st["choices"][str(p2)] = random.choice(["rock", "paper", "scissors"])
        st["revealed"] = True
        game["ended"] = True
        game["result_text"] = f"🏆 نتیجه دور برای {get_user_display_name(p1, game)}"


def create_game_instance(game_id: str, player_ids: List[int], room_code: Optional[str] = None) -> dict:
    gid = f"{game_id}_{int(time.time() * 1000)}_{random.randint(10, 99)}"
    p1, p2 = player_ids[0], player_ids[1] if len(player_ids) > 1 else -1
    builders = {
        "backgammon": lambda: init_backgammon_state(p1, p2),
        "pool8": lambda: init_pool8_state(p1, p2),
        "chess": lambda: init_chess_state(p1, p2),
        "hokm": lambda: init_hokm_state(player_ids),
        "shelem": lambda: init_shelem_state(player_ids),
        "poker": lambda: init_poker_state(player_ids),
        "blackjack": lambda: init_blackjack_state(p1),
        "ttt": lambda: init_ttt_state(p1, p2),
        "rps": lambda: init_rps_state(p1, p2),
    }
    game = {
        "gid": gid,
        "game_id": game_id,
        "room_code": room_code,
        "player_ids": player_ids,
        "players_info": {str(p): {"uid": p, "name": ensure_user(p)["name"], "chips": ensure_user(p)["chips"]} for p in player_ids if p != -1},
        "turn": p1,
        "ended": False,
        "result_text": "",
        "state": builders.get(game_id, lambda: init_rps_state(p1, p2))(),
    }
    DB["games"][gid] = game
    return game


def sanitize_game_for_viewer(game: dict, viewer_uid: int) -> dict:
    payload = json.loads(json.dumps(game))
    if game["game_id"] == "poker" and isinstance(payload["state"].get("hands"), dict):
        for k in list(payload["state"]["hands"].keys()):
            if k != str(viewer_uid):
                payload["state"]["hands"][k] = ["BACK", "BACK"]
    return payload


def _dispatch_move(game: dict, uid: int, action: str) -> None:
    fn = {
        "backgammon": apply_backgammon_move,
        "pool8": apply_pool8_move,
        "chess": apply_chess_move,
        "hokm": apply_hokm_move,
        "shelem": apply_shelem_move,
        "poker": apply_poker_move,
        "blackjack": apply_blackjack_move,
        "ttt": apply_ttt_move,
        "rps": apply_rps_move,
    }.get(game["game_id"])
    if fn:
        fn(game, uid, action)


async def broadcast_room(room_code: str) -> None:
    room = DB["rooms"].get(room_code)
    if not room:
        return
    gid = room.get("game_gid") or room.get("game_id_ref")
    game = DB["games"].get(gid) if gid else None
    for ws in list(ROOM_SOCKETS.get(room_code, [])):
        try:
            await ws.send_json({"type": "state", "room": dict(room), "game": sanitize_game_for_viewer(game, getattr(ws, "_uid", 0)) if game else None})
        except Exception:
            pass


@app.get("/api/health")
async def api_health():
    return {"ok": True, "version": "2.2.2"}


@app.get("/api/games")
async def api_games():
    return {"games": GAMES, "starting_chips": STARTING_CHIPS}


@app.post("/api/register")
async def api_register(req: Request):
    try:
        data = await req.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "درخواست نامعتبر است."}, status_code=400)
    uid = int(data.get("uid", 0) or 0)
    name = data.get("name", "")
    if uid <= 0:
        return JSONResponse({"ok": False, "error": "شناسه کاربر نامعتبر است."}, status_code=400)
    ok, err, clean = validate_username(name)
    if not ok:
        return JSONResponse({"ok": False, "error": err}, status_code=400)
    async with DB_LOCK:
        user = ensure_user(uid, clean)
        _save_db()
    return {"ok": True, "user": user}


@app.post("/api/rooms/create")
async def api_create_room(req: Request):
    data = await req.json()
    uid = int(data.get("uid", 0) or 0)
    game_id = data.get("game_id", "")
    if game_id not in VALID_GAME_IDS:
        return JSONResponse({"ok": False, "error": "بازی نامعتبر است."}, status_code=400)
    user = DB["users"].get(str(uid))
    if not user or not user.get("name"):
        return JSONResponse({"ok": False, "error": "ابتدا نام کاربری معتبر ثبت کنید."}, status_code=400)
    async with DB_LOCK:
        code = generate_two_digit_room_code()
        needed = max_players_for_game(game_id)
        game = create_game_instance(game_id, [uid] + [-1] * (needed - 1), room_code=code)
        room = {"code": code, "game_id": game_id, "game_gid": game["gid"], "game_id_ref": game["gid"], "host_uid": uid, "players": [uid]}
        DB["rooms"][code] = room
        _save_db()
    return {"ok": True, "room": room, "game": sanitize_game_for_viewer(game, uid)}


@app.post("/api/rooms/join")
async def api_join_room(req: Request):
    data = await req.json()
    uid = int(data.get("uid", 0) or 0)
    code = str(data.get("code", "")).strip()
    user = DB["users"].get(str(uid))
    if not user or not user.get("name"):
        return JSONResponse({"ok": False, "error": "ابتدا نام کاربری معتبر ثبت کنید."}, status_code=400)
    async with DB_LOCK:
        room = DB["rooms"].get(code)
        if not room:
            return JSONResponse({"ok": False, "error": "اتاقی با این کد دو رقمی پیدا نشد."}, status_code=404)
        max_p = max_players_for_game(room["game_id"])
        if uid not in room["players"]:
            if len(room["players"]) >= max_p:
                return JSONResponse({"ok": False, "error": "ظرفیت اتاق پر است."}, status_code=400)
            room["players"].append(uid)
        gid = room.get("game_gid") or room.get("game_id_ref")
        game = DB["games"].get(gid) if gid else None
        if game:
            game["player_ids"] = (list(room["players"]) + [-1] * max(0, max_p - len(room["players"])))[:max_p]
            game["players_info"][str(uid)] = {"uid": uid, "name": user["name"], "chips": user["chips"]}
        _save_db()
    await broadcast_room(code)
    return {"ok": True, "room": room, "game": sanitize_game_for_viewer(game, uid) if game else None}


@app.post("/api/move")
async def api_move(req: Request):
    data = await req.json()
    uid = int(data.get("uid", 0) or 0)
    gid = data.get("gid", "")
    action = data.get("action", "")
    async with DB_LOCK:
        game = DB["games"].get(gid)
        if not game:
            return JSONResponse({"ok": False, "error": "بازی پیدا نشد."}, status_code=404)
        _dispatch_move(game, uid, action)
        _save_db()
    if game.get("room_code"):
        await broadcast_room(game["room_code"])
    return {"ok": True, "game": sanitize_game_for_viewer(game, uid)}


@app.websocket("/ws/{room_code}/{uid}")
async def ws_room(websocket: WebSocket, room_code: str, uid: int):
    await websocket.accept()
    websocket._uid = uid  # type: ignore[attr-defined]
    ROOM_SOCKETS.setdefault(room_code, []).append(websocket)
    try:
        await broadcast_room(room_code)
        while True:
            msg = json.loads(await websocket.receive_text())
            if msg.get("type") == "move":
                async with DB_LOCK:
                    game = DB["games"].get(msg.get("gid", ""))
                    if game:
                        _dispatch_move(game, uid, msg.get("action", ""))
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
    html_path = os.path.join(os.path.dirname(__file__), "index.html")
    headers = {"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"}
    if os.path.exists(html_path):
        with open(html_path, "r", encoding="utf-8") as f:
            return HTMLResponse(f.read(), headers=headers)
    return HTMLResponse("<h3>index.html یافت نشد.</h3>", headers=headers)