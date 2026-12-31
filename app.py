import asyncio
import json
import os
import random
import time
from typing import Dict, List, Optional, Tuple

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response

app = FastAPI(
    title="Iranian & Classic Games Mini App",
    version="3.2.2",
    redirect_slashes=False,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

STARTING_CHIPS = 20_000
TARGET_BG_MATCH_POINTS = 5
TARGET_HOKM_SETS = 7
TARGET_SHELEM_SCORE = 1200

# ترتیب و نام دقیق بازی‌ها (فقط فارسی)
GAMES: List[dict] = [
    {"id": "pool8", "title": "بیلیارد", "min_p": 1, "max_p": 2, "icon": "🎱", "cat": "arcade"},
    {"id": "ttt", "title": "دوز", "min_p": 1, "max_p": 2, "icon": "❌", "cat": "board"},
    {"id": "rps", "title": "سنگ کاغذ قیچی", "min_p": 1, "max_p": 2, "icon": "✌️", "cat": "arcade"},
    {"id": "hokm", "title": "حکم", "min_p": 1, "max_p": 4, "icon": "♠️", "cat": "card"},
    {"id": "shelem", "title": "شلم", "min_p": 1, "max_p": 4, "icon": "🃏", "cat": "card"},
    {"id": "blackjack", "title": "۲۱بلک جک", "min_p": 1, "max_p": 5, "icon": "🂡", "cat": "card"},
    {"id": "poker", "title": "پوکر", "min_p": 1, "max_p": 5, "icon": "🪙", "cat": "card"},
    {"id": "backgammon", "title": "تخته نرد", "min_p": 1, "max_p": 2, "icon": "🎲", "cat": "board"},
    {"id": "chess", "title": "شطرنج", "min_p": 1, "max_p": 2, "icon": "♟️", "cat": "board"},
]

GAME_CAPACITY: Dict[str, int] = {g["id"]: g["max_p"] for g in GAMES}
VALID_GAME_IDS = set(GAME_CAPACITY.keys())
DB_PATH = os.environ.get("GAMES_DB_PATH", "games_state.json")

DB: dict = {"users": {}, "rooms": {}, "games": {}}
ROOM_SOCKETS: Dict[str, List[WebSocket]] = {}
DB_LOCK = asyncio.Lock()


@app.middleware("http")
async def prevent_api_405(request: Request, call_next):
    if request.method in ("OPTIONS", "HEAD") and request.url.path.startswith("/api/"):
        return Response(status_code=204)
    response = await call_next(request)
    if response.status_code == 405 and request.url.path.startswith("/api/"):
        return JSONResponse(
            {
                "ok": False,
                "error": f"متد {request.method} در {request.url.path} مجاز نبود (405).",
                "path": str(request.url.path),
                "method": request.method,
                "fallback_supported": True,
            },
            status_code=200,
        )
    return response


@app.exception_handler(405)
async def method_not_allowed_handler(request: Request, exc):
    return JSONResponse(
        {
            "ok": False,
            "error": f"متد {request.method} برای مسیر {request.url.path} مجاز نیست (405).",
            "path": str(request.url.path),
            "method": request.method,
            "fallback_supported": True,
        },
        status_code=200,
    )


def _save_db() -> None:
    try:
        tmp = DB_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "users": DB["users"],
                    "rooms": DB["rooms"],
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


def sanitize_tg_name(name: Optional[str], uid: int) -> str:
    clean = " ".join(str(name or "").split()).strip()
    return clean[:40] if clean else f"کاربر {uid}"


def ensure_user(uid: int, name: Optional[str] = None) -> dict:
    key = str(uid)
    user = DB["users"].get(key)
    if not user:
        user = {
            "uid": uid,
            "name": sanitize_tg_name(name, uid),
            "chips": STARTING_CHIPS,
            "wins": 0,
            "losses": 0,
            "draws": 0,
        }
        DB["users"][key] = user
    elif name:
        user["name"] = sanitize_tg_name(name, uid)
    return user


def is_bot_uid(uid: int) -> bool:
    return uid < 0


def bot_name_for_uid(uid: int) -> str:
    return f"ربات {abs(int(uid))}"


def get_user_display_name(uid: int, game: Optional[dict] = None) -> str:
    if is_bot_uid(uid):
        return bot_name_for_uid(uid)
    if game and isinstance(game.get("players_info"), dict):
        info = game["players_info"].get(str(uid))
        if info and info.get("name"):
            return info["name"]
    user = DB["users"].get(str(uid))
    return user["name"] if (user and user.get("name")) else f"کاربر {uid}"


def max_players_for_game(game_id: str) -> int:
    return GAME_CAPACITY.get(game_id, 2)


def build_seats_with_bots(game_id: str, online_uids: List[int]) -> List[int]:
    cap = max_players_for_game(game_id)
    humans: List[int] = []
    for u in online_uids:
        if not is_bot_uid(u) and u not in humans:
            humans.append(u)
    humans = humans[:cap]
    seats = list(humans)
    bot_slot = 1
    while len(seats) < cap:
        seats.append(-bot_slot)
        bot_slot += 1
    return seats


def generate_two_digit_room_code() -> str:
    used = set(DB["rooms"].keys())
    candidates = [str(c) for c in range(10, 100) if str(c) not in used]
    if candidates:
        return random.choice(candidates)
    oldest_code = next(iter(DB["rooms"].keys()))
    DB["rooms"].pop(oldest_code, None)
    return oldest_code


SUITS = ["S", "H", "D", "C"]
SUIT_ORDER = {"S": 0, "H": 1, "C": 2, "D": 3}
RANKS = ["2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K", "A"]
RANK_VAL = {r: i + 2 for i, r in enumerate(RANKS)}


def make_deck(decks: int = 1, include_jokers: bool = False) -> List[str]:
    cards: List[str] = []
    for _ in range(decks):
        for s in SUITS:
            for r in RANKS:
                cards.append(f"{r}{s}")
        if include_jokers:
            cards.extend(["JOKER_SMALL", "JOKER_BIG"])
    random.shuffle(cards)
    return cards


def card_suit(card: str) -> str:
    return "JOKER" if card.startswith("JOKER") else card[-1]


def card_rank_val(card: str) -> int:
    if card == "JOKER_BIG":
        return 100
    if card == "JOKER_SMALL":
        return 99
    return RANK_VAL.get(card[:-1], 0)


def sort_hand(cards: List[str], trump: Optional[str] = None) -> List[str]:
    def key_fn(c: str) -> Tuple[int, int]:
        if c == "JOKER_BIG":
            return (-2, -100)
        if c == "JOKER_SMALL":
            return (-2, -99)
        s = card_suit(c)
        s_rank = -1 if (trump and s == trump) else SUIT_ORDER.get(s, 9)
        return (s_rank, -card_rank_val(c))

    return sorted(cards, key=key_fn)


def finish_stats(game: dict, winner_uid: Optional[int], draw: bool = False) -> None:
    pids = [p for p in game.get("player_ids", []) if not is_bot_uid(p)]
    if draw:
        for pid in pids:
            ensure_user(pid)["draws"] += 1
        return
    if winner_uid is not None and not is_bot_uid(winner_uid):
        ensure_user(winner_uid)["wins"] += 1
        for pid in pids:
            if pid != winner_uid:
                ensure_user(pid)["losses"] += 1


def _build_players_info(player_ids: List[int], existing: Optional[dict] = None) -> dict:
    info: dict = dict(existing or {})
    for p in player_ids:
        k = str(p)
        if is_bot_uid(p):
            info[k] = {"uid": p, "name": bot_name_for_uid(p), "chips": STARTING_CHIPS, "is_bot": True}
        else:
            u = ensure_user(p)
            info[k] = {"uid": p, "name": u["name"], "chips": u["chips"], "is_bot": False}
    return info


# ------------------ ۱. بیلیارد ------------------
def init_pool8_state(pids: List[int]) -> dict:
    p1 = pids[0]
    p2 = pids[1] if len(pids) > 1 else -1
    balls = [{"id": 0, "group": "cue", "pocketed": False}]
    for b in range(1, 16):
        balls.append(
            {
                "id": b,
                "group": "eight" if b == 8 else ("solids" if b < 8 else "stripes"),
                "pocketed": False,
            }
        )
    return {
        "balls": balls,
        "groups": {str(p1): None, str(p2): None},
        "break_done": False,
        "ball_in_hand": True,
        "last_shot": None,
        "foul": "",
    }


def apply_pool8_move(game: dict, uid: int, action: str) -> None:
    pids = game["player_ids"]
    p1 = pids[0]
    p2 = pids[1] if len(pids) > 1 else -1
    if action == "rematch":
        game["state"] = init_pool8_state(pids)
        game["turn"], game["ended"], game["result_text"] = p1, False, ""
        return
    if game.get("ended"):
        return
    st = game["state"]
    if action.startswith("shot:"):
        raw = action.split(":", 1)[1]
        parts = raw.split(",")
        angle = float(parts[0]) if parts and parts[0] else -1.57
        power = float(parts[1]) if len(parts) > 1 and parts[1] else 0.65
        st["last_shot"] = {"by": uid, "angle": angle, "power": power, "seq": int(time.time() * 1000)}
        remaining = [b for b in st["balls"] if not b["pocketed"] and b["id"] not in (0, 8)]
        foul = random.random() < 0.14
        pocketed_now: List[int] = []
        if foul:
            st["foul"] = f"خطای اسکرچ توسط {get_user_display_name(uid, game)}"
        else:
            st["foul"] = ""
            if remaining and random.random() < (0.38 + power * 0.35):
                target = random.choice(remaining)
                target["pocketed"] = True
                pocketed_now.append(target["id"])
                if not st["groups"].get(str(uid)) and target["group"] in ("solids", "stripes"):
                    grp = target["group"]
                    st["groups"][str(uid)] = grp
                    st["groups"][str(p2)] = "stripes" if grp == "solids" else "solids"
        st["break_done"] = True
        if not remaining and not foul and random.random() < 0.45:
            eight = next(b for b in st["balls"] if b["id"] == 8)
            eight["pocketed"] = True
            game["ended"] = True
            game["result_text"] = f"🏆 {get_user_display_name(uid, game)} برنده بیلیارد شد!"
            finish_stats(game, uid)
            return
        if foul or not pocketed_now:
            st["ball_in_hand"] = foul
            game["turn"] = p2 if uid == p1 else p1
        else:
            st["ball_in_hand"] = False


# ------------------ ۲. دوز ------------------
def init_ttt_state(pids: List[int]) -> dict:
    p1 = pids[0]
    p2 = pids[1] if len(pids) > 1 else -1
    return {"board": [""] * 9, "marks": {str(p1): "X", str(p2): "O"}, "win_line": []}


def _ttt_winner(board: List[str]) -> Tuple[str, List[int]]:
    lines = [
        [0, 1, 2], [3, 4, 5], [6, 7, 8],
        [0, 3, 6], [1, 4, 7], [2, 5, 8],
        [0, 4, 8], [2, 4, 6],
    ]
    for ln in lines:
        a, b, c = ln
        if board[a] and board[a] == board[b] == board[c]:
            return board[a], ln
    return "", []


def apply_ttt_move(game: dict, uid: int, action: str) -> None:
    pids = game["player_ids"]
    p1 = pids[0]
    p2 = pids[1] if len(pids) > 1 else -1
    if action == "rematch":
        game["state"] = init_ttt_state(pids)
        game["turn"], game["ended"], game["result_text"] = p1, False, ""
        return
    if game.get("ended") or game["turn"] != uid:
        return
    st = game["state"]
    if action.startswith("cell:"):
        idx = int(action.split(":", 1)[1])
        if 0 <= idx < 9 and not st["board"][idx]:
            mark = st["marks"].get(str(uid), "X")
            st["board"][idx] = mark
            win_mark, line = _ttt_winner(st["board"])
            if win_mark:
                st["win_line"] = line
                game["ended"] = True
                game["result_text"] = f"🏆 {get_user_display_name(uid, game)} ({win_mark}) برنده شد!"
                finish_stats(game, uid)
            elif all(st["board"]):
                game["ended"] = True
                game["result_text"] = "🤝 بازی مساوی شد."
                finish_stats(game, None, draw=True)
            else:
                game["turn"] = p2 if uid == p1 else p1


# ------------------ ۳. سنگ کاغذ قیچی ------------------
def init_rps_state(pids: List[int]) -> dict:
    p1 = pids[0]
    p2 = pids[1] if len(pids) > 1 else -1
    return {"choices": {}, "revealed": False, "round_num": 1, "scores": {str(p1): 0, str(p2): 0}}


def apply_rps_move(game: dict, uid: int, action: str) -> None:
    pids = game["player_ids"]
    p1 = pids[0]
    p2 = pids[1] if len(pids) > 1 else -1
    if action == "rematch":
        st = game["state"]
        st["choices"] = {}
        st["revealed"] = False
        st["round_num"] = int(st.get("round_num", 1)) + 1
        game["ended"], game["result_text"] = False, ""
        return
    if action not in ("rock", "paper", "scissors"):
        return
    st = game["state"]
    st["choices"][str(uid)] = action
    for pid in pids:
        if is_bot_uid(pid) and str(pid) not in st["choices"]:
            st["choices"][str(pid)] = random.choice(["rock", "paper", "scissors"])
    needed = [str(p) for p in pids]
    if all(k in st["choices"] for k in needed):
        st["revealed"] = True
        game["ended"] = True
        c1 = st["choices"].get(str(p1), "")
        c2 = st["choices"].get(str(p2), "")
        beats = {"rock": "scissors", "paper": "rock", "scissors": "paper"}
        if c1 == c2:
            game["result_text"] = "🤝 مساوی!"
            finish_stats(game, None, draw=True)
        elif beats.get(c1) == c2:
            st["scores"][str(p1)] = st["scores"].get(str(p1), 0) + 1
            game["result_text"] = f"🏆 {get_user_display_name(p1, game)} برنده این دور شد!"
            finish_stats(game, p1)
        else:
            st["scores"][str(p2)] = st["scores"].get(str(p2), 0) + 1
            game["result_text"] = f"🏆 {get_user_display_name(p2, game)} برنده این دور شد!"
            finish_stats(game, p2)
    else:
        game["result_text"] = "⏳ منتظر انتخاب بقیه بازیکنان..."


# ------------------ ۴. حکم ------------------
def init_hokm_state(pids: List[int]) -> dict:
    seats = build_seats_with_bots("hokm", pids)
    deck = make_deck(1, include_jokers=False)
    deal_order: List[dict] = []
    hands: List[List[str]] = [[] for _ in range(4)]
    for i in range(52):
        seat = i % 4
        card = deck[i]
        hands[seat].append(card)
        deal_order.append({"seq": i + 1, "seat": seat, "uid": seats[seat], "card": card})
    hands = [sort_hand(h) for h in hands]
    return {
        "hands": hands,
        "deal_order": deal_order,
        "dealer_seat": 0,
        "hakem_seat": 0,
        "trump": None,
        "phase": "choose_trump",
        "trick": [],
        "lead_suit": None,
        "tricks": [0, 0],
        "set_scores": [0, 0],
        "target_sets": TARGET_HOKM_SETS,
        "deal_seq": int(time.time() * 1000),
    }


def apply_hokm_move(game: dict, uid: int, action: str) -> None:
    pids = game["player_ids"]
    st = game["state"]
    seat = pids.index(uid) if uid in pids else 0
    if action == "rematch":
        game["state"] = init_hokm_state(pids)
        game["turn"], game["ended"], game["result_text"] = pids[0], False, ""
        return
    if action.startswith("trump:") and st["phase"] == "choose_trump":
        trump = action.split(":", 1)[1]
        if trump in SUITS:
            st["trump"] = trump
            st["phase"] = "play"
            st["hands"] = [sort_hand(h, trump=trump) for h in st["hands"]]
            game["turn"] = pids[st["hakem_seat"]]
            game["result_text"] = f"حکم انتخاب شد: {trump}"
        return
    if action.startswith("play:") and st["phase"] == "play":
        card = action.split(":", 1)[1]
        hand = st["hands"][seat]
        if card not in hand:
            return
        lead = st.get("lead_suit")
        if lead and any(card_suit(c) == lead for c in hand) and card_suit(card) != lead:
            return
        hand.remove(card)
        if not st["trick"]:
            st["lead_suit"] = card_suit(card)
        st["trick"].append({"seat": seat, "uid": uid, "card": card})
        if len(st["trick"]) == 4:
            trump = st["trump"]
            lead_s = st["lead_suit"]
            winner_entry = st["trick"][0]
            for entry in st["trick"][1:]:
                cs = card_suit(entry["card"])
                ws = card_suit(winner_entry["card"])
                if cs == trump and ws != trump:
                    winner_entry = entry
                elif cs == ws and card_rank_val(entry["card"]) > card_rank_val(winner_entry["card"]):
                    winner_entry = entry
                elif ws != trump and cs == lead_s and ws != lead_s:
                    winner_entry = entry
            w_seat = winner_entry["seat"]
            team = w_seat % 2
            st["tricks"][team] += 1
            st["trick"] = []
            st["lead_suit"] = None
            game["turn"] = pids[w_seat]
            if st["tricks"][team] >= 7:
                st["set_scores"][team] += 1
                game["result_text"] = f"تیم {team + 1} این دست را برد!"
                if st["set_scores"][team] >= st["target_sets"]:
                    game["ended"] = True
                    game["result_text"] = f"🏆 تیم {team + 1} قهرمان حکم شد!"
                    finish_stats(game, pids[team])
                else:
                    fresh = init_hokm_state(pids)
                    fresh["set_scores"] = st["set_scores"]
                    fresh["hakem_seat"] = w_seat
                    fresh["deal_seq"] = int(time.time() * 1000)
                    game["state"] = fresh
                    game["turn"] = pids[w_seat]
        else:
            game["turn"] = pids[(seat + 1) % 4]


# ------------------ ۵. شلم ------------------
def init_shelem_state(pids: List[int]) -> dict:
    seats = build_seats_with_bots("shelem", pids)
    deck = make_deck(1, include_jokers=True)
    deal_order: List[dict] = []
    hands: List[List[str]] = [[] for _ in range(4)]
    for i in range(48):
        seat = i % 4
        card = deck[i]
        hands[seat].append(card)
        deal_order.append({"seq": i + 1, "seat": seat, "uid": seats[seat], "card": card})
    kitty = deck[48:54]
    hands = [sort_hand(h) for h in hands]
    return {
        "hands": hands,
        "kitty": kitty,
        "discarded": [],
        "deal_order": deal_order,
        "dealer_seat": 0,
        "phase": "bid",
        "highest_bid": 100,
        "bidder_seat": None,
        "trump": None,
        "trick": [],
        "trick_points": [0, 0],
        "total_scores": [0, 0],
        "target_score": TARGET_SHELEM_SCORE,
        "deal_seq": int(time.time() * 1000),
    }


def apply_shelem_move(game: dict, uid: int, action: str) -> None:
    pids = game["player_ids"]
    st = game["state"]
    seat = pids.index(uid) if uid in pids else 0
    if action == "rematch":
        game["state"] = init_shelem_state(pids)
        game["turn"], game["ended"], game["result_text"] = pids[0], False, ""
        return

    if action.startswith("bid:") and st["phase"] == "bid":
        val = int(action.split(":", 1)[1])
        if val > st["highest_bid"]:
            st["highest_bid"] = val
            st["bidder_seat"] = seat
        winner_seat = st["bidder_seat"] if st["bidder_seat"] is not None else seat
        st["bidder_seat"] = winner_seat
        picked = list(st["kitty"])
        st["kitty"] = []
        st["hands"][winner_seat] = sort_hand(st["hands"][winner_seat] + picked)
        st["phase"] = "discard_6"
        game["turn"] = pids[winner_seat]
        game["result_text"] = "۶ کارت زمین برداشته شد؛ ۶ کارت از دست خود کنار بگذارید."
        return

    if action == "pass_bid" and st["phase"] == "bid":
        winner_seat = st["bidder_seat"] if st["bidder_seat"] is not None else seat
        st["bidder_seat"] = winner_seat
        picked = list(st["kitty"])
        st["kitty"] = []
        st["hands"][winner_seat] = sort_hand(st["hands"][winner_seat] + picked)
        st["phase"] = "discard_6"
        game["turn"] = pids[winner_seat]
        game["result_text"] = "۶ کارت زمین برداشته شد؛ ۶ کارت از دست خود کنار بگذارید."
        return

    if action.startswith("discard:") and st["phase"] == "discard_6":
        if seat != st["bidder_seat"]:
            return
        raw_cards = [c.strip() for c in action.split(":", 1)[1].split(",") if c.strip()]
        if len(raw_cards) != 6 or len(set(raw_cards)) != 6:
            game["result_text"] = "باید دقیقاً ۶ کارت متفاوت انتخاب کنید."
            return
        hand = st["hands"][seat]
        if not all(c in hand for c in raw_cards):
            game["result_text"] = "کارت‌های انتخاب‌شده در دست شما نیستند."
            return
        for c in raw_cards:
            hand.remove(c)
        st["discarded"] = raw_cards
        st["hands"][seat] = sort_hand(hand)
        st["phase"] = "choose_trump"
        game["result_text"] = "۶ کارت کنار گذاشته شد؛ حکم را انتخاب کنید."
        return

    if action.startswith("trump:") and st["phase"] == "choose_trump":
        trump = action.split(":", 1)[1]
        if trump in SUITS:
            st["trump"] = trump
            st["phase"] = "play"
            st["hands"] = [sort_hand(h, trump=trump) for h in st["hands"]]
            game["turn"] = pids[st["bidder_seat"] or 0]
            game["result_text"] = f"حکم شلم: {trump}"
        return

    if action.startswith("play:") and st["phase"] == "play":
        card = action.split(":", 1)[1]
        hand = st["hands"][seat]
        if card in hand:
            hand.remove(card)
            st["trick"].append({"seat": seat, "uid": uid, "card": card})
            team = seat % 2
            pts = 10 if card in ("JOKER_BIG", "JOKER_SMALL", "AS", "AH", "AD", "AC") else 5
            st["trick_points"][team] += pts
            if len(st["trick"]) == 4:
                st["trick"] = []
            game["turn"] = pids[(seat + 1) % 4]


# ------------------ ۶. ۲۱بلک جک ------------------
def _bj_score(cards: List[str]) -> int:
    total = 0
    aces = 0
    for c in cards:
        if c == "BACK":
            continue
        r = c[:-1]
        if r == "A":
            total += 11
            aces += 1
        elif r in ("K", "Q", "J", "10"):
            total += 10
        else:
            total += int(r)
    while total > 21 and aces > 0:
        total -= 10
        aces -= 1
    return total


def init_blackjack_state(pids: List[int], shoe: Optional[List[str]] = None) -> dict:
    seats = build_seats_with_bots("blackjack", pids)
    s = shoe if (shoe and len(shoe) >= 24) else make_deck(4, include_jokers=False)
    hands: Dict[str, List[str]] = {str(p): [] for p in seats}
    dealer_cards: List[str] = []
    deal_seq: List[dict] = []
    for rnd in range(2):
        for p in seats:
            c = s.pop()
            hands[str(p)].append(c)
            deal_seq.append({"target": str(p), "round": rnd + 1, "card": c})
        dc = s.pop()
        dealer_cards.append(dc)
        deal_seq.append({"target": "dealer", "round": rnd + 1, "card": dc})
    return {
        "shoe": s,
        "seats": seats,
        "hands": hands,
        "dealer": dealer_cards,
        "dealer_hidden": True,
        "deal_seq": deal_seq,
        "bet": 200,
        "phase": "player_turn",
        "deal_id": int(time.time() * 1000),
    }


def _settle_blackjack_dealer(game: dict) -> None:
    st = game["state"]
    st["dealer_hidden"] = False
    while _bj_score(st["dealer"]) < 17 and st["shoe"]:
        c = st["shoe"].pop()
        st["dealer"].append(c)
        st["deal_seq"].append({"target": "dealer", "card": c})
    d_sc = _bj_score(st["dealer"])
    st["phase"] = "done"
    game["ended"] = True
    summary: List[str] = []
    for p in game["player_ids"]:
        sc = _bj_score(st["hands"].get(str(p), []))
        if is_bot_uid(p):
            summary.append(f"{bot_name_for_uid(p)}: {sc}")
        else:
            u = ensure_user(p)
            if sc <= 21 and (d_sc > 21 or sc > d_sc):
                u["chips"] += st["bet"]
                summary.append(f"{u['name']}: برد ({sc})")
                finish_stats(game, p)
            elif sc == d_sc and sc <= 21:
                summary.append(f"{u['name']}: مساوی ({sc})")
                finish_stats(game, None, draw=True)
            else:
                u["chips"] = max(0, u["chips"] - st["bet"])
                summary.append(f"{u['name']}: باخت ({sc})")
    game["result_text"] = f"دیلر: {d_sc} | " + " • ".join(summary)


def _advance_blackjack_bots(game: dict) -> None:
    pids = game["player_ids"]
    st = game["state"]
    if game.get("ended") or st.get("phase") != "player_turn":
        return
    guard = 0
    while is_bot_uid(game["turn"]) and guard < 20:
        guard += 1
        b_uid = game["turn"]
        b_hand = st["hands"].setdefault(str(b_uid), [])
        while _bj_score(b_hand) < 17 and st["shoe"]:
            c = st["shoe"].pop()
            b_hand.append(c)
            st["deal_seq"].append({"target": str(b_uid), "card": c})
        idx = pids.index(b_uid) if b_uid in pids else 0
        if idx + 1 < len(pids):
            game["turn"] = pids[idx + 1]
        else:
            _settle_blackjack_dealer(game)
            break


def apply_blackjack_move(game: dict, uid: int, action: str) -> None:
    pids = game["player_ids"]
    st = game["state"]
    if action in ("next_round", "rematch"):
        game["state"] = init_blackjack_state(pids, shoe=st.get("shoe"))
        game["turn"], game["ended"], game["result_text"] = pids[0], False, ""
        _advance_blackjack_bots(game)
        return
    if game.get("ended") or game["turn"] != uid:
        return
    if action == "hit" and st["shoe"]:
        c = st["shoe"].pop()
        st["hands"].setdefault(str(uid), []).append(c)
        st["deal_seq"].append({"target": str(uid), "card": c})
        if _bj_score(st["hands"][str(uid)]) > 21:
            idx = pids.index(uid) if uid in pids else 0
            if idx + 1 < len(pids):
                game["turn"] = pids[idx + 1]
                _advance_blackjack_bots(game)
            else:
                _settle_blackjack_dealer(game)
    elif action == "stand":
        idx = pids.index(uid) if uid in pids else 0
        if idx + 1 < len(pids):
            game["turn"] = pids[idx + 1]
            _advance_blackjack_bots(game)
        else:
            _settle_blackjack_dealer(game)


# ------------------ ۷. پوکر ------------------
def init_poker_state(pids: List[int]) -> dict:
    seats = build_seats_with_bots("poker", pids)
    deck = make_deck(1, include_jokers=False)
    stacks: Dict[str, int] = {}
    hands: Dict[str, List[str]] = {}
    deal_seq: List[dict] = []
    for rnd in range(2):
        for p in seats:
            if rnd == 0:
                if is_bot_uid(p):
                    stacks[str(p)] = STARTING_CHIPS
                else:
                    u = ensure_user(p)
                    take = min(u["chips"], 2000)
                    u["chips"] -= take
                    stacks[str(p)] = take
                hands[str(p)] = []
            c = deck.pop()
            hands[str(p)].append(c)
            deal_seq.append({"target": str(p), "round": rnd + 1, "card": c})
    return {
        "deck": deck,
        "seats": seats,
        "community": [],
        "dealer_seat": 0,
        "stage": "preflop",
        "pot": 100 * len(seats),
        "current_bet": 100,
        "stacks": stacks,
        "hands": hands,
        "folded": [],
        "deal_seq": deal_seq,
        "hand_id": int(time.time() * 1000),
    }


def apply_poker_move(game: dict, uid: int, action: str) -> None:
    pids = game["player_ids"]
    st = game["state"]
    if action == "rematch":
        for k, v in st.get("stacks", {}).items():
            if k.lstrip("-").isdigit() and not is_bot_uid(int(k)):
                ensure_user(int(k))["chips"] += v
        game["state"] = init_poker_state(pids)
        game["turn"], game["ended"], game["result_text"] = pids[0], False, ""
        return
    if game.get("ended"):
        return
    ukey = str(uid)
    if action == "fold":
        if ukey not in st["folded"]:
            st["folded"].append(ukey)
    elif action == "call":
        take = min(st["stacks"].get(ukey, 0), 100)
        st["stacks"][ukey] = st["stacks"].get(ukey, 0) - take
        st["pot"] += take
    elif action.startswith("raise:"):
        amt = int(action.split(":", 1)[1] or 200)
        take = min(st["stacks"].get(ukey, 0), amt)
        st["stacks"][ukey] = st["stacks"].get(ukey, 0) - take
        st["pot"] += take
        st["current_bet"] += take

    for p in pids:
        if is_bot_uid(p) and str(p) not in st["folded"]:
            bk = str(p)
            if random.random() < 0.15:
                st["folded"].append(bk)
            else:
                take = min(st["stacks"].get(bk, 0), 100)
                st["stacks"][bk] = st["stacks"].get(bk, 0) - take
                st["pot"] += take

    alive = [p for p in pids if str(p) not in st["folded"]]
    if len(alive) == 1:
        winner = alive[0]
        if not is_bot_uid(winner):
            ensure_user(winner)["chips"] += st["pot"]
            finish_stats(game, winner)
        game["ended"] = True
        game["result_text"] = f"🏆 {get_user_display_name(winner, game)} پات ({st['pot']}) را برد!"
        return

    deck = st.get("deck", [])
    if st["stage"] == "preflop" and len(deck) >= 3:
        st["community"] = [deck.pop(), deck.pop(), deck.pop()]
        st["stage"] = "flop"
    elif st["stage"] == "flop" and deck:
        st["community"].append(deck.pop())
        st["stage"] = "turn"
    elif st["stage"] == "turn" and deck:
        st["community"].append(deck.pop())
        st["stage"] = "river"
    elif st["stage"] == "river":
        winner = random.choice(alive) if alive else uid
        if not is_bot_uid(winner):
            ensure_user(winner)["chips"] += st["pot"]
            finish_stats(game, winner)
        game["ended"] = True
        game["result_text"] = f"🏆 پایان دست؛ {get_user_display_name(winner, game)} برنده {st['pot']} سکه شد!"
        return
    idx = pids.index(uid) if uid in pids else 0
    game["turn"] = pids[(idx + 1) % len(pids)]


# ------------------ ۸. تخته نرد ------------------
def init_backgammon_state(pids: List[int], match_scores: Optional[dict] = None) -> dict:
    p1 = pids[0]
    p2 = pids[1] if len(pids) > 1 else -1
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
        "colors": {str(p1): "cream", str(p2): "brown"},
        "match_scores": scores,
        "target_points": TARGET_BG_MATCH_POINTS,
        "turn": p1,
    }


