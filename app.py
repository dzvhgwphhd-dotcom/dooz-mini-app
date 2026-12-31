import hashlib
import hmac
import json
import math
import os
import random
import time
from urllib.parse import parse_qsl

from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DB_PATH = os.getenv("DB_PATH", "dooz_mini_db.json")
INITIAL_CHIPS = 20000

GAMES = [
    {"id": "dooz", "label": "🟥 دوز", "cap": 2},
    {"id": "bj", "label": "🃏 بلک‌جک ۲۱", "cap": 2},
    {"id": "hokm", "label": "👑 حکم", "cap": 4},
    {"id": "poker", "label": "♠️ پوکر هولدم", "cap": 4},
    {"id": "shelem", "label": "🂡 شلم با جوکر", "cap": 4},
    {"id": "pool", "label": "🎱 بیلیارد ۸-بال", "cap": 2},
    {"id": "backgammon", "label": "🟤 تخته نرد", "cap": 2},
    {"id": "chess", "label": "♟️ شطرنج", "cap": 2},
    {"id": "rps", "label": "✊ سنگ‌کاغذ‌قیچی", "cap": 2},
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
        full_name = " ".join(
            x for x in [verified.get("first_name", ""), verified.get("last_name", "")] if x
        ).strip()
        if full_name:
            u["name"] = full_name
        save_db()
        return u

    fallback_uid = request.headers.get("X-Test-User-Id", "").strip()
    if fallback_uid.isdigit():
        return get_user(int(fallback_uid))

    if not BOT_TOKEN:
        return get_user(100001)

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
        if str(c).startswith("🃏") or c == "🂠":
            continue
        r = str(c)[:-1]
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


def card_rank_num(card: str) -> int:
    if card == "🃏JR":
        return 100
    if card == "🃏JB":
        return 99
    r = str(card)[:-1]
    return {"A": 14, "K": 13, "Q": 12, "J": 11}.get(r, int(r) if r.isdigit() else 0)


def card_points_shelem(card: str) -> int:
    if card == "🃏JR":
        return 20
    if card == "🃏JB":
        return 15
    r = str(card)[:-1]
    if r == "A" or r == "10":
        return 10
    if r == "5":
        return 5
    return 0


def initial_pool_balls() -> list[dict]:
    # مختصات نرمال‌شده در میز عمودی (x: 0..1, y: 0..1)
    rack_rows = [
        [1],
        [9, 2],
        [3, 8, 10],
        [11, 4, 12, 5],
        [6, 13, 14, 7, 15],
    ]
    balls = [{"id": 0, "x": 0.5, "y": 0.79, "vx": 0.0, "vy": 0.0, "pocketed": False}]
    r = 0.025
    start_y = 0.28
    for row_idx, row in enumerate(rack_rows):
        count = len(row)
        y = start_y - row_idx * (r * 1.78)
        for col_idx, ball_id in enumerate(row):
            x = 0.5 + (col_idx - (count - 1) / 2.0) * (r * 2.05)
            balls.append({"id": ball_id, "x": x, "y": y, "vx": 0.0, "vy": 0.0, "pocketed": False})
    return balls


def build_seats_with_bots(members: list[int], capacity: int, fill_bots: bool = True) -> list[int]:
    seats = [int(x) for x in members[:capacity]]
    if fill_bots and capacity > 1:
        while len(seats) < capacity:
            seats.append(-1)
    return seats


def create_game_state(
    gt: str,
    pids: list[int],
    mode: str = "pvp",
    prev_state: dict | None = None,
    fixed_gid: str | None = None,
) -> dict:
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
        kitty = [d.pop() for _ in range(6) if d]
        per = 12
        hands = {str(p): [d.pop() for _ in range(per) if d] for p in pids}
        teams = {
            "team_a": [pids[0], pids[2]] if len(pids) >= 4 else [pids[0]],
            "team_b": [pids[1], pids[3]] if len(pids) >= 3 else [-1],
        }
        st, board = {
            "phase": "bid",
            "bid": 120,
            "bid_draft": 120,
            "highest_bidder": None,
            "passed": [],
            "hakem": None,
            "trump": None,
            "kitty": kitty,
            "deck": d,
            "hands": hands,
            "table": [],
            "lead_suit": None,
            "tricks_points": {"team_a": 0, "team_b": 0},
            "team_scores": dict(prev.get("team_scores") or {"team_a": 0, "team_b": 0}),
            "teams": teams,
            "target_score": 1200,
            "turn": p1,
        }, []
    elif gt == "hokm":
        d = new_deck(False)
        per = 13
        hands = {str(p): [d.pop() for _ in range(per) if d] for p in pids}
        teams = {
            "team_a": [pids[0], pids[2]] if len(pids) >= 4 else [pids[0]],
            "team_b": [pids[1], pids[3]] if len(pids) >= 3 else [-1],
        }
        st, board = {
            "deck": d,
            "hands": hands,
            "table": [],
            "lead_suit": None,
            "trump": None,
            "hakem": p1,
            "tricks": {"team_a": 0, "team_b": 0},
            "sets_won": dict(prev.get("sets_won") or {"team_a": 0, "team_b": 0}),
            "target_sets": 7,
            "teams": teams,
            "turn": p1,
        }, []
    elif gt == "poker":
        d = new_deck(False)
        st, board = {
            "deck": d,
            "hands": {str(p): [d.pop(), d.pop()] for p in pids},
            "community": [d.pop() for _ in range(3)],
            "pot": 500,
            "stack": INITIAL_CHIPS,
            "folded": [],
            "turn": p1,
        }, []
    elif gt == "pool":
        p2 = pids[1] if len(pids) > 1 else -1
        st, board = {
            "balls": initial_pool_balls(),
            "groups": {str(p1): None, str(p2): None},
            "break_done": False,
            "ball_in_hand": False,
            "foul_msg": "",
            "last_shot": None,
            "turn": p1,
        }, []
    elif gt == "backgammon":
        pts = [0] * 24
        pts[23] = 2; pts[12] = 5; pts[7] = 3; pts[5] = 5
        pts[0] = -2; pts[11] = -5; pts[16] = -3; pts[18] = -5
        st, board = {
            "points": pts,
            "bar": {"cream": 0, "brown": 0},
            "borne_off": {"cream": 0, "brown": 0},
            "dice": [0, 0],
            "moves_left": [],
            "opening_done": False,
            "opening": {"me": None, "bot": None, "turn": None},
            "turn": p1,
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
    else:
        st, board = {"turn": p1}, []

    gid = fixed_gid or f"g_{int(time.time() * 1000)}_{random.randint(100, 999)}"
    game = {
        "id": gid,
        "game_type": gt,
        "mode": mode,
        "player_ids": pids,
        "board": board,
        "turn": p1,
        "ended": False,
        "result_text": "",
        "state": st,
        "stats_recorded": False,
    }
    DB["games"][gid] = game
    save_db()
    return game


def team_of(st: dict, pid: int) -> str:
    teams = st.get("teams") or {}
    if pid in teams.get("team_a", []):
        return "team_a"
    return "team_b"


def finish_stats(game: dict, winner_team_or_pid: str | int | None) -> None:
    if game.get("stats_recorded"):
        return
    game["stats_recorded"] = True
    st = game.get("state", {})
    teams = st.get("teams") or {}
    winner_ids: set[int] = set()
    if isinstance(winner_team_or_pid, str) and winner_team_or_pid in teams:
        winner_ids = {int(x) for x in teams[winner_team_or_pid] if int(x) != -1}
    elif isinstance(winner_team_or_pid, int) and winner_team_or_pid != -1:
        winner_ids = {winner_team_or_pid}

    for pid in game.get("player_ids", []):
        if int(pid) == -1:
            continue
        u = get_user(pid)
        if winner_ids:
            if int(pid) in winner_ids:
                u["wins"] = int(u.get("wins", 0)) + 1
                u["chips"] = int(u.get("chips", INITIAL_CHIPS)) + 500
            else:
                u["losses"] = int(u.get("losses", 0)) + 1
    save_db()


def next_turn(pids: list[int], current: int) -> int:
    if not pids:
        return -1
    return pids[(pids.index(current) + 1) % len(pids)] if current in pids else pids[0]


def resolve_trick_winner(table: list[list], trump: str | None, lead_suit: str | None) -> int:
    best_pid = table[0][0]
    best_score = -1
    for pid, card in table:
        s = str(card)
        if s == "🃏JR":
            sc = 1000
        elif s == "🃏JB":
            sc = 990
        else:
            suit = s[-1]
            rank = card_rank_num(s)
            if trump and trump != "NT" and suit == trump:
                sc = 500 + rank
            elif lead_suit and suit == lead_suit:
                sc = 100 + rank
            else:
                sc = rank
        if sc > best_score:
            best_score = sc
            best_pid = pid
    return best_pid


def advance_bots_if_needed(game: dict) -> None:
    gt, pids, st = game["game_type"], game["player_ids"], game["state"]
    guard = 0
    while not game.get("ended") and int(game.get("turn", 0)) == -1 and guard < 16:
        guard += 1
        if gt == "shelem":
            if st.get("phase") == "bid":
                st["hakem"] = st.get("highest_bidder") or pids[0]
                st["phase"] = "trump"
                game["turn"] = st["hakem"]
                st["turn"] = st["hakem"]
            elif not st.get("trump"):
                st["trump"] = random.choice(["♠", "♥", "♦", "♣", "NT"])
                st["phase"] = "play"
                game["turn"] = st["hakem"]
                st["turn"] = st["hakem"]
            else:
                hand = st["hands"].setdefault("-1", [])
                if hand:
                    lead = st.get("lead_suit")
                    chosen_idx = 0
                    if lead:
                        for idx, c in enumerate(hand):
                            if not str(c).startswith("🃏") and str(c)[-1] == lead:
                                chosen_idx = idx
                                break
                    card = hand.pop(chosen_idx)
                    if not st.get("table"):
                        st["lead_suit"] = None if str(card).startswith("🃏") else str(card)[-1]
                    st["table"].append([-1, card])
                if len(st["table"]) >= len(pids):
                    win_pid = resolve_trick_winner(st["table"], st.get("trump"), st.get("lead_suit"))
                    pts = sum(card_points_shelem(c) for _, c in st["table"]) + 5
                    t = team_of(st, win_pid)
                    st["tricks_points"][t] = int(st["tricks_points"].get(t, 0)) + pts
                    st["table"] = []
                    st["lead_suit"] = None
                    game["turn"] = win_pid
                    st["turn"] = win_pid
                else:
                    game["turn"] = next_turn(pids, -1)
                    st["turn"] = game["turn"]

        elif gt == "hokm":
            if not st.get("trump"):
                st["trump"] = random.choice(["♠", "♥", "♦", "♣"])
            hand = st["hands"].setdefault("-1", [])
            if hand:
                lead = st.get("lead_suit")
                chosen_idx = 0
                if lead:
                    for idx, c in enumerate(hand):
                        if str(c)[-1] == lead:
                            chosen_idx = idx
                            break
                card = hand.pop(chosen_idx)
                if not st.get("table"):
                    st["lead_suit"] = str(card)[-1]
                st["table"].append([-1, card])
            if len(st["table"]) >= len(pids):
                win_pid = resolve_trick_winner(st["table"], st.get("trump"), st.get("lead_suit"))
                t = team_of(st, win_pid)
                st["tricks"][t] = int(st["tricks"].get(t, 0)) + 1
                st["table"] = []
                st["lead_suit"] = None
                if st["tricks"][t] >= st.get("target_sets", 7):
                    st["sets_won"][t] = int(st["sets_won"].get(t, 0)) + 1
                    game["ended"] = True
                    game["result_text"] = f"🏆 تیم {'الف' if t == 'team_a' else 'ب'} برنده دست حکم شد!"
                    finish_stats(game, t)
                else:
                    game["turn"] = win_pid
                    st["turn"] = win_pid
            else:
                game["turn"] = next_turn(pids, -1)
                st["turn"] = game["turn"]

        elif gt == "dooz":
            board = st["board"]
            empty = [i for i, v in enumerate(board) if not v]
            if empty:
                board[random.choice(empty)] = "O"
                game["board"] = board
            game["turn"] = next_turn(pids, -1)
            st["turn"] = game["turn"]
        else:
            break


def apply_move(game: dict, uid: int, action: str) -> None:
    gt, pids, st = game["game_type"], game["player_ids"], game["state"]
    uid_s, nxt = str(uid), next_turn(pids, uid)

    if action == "rematch":
        prev_st = {
            "team_scores": st.get("team_scores", {"team_a": 0, "team_b": 0}),
            "sets_won": st.get("sets_won", {"team_a": 0, "team_b": 0}),
        }
        fresh = create_game_state(gt, pids, game.get("mode", "pvp"), prev_state=prev_st, fixed_gid=game["id"])
        game.clear()
        game.update(fresh)
        return

    if game.get("ended"):
        return

    if gt == "dooz":
        try:
            idx = int(action)
        except ValueError:
            raise HTTPException(status_code=400, detail="INVALID_CELL")
        board = st["board"]
        if 0 <= idx < 9 and not board[idx]:
            board[idx] = "X" if pids.index(uid) % 2 == 0 else "O"
            game["board"] = board
            lines = [(0,1,2),(3,4,5),(6,7,8),(0,3,6),(1,4,7),(2,5,8),(0,4,8),(2,4,6)]
            for a, b, c in lines:
                if board[a] and board[a] == board[b] == board[c]:
                    game["ended"] = True
                    game["result_text"] = f"🏆 برنده: {get_user(uid).get('name')}"
                    finish_stats(game, uid)
                    break
            if not game["ended"] and all(board):
                game["ended"] = True
                game["result_text"] = "🤝 مساوی"
                finish_stats(game, None)
            game["turn"] = nxt
            st["turn"] = nxt

    elif gt == "bj":
        hand = st["hands"].setdefault(uid_s, [])
        if action == "hit":
            if not st.get("deck"):
                game["ended"] = True
                game["result_text"] = "🃏 کارت‌های دست تمام شد!"
            else:
                c = st["deck"].pop()
                hand.append(c)
                st.setdefault("table", []).append(c)
                if bj_total(hand) > 21:
                    game["ended"] = True
                    game["result_text"] = "💥 دست شما بالای ۲۱ رفت!"
                    finish_stats(game, -1)
        elif action == "stand":
            dealer = st["hands"].setdefault("-1", [])
            while bj_total(dealer) < 17 and st.get("deck"):
                dealer.append(st["deck"].pop())
            ps, ds = bj_total(hand), bj_total(dealer)
            game["ended"] = True
            if ds > 21 or ps > ds:
                game["result_text"] = f"🏆 برد ({ps} در برابر {ds})"
                finish_stats(game, uid)
            elif ps == ds:
                game["result_text"] = f"🤝 مساوی ({ps})"
                finish_stats(game, None)
            else:
                game["result_text"] = f"🤖 دیلر برد ({ds} در برابر {ps})"
                finish_stats(game, -1)

    elif gt == "poker":
        stack = int(st.get("stack", INITIAL_CHIPS))
        if action == "allin":
            st["pot"] = int(st.get("pot", 0)) + stack
            st["stack"] = 0
            game["ended"] = True
            game["result_text"] = "🔥 All-In!"
        elif action.startswith("raise:"):
            try:
                amt = int(action.split(":", 1)[1] or 0)
            except ValueError:
                raise HTTPException(status_code=400, detail="INVALID_AMOUNT")
            amt = max(0, min(stack, amt))
            st["pot"] = int(st.get("pot", 0)) + amt
            st["stack"] = stack - amt
            game["turn"] = nxt
            st["turn"] = nxt
        elif action == "fold":
            game["ended"] = True
            game["result_text"] = "🏳️ فولد"
        elif action == "call" and len(st.get("community", [])) < 5 and st.get("deck"):
            st["community"].append(st["deck"].pop())
            game["turn"] = nxt
            st["turn"] = nxt

    elif gt == "shelem":
        if action == "bdec":
            st["bid_draft"] = max(int(st.get("bid", 120)), int(st.get("bid_draft", 120)) - 5)
        elif action == "binc":
            st["bid_draft"] = min(200, int(st.get("bid_draft", 120)) + 5)
        elif action.startswith("bid:"):
            try:
                val = int(action.split(":", 1)[1] or 120)
            except ValueError:
                raise HTTPException(status_code=400, detail="INVALID_BID")
            val = max(int(st.get("bid", 120)), min(200, val))
            st["bid"] = val
            st["bid_draft"] = min(200, val + 5)
            st["highest_bidder"] = uid
            st["hakem"] = uid
            st["phase"] = "trump"
            game["turn"] = uid
            st["turn"] = uid
        elif action == "bpass":
            passed = st.setdefault("passed", [])
            if uid not in passed:
                passed.append(uid)
            if not st.get("hakem"):
                st["hakem"] = st.get("highest_bidder") or uid
            st["phase"] = "trump"
            game["turn"] = st["hakem"]
            st["turn"] = st["hakem"]
        elif action.startswith("trump:"):
            st["trump"] = action.split(":", 1)[1]
            st["phase"] = "play"
            game["turn"] = st.get("hakem") or uid
            st["turn"] = game["turn"]
        elif action.startswith("play:"):
            hand = st["hands"].setdefault(uid_s, [])
            try:
                idx = int(action.split(":", 1)[1])
            except ValueError:
                raise HTTPException(status_code=400, detail="INVALID_CARD")
            if 0 <= idx < len(hand):
                lead = st.get("lead_suit")
                has_lead = bool(lead) and any(not str(c).startswith("🃏") and str(c)[-1] == lead for c in hand)
                card = hand[idx]
                if has_lead and (str(card).startswith("🃏") or str(card)[-1] != lead):
                    raise HTTPException(status_code=400, detail="FOLLOW_SUIT_REQUIRED")
                hand.pop(idx)
                if not st.get("table"):
                    st["lead_suit"] = None if str(card).startswith("🃏") else str(card)[-1]
                st["table"].append([uid, card])
            if len(st["table"]) >= len(pids):
                win_pid = resolve_trick_winner(st["table"], st.get("trump"), st.get("lead_suit"))
                pts = sum(card_points_shelem(c) for _, c in st["table"]) + 5
                t = team_of(st, win_pid)
                st["tricks_points"][t] = int(st["tricks_points"].get(t, 0)) + pts
                st["table"] = []
                st["lead_suit"] = None
                if st["tricks_points"][t] >= 165:
                    hakem_team = team_of(st, st.get("hakem") or uid)
                    bid_val = int(st.get("bid", 120))
                    if hakem_team == t:
                        st["team_scores"][t] = int(st["team_scores"].get(t, 0)) + bid_val
                    else:
                        st["team_scores"][hakem_team] = int(st["team_scores"].get(hakem_team, 0)) - bid_val
                    other = "team_b" if t == "team_a" else "team_a"
                    st["team_scores"][other] = int(st["team_scores"].get(other, 0)) + int(st["tricks_points"][other])
                    if st["team_scores"][t] >= st.get("target_score", 1200):
                        game["ended"] = True
                        game["result_text"] = f"🏆 تیم {'الف' if t == 'team_a' else 'ب'} به ۱۲۰۰ امتیاز رسید!"
                        finish_stats(game, t)
                game["turn"] = win_pid
                st["turn"] = win_pid
            else:
                game["turn"] = nxt
                st["turn"] = nxt

    elif gt == "hokm":
        if action.startswith("trump:"):
            st["trump"] = action.split(":", 1)[1]
            game["turn"] = st.get("hakem") or uid
            st["turn"] = game["turn"]
        elif action.startswith("play:"):
            hand = st["hands"].setdefault(uid_s, [])
            try:
                idx = int(action.split(":", 1)[1])
            except ValueError:
                raise HTTPException(status_code=400, detail="INVALID_CARD")
            if 0 <= idx < len(hand):
                lead = st.get("lead_suit")
                has_lead = bool(lead) and any(str(c)[-1] == lead for c in hand)
                card = hand[idx]
                if has_lead and str(card)[-1] != lead:
                    raise HTTPException(status_code=400, detail="FOLLOW_SUIT_REQUIRED")
                hand.pop(idx)
                if not st.get("table"):
                    st["lead_suit"] = str(card)[-1]
                st["table"].append([uid, card])
            if len(st["table"]) >= len(pids):
                win_pid = resolve_trick_winner(st["table"], st.get("trump"), st.get("lead_suit"))
                t = team_of(st, win_pid)
                st["tricks"][t] = int(st["tricks"].get(t, 0)) + 1
                st["table"] = []
                st["lead_suit"] = None
                if st["tricks"][t] >= st.get("target_sets", 7):
                    st["sets_won"][t] = int(st["sets_won"].get(t, 0)) + 1
                    game["ended"] = True
                    game["result_text"] = f"🏆 تیم {'الف' if t == 'team_a' else 'ب'} برنده دست حکم شد!"
                    finish_stats(game, t)
                game["turn"] = win_pid
                st["turn"] = win_pid
            else:
                game["turn"] = nxt
                st["turn"] = nxt

    elif gt == "pool":
        try:
            payload = json.loads(action)
        except Exception:
            raise HTTPException(status_code=400, detail="INVALID_POOL_SHOT")
        if payload.get("type") == "cue_place":
            for b in st["balls"]:
                if b["id"] == 0:
                    b["x"] = max(0.08, min(0.92, float(payload.get("x", 0.5))))
                    b["y"] = max(0.08, min(0.92, float(payload.get("y", 0.79))))
                    b["pocketed"] = False
            st["ball_in_hand"] = False
            return

        angle = float(payload.get("angle", -math.pi / 2))
        power = max(0.05, min(1.0, float(payload.get("power", 0.5))))
        pocketed_ids = [int(x) for x in payload.get("pocketed", [])]
        first_hit = payload.get("first_hit")
        balls_in = payload.get("balls")
        if isinstance(balls_in, list) and len(balls_in) == 16:
            st["balls"] = balls_in

        my_group = st["groups"].get(uid_s)
        opp_id = next((p for p in pids if p != uid), -1)
        opp_s = str(opp_id)
        foul = False
        foul_reason = ""

        cue_pocketed = 0 in pocketed_ids
        eight_pocketed = 8 in pocketed_ids

        if cue_pocketed:
            foul = True
            foul_reason = "توپ سفید وارد پاکت شد (Scratch)"
            for b in st["balls"]:
                if b["id"] == 0:
                    b["pocketed"] = True
                    b["x"], b["y"], b["vx"], b["vy"] = 0.5, 0.79, 0.0, 0.0

        obj_pocketed = [i for i in pocketed_ids if i not in (0, 8)]
        if not st.get("break_done") and obj_pocketed:
            st["break_done"] = True

        if not my_group and obj_pocketed:
            first_obj = obj_pocketed[0]
            if first_obj in range(1, 8):
                st["groups"][uid_s] = "solids"
                if opp_s in st["groups"]:
                    st["groups"][opp_s] = "stripes"
                my_group = "solids"
            elif first_obj in range(9, 16):
                st["groups"][uid_s] = "stripes"
                if opp_s in st["groups"]:
                    st["groups"][opp_s] = "solids"
                my_group = "stripes"

        if first_hit is not None and my_group:
            fh = int(first_hit)
            if my_group == "solids" and fh not in range(1, 8):
                foul = True
                foul_reason = "برخورد اول باید به توپ‌های پررنگ باشد"
            elif my_group == "stripes" and fh not in range(9, 16):
                foul = True
                foul_reason = "برخورد اول باید به توپ‌های راه‌راه باشد"

        remaining_my = [
            b["id"] for b in st["balls"]
            if not b.get("pocketed") and (
                (my_group == "solids" and b["id"] in range(1, 8))
                or (my_group == "stripes" and b["id"] in range(9, 16))
            )
        ]

        if eight_pocketed:
            game["ended"] = True
            if foul or (my_group and len(remaining_my) > 0):
                game["result_text"] = f"🎱 خطا در توپ ۸! {get_user(opp_id).get('name')} برنده شد."
                finish_stats(game, opp_id)
            else:
                game["result_text"] = f"🏆 {get_user(uid).get('name')} برنده بیلیارد ۸-بال شد!"
                finish_stats(game, uid)
            return

        legal_pot = (not foul) and any(
            (my_group == "solids" and i in range(1, 8))
            or (my_group == "stripes" and i in range(9, 16))
            or (not my_group and i in range(1, 16))
            for i in obj_pocketed
        )

        st["last_shot"] = {"uid": uid, "angle": angle, "power": power, "pocketed": pocketed_ids}
        if foul:
            st["foul_msg"] = foul_reason
            st["ball_in_hand"] = True
            game["turn"] = opp_id
            st["turn"] = opp_id
        elif not legal_pot:
            st["foul_msg"] = ""
            st["ball_in_hand"] = False
            game["turn"] = opp_id
            st["turn"] = opp_id
        else:
            st["foul_msg"] = ""
            st["ball_in_hand"] = False

    elif gt == "backgammon":
        if action == "roll":
            op = st.setdefault("opening", {"me": None, "bot": None, "turn": None})
            if not st.get("opening_done"):
                if op["me"] is None:
                    op["me"] = random.randint(1, 6)
                else:
                    op["bot"] = random.randint(1, 6)
                    st["opening_done"] = True
                    op["turn"] = "me" if op["me"] >= op["bot"] else "bot"
                    d1, d2 = random.randint(1, 6), random.randint(1, 6)
                    st["dice"], st["moves_left"] = [d1, d2], [d1, d2]
            else:
                d1, d2 = random.randint(1, 6), random.randint(1, 6)
                st["dice"], st["moves_left"] = [d1, d2], [d1, d2]
        elif action.startswith("bmove:"):
            try:
                src, dst = [int(x) for x in action.split(":", 1)[1].split(",")]
            except ValueError:
                raise HTTPException(status_code=400, detail="INVALID_MOVE")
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
            st["turn"] = nxt
        elif action == "resign":
            game["ended"] = True
            game["result_text"] = f"🏳️ {get_user(uid).get('name')} تسلیم شد."
            finish_stats(game, nxt)

    elif gt == "rps":
        if action not in ("rock", "paper", "scissors"):
            raise HTTPException(status_code=400, detail="INVALID_CHOICE")
        st["choices"][uid_s] = action
        bot_pick = random.choice(["rock", "paper", "scissors"])
        beats = {"rock": "scissors", "scissors": "paper", "paper": "rock"}
        game["ended"] = True
        if action == bot_pick:
            game["result_text"] = "🤝 مساوی"
            finish_stats(game, None)
        elif beats[action] == bot_pick:
            game["result_text"] = f"🏆 برد ({action} در برابر {bot_pick})"
            finish_stats(game, uid)
        else:
            game["result_text"] = f"🤖 بات برد ({bot_pick} در برابر {action})"
            finish_stats(game, -1)

    advance_bots_if_needed(game)
    save_db()


def game_payload(game: dict) -> dict:
    st = game.get("state", {})
    safe_st = {k: v for k, v in st.items() if k != "deck"}
    safe_st["deck_left"] = len(st.get("deck", []))
    players_info = {
        str(p): ("بات / دیلر" if int(p) == -1 else get_user(p).get("name", f"بازیکن {p}"))
        for p in game.get("player_ids", [])
    }
    return {
        "type": "state",
        "game": {
            "id": game["id"],
            "game_type": game["game_type"],
            "mode": game["mode"],
            "player_ids": game["player_ids"],
            "players_info": players_info,
            "board": game.get("board", []),
            "turn": game.get("turn"),
            "ended": game.get("ended", False),
            "result_text": game.get("result_text", ""),
            "state": safe_st,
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


class StartRoomReq(BaseModel):
    code: str
    fill_bots: bool = True


class MoveReq(BaseModel):
    action: str


app = FastAPI(title="Doz-bot Mini App API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health")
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
def api_room_create(req: CreateRoomReq, request: Request):
    user = resolve_user(request)
    gt = req.game_type.strip()
    if gt not in GAME_MAP:
        raise HTTPException(status_code=400, detail="UNKNOWN_GAME")

    code = next(
        (f"{random.randint(100, 999)}" for _ in range(50) if f"{random.randint(100, 999)}" not in DB["rooms"]),
        str(int(time.time()) % 900 + 100),
    )
    cap = GAME_MAP[gt]["cap"]
    room = {
        "code": code,
        "game_type": gt,
        "capacity": cap,
        "members": [user["id"]],
        "started": False,
        "game_id": None,
        "created_at": int(time.time()),
    }
    if cap == 1:
        game = create_game_state(gt, [user["id"]], mode="solo")
        room["started"], room["game_id"] = True, game["id"]

    DB["rooms"][code] = room
    save_db()
    return {
        "code": code,
        "game_type": gt,
        "members": len(room["members"]),
        "capacity": cap,
        "started": room["started"],
        "game_id": room["game_id"],
    }


@app.post("/api/room/join")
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
        advance_bots_if_needed(game)
        room["started"], room["game_id"] = True, game["id"]
    save_db()
    return {
        "code": room["code"],
        "game_type": room["game_type"],
        "members": len(room["members"]),
        "capacity": room["capacity"],
        "started": room["started"],
        "game_id": room["game_id"],
    }


@app.post("/api/room/start")
def api_room_start(req: StartRoomReq, request: Request):
    resolve_user(request)
    room = DB["rooms"].get(req.code.strip())
    if not room:
        raise HTTPException(status_code=404, detail="ROOM_NOT_FOUND")
    if not room["started"]:
        seats = build_seats_with_bots(room["members"], room["capacity"], fill_bots=req.fill_bots)
        game = create_game_state(room["game_type"], seats, mode="hybrid_ai" if -1 in seats else "pvp")
        advance_bots_if_needed(game)
        room["started"], room["game_id"] = True, game["id"]
        save_db()
    return {
        "code": room["code"],
        "game_type": room["game_type"],
        "members": len(room["members"]),
        "capacity": room["capacity"],
        "started": room["started"],
        "game_id": room["game_id"],
    }


@app.get("/api/room/{code}")
def api_room_status(code: str, request: Request):
    resolve_user(request)
    room = DB["rooms"].get(code.strip())
    if not room:
        raise HTTPException(status_code=404, detail="ROOM_NOT_FOUND")
    return {
        "code": room["code"],
        "game_type": room["game_type"],
        "members": len(room["members"]),
        "capacity": room["capacity"],
        "started": room["started"],
        "game_id": room["game_id"],
    }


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
    if not verify_init_data(init_data) and BOT_TOKEN:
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
        WS_ROOMS.get(gid, set()).discard(websocket)