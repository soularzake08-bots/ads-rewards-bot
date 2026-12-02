import os, hmac, hashlib, json, time, secrets, asyncio
from urllib.parse import parse_qsl
import asyncpg
from aiohttp import web
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart, Command
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

E = os.environ
TOKEN = E["BOT_TOKEN"]; ADMIN = int(E["ADMIN_ID"]); PUBLIC = E["PUBLIC_URL"].rstrip("/")
PPA = int(E.get("POINTS_PER_AD", 10)); PPU = int(E.get("POINTS_PER_USD", 20000))
MINW = float(E.get("MIN_WITHDRAW_USD", 2)); CAP = int(E.get("DAILY_AD_CAP", 40))
CD = int(E.get("AD_COOLDOWN_SEC", 45)); REF = int(E.get("REF_PERCENT", 10))
SECRET = E.get("WEBHOOK_SECRET", "x")
bot = Bot(TOKEN); dp = Dispatcher(); pool = None
tokens = {}  # uid -> (token, started_at)

SCHEMA = """
create table if not exists users(id bigint primary key, points bigint default 0, ref_by bigint,
 ads_today int default 0, day date default current_date, last_ad double precision default 0, total_ads int default 0);
create table if not exists withdrawals(id serial primary key, uid bigint, usd numeric, points bigint,
 address text, network text, status text default 'pending', ts timestamptz default now());
"""

def check_init(init: str):
    d = dict(parse_qsl(init, keep_blank_values=True)); h = d.pop("hash", "")
    s = "\n".join(f"{k}={v}" for k, v in sorted(d.items()))
    key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(hmac.new(key, s.encode(), hashlib.sha256).hexdigest(), h): return None
    if time.time() - int(d.get("auth_date", 0)) > 86400: return None
    return json.loads(d["user"])["id"]

async def user(uid):
    await pool.execute("insert into users(id) values($1) on conflict do nothing", uid)
    await pool.execute("update users set ads_today=0, day=current_date where id=$1 and day<current_date", uid)
    return await pool.fetchrow("select * from users where id=$1", uid)

def view(u): return {"points": u["points"], "usd": round(u["points"] / PPU, 3)}

async def api_me(r):
    uid = check_init(r.headers.get("X-Init", ""))
    if not uid: return web.json_response({"error": "auth"}, status=401)
    return web.json_response(view(await user(uid)))

async def api_start(r):
    uid = check_init(r.headers.get("X-Init", ""))
    if not uid: return web.json_response({"error": "auth"}, status=401)
    u = await user(uid)
    if u["ads_today"] >= CAP: return web.json_response({"error": "وصلت الحد اليومي / Daily limit reached"})
    if time.time() - u["last_ad"] < CD: return web.json_response({"error": "تمهل شوية / Wait a bit"})
    t = secrets.token_hex(8); tokens[uid] = (t, time.time())
    return web.json_response({"token": t})