def apply_backgammon_move(game: dict, uid: int, action: str) -> None:
    pids = game["player_ids"]
    p1 = pids[0]
    p2 = pids[1] if len(pids) > 1 else -1
    if action in ("new_match", "rematch"):
        game["state"] = init_backgammon_state(pids, {str(p1): 0, str(p2): 0})
        game["turn"], game["ended"], game["result_text"] = p1, False, ""
        return
    st = game["state"]
    if action == "roll":
        d1, d2 = random.randint(1, 6), random.randint(1, 6)
        st["dice"] = [d1, d2]
        st["moves_left"] = [d1, d1, d2, d2] if d1 == d2 else [d1, d2]
        game["result_text"] = f"تاس: {d1} و {d2}"
    elif action.startswith("bmove:"):
        parts = action.split(":", 1)[1].split(",")
        if len(parts) == 2:
            src, dst = int(parts[0]), int(parts[1])
            pts = st["points"]
            color = st["colors"].get(str(uid), "cream")
            sign = 1 if color == "cream" else -1
            if 0 <= src < 24 and 0 <= dst < 24 and pts[src] * sign > 0:
                if pts[dst] * (-sign) == 1:
                    opp_color = "brown" if color == "cream" else "cream"
                    st["bar"][opp_color] += 1
                    pts[dst] = 0
                if pts[dst] * (-sign) < 2:
                    pts[src] -= sign
                    pts[dst] += sign
                    if st["moves_left"]:
                        st["moves_left"].pop(0)
                    if not st["moves_left"]:
                        game["turn"] = p2 if uid == p1 else p1


