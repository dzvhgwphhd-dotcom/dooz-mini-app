#!/usr/bin/env python3
import os, json, hmac, hashlib, random, logging, secrets, asyncio
from urllib.parse import parse_qsl
from pathlib import Path
from datetime import datetime, timezone
from aiohttp import web
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, MessageHandler, ContextTypes, filters

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("DOOZ-IRAN")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "795468583"))
DATA_FILE = Path(os.getenv("DATA_FILE", "/home/container/users_data.json"))
WEB_HOST = os.getenv("WEB_HOST", "0.0.0.0")
WEB_PORT = int(os.getenv("SERVER_PORT", "26848"))
WEB_APP_URL = os.getenv("WEB_APP_URL", "").strip()

DB = {"users": {}, "settings": {"enabled": True}, "next_order": 1, "blocked": [], "rooms": {}, "games": {}, "code_map": {}, "next_code": 1}
GAMES, GAME_MSGS, PENDING, WS_CLIENTS = {}, {}, {}, {}
DB_LOCK = asyncio.Lock()
LABELS = {"dooz": "🟥 دوز", "bj": "🃏 بلک‌جک ۲۱"}
LINES = [(0,1,2),(3,4,5),(6,7,8),(0,3,6),(1,4,7),(2,5,8),(0,4,8),(2,4,6)]
RANKS = ["A","2","3","4","5","6","7","8","9","10","J","Q","K"]
SUITS = ["♠","♥","♦","♣"]

now = lambda: datetime.now(timezone.utc).isoformat()
key = lambda u: str(u)
is_admin = lambda u: int(u) == ADMIN_ID
enabled = lambda: bool(DB["settings"].get("enabled", True))
get_user = lambda u: DB["users"].get(key(u))
new_deck = lambda: (lambda d: (random.SystemRandom().shuffle(d), d)[1])([f"{r}{s}" for s in SUITS for r in RANKS])

def save_db():
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = DATA_FILE.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(DB, f, ensure_ascii=False, indent=2); f.flush(); os.fsync(f.fileno())
    tmp.replace(DATA_FILE)

