import json
import os
import random
import re
import time
import asyncio
from typing import Dict, List, Optional, Tuple

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware

app = FastAPI(title="Iranian & Classic Games Mini App", version="2.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# =====================================================================
# تنظیمات پایه و فهرست بازی‌ها (حدس عدد کاملاً حذف شده است)
# =====================================================================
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

# =====================================================================
# دیتابیس حافظه‌ای با ذخیره ایمن روی دیسک (در صورت امکان)
# =====================================================================
DB_PATH = os.environ.get("GAMES_DB_PATH", "games_state.json")

DB: dict = {
    "users": {},   # str(uid) -> {uid, name, chips, wins, losses, draws}
    "rooms": {},   # str(code) -> room dict (کد دو رقمی 10..99)
    "games": {},   # gid -> game dict
}

ROOM_SOCKETS: Dict[str, List[WebSocket]] = {}
DB_LOCK = asyncio.Lock()


def _save_db() -> None:
    try:
        tmp = DB_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "users": DB["users"],
                    "rooms": {
                        k: {kk: vv for kk, vv in v.items() if kk != "sockets"}
                        for k, v in DB["rooms"].items()
                    },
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

# =====================================================================
# اعتبارسنجی نام کاربر (۳ تا ۳۰ حرف فارسی/انگلیسی، ایموجی فقط در انتها)
# =====================================================================
_EMOJI_PATTERN = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0001F1E6-\U0001F1FF"
    "]+",
    flags=re.UNICODE,
)
_LETTER_PATTERN = re.compile(r"[\u0600-\u06FFa-zA-Z]")
_ALLOWED_BODY_PATTERN = re.compile(r"^[\u0600-\u06FFa-zA-Z\s]+$")


def validate_username(name: str) -> Tuple[bool, str, str]:
    if not isinstance(name, str):
        return False, "نام معتبر نیست.", ""
    raw = name.strip()
    if not raw:
        return False, "ثبت نام کاربر اجباری است.", ""

    # جداسازی بخش ایموجیِ انتهایی
    trailing_emojis = ""
    body = raw
    m = re.search(r"([\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\s]+)$", raw)
    if m:
        tail = m.group(1)
        if _EMOJI_PATTERN.search(tail):
            # بررسی اینکه در tail کاراکتر متنی نباشد
            if _LETTER_PATTERN.search(tail):
                return False, "ایموجی فقط در انتهای نام مجاز است.", ""
            trailing_emojis = "".join(_EMOJI_PATTERN.findall(tail))
            body = raw[: m.start(1)].strip()

    # اگر در بدنه ایموجی وجود داشته باشد (ابتدا یا وسط) رد می‌شود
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
        user = {
            "uid": uid,
            "name": "",
            "chips": STARTING_CHIPS,
            "wins": 0,
            "losses": 0,
            "draws": 0,
        }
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
    if u and u.get("name"):
        return u["name"]
    return f"بازیکن {uid}"


def generate_two_digit_room_code() -> str:
    used = set(DB["rooms"].keys())
    candidates = [str(c) for c in range(10, 100) if str(c) not in used]
    if not candidates:
        raise ValueError("ظرفیت کدهای اتاق دو رقمی پر است.")
    return random.choice(candidates)


# =====================================================================
# ابزار کارت و دسته (شامل جوکر برای شلم)
# =====================================================================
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
    if card.startswith("JOKER"):
        return "JOKER"
    return card[-1]


def card_rank(card: str) -> str:
    if card.startswith("JOKER"):
        return card
    return card[:-1]


def finish_stats(game: dict, winner_uid: Optional[int], draw: bool = False) -> None:
    pids = [p for p in game.get("player_ids", []) if p != -1]
    if draw:
        for pid in pids:
            u = ensure_user(pid)
            u["draws"] += 1
        return
    if winner_uid is not None and winner_uid != -1:
        w_user = ensure_user(winner_uid)
        w_user["wins"] += 1
        for pid in pids:
            if pid != winner_uid:
                l_user = ensure_user(pid)
                l_user["losses"] += 1


# =====================================================================
# ۱) تخته‌نرد (امتیاز ۵، تاس افتتاحیه، دوبل، مارس، بک‌گامون)
# =====================================================================
def init_backgammon_state(p1: int, p2: int = -1, match_scores: Optional[dict] = None) -> dict:
    pts = [0] * 24
    pts[0] = 2
    pts[5] = -5
    pts[7] = -3
    pts[11] = 5
    pts[12] = -5
    pts[16] = 3
    pts[18] = 5
    pts[23] = -2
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
        "last_outcome": "",
        "turn": p1,
    }


def _bg_can_bear_off(pts: List[int], bar_count: int, color: str) -> bool:
    if bar_count > 0:
        return False
    if color == "cream":
        return all(v <= 0 for i, v in enumerate(pts) if i > 5)
    return all(v >= 0 for i, v in enumerate(pts) if i < 18)


def _bg_evaluate_win(st: dict, loser_color: str) -> Tuple[int, str]:
    if int(st["borne_off"].get(loser_color, 0)) > 0:
        return 1, "برد عادی (+۱ امتیاز)"
    pts = st["points"]
    in_winner_home = (
        any(v < 0 for v in pts[0:6]) if loser_color == "brown" else any(v > 0 for v in pts[18:24])
    )
    if int(st["bar"].get(loser_color, 0)) > 0 or in_winner_home:
        return 3, "بک‌گامون (+۳ امتیاز)"
    return 2, "مارس / گامون (+۲ امتیاز)"