# ------------------ ۹. شطرنج ------------------
def init_chess_state(pids: List[int]) -> dict:
    p1 = pids[0]
    p2 = pids[1] if len(pids) > 1 else -1
    back = ["r", "n", "b", "q", "k", "b", "n", "r"]
    board = [
        [c.upper() for c in back],
        ["P"] * 8,
        [""] * 8,
        [""] * 8,
        [""] * 8,
        [""] * 8,
        ["p"] * 8,
        back[:],
    ]
    return {"board": board, "colors": {str(p1): "w", str(p2): "b"}, "status": "در جریان", "last_move": None}


def _bot_chess_move(board: List[List[str]]) -> None:
    moves: List[Tuple[int, int, int, int]] = []
    for r in range(8):
        for c in range(8):
            piece = board[r][c]
            if piece and piece.islower():
                for dr in (-1, 0, 1):
                    for dc in (-1, 0, 1):
                        if dr == 0 and dc == 0:
                            continue
                        nr, nc = r + dr, c + dc
                        if 0 <= nr < 8 and 0 <= nc < 8:
                            target = board[nr][nc]
                            if not target or target.isupper():
                                moves.append((r, c, nr, nc))
    if moves:
        sr, sc, tr, tc = random.choice(moves)
        board[tr][tc] = board[sr][sc]
        board[sr][sc] = ""