def load_db():
    if DATA_FILE.exists():
        with DATA_FILE.open("r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict): DB.update(d)
    for k, v in {"users":{},"settings":{"enabled":True},"next_order":1,"blocked":[],"rooms":{},"games":{},"code_map":{},"next_code":1}.items():
        DB.setdefault(k, v)
    DB["code_map"] = {}
    ak, mo = key(ADMIN_ID), 0
    for us, u in DB["users"].items():
        for fk, fv in [("id",int(us)),("name","بازیکن"),("username",""),("score",0),("wins",0),("losses",0),("draws",0),("games",0),("joined_at",now()),("restricted",False),("banned",False),("referrals",0),("referred_by",None)]:
            u.setdefault(fk, fv)
        if us == ak: u["order"] = u["code_num"] = 1; u["code"] = "1"
        else:
            u["order"] = int(u.get("order", u.get("code_num", DB["next_order"])) or DB["next_order"])
            if u["order"] == 1: u["order"] = max(2, int(DB["next_order"]))
            u["code_num"] = u["order"]; u["code"] = str(u["order"])
        u["id"] = int(u["id"]); mo = max(mo, u["order"]); DB["code_map"][u["code"].upper()] = us
    DB["next_order"] = DB["next_code"] = max(int(DB["next_order"]), mo + 1, 2 if ak in DB["users"] else 1)
    GAMES.clear()
    for gid, g in list(DB["games"].items()):
        if isinstance(g, dict):
            g.setdefault("game_type", "dooz")
            if g["game_type"] not in LABELS: g["game_type"] = "dooz"
            g.setdefault("player_ids", [int(v) for v in g.get("players", {}).values() if int(v) != -1])
            g.setdefault("players", {"X": g["player_ids"][0] if g["player_ids"] else 0, "O": -1})
            g.setdefault("board", [""]*9); g.setdefault("turn", g["player_ids"][0] if g["player_ids"] else 0)
            g.setdefault("ended", False); g.setdefault("stats_done", False); g.setdefault("result_text", "")
            if not isinstance(g.get("state"), dict):
                g["state"] = {"players": dict(g["players"]), "board": list(g["board"])[:9], "turn": int(g["turn"])}
            if not g["ended"]: GAMES[gid] = g
    save_db()

async def ensure_user(tg):
    async with DB_LOCK:
        uid, own = key(tg.id), int(tg.id) == ADMIN_ID
        if uid not in DB["users"]:
            o = 1 if own else max(2, int(DB["next_order"]))
            while not own and str(o) in DB["code_map"]: o += 1
            if not own: DB["next_order"] = DB["next_code"] = o + 1
            DB["users"][uid] = {"id":tg.id,"code_num":o,"name":tg.full_name or "بازیکن","username":tg.username or "","score":0,"wins":0,"losses":0,"draws":0,"games":0,"banned":False,"code":str(o),"order":o,"joined_at":now(),"restricted":False,"referrals":0,"referred_by":None}
            DB["code_map"][str(o)] = uid
        else:
            u = DB["users"][uid]; u["name"] = tg.full_name or "بازیکن"; u["username"] = tg.username or ""
            if own: u["order"] = u["code_num"] = 1; u["code"] = "1"; DB["code_map"]["1"] = uid
        save_db(); return DB["users"][uid]

is_blocked = lambda uid: int(uid) in [int(x) for x in DB["blocked"]] or bool((get_user(uid) or {}).get("restricted") or (get_user(uid) or {}).get("banned"))
active_game = lambda uid: any(not g.get("ended") and int(uid) in g.get("player_ids", []) for g in GAMES.values())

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

def kb_main(uid):
    rows = []
    if WEB_APP_URL: rows.append([InlineKeyboardButton("🚀 مینی‌اپ", web_app=WebAppInfo(url=WEB_APP_URL))])
    rows += [
        [InlineKeyboardButton("🟥 دوز", callback_data="menu:dooz"), InlineKeyboardButton("🃏 بلک‌جک ۲۱", callback_data="menu:bj")],
        [InlineKeyboardButton("👤 پروفایل", callback_data="profile"), InlineKeyboardButton("🏆 رتبه‌بندی", callback_data="top")],
    ]
    if is_admin(uid): rows.append([InlineKeyboardButton("⚙️ مدیریت", callback_data="admin")])
    return InlineKeyboardMarkup(rows)

kb_back = lambda t="home": InlineKeyboardMarkup([[InlineKeyboardButton("🔙 بازگشت", callback_data=t)]])

def create_game(p1, p2, mode, gt):
    gid = secrets.token_hex(4).upper()
    pids = [int(p1)] if p2 == -1 else [int(p1), int(p2)]
    if gt == "dooz": st = {"players":{"X":int(p1),"O":int(p2)},"board":[""]*9,"turn":int(p1)}
    else:
        d = new_deck()
        st = {"deck":d,"hands":{str(p1):[d.pop(),d.pop()],str(p2):[d.pop(),d.pop()]},"stood":[],"turn":int(p1)}
    g = {"id":gid,"game_type":gt,"mode":mode,"player_ids":pids,"players":{"X":int(p1),"O":int(p2)},"state":st,"board":st.get("board",[""]*9),"turn":int(p1),"ended":False,"stats_done":False,"result_text":""}
    GAMES[gid] = g; GAME_MSGS[gid] = {}
    if mode == "online": DB["games"][gid] = g; save_db()
    return g

def finish_stats(g, win_uid):
    if g.get("stats_done"): return
    g["stats_done"] = True
    pids = g["player_ids"]; u1 = get_user(pids[0])
    if not u1: return
    u1["games"] += 1
    if len(pids) == 1:
        if win_uid == pids[0]: u1["wins"]+=1; u1["score"]+=10; g["result_text"]="🏆 بردی!"
        elif win_uid is None: u1["draws"]+=1; u1["score"]+=2; g["result_text"]="🤝 مساوی."
        else: u1["losses"]+=1; u1["score"]=max(0,u1["score"]-3); g["result_text"]="🤖 دیلر برد."
        save_db(); return
    u2 = get_user(pids[1])
    if not u2: return
    u2["games"] += 1
    if win_uid == pids[0]: u1["wins"]+=1; u1["score"]+=10; u2["losses"]+=1; u2["score"]=max(0,u2["score"]-3); g["result_text"]=f"🏆 {u1['name']} برد!"
    elif win_uid == pids[1]: u2["wins"]+=1; u2["score"]+=10; u1["losses"]+=1; u1["score"]=max(0,u1["score"]-3); g["result_text"]=f"🏆 {u2['name']} برد!"
    else: u1["draws"]+=1; u2["draws"]+=1; u1["score"]+=2; u2["score"]+=2; g["result_text"]="🤝 مساوی."
    save_db()

def render_game(g, uid):
    gt, lbl, pids = g["game_type"], LABELS[g["game_type"]], g["player_ids"]
    names = [get_user(p)["name"] if get_user(p) else ("هوش مصنوعی" if p==-1 else "بازیکن") for p in pids]
    if g["ended"]: return f"{lbl}\n{' vs '.join(names)}\n\n{g['result_text']}", kb_back("home")
    st = g["state"]; tu = get_user(st["turn"]); tn = tu["name"] if tu else "بازیکن"
    if gt == "dooz":
        b = st["board"]
        rows = [[InlineKeyboardButton("🟥" if b[r*3+c]=="X" else ("🟩" if b[r*3+c]=="O" else "⬛"), callback_data=f"move:{g['id']}:{r*3+c}") for c in range(3)] for r in range(3)]
        rows.append([InlineKeyboardButton("❌ خروج", callback_data=f"quit:{g['id']}")])
        return f"{lbl} ({g['id']})\nنوبت: {tn}", InlineKeyboardMarkup(rows)
    mc = st["hands"].get(str(uid), [])
    opp_txt = f"{st['hands']['-1'][0]} 🂠" if len(pids)==1 else "حریف در حال بازی"
    return f"{lbl} ({g['id']})\n{opp_txt}\nشما: {' '.join(mc)} ({bj_total(mc)})\nنوبت: {tn}", InlineKeyboardMarkup([[InlineKeyboardButton("➕ کارت", callback_data=f"move:{g['id']}:hit"), InlineKeyboardButton("✋ توقف", callback_data=f"move:{g['id']}:stand")],[InlineKeyboardButton("❌ خروج", callback_data=f"quit:{g['id']}")]])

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
        g = GAMES.get(gid)
        if not g or g.get("ended") or uid not in g["player_ids"]: return False, "بازی فعال نیست."
        st, pids = g["state"], g["player_ids"]
        if uid != st["turn"]: return False, "نوبت شما نیست."
        opp = pids[1] if len(pids)>1 and pids[0]==uid else (pids[0] if len(pids)>1 else -1)
        if g["game_type"] == "dooz":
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
            else: st["turn"] = opp
            g["board"], g["turn"] = st["board"], st["turn"]
        else:
            if act == "hit":
                if not st["deck"]: st["deck"] = new_deck()
                st["hands"][str(uid)].append(st["deck"].pop())
                if bj_total(st["hands"][str(uid)]) > 21: g["ended"] = True; finish_stats(g, opp)
            else:
                if opp == -1:
                    dh = st["hands"]["-1"]
                    while bj_total(dh) < 17: dh.append(st["deck"].pop() if st["deck"] else new_deck().pop())
                    ps, ds = bj_total(st["hands"][str(uid)]), bj_total(dh)
                    g["ended"] = True; finish_stats(g, uid if (ds>21 or ps>ds) else (None if ps==ds else -1))
                else:
                    if uid not in st["stood"]: st["stood"].append(uid)
                    if len(st["stood"]) >= 2:
                        s0, s1 = bj_total(st["hands"][str(pids[0])]), bj_total(st["hands"][str(pids[1])])
                        g["ended"] = True; finish_stats(g, None if (s0>21 and s1>21) or s0==s1 else (pids[0] if s1>21 or (s0<=21 and s0>s1) else pids[1]))
                    else: st["turn"] = opp
        if g["mode"] == "online": DB["games"][gid] = g; save_db()
    return True, "ok"

async def join_room(uid, code, upd, ctx):
    async with DB_LOCK:
        r = DB["rooms"].get(code)
        if not r: await upd.message.reply_text("❌ کد نامعتبر است."); return
        host, gt = int(r["host"]), r.get("game_type","dooz")
        if host == uid or active_game(uid) or active_game(host): await upd.message.reply_text("❌ امکان ورود نیست."); return
        del DB["rooms"][code]; g = create_game(host, uid, "online", gt); save_db()
    await upd.message.reply_text(f"✅ وارد {LABELS[gt]} شدی."); await send_game(ctx, g)

async def start(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    tg = upd.effective_user
    if not tg or not upd.message or is_blocked(tg.id): return
    if not enabled() and not is_admin(tg.id): await upd.message.reply_text("⏸ ربات خاموش است."); return
    u = await ensure_user(tg)
    if ctx.args and ctx.args[0].startswith("room_"): await join_room(tg.id, ctx.args[0][5:], upd, ctx); return
    await upd.message.reply_text(f"سلام {u['name']} 👋\nکد: #{u['code']}", reply_markup=kb_main(tg.id))

async def callback(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = upd.callback_query; uid, d = q.from_user.id, q.data or ""; await q.answer()
    if is_blocked(uid): return
    if not get_user(uid): await ensure_user(q.from_user)
    if d == "home": u = get_user(uid); await q.edit_message_text(f"سلام {u['name']} 👋\nکد: #{u['code']}", reply_markup=kb_main(uid)); return
    if d == "profile": u = get_user(uid); await q.edit_message_text(f"👤 {u['name']}\nکد: #{u['code']}\nامتیاز: {u['score']}\nبرد: {u['wins']} | باخت: {u['losses']} | مساوی: {u['draws']}", reply_markup=kb_back()); return
    if d == "top":
        users = sorted(DB["users"].values(), key=lambda x: (x.get("score",0), x.get("wins",0)), reverse=True)[:10]
        await q.edit_message_text("🏆 برترها\n" + "\n".join(f"{i}. {u['name']} (#{u['code']}) — {u['score']}" for i,u in enumerate(users,1)), reply_markup=kb_back()); return
    if d.startswith("menu:"):
        gt = d.split(":",1)[1]
        await q.edit_message_text(f"{LABELS[gt]}:", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🤖 تک‌نفره", callback_data=f"solo:{gt}"), InlineKeyboardButton("🌐 آنلاین", callback_data=f"online:{gt}")],[InlineKeyboardButton("🔙 بازگشت", callback_data="home")]])); return
    if d.startswith("solo:"):
        gt = d.split(":",1)[1]
        if active_game(uid): await q.answer("بازی فعال داری.", show_alert=True); return
        g = create_game(uid, -1, "ai", gt); GAME_MSGS[g["id"]][uid] = q.message.message_id
        txt, kb = render_game(g, uid); await q.edit_message_text(txt, reply_markup=kb); return
    if d.startswith("online:"):
        gt = d.split(":",1)[1]; ctx.user_data["gt"] = gt
        await q.edit_message_text(f"🌐 {LABELS[gt]}", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("➕ ساخت اتاق", callback_data=f"mkroom:{gt}"), InlineKeyboardButton("🔑 ورود با کد", callback_data="wait:room")],[InlineKeyboardButton("👤 دعوت با کد بازیکن", callback_data="wait:code")],[InlineKeyboardButton("🔙 بازگشت", callback_data=f"menu:{gt}")]])); return
    if d.startswith("mkroom:"):
        gt = d.split(":",1)[1]
        async with DB_LOCK:
            code = str(random.randint(100000,999999))
            DB["rooms"][code] = {"host":uid,"created_at":now(),"game_type":gt}; save_db()
        b = await ctx.bot.get_me()
        await q.edit_message_text(f"کد اتاق: {code}\nhttps://t.me/{b.username}?start=room_{code}", reply_markup=kb_back(f"online:{gt}")); return
    if d.startswith("wait:"):
        ctx.user_data["wait"] = d.split(":",1)[1]; await q.edit_message_text("کد را بفرست."); return
    if d.startswith("inv_dec:"):
        code = d.split(":",1)[1]
        async with DB_LOCK: r = DB["rooms"].pop(code, None); save_db()
        await q.edit_message_text("❌ رد شد.")
        if r:
            try: await ctx.bot.send_message(int(r["host"]), "❌ حریف رد کرد.")
            except Exception: pass
        return
    if d.startswith("inv_acc:"):
        code = d.split(":",1)[1]
        async with DB_LOCK:
            r = DB["rooms"].get(code)
            if not r: await q.edit_message_text("❌ منقضی شد."); return
            host, gt = int(r["host"]), r.get("game_type","dooz")
            del DB["rooms"][code]; g = create_game(host, uid, "online", gt); save_db()
        await q.edit_message_text("✅ شروع شد."); await send_game(ctx, g); return
    if d.startswith("move:"):
        _, gid, act = d.split(":",2); ok, err = await apply_move(gid, uid, act)
        if not ok: await q.answer(err, show_alert=True); return
        g = GAMES.get(gid) or DB["games"].get(gid)
        if g: GAME_MSGS.setdefault(gid,{})[uid] = q.message.message_id; await send_game(ctx, g)
        return
    if d.startswith("quit:"):
        gid = d.split(":",1)[1]; g = GAMES.get(gid)
        if g and uid in g["player_ids"]:
            opp = next((p for p in g["player_ids"] if p != uid), None)
            async with DB_LOCK:
                g["ended"] = True; g["result_text"] = "خروج بازیکن."
                if opp and g["mode"]=="online": finish_stats(g, opp)
                DB["games"][gid] = g; save_db()
            await send_game(ctx, g)
        await q.edit_message_text("خارج شدی.", reply_markup=kb_main(uid)); return
    if d == "admin" and is_admin(uid):
        await q.edit_message_text("⚙️ مدیریت", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔄 روشن/خاموش", callback_data="tog"), InlineKeyboardButton("🔙 بازگشت", callback_data="home")]])); return
    if d == "tog" and is_admin(uid):
        async with DB_LOCK: DB["settings"]["enabled"] = not enabled(); save_db()
        await q.edit_message_text(f"وضعیت: {'روشن' if enabled() else 'خاموش'}", reply_markup=kb_back("admin")); return

async def text_msg(upd: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid, txt = upd.effective_user.id, (upd.message.text or "").strip()
    if is_blocked(uid): return
    w = ctx.user_data.pop("wait", None); gt = ctx.user_data.get("gt", "dooz")
    if w == "room": await join_room(uid, txt, upd, ctx); return
    if w == "code":
        tid = DB["code_map"].get(txt.upper())
        if not tid or int(tid)==uid or active_game(uid) or active_game(int(tid)): await upd.message.reply_text("❌ امکان دعوت نیست."); return
        tid = int(tid)
        async with DB_LOCK:
            code = str(random.randint(100000,999999))
            DB["rooms"][code] = {"host":uid,"created_at":now(),"target":tid,"game_type":gt}; save_db()
        s = get_user(uid)
        try:
            await ctx.bot.send_message(tid, f"🎮 دعوت {LABELS[gt]} از {s['name']} (#{s['code']})", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✅ قبول", callback_data=f"inv_acc:{code}"), InlineKeyboardButton("❌ رد", callback_data=f"inv_dec:{code}")]]))
            await upd.message.reply_text(f"دعوت ارسال شد. کد: {code}")
        except Exception: await upd.message.reply_text("بازیکن باید ربات را استارت کند.")
        return
    if not get_user(uid): await ensure_user(upd.effective_user)
    await upd.message.reply_text("/start را بزن.", reply_markup=kb_main(uid))

def verify_init_data(init_data):
    if not init_data or not BOT_TOKEN: return None
    p = dict(parse_qsl(init_data, keep_blank_values=True)); rh = p.pop("hash", None)
    if not rh: return None
    cs = "\n".join(f"{k}={v}" for k, v in sorted(p.items()))
    sk = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(hmac.new(sk, cs.encode(), hashlib.sha256).hexdigest(), rh): return None
    try: return json.loads(p.get("user") or "")
    except Exception: return None

async def post_init(application):
    wa = web.Application()
    wa.router.add_get("/", lambda r: web.FileResponse(Path(__file__).with_name("index.html")) if Path(__file__).with_name("index.html").exists() else web.json_response({"status":"online"}))
    wa.router.add_get("/health", lambda r: web.json_response({"status":"ok","users":len(DB["users"])}))
    runner = web.AppRunner(wa); await runner.setup()
    await web.TCPSite(runner, WEB_HOST, WEB_PORT).start()
    application.bot_data["web_runner"] = runner

def main():
    if not BOT_TOKEN or ":" not in BOT_TOKEN: raise RuntimeError("BOT_TOKEN را تنظیم کنید.")
    load_db()
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).post_shutdown(lambda a: a.bot_data["web_runner"].cleanup() if a.bot_data.get("web_runner") else asyncio.sleep(0)).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_msg))
    app.run_polling(drop_pending_updates=False, allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__": main()