def apply_backgammon_move(game: dict, uid: int, action: str) -> None:
    pids = game["player_ids"]
    st = game["state"]
    p1 = pids[0]
    p2 = pids[1] if len(pids) > 1 else -1
    uid_s = str(uid)
    opp_id = p2 if uid == p1 else p1
    opp_s = str(opp_id)
    color = st["colors"].get(uid_s, "cream")
    opp_color = "brown" if color == "cream" else "cream"
    sign = 1 if color == "cream" else -1

    if action in ("new_match", "rematch"):
        game["state"] = init_backgammon_state(p1, p2, {str(p1): 0, str(p2): 0})
        game["turn"] = p1
        game["ended"] = False
        game["result_text"] = ""
        return

    if action == "next_hand":
        game["state"] = init_backgammon_state(p1, p2, st.get("match_scores"))
        game["turn"] = p1
        game["ended"] = False
        game["result_text"] = ""
        return

    if game.get("ended"):
        return

    if action == "roll":
        op = st["opening"]
        if not st.get("opening_done"):
            if uid == p1 and op["p1"] is None:
                op["p1"] = random.randint(1, 6)
                game["turn"] = p2 if p2 != -1 else p1
            elif op["p2"] is None:
                op["p2"] = random.randint(1, 6)
                if op["p1"] is None:
                    op["p1"] = random.randint(1, 6)
                if op["p1"] == op["p2"]:
                    op["p1"], op["p2"] = None, None
                    game["turn"] = p1
                else:
                    starter = p1 if op["p1"] > op["p2"] else p2
                    op["starter"] = starter
                    st["opening_done"] = True
                    d1, d2 = op["p1"], op["p2"]
                    st["dice"] = [d1, d2]
                    st["moves_left"] = [d1, d1, d2, d2] if d1 == d2 else [d1, d2]
                    game["turn"] = starter
            st["turn"] = game["turn"]
            return

        if not st.get("moves_left"):
            d1, d2 = random.randint(1, 6), random.randint(1, 6)
            st["dice"] = [d1, d2]
            st["moves_left"] = [d1, d1, d2, d2] if d1 == d2 else [d1, d2]
        return

    if action.startswith("bmove:"):
        try:
            src_s, dst_s = action.split(":", 1)[1].split(",")
            src, dst = int(src_s), int(dst_s)
        except Exception:
            return
        pts = st["points"]
        moves = st.get("moves_left", [])

        if st["bar"][color] > 0:
            if src != -1:
                return
            need = (dst + 1) if color == "cream" else (24 - dst)
            valid_range = range(0, 6) if color == "cream" else range(18, 24)
            if dst not in valid_range or need not in moves:
                return
            if pts[dst] * sign < -1:
                return
            if pts[dst] == -sign:
                pts[dst] = 0
                st["bar"][opp_color] += 1
            pts[dst] += sign
            st["bar"][color] -= 1
            moves.remove(need)
        elif dst in (24, -1):
            if not _bg_can_bear_off(pts, st["bar"][color], color) or not (0 <= src < 24) or pts[src] * sign <= 0:
                return
            dist = (24 - src) if color == "cream" else (src + 1)
            usable = next((m for m in sorted(moves) if m >= dist), None)
            if usable is None:
                return
            pts[src] -= sign
            st["borne_off"][color] += 1
            moves.remove(usable)
        else:
            if not (0 <= src < 24 and 0 <= dst < 24) or pts[src] * sign <= 0:
                return
            dist = (dst - src) * sign
            if dist <= 0 or dist not in moves:
                return
            if pts[dst] * sign < -1:
                return
            if pts[dst] == -sign:
                pts[dst] = 0
                st["bar"][opp_color] += 1
            pts[src] -= sign
            pts[dst] += sign
            moves.remove(dist)

        if st["borne_off"][color] >= 15:
            win_pts, label = _bg_evaluate_win(st, opp_color)
            st["match_scores"][uid_s] = int(st["match_scores"].get(uid_s, 0)) + win_pts
            st["last_outcome"] = label
            winner_name = get_user_display_name(uid, game)
            if st["match_scores"][uid_s] >= st.get("target_points", TARGET_BG_MATCH_POINTS):
                game["ended"] = True
                game["result_text"] = f"🏆 برنده مسابقه: {winner_name} ({st['match_scores'][uid_s]}/۵) — {label}"
                finish_stats(game, uid)
            else:
                game["result_text"] = f"{label} برای {winner_name} — امتیاز: {st['match_scores'][uid_s]} در برابر {st['match_scores'].get(opp_s, 0)}"
            return

        if not moves:
            game["turn"] = opp_id if opp_id != -1 else p1
            st["turn"] = game["turn"]


# =====================================================================
# ۲) بیلیارد ۸-بال (بریک، میز باز، خطا، Ball-in-hand، توپ ۸)
# =====================================================================
def init_pool8_state(p1: int, p2: int = -1) -> dict:
    balls = [{"id": 0, "group": "cue", "pocketed": False}]
    solids = [1, 2, 3, 4, 5, 6, 7]
    stripes = [9, 10, 11, 12, 13, 14, 15]
    for b in solids:
        balls.append({"id": b, "group": "solids", "pocketed": False})
    balls.append({"id": 8, "group": "eight", "pocketed": False})
    for b in stripes:
        balls.append({"id": b, "group": "stripes", "pocketed": False})
    return {
        "balls": balls,
        "groups": {str(p1): None, str(p2): None},
        "break_done": False,
        "ball_in_hand": True,
        "foul_reason": "",
        "last_shot": {"angle": 0, "power": 0, "pocketed": []},
    }


def apply_pool8_move(game: dict, uid: int, action: str) -> None:
    pids = game["player_ids"]
    p1 = pids[0]
    p2 = pids[1] if len(pids) > 1 else -1
    opp = p2 if uid == p1 else p1
    st = game["state"]

    if action == "rematch":
        game["state"] = init_pool8_state(p1, p2)
        game["turn"] = p1
        game["ended"] = False
        game["result_text"] = ""
        return

    if game.get("ended"):
        return

    if action.startswith("shot:"):
        # قالب: shot:angle,power,first_hit_id,rail_hits,pocketed_ids_semicolon
        try:
            payload = action.split(":", 1)[1]
            parts = payload.split(",")
            angle = float(parts[0])
            power = max(0.05, min(1.0, float(parts[1])))
            first_hit = int(parts[2]) if len(parts) > 2 and parts[2] != "" else -1
            rail_hits = int(parts[3]) if len(parts) > 3 else 0
            pock_raw = parts[4] if len(parts) > 4 else ""
            pocketed = [int(x) for x in pock_raw.split(";") if x.strip().isdigit()]
        except Exception:
            return

        uid_s = str(uid)
        opp_s = str(opp)
        my_group = st["groups"].get(uid_s)
        opp_group = st["groups"].get(opp_s)
        winner_name = get_user_display_name(uid, game)
        loser_name = get_user_display_name(opp, game)

        cue_scratch = 0 in pocketed
        eight_pocketed = 8 in pocketed

        # بررسی باخت فوری در توپ ۸
        if eight_pocketed:
            remaining_own = [
                b for b in st["balls"]
                if b["group"] == my_group and not b["pocketed"]
            ]
            if not st["break_done"] or my_group is None or len(remaining_own) > 0 or cue_scratch:
                game["ended"] = True
                game["result_text"] = f"❌ خطای توپ ۸ توسط {winner_name} — برنده: {loser_name}"
                finish_stats(game, opp)
                return
            game["ended"] = True
            game["result_text"] = f"🏆 برنده بیلیارد ۸-بال: {winner_name}"
            finish_stats(game, uid)
            return

        # به‌روزرسانی توپ‌های افتاده
        for b in st["balls"]:
            if b["id"] in pocketed and b["id"] != 0:
                b["pocketed"] = True

        # بررسی خطاها
        foul = False
        foul_msg = ""
        if cue_scratch:
            foul = True
            foul_msg = "افتادن توپ سفید (Scratch)"
        elif first_hit == -1:
            foul = True
            foul_msg = "برخورد نکردن توپ سفید به هیچ توپی"
        elif my_group is not None and first_hit != 0:
            hit_ball = next((b for b in st["balls"] if b["id"] == first_hit), None)
            if hit_ball and hit_ball["group"] != my_group:
                foul = True
                foul_msg = "برخورد اول به توپ گروه حریف"
        if not st["break_done"] and len(pocketed) == 0 and rail_hits < 4:
            foul = True
            foul_msg = "خطای ضربه شروع (بریک)"

        st["break_done"] = True
        st["last_shot"] = {"angle": angle, "power": power, "pocketed": pocketed}

        # تعیین گروه در میز باز
        legal_balls = [pid for pid in pocketed if pid not in (0, 8)]
        if my_group is None and legal_balls and not foul:
            first_p = legal_balls[0]
            chosen = "solids" if 1 <= first_p <= 7 else "stripes"
            st["groups"][uid_s] = chosen
            st["groups"][opp_s] = "stripes" if chosen == "solids" else "solids"

        if foul:
            st["foul_reason"] = foul_msg
            st["ball_in_hand"] = True
            game["turn"] = opp if opp != -1 else p1
        else:
            st["foul_reason"] = ""
            st["ball_in_hand"] = False
            if not legal_balls:
                game["turn"] = opp if opp != -1 else p1


# =====================================================================
# ۳) شطرنج (حرکت قانونی کامل، قلعه‌رفتن، آن‌پاسان، ترفیع، کیش و مات، پات)
# =====================================================================
def init_chess_state(p1: int, p2: int = -1) -> dict:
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
    return {
        "board": board,
        "colors": {str(p1): "w", str(p2): "b"},
        "castling": {"K": True, "Q": True, "k": True, "q": True},
        "ep": None,
        "in_check": False,
        "status": "در جریان",
    }