def apply_chess_move(game: dict, uid: int, action: str) -> None:
    pids = game["player_ids"]
    p1 = pids[0]
    p2 = pids[1] if len(pids) > 1 else -1
    if action == "rematch":
        game["state"] = init_chess_state(pids)
        game["turn"], game["ended"], game["result_text"] = p1, False, ""
        return
    if action == "resign":
        winner = p2 if uid == p1 else p1
        game["ended"] = True
        game["result_text"] = f"🏳️ تسلیم؛ {get_user_display_name(winner, game)} برنده شد!"
        finish_stats(game, winner)
        return
    if action.startswith("cmove:"):
        parts = action.split(":", 1)[1].split(",")
        if len(parts) >= 4:
            sr, sc, tr, tc = [int(x) for x in parts[:4]]
            promo = parts[4] if len(parts) > 4 and parts[4] else "q"
            board = game["state"]["board"]
            if 0 <= sr < 8 and 0 <= sc < 8 and 0 <= tr < 8 and 0 <= tc < 8:
                piece = board[sr][sc]
                if piece:
                    if piece == "P" and tr == 7:
                        piece = promo.upper()
                    elif piece == "p" and tr == 0:
                        piece = promo.lower()
                    board[tr][tc] = piece
                    board[sr][sc] = ""
                    game["state"]["last_move"] = {"from": [sr, sc], "to": [tr, tc]}
                    if is_bot_uid(p2):
                        _bot_chess_move(board)
                        game["turn"] = p1
                    else:
                        game["turn"] = p2 if uid == p1 else p1


