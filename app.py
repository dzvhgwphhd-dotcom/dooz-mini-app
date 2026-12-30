import hashlib
import hmac
import json
import os
import random
import time
from urllib.parse import parse_qsl

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip()
DB_PATH = os.getenv("DB_PATH", "dooz_mini_db.json")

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

DB = {
    "users": {},
    "rooms": {},
    "games": {},
}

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
    if int(key) == -1 if key.lstrip("-").isdigit() else False:
        return {"id": -1, "name": "بات / دیلر", "chips": 0, "wins": 0, "losses": 0}
    if key not in DB["users"]:
        DB["users"][key] = {
            "id": int(uid) if str(uid).lstrip("-").isdigit() else 0,
            "name": f"بازیکن {key}",
            "chips": 1000,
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
        if user_obj and "id" in user_obj:
            return user_obj
        return {"id": 100001, "first_name": "کاربر تست"}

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
    total = 0
    aces = 0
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


def card_value_shelem(card: str) -> int:
    if card == "🃏JR":
        return 30
    if card == "🃏JB":
        return 25
    r = card[:-1]
    if r == "A":
        return 14
    if r == "K":
        return 13
    if r == "Q":
        return 12
    if r == "J":
        return 11
    try:
        return int(r)
    except ValueError:
        return 0


def evaluate_poker_hand(cards: list[str]) -> tuple[int, list[int], str]:
    if not cards:
        return (0, [], "بدون دست")
    rank_map = {"2": 2, "3": 3, "4": 4, "5": 5, "6": 6, "7": 7, "8": 8, "9": 9, "10": 10, "J": 11, "Q": 12, "K": 13, "A": 14}
    vals = sorted([rank_map.get(c[:-1], 2) for c in cards if not c.startswith("🃏")], reverse=True)
    if not vals:
        return (1, [2], "کارت بالا")
    counts = {}
    for v in vals:
        counts[v] = counts.get(v, 0) + 1
    freq = sorted(counts.values(), reverse=True)
    if freq and freq[0] >= 4:
        return (7, vals[:1], "پوکر")
    if len(freq) >= 2 and freq[0] == 3 and freq[1] >= 2:
        return (6, vals[:2], "فول هاوس")
    if freq and freq[0] == 3:
        return (3, vals[:1], "سه تایی")
    if len(freq) >= 2 and freq[0] == 2 and freq[1] == 2:
        return (2, vals[:2], "دو جفت")
    if freq and freq[0] == 2:
        return (1, vals[:1], "یک جفت")
    return (0, vals[:1], f"کارت بالا {vals[0]}")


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
        st = {"board": [""] * 9, "turn": p1}
        board = [""] * 9
    elif gt == "bj":
        deck = prev.get("deck") if (prev and len(prev.get("deck", [])) >= len(pids) * 2) else new_deck(False)
        hands = {}
        for p in pids:
            hands[str(p)] = [deck.pop() for _ in range(2) if deck]
        hands["-1"] = [deck.pop() for _ in range(2) if deck]
        st = {"deck": deck, "hands": hands, "table": [], "stood": [], "turn": p1}
        board = []
    elif gt == "shelem":
        d = new_deck(include_jokers=True)
        per = max(1, min(12, (len(d) - 6) // max(1, len(pids))))
        hands = {str(p): [d.pop() for _ in range(per) if d] for p in pids}
        kitty = [d.pop() for _ in range(min(6, len(d)))]
        team_scores = dict(prev.get("team_scores") or {"team_a": 0, "team_b": 0})
        st = {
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
            "tricks": {str(p): 0 for p in pids},
            "points": {str(p): 0 for p in pids},
            "team_scores": team_scores,
            "target_score": 1200,
            "turn": p1,
            "round": 1,
            "max_rounds": per,
        }
        board = []
    elif gt == "hokm":
        d = new_deck(False)
        per = max(1, min(13, len(d) // max(1, len(pids))))
        sets_won = dict(prev.get("sets_won") or {str(p): 0 for p in pids})
        st = {
            "deck": d,
            "hands": {str(p): [d.pop() for _ in range(per) if d] for p in pids},
            "tricks": {str(p): 0 for p in pids},
            "sets_won": sets_won,
            "target_sets": 7,
            "table": [],
            "lead_suit": None,
            "trump": None,
            "hakem": p1,
            "turn": p1,
            "round": 1,
            "max_rounds": per,
        }
        board = []
    elif gt == "poker":
        d = new_deck(False)
        st = {
            "deck": d,
            "hands": {str(p): [d.pop() for _ in range(2) if d] for p in pids},
            "community": [d.pop() for _ in range(3) if d],
            "pot": len(pids) * 20,
            "folded": [],
            "turn": p1,
        }
        board = []
    elif gt == "backgammon":
        pts = [0] * 24
        pts[23] = 2; pts[12] = 5; pts[7] = 3; pts[5] = 5
        pts[0] = -2; pts[11] = -5; pts[16] = -3; pts[18] = -5
        st = {"points": pts, "dice": [0, 0], "moves_left": [], "borne": 0, "turn": p1}
        board = []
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
        st = {"board": b, "selected": None, "turn": p1}
        board = b
    elif gt == "rps":
        st = {"choices": {}, "turn": p1}
        board = []
    elif gt == "guess":
        st = {"secret": random.randint(1, 100), "tries": 0, "last_hint": "", "turn": p1}
        board = []
    else:
        st = {"turn": p1}
        board = []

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


def finish_stats(game: dict, winner_id: int | None) -> None:
    if game.get("stats_recorded"):
        return
    game["stats_recorded"] = True
    for pid in game.get("player_ids", []):
        if int(pid) == -1:
            continue
        u = get_user(pid)
        if winner_id is not None and int(pid) == int(winner_id):
            u["wins"] = int(u.get("wins", 0)) + 1
            u["chips"] = int(u.get("chips", 1000)) + 100
        elif winner_id is not None:
            u["losses"] = int(u.get("losses", 0)) + 1
    save_db()


def next_turn(pids: list[int], current: int) -> int:
    if not pids:
        return -1
    if current in pids:
        return pids[(pids.index(current) + 1) % len(pids)]
    return pids[0]


def advance_bots_if_needed(game: dict) -> None:
    gt = game["game_type"]
    pids = game["player_ids"]
    st = game["state"]
    guard = 0
    while not game.get("ended") and int(game.get("turn", 0)) == -1 and guard < 12:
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
            else:
                hand = st["hands"].setdefault("-1", [])
                if hand:
                    card = hand.pop(0)
                    st["table"].append([-1, card])
                    st["points"]["-1"] = int(st["points"].get("-1", 0)) + card_value_shelem(card)
                game["turn"] = next_turn(pids, -1)
                st["turn"] = game["turn"]
        elif gt == "hokm":
            if not st.get("trump"):
                st["trump"] = random.choice(["♠", "♥", "♦", "♣"])
            hand = st["hands"].setdefault("-1", [])
            if hand:
                card = hand.pop(0)
                st["table"].append([-1, card])
            game["turn"] = next_turn(pids, -1)
            st["turn"] = game["turn"]
        elif gt == "poker":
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
    gt = game["game_type"]
    pids = game["player_ids"]
    st = game["state"]
    uid_s = str(uid)
    nxt = next_turn(pids, uid)

    if action == "rematch":
        prev_st = {"team_scores": {"team_a": 0, "team_b": 0}, "sets_won": {str(p): 0 for p in pids}}
        fresh = create_game_state(gt, pids, game.get("mode", "pvp"), prev_state=prev_st, fixed_gid=game["id"])
        game.clear()
        game.update(fresh)
        return

    if game.get("ended"):
        return

    if gt == "dooz":
        if uid != game["turn"]:
            raise HTTPException(status_code=400, detail="NOT_YOUR_TURN")
        try:
            idx = int(action)
        except ValueError:
            raise HTTPException(status_code=400, detail="INVALID_CELL")
        board = st["board"]
        if idx < 0 or idx >= 9 or board[idx]:
            raise HTTPException(status_code=400, detail="CELL_TAKEN")
        board[idx] = "X" if pids.index(uid) % 2 == 0 else "O"
        game["board"] = board
        lines = [(0,1,2),(3,4,5),(6,7,8),(0,3,6),(1,4,7),(2,5,8),(0,4,8),(2,4,6)]
        for a, b, c in lines:
            if board[a] and board[a] == board[b] == board[c]:
                game["ended"] = True
                game["result_text"] = f"🏆 برنده: {get_user(uid).get('name')}"
                finish_stats(game, uid)
                save_db()
                return
        if all(board):
            game["ended"] = True
            game["result_text"] = "🤝 بازی مساوی شد."
            finish_stats(game, None)
            save_db()
            return
        game["turn"] = nxt
        st["turn"] = nxt

    elif gt == "bj":
        hand = st["hands"].setdefault(uid_s, [])
        if action == "hit":
            if not st.get("deck"):
                game["ended"] = True
                game["result_text"] = "🃏 کارت‌های دست تمام شد! پایان بازی."
                finish_stats(game, None)
            else:
                card = st["deck"].pop()
                hand.append(card)
                st.setdefault("table", []).append(card)
                if bj_total(hand) > 21:
                    if len(pids) == 1:
                        game["ended"] = True
                        game["result_text"] = "💥 دست شما بالای ۲۱ رفت!"
                        finish_stats(game, -1)
                    else:
                        st["stood"].append(uid)
                        game["turn"] = nxt
                        st["turn"] = nxt
        elif action == "stand":
            if uid not in st["stood"]:
                st["stood"].append(uid)
            if len(pids) == 1 or set(pids).issubset(set(st["stood"])):
                dealer = st["hands"].setdefault("-1", [])
                while bj_total(dealer) < 17 and st.get("deck"):
                    dealer.append(st["deck"].pop())
                ds = bj_total(dealer)
                best_p = max(pids, key=lambda p: bj_total(st["hands"].get(str(p), [])) if bj_total(st["hands"].get(str(p), [])) <= 21 else -1)
                ps = bj_total(st["hands"].get(str(best_p), []))
                game["ended"] = True
                if ps < 0 and ds > 21:
                    game["result_text"] = "🤝 هر دو دست بالای ۲۱ رفتند."
                    finish_stats(game, None)
                elif ds > 21 or ps > ds:
                    game["result_text"] = f"🏆 {get_user(best_p).get('name')} برد ({ps} در برابر {ds})"
                    finish_stats(game, best_p)
                elif ps == ds:
                    game["result_text"] = f"🤝 مساوی ({ps})"
                    finish_stats(game, None)
                else:
                    game["result_text"] = f"🤖 دیلر برد ({ds} در برابر {ps})"
                    finish_stats(game, -1)
            else:
                game["turn"] = nxt
                st["turn"] = nxt

    elif gt == "shelem":
        phase = st.get("phase", "bid")
        if phase == "bid":
            if action == "bdec":
                st["bid_draft"] = max(int(st.get("bid", 120)), int(st.get("bid_draft", 120)) - 5)
            elif action == "binc":
                st["bid_draft"] = min(200, int(st.get("bid_draft", 120)) + 5)
            elif action.startswith("bid:"):
                val = max(int(st.get("bid", 120)), min(200, int(action.split(":", 1)[1] or st.get("bid", 120))))
                st["bid"] = val; st["bid_draft"] = min(200, val + 5)
                st["highest_bidder"] = uid; st["hakem"] = uid; st["phase"] = "trump"
                game["turn"] = uid; st["turn"] = uid
            elif action == "bpass":
                st["passed"].append(uid)
                if not st.get("hakem"):
                    st["hakem"] = uid
                st["phase"] = "trump"
                game["turn"] = st["hakem"]; st["turn"] = st["hakem"]
        elif action.startswith("trump:"):
            st["trump"] = action.split(":", 1)[1]
            st["phase"] = "play"
        elif action.startswith("play:"):
            hand = st["hands"].setdefault(uid_s, [])
            idx = int(action.split(":", 1)[1])
            if idx < 0 or idx >= len(hand):
                raise HTTPException(status_code=400, detail="INVALID_CARD")
            card = hand.pop(idx)
            st["table"].append([uid, card])
            st["points"][uid_s] = int(st["points"].get(uid_s, 0)) + card_value_shelem(card)

            if len(st["table"]) >= len(pids):
                win_uid = max([p for p, _ in st["table"]], key=lambda p: card_value_shelem(dict(st["table"])[p]))
                st["tricks"][str(win_uid)] = int(st["tricks"].get(str(win_uid), 0)) + 1
                st["table"] = []
                st["round"] = int(st.get("round", 1)) + 1
                nxt = win_uid

            if st["round"] > st["max_rounds"] or all(len(st["hands"].get(str(p), [])) == 0 for p in pids):
                hakem = st.get("hakem") or pids[0]
                target = int(st.get("bid", 120))
                h_pts = int(st["points"].get(str(hakem), 0))
                team_scores = st.setdefault("team_scores", {"team_a": 0, "team_b": 0})
                hakem_is_a = (pids.index(hakem) % 2 == 0) if hakem in pids else True
                if h_pts >= target:
                    team_scores["team_a" if hakem_is_a else "team_b"] += h_pts
                else:
                    team_scores["team_b" if hakem_is_a else "team_a"] += target

                if team_scores["team_a"] >= 1200 or team_scores["team_b"] >= 1200:
                    game["ended"] = True
                    a_win = team_scores["team_a"] >= team_scores["team_b"]
                    game["result_text"] = f"🏆 {'تیم A' if a_win else 'تیم B'} به ۱۲۰۰ رسید! (A: {team_scores['team_a']} | B: {team_scores['team_b']})"
                    finish_stats(game, pids[0] if a_win else (pids[1] if len(pids) > 1 else pids[0]))
                else:
                    fresh = create_game_state("shelem", pids, game.get("mode", "pvp"), prev_state=st, fixed_gid=game["id"])
                    game["state"] = fresh["state"]
                    game["turn"] = nxt; game["state"]["turn"] = nxt
            else:
                game["turn"] = nxt; st["turn"] = nxt

    elif gt == "hokm":
        if action.startswith("trump:"):
            st["trump"] = action.split(":", 1)[1]
        elif action.startswith("play:"):
            hand = st["hands"].setdefault(uid_s, [])
            idx = int(action.split(":", 1)[1])
            if idx < 0 or idx >= len(hand):
                raise HTTPException(status_code=400, detail="INVALID_CARD")
            card = hand.pop(idx)
            st["table"].append([uid, card])
            if len(st["table"]) >= len(pids):
                win_uid = max([p for p, _ in st["table"]], key=lambda p: card_value_shelem(dict(st["table"])[p]))
                st["tricks"][str(win_uid)] = int(st["tricks"].get(str(win_uid), 0)) + 1
                st["table"] = []
                st["round"] = int(st.get("round", 1)) + 1
                if st["tricks"][str(win_uid)] >= 7 or st["round"] > st["max_rounds"]:
                    sets_won = st.setdefault("sets_won", {str(p): 0 for p in pids})
                    sets_won[str(win_uid)] = int(sets_won.get(str(win_uid), 0)) + 1
                    if sets_won[str(win_uid)] >= int(st.get("target_sets", 7)):
                        game["ended"] = True
                        game["result_text"] = f"🏆 {get_user(win_uid).get('name')} مسابقه ۷ دستی حکم را برد!"
                        finish_stats(game, win_uid)
                    else:
                        fresh = create_game_state("hokm", pids, game.get("mode", "pvp"), prev_state=st, fixed_gid=game["id"])
                        game["state"] = fresh["state"]
                        game["turn"] = win_uid; game["state"]["turn"] = win_uid
                else:
                    game["turn"] = win_uid; st["turn"] = win_uid
            else:
                game["turn"] = nxt; st["turn"] = nxt

    elif gt == "poker":
        if action == "fold":
            st["folded"].append(uid)
            active = [p for p in pids if p not in st["folded"]]
            if len(active) == 1:
                game["ended"] = True
                game["result_text"] = f"🏆 {get_user(active[0]).get('name')} پات {st['pot']} را برد!"
                finish_stats(game, active[0])
            else:
                game["turn"] = nxt; st["turn"] = nxt
        elif action == "raise":
            st["pot"] = int(st.get("pot", 0)) + 50
            game["turn"] = nxt; st["turn"] = nxt
        elif action == "call":
            if len(st.get("community", [])) < 5 and st.get("deck"):
                st["community"].append(st["deck"].pop())
                game["turn"] = nxt; st["turn"] = nxt
            else:
                active = [p for p in pids if p not in st["folded"]] or pids
                comm = st.get("community", [])
                winner = max(active, key=lambda p: evaluate_poker_hand(st["hands"].get(str(p), []) + comm)[:2])
                game["ended"] = True
                game["result_text"] = f"🏆 {get_user(winner).get('name')} برنده پات {st['pot']} شد!"
                finish_stats(game, winner)

    elif gt == "backgammon":
        if action == "roll":
            d1, d2 = random.randint(1, 6), random.randint(1, 6)
            st["dice"] = [d1, d2]
            st["moves_left"] = [d1, d2] if d1 != d2 else [d1] * 4
        game["turn"] = nxt; st["turn"] = nxt

    elif gt == "chess":
        b = st["board"]
        if action.startswith("csel:"):
            st["selected"] = action.split(":", 1)[1]
        elif action == "ccancel":
            st["selected"] = None
        elif action.startswith("cmove:") and st.get("selected"):
            sr, sc = [int(x) for x in st["selected"].split(",")]
            tr, tc = [int(x) for x in action.split(":", 1)[1].split(",")]
            piece = b[sr][sc]
            if piece:
                b[sr][sc] = ""; b[tr][tc] = piece
            st["selected"] = None
            game["board"] = b
            game["turn"] = nxt; st["turn"] = nxt
        elif action == "resign":
            game["ended"] = True
            game["result_text"] = f"🏳️ {get_user(uid).get('name')} تسلیم شد."
            finish_stats(game, nxt)

    elif gt == "rps":
        if action in ("rock", "paper", "scissors"):
            st["choices"][uid_s] = action
            if len(st["choices"]) >= len(pids):
                p_a, p_b = pids[0], pids[-1]
                ca, cb = st["choices"].get(str(p_a)), st["choices"].get(str(p_b))
                beats = {"rock": "scissors", "scissors": "paper", "paper": "rock"}
                game["ended"] = True
                if ca == cb:
                    game["result_text"] = "🤝 مساوی!"; finish_stats(game, None)
                elif beats.get(ca) == cb:
                    game["result_text"] = f"🏆 {get_user(p_a).get('name')} برد!"; finish_stats(game, p_a)
                else:
                    game["result_text"] = f"🏆 {get_user(p_b).get('name')} برد!"; finish_stats(game, p_b)

    elif gt == "guess":
        num = int(action)
        st["tries"] = int(st.get("tries", 0)) + 1
        secret = int(st["secret"])
        if num == secret:
            game["ended"] = True
            game["result_text"] = f"🎉 درست حدس زدید ({secret}) در {st['tries']} تلاش!"
            finish_stats(game, uid)
        else:
            st["last_hint"] = "عدد بزرگ‌تر است ⬆️" if num < secret else "عدد کوچک‌تر است ⬇️"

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
    if game.get("game_type") == "poker":
        comm = st.get("community", [])
        safe_st["hand_ratings"] = {
            pid_s: evaluate_poker_hand(cards + comm)[2]
            for pid_s, cards in st.get("hands", {}).items()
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
    sockets = list(WS_ROOMS.get(gid, set()))
    dead = []
    for ws in sockets:
        try:
            await ws.send_json(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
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

    code = ""
    for _ in range(50):
        candidate = f"{random.randint(100, 999)}"
        if candidate not in DB["rooms"]:
            code = candidate
            break
    if not code:
        code = str(int(time.time()) % 900 + 100)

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
        room["started"] = True
        room["game_id"] = game["id"]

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
    code = req.code.strip()
    room = DB["rooms"].get(code)
    if not room:
        raise HTTPException(status_code=404, detail="ROOM_NOT_FOUND")

    uid = user["id"]
    if uid not in room["members"]:
        if len(room["members"]) >= room["capacity"]:
            raise HTTPException(status_code=400, detail="ROOM_FULL")
        room["members"].append(uid)

    should_start = (not room["started"]) and (
        len(room["members"]) >= room["capacity"]
        or (req.force_start and len(room["members"]) >= 1)
    )
    if should_start:
        seats = build_seats_with_bots(room["members"], room["capacity"], fill_bots=True)
        mode = "hybrid_ai" if -1 in seats else "pvp"
        game = create_game_state(room["game_type"], seats, mode=mode)
        advance_bots_if_needed(game)
        room["started"] = True
        room["game_id"] = game["id"]

    save_db()
    return {
        "code": code,
        "game_type": room["game_type"],
        "members": len(room["members"]),
        "capacity": room["capacity"],
        "started": room["started"],
        "game_id": room["game_id"],
    }


@app.post("/api/room/start")
def api_room_start(req: StartRoomReq, request: Request):
    resolve_user(request)
    code = req.code.strip()
    room = DB["rooms"].get(code)
    if not room:
        raise HTTPException(status_code=404, detail="ROOM_NOT_FOUND")

    if not room["started"]:
        seats = build_seats_with_bots(room["members"], room["capacity"], fill_bots=req.fill_bots)
        mode = "hybrid_ai" if -1 in seats else "pvp"
        game = create_game_state(room["game_type"], seats, mode=mode)
        advance_bots_if_needed(game)
        room["started"] = True
        room["game_id"] = game["id"]
        save_db()

    return {
        "code": code,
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
    verified = verify_init_data(init_data)
    if not verified and BOT_TOKEN:
        await websocket.close(code=1008)
        return

    game = DB["games"].get(gid)
    if not game:
        await websocket.close(code=1008)
        return

    await websocket.accept()
    WS_ROOMS.setdefault(gid, set()).add(websocket)
    try:
        await websocket.send_json(game_payload(game))
        while True:
            _ = await websocket.receive_text()
    except WebSocketDisconnect:
        WS_ROOMS.get(gid, set()).discard(websocket)
    except Exception:
        WS_ROOMS.get(gid, set()).discard(websocket)