def _is_white(piece: str) -> bool:
    return bool(piece) and piece.isupper()


def _in_bounds(r: int, c: int) -> bool:
    return 0 <= r < 8 and 0 <= c < 8


def _square_attacked(board: List[List[str]], tr: int, tc: int, by_white: bool) -> bool:
    # سرباز
    p_dir = 1 if by_white else -1
    for dc in (-1, 1):
        rr, cc = tr + p_dir, tc + dc
        if _in_bounds(rr, cc):
            pc = board[rr][cc]
            if pc == ("P" if by_white else "p"):
                return True
    # اسب
    for dr, dc in ((-2, -1), (-2, 1), (-1, -2), (-1, 2), (1, -2), (1, 2), (2, -1), (2, 1)):
        rr, cc = tr + dr, tc + dc
        if _in_bounds(rr, cc) and board[rr][cc] == ("N" if by_white else "n"):
            return True
    # شاه
    for dr in (-1, 0, 1):
        for dc in (-1, 0, 1):
            if dr == 0 and dc == 0:
                continue
            rr, cc = tr + dr, tc + dc
            if _in_bounds(rr, cc) and board[rr][cc] == ("K" if by_white else "k"):
                return True
    # رخ / وزیر
    for dr, dc in ((-1, 0), (1, 0), (0, -1), (0, 1)):
        rr, cc = tr + dr, tc + dc
        while _in_bounds(rr, cc):
            pc = board[rr][cc]
            if pc:
                if pc in (("R", "Q") if by_white else ("r", "q")):
                    return True
                break
            rr += dr
            cc += dc
    # فیل / وزیر
    for dr, dc in ((-1, -1), (-1, 1), (1, -1), (1, 1)):
        rr, cc = tr + dr, tc + dc
        while _in_bounds(rr, cc):
            pc = board[rr][cc]
            if pc:
                if pc in (("B", "Q") if by_white else ("b", "q")):
                    return True
                break
            rr += dr
            cc += dc
    return False


def _find_king(board: List[List[str]], white: bool) -> Optional[Tuple[int, int]]:
    target = "K" if white else "k"
    for r in range(8):
        for c in range(8):
            if board[r][c] == target:
                return (r, c)
    return None


def _pseudo_moves(st: dict, r: int, c: int) -> List[Tuple[int, int, str]]:
    board = st["board"]
    pc = board[r][c]
    if not pc:
        return []
    white = _is_white(pc)
    kind = pc.lower()
    moves: List[Tuple[int, int, str]] = []

    if kind == "p":
        step = -1 if white else 1
        start_row = 6 if white else 1
        promo_row = 0 if white else 7
        nr = r + step
        if _in_bounds(nr, c) and not board[nr][c]:
            moves.append((nr, c, "promo" if nr == promo_row else ""))
            nr2 = r + 2 * step
            if r == start_row and not board[nr2][c]:
                moves.append((nr2, c, "double"))
        for dc in (-1, 1):
            nc = c + dc
            if _in_bounds(nr, nc):
                tgt = board[nr][nc]
                if tgt and _is_white(tgt) != white:
                    moves.append((nr, nc, "promo" if nr == promo_row else ""))
                if st.get("ep") == [nr, nc]:
                    moves.append((nr, nc, "ep"))
    elif kind == "n":
        for dr, dc in ((-2, -1), (-2, 1), (-1, -2), (-1, 2), (1, -2), (1, 2), (2, -1), (2, 1)):
            nr, nc = r + dr, c + dc
            if _in_bounds(nr, nc):
                tgt = board[nr][nc]
                if not tgt or _is_white(tgt) != white:
                    moves.append((nr, nc, ""))
    elif kind in ("b", "r", "q"):
        dirs = []
        if kind in ("b", "q"):
            dirs += [(-1, -1), (-1, 1), (1, -1), (1, 1)]
        if kind in ("r", "q"):
            dirs += [(-1, 0), (1, 0), (0, -1), (0, 1)]
        for dr, dc in dirs:
            nr, nc = r + dr, c + dc
            while _in_bounds(nr, nc):
                tgt = board[nr][nc]
                if not tgt:
                    moves.append((nr, nc, ""))
                else:
                    if _is_white(tgt) != white:
                        moves.append((nr, nc, ""))
                    break
                nr += dr
                nc += dc
    elif kind == "k":
        for dr in (-1, 0, 1):
            for dc in (-1, 0, 1):
                if dr == 0 and dc == 0:
                    continue
                nr, nc = r + dr, c + dc
                if _in_bounds(nr, nc):
                    tgt = board[nr][nc]
                    if not tgt or _is_white(tgt) != white:
                        moves.append((nr, nc, ""))
        # قلعه‌رفتن
        cast = st.get("castling", {})
        row = 7 if white else 0
        if r == row and c == 4 and not _square_attacked(board, row, 4, not white):
            k_key = "K" if white else "k"
            q_key = "Q" if white else "q"
            rook_k = "R" if white else "r"
            if cast.get(k_key) and not board[row][5] and not board[row][6] and board[row][7] == rook_k:
                if not _square_attacked(board, row, 5, not white) and not _square_attacked(board, row, 6, not white):
                    moves.append((row, 6, "castle_k"))
            if cast.get(q_key) and not board[row][3] and not board[row][2] and not board[row][1] and board[row][0] == rook_k:
                if not _square_attacked(board, row, 3, not white) and not _square_attacked(board, row, 2, not white):
                    moves.append((row, 2, "castle_q"))
    return moves


def _legal_moves_for_color(st: dict, white: bool) -> List[Tuple[int, int, int, int, str]]:
    legal = []
    board = st["board"]
    for r in range(8):
        for c in range(8):
            pc = board[r][c]
            if not pc or _is_white(pc) != white:
                continue
            for tr, tc, flag in _pseudo_moves(st, r, c):
                sim = [row[:] for row in board]
                sim[tr][tc] = sim[r][c]
                sim[r][c] = ""
                if flag == "ep":
                    sim[r][tc] = ""
                kp = _find_king(sim, white)
                if kp and not _square_attacked(sim, kp[0], kp[1], not white):
                    legal.append((r, c, tr, tc, flag))
    return legal