def create_game_instance(game_id: str, online_uids: List[int], room_code: Optional[str] = None) -> dict:
    gid = f"{game_id}_{int(time.time() * 1000)}_{random.randint(10, 99)}"
    seats = build_seats_with_bots(game_id, online_uids)
    builders = {
        "pool8": lambda: init_pool8_state(seats),
        "ttt": lambda: init_ttt_state(seats),
        "rps": lambda: init_rps_state(seats),
        "hokm": lambda: init_hokm_state(seats),
        "shelem": lambda: init_shelem_state(seats),
        "blackjack": lambda: init_blackjack_state(seats),
        "poker": lambda: init_poker_state(seats),
        "backgammon": lambda: init_backgammon_state(seats),
        "chess": lambda: init_chess_state(seats),
    }
    game = {
        "gid": gid,
        "game_id": game_id,
        "room_code": room_code,
        "player_ids": seats,
        "players_info": _build_players_info(seats),
        "turn": seats[0],
        "ended": False,
        "result_text": "",
        "state": builders[game_id](),
    }
    DB["games"][gid] = game
    return game


def sanitize_game_for_viewer(game: dict, viewer_uid: int) -> dict:
    payload = json.loads(json.dumps(game))
    gid = game["game_id"]
    st = payload.get("state", {})
    if gid == "poker" and isinstance(st.get("hands"), dict):
        for k in list(st["hands"].keys()):
            if k != str(viewer_uid) and not payload.get("ended"):
                st["hands"][k] = ["BACK", "BACK"]
    elif gid == "blackjack" and st.get("dealer_hidden") and isinstance(st.get("dealer"), list) and len(st["dealer"]) > 1:
        st["dealer"][1] = "BACK"
    elif gid == "rps" and not st.get("revealed") and isinstance(st.get("choices"), dict):
        for k in list(st["choices"].keys()):
            if k != str(viewer_uid):
                st["choices"][k] = "HIDDEN"
    return payload