async def api_reward(r):
    uid = check_init(r.headers.get("X-Init", ""))
    if not uid: return web.json_response({"error": "auth"}, status=401)
    body = await r.json(); tk = tokens.pop(uid, None)
    # token must match and at least 8 s must pass (a real ad takes longer)
    if not tk or tk[0] != body.get("t") or time.time() - tk[1] < 8:
        return web.json_response({"error": "invalid"})
    u = await user(uid)
    if u["ads_today"] >= CAP: return web.json_response({"error": "limit"})
    await pool.execute("update users set points=points+$2, ads_today=ads_today+1, total_ads=total_ads+1, last_ad=$3 where id=$1", uid, PPA, time.time())
    if u["ref_by"]:
        await pool.execute("update users set points=points+$2 where id=$1", u["ref_by"], PPA * REF // 100)
    d = view(await user(uid)); d["added"] = PPA
    return web.json_response(d)

async def index(r):
    html = open("index.html", encoding="utf-8").read()
    html = html.replace("__AD_SCRIPT_TAG__", E.get("AD_SCRIPT_TAG", "")).replace("__AD_SHOW_JS__", E.get("AD_SHOW_JS", "Promise.reject()"))
    return web.Response(text=html, content_type="text/html")

def kb():
    return types.InlineKeyboardMarkup(inline_keyboard=[[types.InlineKeyboardButton(
        text="▶️ شاهد الإعلانات واربح", web_app=types.WebAppInfo(url=PUBLIC + "/app"))]])

@dp.message(CommandStart())
async def start(m: types.Message):
    uid = m.from_user.id; ex = await pool.fetchval("select 1 from users where id=$1", uid)
    await user(uid)
    arg = (m.text.split(maxsplit=1) + [""])[1]
    if not ex and arg.isdigit() and int(arg) != uid:
        await pool.execute("update users set ref_by=$2 where id=$1", uid, int(arg))
    me = await bot.get_me()
    await m.answer("مرحبا! شاهد إعلانات واجمع نقاط، وبدلها بـ USDT.\n"
                   f"رابط الدعوة ديالك (10% من أرباح اللي تدعو):\nhttps://t.me/{me.username}?start={uid}\n"
                   "/balance الرصيد | /withdraw السحب", reply_markup=kb())

@dp.message(Command("balance"))
async def bal(m: types.Message):
    u = await user(m.from_user.id); v = view(u)
    await m.answer(f"النقاط: {v['points']} ≈ {v['usd']} USDT\nأقل سحب: {MINW} USDT", reply_markup=kb())

@dp.message(Command("withdraw"))
async def wd(m: types.Message):
    p = m.text.split()
    if len(p) != 3 or p[1].upper() not in ("TRC20", "BEP20"):
        return await m.answer("الاستعمال: /withdraw TRC20 عنوان_المحفظة\nأو: /withdraw BEP20 عنوان_المحفظة\n(عنوان USDT من Binance، دابا تأكد من الشبكة)")
    u = await user(m.from_user.id); usd = u["points"] / PPU
    if usd < MINW: return await m.answer(f"الرصيد ناقص. أقل سحب {MINW} USDT، عندك {usd:.3f}")
    if await pool.fetchval("select 1 from withdrawals where uid=$1 and status='pending'", u["id"]):
        return await m.answer("عندك طلب سحب قيد المعالجة.")
    pts = u["points"]
    await pool.execute("update users set points=0 where id=$1", u["id"])
    wid = await pool.fetchval("insert into withdrawals(uid,usd,points,address,network) values($1,$2,$3,$4,$5) returning id", u["id"], round(usd, 3), pts, p[2], p[1].upper())
    await m.answer("تسجل طلب السحب. غادي يتخلص يدويا قريبا.")
    await bot.send_message(ADMIN, f"طلب سحب #{wid}\nUser {u['id']}\n{usd:.3f} USDT\n{p[1].upper()}\n{p[2]}",
        reply_markup=types.InlineKeyboardMarkup(inline_keyboard=[[
            types.InlineKeyboardButton(text="✅ تخلص", callback_data=f"paid:{wid}"),
            types.InlineKeyboardButton(text="❌ رفض (رجع النقاط)", callback_data=f"rej:{wid}")]]))

@dp.callback_query(F.data.regexp(r"^(paid|rej):\d+$"))
async def adm(c: types.CallbackQuery):
    if c.from_user.id != ADMIN: return await c.answer()
    act, wid = c.data.split(":"); w = await pool.fetchrow("select * from withdrawals where id=$1 and status='pending'", int(wid))
    if not w: return await c.answer("done already")
    if act == "paid":
        await pool.execute("update withdrawals set status='paid' where id=$1", w["id"])
        await bot.send_message(w["uid"], f"تخلصتي {w['usd']} USDT ✅")
    else:
        await pool.execute("update withdrawals set status='rejected' where id=$1", w["id"])
        await pool.execute("update users set points=points+$2 where id=$1", w["uid"], w["points"])
        await bot.send_message(w["uid"], "تم رفض السحب، رجعت النقاط.")
    await c.message.edit_text(c.message.text + f"\n=> {act}")

@dp.message(Command("stats"))
async def stats(m: types.Message):
    if m.from_user.id != ADMIN: return
    r = await pool.fetchrow("select count(*) n, coalesce(sum(total_ads),0) a, coalesce(sum(points),0) p from users")
    await m.answer(f"users {r['n']} | ads watched {r['a']} | unpaid points {r['p']} (~{r['p']/PPU:.2f} USDT)")

async def on_start(app):
    global pool
    pool = await asyncpg.create_pool(E["DATABASE_URL"]); await pool.execute(SCHEMA)
    await bot.set_webhook(PUBLIC + "/wh", secret_token=SECRET, drop_pending_updates=True)

app = web.Application()
app.add_routes([web.get("/", lambda r: web.Response(text="ok")), web.get("/app", index),
                web.get("/api/me", api_me), web.post("/api/start", api_start), web.post("/api/reward", api_reward)])
SimpleRequestHandler(dp, bot, secret_token=SECRET).register(app, path="/wh")
setup_application(app, dp, bot=bot); app.on_startup.append(on_start)
if __name__ == "__main__":
    web.run_app(app, port=int(E.get("PORT", 8080)))