def apply_chess_move(game: dict, uid: int, action: str) -> None:
    pids = game["player_ids"]
    p1 = pids[0]
    p2 = pids[1] if len(pids) > 1 else -1
    opp = p2 if uid == p1 else p1
    st = game["state"]

    if action == "rematch":
        game["state"] = init_chess_state(p1, p2)
        game["turn"] = p1
        game["ended"] = False
        game["result_text"] = ""
        return

    if game.get("ended"):
        return

    color = st["colors"].get(str(uid), "w")
    white = color == "w"

    if action == "resign":
        game["ended"] = True
        winner_name = get_user_display_name(opp, game)
        game["result_text"] = f"🏳️ تسلیم — برنده شطرنج: {winner_name}"
        finish_stats(game, opp)
        return

    if not action.startswith("cmove:"):
        return
    try:
        parts = action.split(":", 1)[1].split(",")
        sr, sc, tr, tc = int(parts[0]), int(parts[1]), int(parts[2]), int(parts[3])
        promo_choice = parts[4].lower() if len(parts) > 4 and parts[4] else "q"
    except Exception:
        return

    legal = _legal_moves_for_color(st, white)
    matched = next((m for m in legal if m[0] == sr and m[1] == sc and m[2] == tr and m[3] == tc), None)
    if not matched:
        return

    _, _, _, _, flag = matched
    board = st["board"]
    pc = board[sr][sc]
    captured = board[tr][tc]
    board[tr][tc] = pc
    board[sr][sc] = ""
    st["ep"] = None

    if flag == "double":
        st["ep"] = [(sr + tr) // 2, sc]
    elif flag == "ep":
        board[sr][tc] = ""
    elif flag == "castle_k":
        board[tr][5] = board[tr][7]
        board[tr][7] = ""
    elif flag == "castle_q":
        board[tr][3] = board[tr][0]
        board[tr][0] = ""
    elif flag == "promo":
        p_map = {"q": "q", "r": "r", "b": "b", "n": "n"}
        ch = p_map.get(promo_choice, "q")
        board[tr][tc] = ch.upper() if white else ch

    # به‌روزرسانی حق قلعه‌رفتن
    cast = st["castling"]
    if pc == "K":
        cast["K"] = cast["Q"] = False
    elif pc == "k":
        cast["k"] = cast["q"] = False
    if (sr, sc) == (7, 7) or (tr, tc) == (7, 7):
        cast["K"] = False
    if (sr, sc) == (7, 0) or (tr, tc) == (7, 0):
        cast["Q"] = False
    if (sr, sc) == (0, 7) or (tr, tc) == (0, 7):
        cast["k"] = False
    if (sr, sc) == (0, 0) or (tr, tc) == (0, 0):
        cast["q"] = False

    opp_white = not white
    kp = _find_king(board, opp_white)
    in_check = bool(kp and _square_attacked(board, kp[0], kp[1], white))
    st["in_check"] = in_check
    opp_legal = _legal_moves_for_color(st, opp_white)

    if not opp_legal:
        game["ended"] = True
        if in_check:
            winner_name = get_user_display_name(uid, game)
            st["status"] = "کیش و مات"
            game["result_text"] = f"♚ کیش و مات! برنده شطرنج: {winner_name}"
            finish_stats(game, uid)
        else:
            st["status"] = "پات (مساوی)"
            game["result_text"] = "🤝 پات — بازی شطرنج مساوی شد"
            finish_stats(game, None, draw=True)
        return

    st["status"] = "کیش!" if in_check else "در جریان"
    game["turn"] = opp if opp != -1 else p1


# =====================================================================
# ۴) حکم (سبک برش: ۷ گش = ۱ امتیاز ست، ۷ ست = برد، کُت، کُت حاکم، کُت بام)
# =====================================================================
def init_hokm_state(pids: List[int], set_scores: Optional[List[int]] = None, hakim_team: int = 0, prev_kot_team: Optional[int] = None) -> dict:
    deck = make_deck(1, include_jokers=False)
    hands = [sorted(deck[i * 13 : (i + 1) * 13]) for i in range(4)]
    return {
        "hands": hands,
        "trump": None,
        "phase": "choose_trump",
        "lead_suit": None,
        "trick": [],
        "tricks": [0, 0],
        "set_scores": list(set_scores or [0, 0]),
        "target_sets": TARGET_HOKM_SETS,
        "hakim_team": hakim_team,
        "prev_kot_team": prev_kot_team,
        "kot_bam_active": False,
        "last_event": "",
    }


def _hokm_card_power(card: str, lead_suit: str, trump: str) -> int:
    s = card_suit(card)
    v = RANK_VAL[card_rank(card)]
    if s == trump:
        return 200 + v
    if s == lead_suit:
        return 100 + v
    return v


def apply_hokm_move(game: dict, uid: int, action: str) -> None:
    pids = game["player_ids"]
    st = game["state"]
    seat = pids.index(uid) if uid in pids else 0
    team = seat % 2

    if action == "rematch":
        game["state"] = init_hokm_state(pids)
        game["turn"] = pids[0]
        game["ended"] = False
        game["result_text"] = ""
        return

    if game.get("ended"):
        return

    if action.startswith("trump:") and st["phase"] == "choose_trump":
        tr = action.split(":", 1)[1]
        if tr in SUITS and team == st["hakim_team"]:
            st["trump"] = tr
            st["phase"] = "play"
            game["turn"] = pids[st["hakim_team"]]
        return

    if action.startswith("play:") and st["phase"] == "play" and game["turn"] == uid:
        card = action.split(":", 1)[1]
        hand = st["hands"][seat]
        if card not in hand:
            return
        lead = st["lead_suit"]
        if lead and any(card_suit(c) == lead for c in hand) and card_suit(card) != lead:
            return
        if not lead:
            st["lead_suit"] = card_suit(card)
        hand.remove(card)
        st["trick"].append({"seat": seat, "card": card})

        if len(st["trick"]) < 4:
            game["turn"] = pids[(seat + 1) % 4]
            return

        # ارزیابی گش
        trump = st["trump"]
        winner_entry = max(st["trick"], key=lambda x: _hokm_card_power(x["card"], st["lead_suit"], trump))
        w_seat = winner_entry["seat"]
        w_team = w_seat % 2
        st["tricks"][w_team] += 1
        st["trick"] = []
        st["lead_suit"] = None
        game["turn"] = pids[w_seat]

        # پایان دست ۷-گشی
        if st["tricks"][0] >= 7 or st["tricks"][1] >= 7:
            win_team = 0 if st["tricks"][0] >= 7 else 1
            lose_team = 1 - win_team
            kot = st["tricks"][lose_team] == 0
            hakim_kot = kot and (lose_team == st["hakim_team"])
            kot_bam = kot and (st.get("prev_kot_team") == win_team)
            st["kot_bam_active"] = kot_bam

            gain = 2 if kot_bam else 1
            st["set_scores"][win_team] += gain

            if hakim_kot:
                next_hakim = win_team
                ev = "کُت حاکم! حاکمیت به تیم حریف منتقل شد."
            elif kot_bam:
                next_hakim = win_team
                ev = "کُت بام! امتیاز مضاعف ثبت شد."
            elif kot:
                next_hakim = st["hakim_team"]
                ev = "کُت شد!"
            else:
                next_hakim = st["hakim_team"]
                ev = f"تیم {win_team + 1} برنده گش شد."
            st["last_event"] = ev

            if st["set_scores"][win_team] >= st["target_sets"]:
                game["ended"] = True
                names = [get_user_display_name(pids[i], game) for i in range(4) if i % 2 == win_team]
                game["result_text"] = f"🏆 برد کامل حکم — تیم برنده: {' و '.join(names)}"
                finish_stats(game, pids[win_team])
            else:
                next_st = init_hokm_state(
                    pids,
                    set_scores=st["set_scores"],
                    hakim_team=next_hakim,
                    prev_kot_team=win_team if kot else None,
                )
                next_st["last_event"] = ev
                game["state"] = next_st
                game["turn"] = pids[next_hakim]


# =====================================================================
# ۵) شلم کلاسیک با جوکر (۲۰۰ امتیاز، ۶ کارت زمین، شلم=۲×، سرِ شلم=۴۰۰، منفی)
# =====================================================================
def _shelem_card_points(card: str) -> int:
    if card == "JOKER_BIG":
        return 15
    if card == "JOKER_SMALL":
        return 10
    r = card_rank(card)
    if r in ("A", "10"):
        return 10
    if r == "5":
        return 5
    return 0


def init_shelem_state(pids: List[int], total_scores: Optional[List[int]] = None) -> dict:
    deck = make_deck(1, include_jokers=True)  # 54 کارت
    hands = [sorted(deck[i * 12 : (i + 1) * 12]) for i in range(4)]
    kitty = deck[48:54]  # 6 کارت زمین
    return {
        "hands": hands,
        "kitty": kitty,
        "phase": "bid",  # bid -> discard -> trump -> play
        "min_bid": 120,
        "highest_bid": 0,
        "bidder_seat": None,
        "shelem_declared": False,
        "passed": [False, False, False, False],
        "trump": None,
        "trick": [],
        "trick_points": [0, 0],
        "total_scores": list(total_scores or [0, 0]),
        "target_score": TARGET_SHELEM_SCORE,
        "last_summary": "",
    }


def apply_shelem_move(game: dict, uid: int, action: str) -> None:
    pids = game["player_ids"]
    st = game["state"]
    seat = pids.index(uid) if uid in pids else 0
    team = seat % 2

    if action == "rematch":
        game["state"] = init_shelem_state(pids)
        game["turn"] = pids[0]
        game["ended"] = False
        game["result_text"] = ""
        return

    if game.get("ended"):
        return

    if st["phase"] == "bid":
        if action == "pass":
            st["passed"][seat] = True
            active = [i for i, p in enumerate(st["passed"]) if not p]
            if len(active) == 1 and st["bidder_seat"] is not None:
                winner_seat = st["bidder_seat"]
                st["hands"][winner_seat].extend(st["kitty"])
                st["kitty"] = []
                st["phase"] = "discard"
                game["turn"] = pids[winner_seat]
                return
            if len(active) == 0:
                game["state"] = init_shelem_state(pids, st["total_scores"])
                game["turn"] = pids[0]
                return
            nxt = next((i for i in range(1, 5) if not st["passed"][(seat + i) % 4]), seat)
            game["turn"] = pids[(seat + nxt) % 4]
            return

        if action == "shelem_bid":
            st["highest_bid"] = 200
            st["bidder_seat"] = seat
            st["shelem_declared"] = True
            st["hands"][seat].extend(st["kitty"])
            st["kitty"] = []
            st["phase"] = "discard"
            game["turn"] = pids[seat]
            return

        if action.startswith("bid:"):
            try:
                val = int(action.split(":", 1)[1])
            except Exception:
                return
            min_allowed = max(120, st["highest_bid"] + 5)
            if val < min_allowed or val > 200 or val % 5 != 0:
                return
            st["highest_bid"] = val
            st["bidder_seat"] = seat
            nxt = next((i for i in range(1, 5) if not st["passed"][(seat + i) % 4]), seat)
            game["turn"] = pids[(seat + nxt) % 4]
            return

    if st["phase"] == "discard" and seat == st["bidder_seat"]:
        if action.startswith("discard:"):
            cards = [c for c in action.split(":", 1)[1].split(",") if c]
            hand = st["hands"][seat]
            if len(cards) != 6 or any(c not in hand for c in cards):
                return
            for c in cards:
                hand.remove(c)
            st["kitty"] = cards
            st["phase"] = "trump"
        return

    if st["phase"] == "trump" and seat == st["bidder_seat"]:
        if action.startswith("trump:"):
            tr = action.split(":", 1)[1]
            if tr in SUITS:
                st["trump"] = tr
                st["phase"] = "play"
                game["turn"] = pids[seat]
        return

    if st["phase"] == "play" and game["turn"] == uid:
        if not action.startswith("play:"):
            return
        card = action.split(":", 1)[1]
        hand = st["hands"][seat]
        if card not in hand:
            return
        hand.remove(card)
        st["trick"].append({"seat": seat, "card": card})

        if len(st["trick"]) < 4:
            game["turn"] = pids[(seat + 1) % 4]
            return

        # محاسبه امتیاز گش
        pts_in_trick = sum(_shelem_card_points(x["card"]) for x in st["trick"])
        trump = st["trump"]
        lead_suit = card_suit(st["trick"][0]["card"])

        def _power(entry: dict) -> int:
            c = entry["card"]
            if c == "JOKER_BIG":
                return 999
            if c == "JOKER_SMALL":
                return 998
            if card_suit(c) == trump:
                return 300 + RANK_VAL[card_rank(c)]
            if card_suit(c) == lead_suit:
                return 200 + RANK_VAL[card_rank(c)]
            return RANK_VAL[card_rank(c)]

        w_entry = max(st["trick"], key=_power)
        w_team = w_entry["seat"] % 2
        st["trick_points"][w_team] += pts_in_trick
        st["trick"] = []
        game["turn"] = pids[w_entry["seat"]]

        # پایان دست وقتی کارتی باقی نماند
        if all(len(h) == 0 for h in st["hands"]):
            bid_team = (st["bidder_seat"] or 0) % 2
            def_team = 1 - bid_team
            bid_val = st["highest_bid"]
            got = st["trick_points"][bid_team]
            total_pts = sum(st["trick_points"])

            if st["shelem_declared"]:
                if got >= total_pts and total_pts > 0:
                    gain = 400 if bid_val >= 200 else bid_val * 2
                    st["total_scores"][bid_team] += gain
                    summary = f"شلم موفق! تیم {bid_team + 1} امتیاز +{gain} گرفت."
                else:
                    penalty = -(bid_val * 2 if bid_val > 0 else 200)
                    st["total_scores"][bid_team] += penalty
                    st["total_scores"][def_team] += st["trick_points"][def_team]
                    summary = f"شکست در شلم! تیم {bid_team + 1} امتیاز {penalty} (منفی) گرفت."
            else:
                if got >= bid_val:
                    st["total_scores"][bid_team] += got
                    st["total_scores"][def_team] += st["trick_points"][def_team]
                    summary = f"بید پاس شد! تیم {bid_team + 1} امتیاز +{got} گرفت."
                else:
                    penalty = -bid_val
                    st["total_scores"][bid_team] += penalty
                    st["total_scores"][def_team] += st["trick_points"][def_team]
                    summary = f"خوردن بید! تیم {bid_team + 1} امتیاز {penalty} (منفی) گرفت."

            st["last_summary"] = summary
            if st["total_scores"][bid_team] >= st["target_score"] or st["total_scores"][def_team] >= st["target_score"]:
                win_team = 0 if st["total_scores"][0] >= st["total_scores"][1] else 1
                names = [get_user_display_name(pids[i], game) for i in range(4) if i % 2 == win_team]
                game["ended"] = True
                game["result_text"] = f"🏆 برنده شلم: تیم {' و '.join(names)}"
                finish_stats(game, pids[win_team])
            else:
                next_st = init_shelem_state(pids, st["total_scores"])
                next_st["last_summary"] = summary
                game["state"] = next_st
                game["turn"] = pids[0]


# =====================================================================
# ۶) پوکر تگزاس هولدم (اتصال واقعی به چیپ ۲۰٬۰۰۰، مراحل دست، Side Pot)
# =====================================================================
def _buy_in_poker_player(uid: int, amount: int = 2000) -> int:
    u = ensure_user(uid)
    take = min(u["chips"], amount)
    u["chips"] -= take
    return take


def init_poker_state(pids: List[int]) -> dict:
    deck = make_deck(1, include_jokers=False)
    stacks: Dict[str, int] = {}
    hands: Dict[str, List[str]] = {}
    bets: Dict[str, int] = {}
    folded: Dict[str, bool] = {}

    for pid in pids:
        if pid == -1:
            continue
        k = str(pid)
        stacks[k] = _buy_in_poker_player(pid, 2000)
        hands[k] = [deck.pop(), deck.pop()]
        bets[k] = 0
        folded[k] = False

    active_ids = [p for p in pids if p != -1]
    sb_cost = 50
    bb_cost = 100
    pot = 0
    if active_ids:
        sb = active_ids[0]
        sb_pay = min(stacks[str(sb)], sb_cost)
        stacks[str(sb)] -= sb_pay
        bets[str(sb)] = sb_pay
        pot += sb_pay
    if len(active_ids) > 1:
        bb = active_ids[1]
        bb_pay = min(stacks[str(bb)], bb_cost)
        stacks[str(bb)] -= bb_pay
        bets[str(bb)] = bb_pay
        pot += bb_pay

    return {
        "deck": deck,
        "community": [],
        "stage": "preflop",
        "pot": pot,
        "current_bet": bb_cost,
        "min_raise": bb_cost,
        "stacks": stacks,
        "hands": hands,
        "bets": bets,
        "folded": folded,
        "acted": {str(p): False for p in active_ids},
    }


def _poker_hand_rank(cards7: List[str]) -> Tuple[int, List[int]]:
    vals = sorted([RANK_VAL[card_rank(c)] for c in cards7], reverse=True)
    suits: Dict[str, List[int]] = {s: [] for s in SUITS}
    for c in cards7:
        suits[card_suit(c)].append(RANK_VAL[card_rank(c)])
    for s in suits:
        suits[s].sort(reverse=True)

    flush_suit = next((s for s, v in suits.items() if len(v) >= 5), None)
    if flush_suit:
        fv = suits[flush_suit]
        for i in range(len(fv) - 4):
            seq = fv[i : i + 5]
            if seq[0] - seq[4] == 4 and len(set(seq)) == 5:
                return (8, seq)
        return (5, fv[:5])

    uniq = sorted(set(vals), reverse=True)
    for i in range(len(uniq) - 4):
        seq = uniq[i : i + 5]
        if seq[0] - seq[4] == 4:
            return (4, seq)

    counts = {v: vals.count(v) for v in set(vals)}
    by_cnt = sorted(counts.items(), key=lambda x: (x[1], x[0]), reverse=True)
    if by_cnt[0][1] == 4:
        return (7, [by_cnt[0][0], by_cnt[1][0]])
    if by_cnt[0][1] == 3 and len(by_cnt) > 1 and by_cnt[1][1] >= 2:
        return (6, [by_cnt[0][0], by_cnt[1][0]])
    if by_cnt[0][1] == 3:
        kick = [v for v in vals if v != by_cnt[0][0]][:2]
        return (3, [by_cnt[0][0]] + kick)
    if by_cnt[0][1] == 2 and len(by_cnt) > 1 and by_cnt[1][1] == 2:
        kick = next(v for v in vals if v not in (by_cnt[0][0], by_cnt[1][0]))
        return (2, [by_cnt[0][0], by_cnt[1][0], kick])
    if by_cnt[0][1] == 2:
        kick = [v for v in vals if v != by_cnt[0][0]][:3]
        return (1, [by_cnt[0][0]] + kick)
    return (0, vals[:5])


def _settle_poker_showdown(game: dict) -> None:
    st = game["state"]
    pids = [p for p in game["player_ids"] if p != -1]
    alive = [p for p in pids if not st["folded"].get(str(p), False)]
    if len(alive) == 1:
        win_id = alive[0]
        ensure_user(win_id)["chips"] += st["pot"]
        game["ended"] = True
        game["result_text"] = f"🏆 برنده پات پوکر: {get_user_display_name(win_id, game)} ({st['pot']})"
        finish_stats(game, win_id)
        return

    comm = st["community"]
    scored = []
    for p in alive:
        rk = _poker_hand_rank(st["hands"].get(str(p), []) + comm)
        scored.append((rk, p))
    scored.sort(key=lambda x: x[0], reverse=True)
    best_rk = scored[0][0]
    winners = [p for rk, p in scored if rk == best_rk]
    share = st["pot"] // len(winners)
    rem = st["pot"] % len(winners)
    for idx, w in enumerate(winners):
        ensure_user(w)["chips"] += share + (1 if idx < rem else 0)
    names = " و ".join(get_user_display_name(w, game) for w in winners)
    game["ended"] = True
    game["result_text"] = f"🏆 برنده Showdown پوکر: {names} ({st['pot']})"
    finish_stats(game, winners[0] if len(winners) == 1 else None, draw=len(winners) > 1)


def apply_poker_move(game: dict, uid: int, action: str) -> None:
    pids = [p for p in game["player_ids"] if p != -1]
    st = game["state"]
    u_key = str(uid)

    if action == "rematch":
        # بازگرداندن استک باقی‌مانده قبل از دست جدید
        for k, val in st.get("stacks", {}).items():
            if k.isdigit():
                ensure_user(int(k))["chips"] += val
        game["state"] = init_poker_state(pids)
        game["turn"] = pids[0]
        game["ended"] = False
        game["result_text"] = ""
        return

    if game.get("ended"):
        return

    if action == "fold":
        st["folded"][u_key] = True
    elif action == "call":
        to_call = max(0, st["current_bet"] - st["bets"].get(u_key, 0))
        pay = min(st["stacks"].get(u_key, 0), to_call)
        st["stacks"][u_key] -= pay
        st["bets"][u_key] = st["bets"].get(u_key, 0) + pay
        st["pot"] += pay
        st["acted"][u_key] = True
    elif action.startswith("raise:"):
        try:
            inc = max(st["min_raise"], int(action.split(":", 1)[1]))
        except Exception:
            inc = st["min_raise"]
        target = st["current_bet"] + inc
        need = max(0, target - st["bets"].get(u_key, 0))
        pay = min(st["stacks"].get(u_key, 0), need)
        st["stacks"][u_key] -= pay
        st["bets"][u_key] = st["bets"].get(u_key, 0) + pay
        st["pot"] += pay
        st["current_bet"] = st["bets"][u_key]
        st["acted"] = {str(p): (p == uid) for p in pids}

    alive = [p for p in pids if not st["folded"].get(str(p), False)]
    if len(alive) <= 1:
        _settle_poker_showdown(game)
        return

    # بررسی پایان دور شرط‌بندی
    round_done = all(st["acted"].get(str(p), False) and st["bets"].get(str(p), 0) == st["current_bet"] for p in alive)
    if round_done:
        stages = ["preflop", "flop", "turn", "river", "showdown"]
        idx = stages.index(st["stage"])
        if idx < 3:
            nxt_stage = stages[idx + 1]
            st["stage"] = nxt_stage
            add_n = 3 if nxt_stage == "flop" else 1
            for _ in range(add_n):
                if st["deck"]:
                    st["community"].append(st["deck"].pop())
            st["current_bet"] = 0
            st["bets"] = {str(p): 0 for p in pids}
            st["acted"] = {str(p): False for p in alive}
            game["turn"] = alive[0]
            return
        _settle_poker_showdown(game)
        return

    pos = pids.index(uid) if uid in pids else 0
    for i in range(1, len(pids) + 1):
        cand = pids[(pos + i) % len(pids)]
        if not st["folded"].get(str(cand), False):
            game["turn"] = cand
            break


# =====================================================================
# ۷) بلک‌جک ۲۱ (ادامه کارت‌ها تا انتهای دسته / Shoe + بازی مجدد)
# =====================================================================
def _bj_score(cards: List[str]) -> int:
    total = 0
    aces = 0
    for c in cards:
        r = card_rank(c)
        if r == "A":
            aces += 1
            total += 11
        elif r in ("K", "Q", "J", "10"):
            total += 10
        else:
            total += int(r)
    while total > 21 and aces > 0:
        total -= 10
        aces -= 1
    return total


def init_blackjack_state(uid: int, shoe: Optional[List[str]] = None) -> dict:
    s = shoe if (shoe is not None and len(shoe) >= 8) else make_deck(4, include_jokers=False)
    player = [s.pop(), s.pop()]
    dealer = [s.pop(), s.pop()]
    return {
        "shoe": s,
        "shoe_empty": False,
        "player": player,
        "dealer": dealer,
        "bet": 200,
        "stood": False,
        "round_over": False,
        "outcome": "",
    }


def apply_blackjack_move(game: dict, uid: int, action: str) -> None:
    st = game["state"]
    u = ensure_user(uid)
    name = get_user_display_name(uid, game)

    if action == "reshuffle":
        game["state"] = init_blackjack_state(uid, shoe=make_deck(4, include_jokers=False))
        game["ended"] = False
        game["result_text"] = ""
        return

    if action in ("next_round", "rematch"):
        if len(st.get("shoe", [])) < 8:
            st["shoe_empty"] = True
            st["outcome"] = "کارت‌های کفش به پایان رسید؛ دسته جدید را بر بزنید."
            return
        game["state"] = init_blackjack_state(uid, shoe=st["shoe"])
        game["ended"] = False
        game["result_text"] = ""
        return

    if st.get("round_over"):
        return

    if action == "hit" and st["shoe"]:
        st["player"].append(st["shoe"].pop())
        if _bj_score(st["player"]) > 21:
            st["round_over"] = True
            u["chips"] = max(0, u["chips"] - st["bet"])
            st["outcome"] = f"باخت (Bust) برای {name}"
            game["ended"] = True
            game["result_text"] = f"❌ {name} دستش بالای ۲۱ رفت"
            finish_stats(game, -1)

    elif action == "stand":
        st["stood"] = True
        while _bj_score(st["dealer"]) < 17 and st["shoe"]:
            st["dealer"].append(st["shoe"].pop())
        ps = _bj_score(st["player"])
        ds = _bj_score(st["dealer"])
        st["round_over"] = True
        game["ended"] = True
        if ds > 21 or ps > ds:
            u["chips"] += st["bet"]
            st["outcome"] = f"برد {name}"
            game["result_text"] = f"🏆 برنده بلک‌جک: {name} ({ps} در برابر {ds})"
            finish_stats(game, uid)
        elif ps == ds:
            st["outcome"] = "مساوی"
            game["result_text"] = f"🤝 مساوی بین {name} و دیلر ({ps})"
            finish_stats(game, None, draw=True)
        else:
            u["chips"] = max(0, u["chips"] - st["bet"])
            st["outcome"] = "برد دیلر"
            game["result_text"] = f"دیـلر برد ({ds} در برابر {ps})"
            finish_stats(game, -1)


# =====================================================================
# ۸) دوز (نمایش قطعی نام برنده + بازی مجدد بدون خروج)
# =====================================================================
def init_ttt_state(p1: int, p2: int = -1) -> dict:
    return {
        "board": [""] * 9,
        "marks": {str(p1): "X", str(p2): "O"},
    }


def apply_ttt_move(game: dict, uid: int, action: str) -> None:
    pids = game["player_ids"]
    p1 = pids[0]
    p2 = pids[1] if len(pids) > 1 else -1
    opp = p2 if uid == p1 else p1
    st = game["state"]

    if action == "rematch":
        game["state"] = init_ttt_state(p1, p2)
        game["turn"] = p1
        game["ended"] = False
        game["result_text"] = ""
        return

    if game.get("ended") or not action.startswith("cell:"):
        return
    try:
        idx = int(action.split(":", 1)[1])
    except Exception:
        return
    if not (0 <= idx < 9) or st["board"][idx]:
        return

    mark = st["marks"].get(str(uid), "X")
    st["board"][idx] = mark
    wins = [
        (0, 1, 2), (3, 4, 5), (6, 7, 8),
        (0, 3, 6), (1, 4, 7), (2, 5, 8),
        (0, 4, 8), (2, 4, 6),
    ]
    for a, b, c in wins:
        if st["board"][a] == mark and st["board"][b] == mark and st["board"][c] == mark:
            winner_name = get_user_display_name(uid, game)
            game["ended"] = True
            game["result_text"] = f"🏆 برنده دوز: {winner_name} ({mark})"
            finish_stats(game, uid)
            return

    if all(st["board"]):
        n1 = get_user_display_name(p1, game)
        n2 = get_user_display_name(p2, game)
        game["ended"] = True
        game["result_text"] = f"🤝 مساوی بین {n1} و {n2}"
        finish_stats(game, None, draw=True)
        return

    game["turn"] = opp if opp != -1 else p1


# =====================================================================
# ۹) سنگ‌کاغذ‌قیچی (مخفی ماندن انتخاب در آنلاین + بازی مجدد واقعی)
# =====================================================================
def init_rps_state(p1: int, p2: int = -1) -> dict:
    return {
        "choices": {},
        "revealed": False,
        "round_num": 1,
        "scores": {str(p1): 0, str(p2): 0},
        "last_round": "",
    }


def apply_rps_move(game: dict, uid: int, action: str) -> None:
    pids = game["player_ids"]
    p1 = pids[0]
    p2 = pids[1] if len(pids) > 1 else -1
    st = game["state"]

    if action == "rematch":
        st["choices"] = {}
        st["revealed"] = False
        st["round_num"] = int(st.get("round_num", 1)) + 1
        st["last_round"] = ""
        game["ended"] = False
        game["result_text"] = ""
        game["turn"] = p1
        return

    if action not in ("rock", "paper", "scissors"):
        return

    st["choices"][str(uid)] = action
    if p2 == -1:
        st["choices"][str(p2)] = random.choice(["rock", "paper", "scissors"])

    if len(st["choices"]) < 2:
        game["result_text"] = "منتظر انتخاب حریف..."
        return

    st["revealed"] = True
    c1 = st["choices"].get(str(p1))
    c2 = st["choices"].get(str(p2))
    beats = {"rock": "scissors", "scissors": "paper", "paper": "rock"}

    n1 = get_user_display_name(p1, game)
    n2 = get_user_display_name(p2, game)

    if c1 == c2:
        game["result_text"] = f"🤝 مساوی بین {n1} و {n2}"
        finish_stats(game, None, draw=True)
    elif beats.get(c1) == c2:
        st["scores"][str(p1)] = int(st["scores"].get(str(p1), 0)) + 1
        game["result_text"] = f"🏆 برنده سنگ‌کاغذ‌قیچی: {n1}"
        finish_stats(game, p1)
    else:
        st["scores"][str(p2)] = int(st["scores"].get(str(p2), 0)) + 1
        game["result_text"] = f"🏆 برنده سنگ‌کاغذ‌قیچی: {n2}"
        finish_stats(game, p2)
    game["ended"] = True


# =====================================================================
# موتور یکپارچه مدیریت بازی و اتاق‌ها
# =====================================================================
def create_game_instance(game_id: str, player_ids: List[int], room_code: Optional[str] = None) -> dict:
    gid = f"{game_id}_{int(time.time() * 1000)}_{random.randint(10, 99)}"
    players_info = {}
    for pid in player_ids:
        if pid != -1:
            u = ensure_user(pid)
            players_info[str(pid)] = {"uid": pid, "name": u["name"], "chips": u["chips"]}

    if game_id == "backgammon":
        state = init_backgammon_state(player_ids[0], player_ids[1] if len(player_ids) > 1 else -1)
    elif game_id == "pool8":
        state = init_pool8_state(player_ids[0], player_ids[1] if len(player_ids) > 1 else -1)
    elif game_id == "chess":
        state = init_chess_state(player_ids[0], player_ids[1] if len(player_ids) > 1 else -1)
    elif game_id == "hokm":
        state = init_hokm_state(player_ids)
    elif game_id == "shelem":
        state = init_shelem_state(player_ids)
    elif game_id == "poker":
        state = init_poker_state(player_ids)
    elif game_id == "blackjack":
        state = init_blackjack_state(player_ids[0])
    elif game_id == "ttt":
        state = init_ttt_state(player_ids[0], player_ids[1] if len(player_ids) > 1 else -1)
    else:
        state = init_rps_state(player_ids[0], player_ids[1] if len(player_ids) > 1 else -1)

    game = {
        "gid": gid,
        "game_id": game_id,
        "room_code": room_code,
        "player_ids": player_ids,
        "players_info": players_info,
        "turn": player_ids[0],
        "ended": False,
        "result_text": "",
        "state": state,
    }
    DB["games"][gid] = game
    return game


def sanitize_game_for_viewer(game: dict, viewer_uid: int) -> dict:
    payload = json.loads(json.dumps(game))
    gid_type = game["game_id"]
    st = payload["state"]

    # مخفی کردن انتخاب حریف در سنگ‌کاغذ‌قیچی تا زمان رو شدن
    if gid_type == "rps" and not st.get("revealed"):
        hidden = {}
        for k in st.get("choices", {}):
            hidden[k] = "HIDDEN" if k != str(viewer_uid) else st["choices"][k]
        st["choices"] = hidden

    # مخفی کردن کارت‌های خصوصی بقیه در پوکر
    if gid_type == "poker" and isinstance(st.get("hands"), dict):
        for k in list(st["hands"].keys()):
            if k != str(viewer_uid):
                st["hands"][k] = ["BACK", "BACK"]
    return payload


async def broadcast_room(room_code: str) -> None:
    room = DB["rooms"].get(room_code)
    if not room:
        return
    gid = room.get("game_id")
    game = DB["games"].get(gid) if gid else None
    sockets = list(ROOM_SOCKETS.get(room_code, []))
    for ws in sockets:
        uid = getattr(ws, "_uid", 0)
        msg = {
            "type": "state",
            "room": {k: v for k, v in room.items()},
            "game": sanitize_game_for_viewer(game, uid) if game else None,
        }
        try:
            await ws.send_json(msg)
        except Exception:
            pass


# =====================================================================
# Endpoints HTTP و WebSocket
# =====================================================================
@app.get("/api/games")
async def api_games():
    return {"games": GAMES, "starting_chips": STARTING_CHIPS}


@app.post("/api/register")
async def api_register(req: Request):
    data = await req.json()
    uid = int(data.get("uid", 0))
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
    uid = int(data.get("uid", 0))
    game_id = data.get("game_id", "")
    if game_id not in VALID_GAME_IDS:
        return JSONResponse({"ok": False, "error": "بازی نامعتبر است."}, status_code=400)
    user = DB["users"].get(str(uid))
    if not user or not user.get("name"):
        return JSONResponse({"ok": False, "error": "ابتدا نام کاربری معتبر ثبت کنید."}, status_code=400)

    async with DB_LOCK:
        code = generate_two_digit_room_code()
        needed = 4 if game_id in ("hokm", "shelem") else (1 if game_id == "blackjack" else 2)
        player_ids = [uid] + [-1] * (needed - 1)
        game = create_game_instance(game_id, player_ids, room_code=code)
        room = {
            "code": code,
            "game_id": game_id,
            "host_uid": uid,
            "players": [uid],
            "game_id_ref": game["gid"],
            "game_id": game["gid"],
        }
        DB["rooms"][code] = room
        _save_db()
    return {"ok": True, "room": room, "game": sanitize_game_for_viewer(game, uid)}


@app.post("/api/rooms/join")
async def api_join_room(req: Request):
    data = await req.json()
    uid = int(data.get("uid", 0))
    code = str(data.get("code", "")).strip()
    user = DB["users"].get(str(uid))
    if not user or not user.get("name"):
        return JSONResponse({"ok": False, "error": "ابتدا نام کاربری معتبر ثبت کنید."}, status_code=400)

    async with DB_LOCK:
        room = DB["rooms"].get(code)
        if not room:
            return JSONResponse({"ok": False, "error": "اتاقی با این کد دو رقمی پیدا نشد."}, status_code=404)
        game_id = room["game_id"]
        max_p = 4 if game_id in ("hokm", "shelem") else (1 if game_id == "blackjack" else 2)
        if uid not in room["players"]:
            if len(room["players"]) >= max_p:
                return JSONResponse({"ok": False, "error": "ظرفیت اتاق پر است."}, status_code=400)
            room["players"].append(uid)
        game = DB["games"].get(room["game_id_ref"])
        if game:
            pids = list(room["players"]) + [-1] * max(0, max_p - len(room["players"]))
            game["player_ids"] = pids[:max_p]
            game["players_info"][str(uid)] = {"uid": uid, "name": user["name"], "chips": user["chips"]}
        _save_db()

    await broadcast_room(code)
    return {"ok": True, "room": room, "game": sanitize_game_for_viewer(game, uid) if game else None}


@app.post("/api/move")
async def api_move(req: Request):
    data = await req.json()
    uid = int(data.get("uid", 0))
    gid = data.get("gid", "")
    action = data.get("action", "")
    async with DB_LOCK:
        game = DB["games"].get(gid)
        if not game:
            return JSONResponse({"ok": False, "error": "بازی پیدا نشد."}, status_code=404)
        kind = game["game_id"]
        if kind == "backgammon":
            apply_backgammon_move(game, uid, action)
        elif kind == "pool8":
            apply_pool8_move(game, uid, action)
        elif kind == "chess":
            apply_chess_move(game, uid, action)
        elif kind == "hokm":
            apply_hokm_move(game, uid, action)
        elif kind == "shelem":
            apply_shelem_move(game, uid, action)
        elif kind == "poker":
            apply_poker_move(game, uid, action)
        elif kind == "blackjack":
            apply_blackjack_move(game, uid, action)
        elif kind == "ttt":
            apply_ttt_move(game, uid, action)
        elif kind == "rps":
            apply_rps_move(game, uid, action)
        _save_db()

    room_code = game.get("room_code")
    if room_code:
        await broadcast_room(room_code)
    return {"ok": True, "game": sanitize_game_for_viewer(game, uid)}


@app.websocket("/ws/{room_code}/{uid}")
async def ws_room(websocket: WebSocket, room_code: str, uid: int):
    await websocket.accept()
    websocket._uid = uid  # type: ignore[attr-defined]
    ROOM_SOCKETS.setdefault(room_code, []).append(websocket)
    try:
        await broadcast_room(room_code)
        while True:
            raw = await websocket.receive_text()
            msg = json.loads(raw)
            if msg.get("type") == "move":
                gid = msg.get("gid", "")
                action = msg.get("action", "")
                async with DB_LOCK:
                    game = DB["games"].get(gid)
                    if game:
                        kind = game["game_id"]
                        if kind == "backgammon":
                            apply_backgammon_move(game, uid, action)
                        elif kind == "pool8":
                            apply_pool8_move(game, uid, action)
                        elif kind == "chess":
                            apply_chess_move(game, uid, action)
                        elif kind == "hokm":
                            apply_hokm_move(game, uid, action)
                        elif kind == "shelem":
                            apply_shelem_move(game, uid, action)
                        elif kind == "poker":
                            apply_poker_move(game, uid, action)
                        elif kind == "blackjack":
                            apply_blackjack_move(game, uid, action)
                        elif kind == "ttt":
                            apply_ttt_move(game, uid, action)
                        elif kind == "rps":
                            apply_rps_move(game, uid, action)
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
    if os.path.exists(html_path):
        with open(html_path, "r", encoding="utf-8") as f:
            return HTMLResponse(f.read())
    return HTMLResponse("<h3>index.html یافت نشد.</h3>")