def _auto_play_bots_if_needed(game: dict) -> None:
    gid = game["game_id"]
    st = game.get("state", {})
    pids = game.get("player_ids", [])
    if game.get("ended") or not pids:
        return
    if gid == "ttt" and is_bot_uid(game.get("turn", 0)):
        board = st.get("board", [])
        empty = [i for i, v in enumerate(board) if not v]
        if empty:
            apply_ttt_move(game, game["turn"], f"cell:{random.choice(empty)}")
    elif gid == "hokm":
        seat = pids.index(game["turn"]) if game["turn"] in pids else 0
        if is_bot_uid(game["turn"]):
            if st.get("phase") == "choose_trump":
                apply_hokm_move(game, game["turn"], f"trump:{random.choice(SUITS)}")
            elif st.get("phase") == "play":
                hand = st["hands"][seat]
                if hand:
                    lead = st.get("lead_suit")
                    legal = [c for c in hand if card_suit(c) == lead] if lead else hand
                    card = random.choice(legal or hand)
                    apply_hokm_move(game, game["turn"], f"play:{card}")
    elif gid == "shelem":
        seat = pids.index(game["turn"]) if game["turn"] in pids else 0
        if is_bot_uid(game["turn"]):
            phase = st.get("phase")
            if phase == "bid":
                apply_shelem_move(game, game["turn"], "pass_bid")
            elif phase == "discard_6":
                hand = list(st["hands"][seat])
                if len(hand) >= 6:
                    apply_shelem_move(game, game["turn"], "discard:" + ",".join(hand[:6]))
            elif phase == "choose_trump":
                apply_shelem_move(game, game["turn"], f"trump:{random.choice(SUITS)}")
            elif phase == "play":
                hand = st["hands"][seat]
                if hand:
                    apply_shelem_move(game, game["turn"], f"play:{random.choice(hand)}")


def _dispatch_move(game: dict, uid: int, action: str) -> None:
    fn = {
        "pool8": apply_pool8_move,
        "ttt": apply_ttt_move,
        "rps": apply_rps_move,
        "hokm": apply_hokm_move,
        "shelem": apply_shelem_move,
        "blackjack": apply_blackjack_move,
        "poker": apply_poker_move,
        "backgammon": apply_backgammon_move,
        "chess": apply_chess_move,
    }.get(game["game_id"])
    if fn:
        fn(game, uid, action)
        _auto_play_bots_if_needed(game)
        game["players_info"] = _build_players_info(game.get("player_ids", []), game.get("players_info"))


async def broadcast_room(room_code: str) -> None:
    room = DB["rooms"].get(room_code)
    if not room:
        return
    gid = room.get("game_gid")
    game = DB["games"].get(gid) if gid else None
    for ws in list(ROOM_SOCKETS.get(room_code, [])):
        try:
            viewer_uid = getattr(ws, "_uid", 0)
            await ws.send_json(
                {
                    "type": "state",
                    "room": dict(room),
                    "game": sanitize_game_for_viewer(game, viewer_uid) if game else None,
                }
            )
        except Exception:
            pass


@app.get("/api/health")
async def api_health():
    return {"ok": True, "version": "3.2.2"}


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
async def api_register_compat(req: Request):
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


@app.api_route("/api/rooms/create", methods=["GET", "POST"])
@app.api_route("/api/rooms/create/", methods=["GET", "POST"])
async def api_create_room(req: Request):
    data: dict = {}
    if req.method == "POST":
        try:
            data = await req.json()
        except Exception:
            data = {}
    else:
        data = dict(req.query_params)
    uid = int(data.get("uid", 0) or 0) or 1
    game_id = str(data.get("game_id", "") or "")
    if game_id not in VALID_GAME_IDS:
        return JSONResponse({"ok": False, "error": "بازی نامعتبر است."}, status_code=400)
    tg_name = data.get("name")
    async with DB_LOCK:
        user = ensure_user(uid, tg_name)
        code = generate_two_digit_room_code()
        cap = max_players_for_game(game_id)
        game = create_game_instance(game_id, [uid], room_code=code)
        room = {
            "code": code,
            "game_id": game_id,
            "game_gid": game["gid"],
            "host_uid": uid,
            "players": [uid],
            "max_players": cap,
            "bot_count": sum(1 for p in game["player_ids"] if is_bot_uid(p)),
        }
        DB["rooms"][code] = room
        _save_db()
    return {"ok": True, "user": user, "room": room, "suggested_code": code, "game": sanitize_game_for_viewer(game, uid)}


@app.api_route("/api/rooms/join", methods=["GET", "POST"])
@app.api_route("/api/rooms/join/", methods=["GET", "POST"])
async def api_join_room(req: Request):
    data: dict = {}
    if req.method == "POST":
        try:
            data = await req.json()
        except Exception:
            data = {}
    else:
        data = dict(req.query_params)
    uid = int(data.get("uid", 0) or 0) or 1
    code = str(data.get("code", "")).strip()
    if not (code.isdigit() and len(code) == 2):
        return JSONResponse({"ok": False, "error": "کد اتاق باید دو رقمی (10 تا 99) باشد."}, status_code=400)
    tg_name = data.get("name")
    async with DB_LOCK:
        user = ensure_user(uid, tg_name)
        room = DB["rooms"].get(code)
        if not room:
            return JSONResponse({"ok": False, "error": "اتاقی با این کد دو رقمی پیدا نشد."}, status_code=404)
        cap = max_players_for_game(room["game_id"])
        if uid not in room["players"]:
            if len(room["players"]) >= cap:
                return JSONResponse({"ok": False, "error": "ظرفیت این اتاق پر است."}, status_code=400)
            room["players"].append(uid)
        room["max_players"] = cap
        game = DB["games"].get(room.get("game_gid", ""))
        if game:
            new_seats = build_seats_with_bots(room["game_id"], room["players"])
            game["player_ids"] = new_seats
            game["players_info"] = _build_players_info(new_seats, game.get("players_info"))
            room["bot_count"] = sum(1 for p in new_seats if is_bot_uid(p))
            if game["game_id"] == "poker":
                game["state"] = init_poker_state(new_seats)
            elif game["game_id"] == "blackjack":
                game["state"] = init_blackjack_state(new_seats)
            if game["turn"] not in new_seats:
                game["turn"] = new_seats[0]
        _save_db()
    await broadcast_room(code)
    return {"ok": True, "user": user, "room": room, "game": sanitize_game_for_viewer(game, uid) if game else None}


@app.api_route("/api/move", methods=["GET", "POST"])
@app.api_route("/api/move/", methods=["GET", "POST"])
async def api_move(req: Request):
    data: dict = {}
    if req.method == "POST":
        try:
            data = await req.json()
        except Exception:
            data = {}
    else:
        data = dict(req.query_params)
    uid = int(data.get("uid", 0) or 0) or 1
    gid = str(data.get("gid", "") or "")
    action = str(data.get("action", "") or "")
    async with DB_LOCK:
        game = DB["games"].get(gid)
        if not game:
            return JSONResponse({"ok": False, "error": "بازی پیدا نشد."}, status_code=404)
        _dispatch_move(game, uid, action)
        _save_db()
    if game.get("room_code"):
        await broadcast_room(game["room_code"])
    user = ensure_user(uid) if uid > 0 else None
    return {"ok": True, "user": user, "game": sanitize_game_for_viewer(game, uid)}


@app.websocket("/ws/{room_code}/{uid}")
async def ws_room(websocket: WebSocket, room_code: str, uid: int):
    await websocket.accept()
    websocket._uid = uid  # type: ignore[attr-defined]
    ROOM_SOCKETS.setdefault(room_code, []).append(websocket)
    try:
        await broadcast_room(room_code)
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except Exception:
                continue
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