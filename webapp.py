"""Telegram Mini App (WebApp) UI + strictly authenticated HMAC-SHA256 API routes."""
import asyncio
import base64
import hashlib
import hmac
import json
import time
import urllib.parse
import re
from io import BytesIO

from aiohttp import web
from bson import ObjectId

from config import BOT_TOKEN, BOT_TITLE, BOT_USERNAME, SUPPORT_LINK, WEBAPP_SLUG, WEBAPP_URL
from db import (
    get_balance,
    get_settings,
    orders,
    txns,
    users,
    tg_stock,
    charge,
    refund,
    utcnow,
)
import lzt
import notify
import payments
import tg_session
from db import get_tg_api
from utils import fmt_curr, fmt_ist, normalize_support, strip_html

MAX_INIT_DATA_AGE_SEC = 86400  # 24 hours


def verify_telegram_init_data(init_data: str, bot_token: str = BOT_TOKEN):
    """Validate Telegram WebApp initData using official HMAC-SHA256 algorithm.
    Returns parsed user dict on success, or None if invalid/expired.
    """
    if not init_data or not bot_token:
        return None
    try:
        parsed = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))
        got_hash = parsed.pop("hash", "").strip().lower()
        if not got_hash:
            return None
        auth_date = int(parsed.get("auth_date") or 0)
        if not auth_date or abs(int(time.time()) - auth_date) > MAX_INIT_DATA_AGE_SEC:
            return None
        check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
        secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
        calc_hash = hmac.new(secret_key, check_string.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc_hash, got_hash):
            return None
        user_raw = parsed.get("user")
        if not user_raw:
            return None
        user = json.loads(user_raw)
        if not isinstance(user, dict) or not user.get("id"):
            return None
        return user
    except Exception:
        return None


async def _auth_user(request):
    init_data = request.headers.get("X-Telegram-Init-Data", "").strip()
    user = verify_telegram_init_data(init_data)
    if not user:
        return None
    uid = int(user["id"])
    doc = await users.find_one({"_id": uid})
    if doc is None:
        try:
            await users.insert_one({
                "_id": uid,
                "balance": 0.0,
                "username": user.get("username"),
                "name": f"{user.get('first_name', '')} {user.get('last_name', '')}".strip() or "User",
                "joined": utcnow(),
            })
        except Exception:
            pass
    return user


def _make_qr_b64(data: str) -> str:
    try:
        import qrcode

        qr = qrcode.QRCode(version=1, box_size=7, border=2)
        qr.add_data(data)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        buf = BytesIO()
        img.save(buf, format="PNG")
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return ""


def _safe_err_text(err):
    clean = strip_html(err) or "Temporarily unavailable. Please try again."
    low = clean.lower()
    if any(w in low for w in ("not enough money", "add credit", "deposit?amount", "insufficient", "low balance", "недостаточно")):
        return "This account is temporarily unavailable right now. Please try again in a few minutes."
    return clean


def get_webapp_slug() -> str:
    """Return a strictly sanitized lowercase URL slug matching the bot's username."""
    raw = (notify.get_bot_username() or BOT_USERNAME or BOT_TITLE or "store").lower().lstrip("@")
    return re.sub(r"[^a-z0-9_]", "", raw) or WEBAPP_SLUG


def get_webapp_url() -> str:
    """Return the branded HTTPS Mini App URL (https://<domain>/<bot_username>)."""
    if not WEBAPP_URL or not WEBAPP_URL.startswith("https://"):
        return ""
    return f"{WEBAPP_URL}/{get_webapp_slug()}"


async def handle_webapp_page(_request):
    title = strip_html(BOT_TITLE)[:40]
    handle = strip_html(notify.get_bot_username() or BOT_USERNAME or BOT_TITLE).lstrip("@")[:40]
    html_page = (
        WEBAPP_HTML
        .replace("__BOT_TITLE__", title)
        .replace("__BOT_HANDLE__", f"@{handle}")
    )
    return web.Response(text=html_page, content_type="text/html", charset="utf-8")


async def handle_slug_page(request):
    slug = (request.match_info.get("slug") or "").strip().lower()
    allowed = {WEBAPP_SLUG, get_webapp_slug(), "webapp"}
    if not slug or slug not in allowed:
        return web.Response(status=404, text="Not Found")
    return await handle_webapp_page(request)


async def handle_me(request):
    user = await _auth_user(request)
    if not user:
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    uid = int(user["id"])
    bal = await get_balance(uid)
    ord_cnt = len(await orders.find({"user_id": uid}).limit(500).to_list(500))
    s = await get_settings()
    return web.json_response({
        "ok": True,
        "user": {
            "id": uid,
            "name": f"{user.get('first_name', '')} {user.get('last_name', '')}".strip() or "User",
            "username": user.get("username") or "",
            "balance": round(float(bal), 2),
            "orders_count": ord_cnt,
        },
        "support_url": normalize_support(SUPPORT_LINK),
        "upi_id": s.get("AUTO_UPI_ID") or s.get("MANUAL_UPI_ID") or "",
        "panel_ok": bool(lzt.PANEL_STATUS.get("ok")),
    })


async def handle_countries(request):
    user = await _auth_user(request)
    if not user:
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    q = (request.query.get("q") or "").strip().lower()
    rows, _err = await lzt.list_countries(force=False)
    if q:
        rows = [r for r in rows if q in r["country_name"].lower() or q in r["country_code"].lower()]
    return web.json_response({
        "ok": True,
        "countries": [
            {
                "code": r["country_code"],
                "name": r["country_name"],
                "flag": lzt.flag_for(r["country_code"]),
                "price": r["my_price"],
            }
            for r in rows[:60]
        ],
    })


async def handle_items(request):
    user = await _auth_user(request)
    if not user:
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    cc = (request.query.get("country") or "IN").upper().strip()[:4]
    cat = (request.query.get("cat") or "all").lower().strip()
    if cat not in ("all", "nonspam", "premium", "old", "star"):
        cat = "all"
    items, total, _has_next, err = await lzt.country_listings(cc, page=1, cat=cat)
    if items is None:
        return web.json_response({"ok": False, "error": _safe_err_text(err)}, status=502)
    return web.json_response({
        "ok": True,
        "country": cc,
        "country_name": lzt._catalog_name(cc),
        "flag": lzt.flag_for(cc),
        "total": total,
        "items": [
            {
                "item_id": it["item_id"],
                "price": it["my_price"],
                "has_2fa": bool(it["has_2fa"]),
                "spam": bool(it["spam_block"]),
                "premium": bool(it["premium"]),
                "star": bool(it["star"]),
                "origin": it.get("origin") or "Autoreg",
                "channels": int(it.get("channels") or 0),
                "groups": int(it.get("groups") or 0),
            }
            for it in items[:25]
        ],
    })


async def handle_buy(request):
    user = await _auth_user(request)
    if not user:
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    uid = int(user["id"])
    try:
        body = await request.json()
        item_id = int(body.get("item_id") or 0)
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid item"}, status=400)
    if item_id <= 0:
        return web.json_response({"ok": False, "error": "Invalid item"}, status=400)

    it = await lzt.get_item(item_id, use_cache=True)
    if not it:
        return web.json_response({"ok": False, "error": "Account already sold. Please pick another!"}, status=404)
    price = float(it["my_price"])
    if not await charge(uid, price):
        bal = await get_balance(uid)
        return web.json_response({
            "ok": False,
            "error": f"Insufficient balance. Need {fmt_curr(max(0, price - bal))} more.",
        }, status=402)

    ok, res, err = await lzt.buy_item(it["item_id"], it["lzt_price"], it.get("currency", ""))
    if not ok:
        await refund(uid, price)
        return web.json_response({"ok": False, "error": _safe_err_text(err)}, status=400)

    pw = res.get("password") or ""
    order_doc = {
        "user_id": uid,
        "type": "tg",
        "server": "lsz",
        "category": "Fresh Account",
        "country": it["country_name"],
        "lsz_item_id": res["item_id"],
        "title": f"Telegram · {it['country_name']}",
        "number": res["phone"],
        "password": pw,
        "session": res.get("raw") or "",
        "price": price,
        "date": utcnow(),
    }
    ins = await orders.insert_one(order_doc)
    oid = str(ins.inserted_id)
    try:
        await notify.log_number_purchased(uid, "Fresh Account", it["country_name"], res["phone"], price)
    except Exception:
        pass
    new_bal = await get_balance(uid)
    return web.json_response({
        "ok": True,
        "order": {
            "id": oid,
            "number": res["phone"],
            "password": pw,
            "country": it["country_name"],
            "flag": it["flag"],
            "price": price,
            "date": fmt_ist(utcnow(), short_fmt=True),
        },
        "balance": round(float(new_bal), 2),
    })


async def handle_orders(request):
    user = await _auth_user(request)
    if not user:
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    uid = int(user["id"])
    rows = await orders.find({"user_id": uid}).sort("date", -1).limit(30).to_list(30)
    out = []
    for o in rows:
        out.append({
            "id": str(o["_id"]),
            "title": o.get("title") or "Telegram Account",
            "number": o.get("number") or "",
            "password": o.get("password") or "",
            "code": o.get("code") or "",
            "price": float(o.get("price") or 0),
            "source": "lsz" if o.get("lsz_item_id") else ("local" if o.get("session") else "other"),
            "date": fmt_ist(o.get("date"), short_fmt=True) if o.get("date") else "",
        })
    return web.json_response({"ok": True, "orders": out})


async def handle_otp(request):
    user = await _auth_user(request)
    if not user:
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    uid = int(user["id"])
    oid_str = (request.query.get("order_id") or "").strip()
    try:
        oid = ObjectId(oid_str)
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid order"}, status=400)
    o = await orders.find_one({"_id": oid, "user_id": uid})
    if not o:
        return web.json_response({"ok": False, "error": "Order not found"}, status=404)

    if o.get("lsz_item_id"):
        status, code, pw_new, info = await lzt.get_login_code(o["lsz_item_id"])
        pw = pw_new or o.get("password") or ""
        if status == "ok":
            upd = {"code": code}
            if pw and not o.get("password"):
                upd["password"] = pw
            await orders.update_one({"_id": oid}, {"$set": upd})
            return web.json_response({"ok": True, "status": "ok", "code": code, "password": pw})
        return web.json_response({"ok": True, "status": status, "message": strip_html(info), "password": pw})

    if o.get("session"):
        aid, ahash = await get_tg_api()
        status, code, info = await tg_session.fetch_latest_otp(o["session"], aid, ahash, after_dt=o.get("date"))
        if status == "ok":
            await orders.update_one({"_id": oid}, {"$set": {"code": code}})
            return web.json_response({"ok": True, "status": "ok", "code": code, "password": o.get("password") or ""})
        return web.json_response({"ok": True, "status": status, "message": strip_html(info), "password": o.get("password") or ""})

    return web.json_response({"ok": False, "error": "No OTP source for this order"}, status=400)


async def handle_deposit_qr(request):
    user = await _auth_user(request)
    if not user:
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    try:
        body = await request.json()
        amt = round(float(body.get("amount") or 0), 2)
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid amount"}, status=400)
    if amt < payments.MIN_AUTO_UPI or amt > payments.MAX_AUTO_UPI:
        return web.json_response({
            "ok": False,
            "error": f"Enter amount between ₹{payments.MIN_AUTO_UPI} and ₹{payments.MAX_AUTO_UPI}",
        }, status=400)
    s = await get_settings()
    upi_id = s.get("AUTO_UPI_ID") or s.get("MANUAL_UPI_ID") or ""
    if not upi_id:
        return web.json_response({"ok": False, "error": "UPI not configured yet"}, status=503)
    upi_uri = f"upi://pay?pa={urllib.parse.quote(upi_id)}&pn={urllib.parse.quote(BOT_TITLE)}&am={amt:.2f}&cu=INR"
    qr_data = await asyncio.to_thread(_make_qr_b64, upi_uri)
    return web.json_response({
        "ok": True,
        "amount": amt,
        "upi_id": upi_id,
        "upi_uri": upi_uri,
        "qr": qr_data,
    })


async def handle_submit_utr(request):
    user = await _auth_user(request)
    if not user:
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    uid = int(user["id"])
    try:
        body = await request.json()
        amt = round(float(body.get("amount") or 0), 2)
        utr = payments.clean_id(body.get("utr"))
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid data"}, status=400)
    if not utr or len(utr) < 6 or amt < payments.MIN_AUTO_UPI:
        return web.json_response({"ok": False, "error": "Enter valid amount and UTR"}, status=400)
    if await payments.id_in_use([utr]):
        return web.json_response({"ok": False, "error": "This UTR was already used!"}, status=409)

    uname = user.get("username") or ""
    fname = f"{user.get('first_name', '')} {user.get('last_name', '')}".strip() or "User"
    st, res = await payments.utr_lookup(utr, amt)
    if st == "found":
        r, bal = await payments.auto_upi_credit(uid, uname, fname, amt, utr, res, source="webapp_auto_upi")
        if r == "ok":
            return web.json_response({"ok": True, "status": "approved", "balance": round(float(bal), 2)})
        return web.json_response({"ok": False, "error": "Payment already claimed"}, status=409)

    existing = await txns.find_one({"utr": utr, "status": "pending", "user_id": uid})
    if not existing:
        await txns.insert_one({
            "user_id": uid,
            "username": uname,
            "full_name": fname,
            "amount": amt,
            "method": "auto_upi_pending",
            "utr": utr,
            "status": "pending",
            "created_at": utcnow(),
        })
    return web.json_response({
        "ok": True,
        "status": "pending",
        "message": "Queued for auto-approval! Your wallet will credit automatically once the bank confirms.",
    })


def register_routes(app: web.Application) -> None:
    app.router.add_get("/webapp", handle_webapp_page)
    app.router.add_get("/api/webapp/me", handle_me)
    app.router.add_get("/api/webapp/countries", handle_countries)
    app.router.add_get("/api/webapp/items", handle_items)
    app.router.add_post("/api/webapp/buy", handle_buy)
    app.router.add_get("/api/webapp/orders", handle_orders)
    app.router.add_get("/api/webapp/otp", handle_otp)
    app.router.add_post("/api/webapp/deposit", handle_deposit_qr)
    app.router.add_post("/api/webapp/utr", handle_submit_utr)
    # Branded bot-name route (e.g. /tg_x_storezbot) — strictly allowlisted
    app.router.add_get("/{slug}", handle_slug_page)


WEBAPP_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no" />
<title>__BOT_TITLE__</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root{--bg:#0b1120;--card:#131c31;--line:#1f2c48;--txt:#f1f5f9;--muted:#94a3b8;--accent:#10b981;--accent2:#3b82f6;--danger:#ef4444;}
*{box-sizing:border-box;margin:0;padding:0;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;}
body{background:var(--bg);color:var(--txt);padding:14px 14px 86px;min-height:100vh;}
.hdr{display:flex;align-items:center;justify-content:space-between;background:linear-gradient(135deg,#131c31,#172544);border:1px solid var(--line);border-radius:16px;padding:14px 16px;margin-bottom:14px;}
.brand{font-weight:800;font-size:16px;letter-spacing:.3px;}
.bal{background:rgba(16,185,129,.15);border:1px solid rgba(16,185,129,.4);color:#6ee7b7;padding:6px 12px;border-radius:12px;font-weight:700;font-size:14px;}
.search{width:100%;background:var(--card);border:1px solid var(--line);color:var(--txt);padding:12px 14px;border-radius:12px;font-size:14px;margin-bottom:12px;outline:none;}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:10px;}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:12px;}
.row{display:flex;align-items:center;justify-content:space-between;gap:8px;}
.ctry{cursor:pointer;transition:.15s;}
.ctry:active{transform:scale(.98);border-color:var(--accent);}
.flag{font-size:22px;}
.cname{font-weight:700;font-size:14px;margin-top:4px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.price{color:#6ee7b7;font-weight:800;font-size:13px;margin-top:4px;}
.badge{display:inline-block;padding:2px 7px;border-radius:7px;font-size:11px;font-weight:700;margin-right:4px;background:#1e293b;color:#cbd5e1;}
.badge.ok{background:rgba(16,185,129,.18);color:#6ee7b7;}
.badge.prem{background:rgba(245,158,11,.2);color:#fcd34d;}
.btn{border:none;border-radius:12px;padding:11px 14px;font-weight:800;font-size:12.5px;letter-spacing:.6px;cursor:pointer;color:#fff;background:linear-gradient(135deg,#2563eb,#3b82f6);box-shadow:0 3px 10px rgba(37,99,235,.28);width:100%;transition:.15s;}
.btn.green{background:linear-gradient(135deg,#059669,#10b981);color:#ecfdf5;box-shadow:0 3px 10px rgba(16,185,129,.28);}
.btn.red{background:linear-gradient(135deg,#dc2626,#ef4444);box-shadow:0 3px 10px rgba(239,68,68,.26);}
.btn:disabled{opacity:.55;cursor:not-allowed;}
.chips{display:flex;gap:6px;overflow-x:auto;padding-bottom:8px;margin-bottom:8px;}
.chip{white-space:nowrap;padding:6px 12px;border-radius:10px;border:1px solid var(--line);background:var(--card);color:var(--muted);font-size:12px;font-weight:700;cursor:pointer;}
.chip.act{background:var(--accent2);color:#fff;border-color:var(--accent2);}
.nav{position:fixed;bottom:0;left:0;right:0;background:#0e1629;border-top:1px solid var(--line);display:grid;grid-template-columns:repeat(4,1fr);padding:8px 6px calc(8px + env(safe-area-inset-bottom));}
.nt{display:flex;flex-direction:column;align-items:center;gap:3px;color:var(--muted);font-size:11px;font-weight:700;background:none;border:none;cursor:pointer;padding:4px 0;}
.nt.act{color:#6ee7b7;}
.nt span{font-size:18px;}
.toast{position:fixed;top:12px;left:50%;transform:translateX(-50%);background:#0f172a;border:1px solid var(--accent);color:#fff;padding:10px 16px;border-radius:12px;font-size:13px;font-weight:600;z-index:99;display:none;max-width:92%;}
.codebox{background:#0b1222;border:1px dashed var(--accent);border-radius:10px;padding:10px;margin:8px 0;font-family:monospace;font-size:15px;color:#6ee7b7;word-break:break-all;}
.qrimg{display:block;width:220px;height:220px;margin:12px auto;border-radius:12px;background:#fff;padding:8px;}
.muted{color:var(--muted);font-size:12px;}
.item{margin-bottom:10px;}
</style>
</head>
<body>
<div id="toast" class="toast"></div>
<div class="hdr">
  <div>
    <div class="brand">✦ __BOT_TITLE__<div style="font-size:11px;font-weight:600;color:#6ee7b7;margin-top:2px;letter-spacing:.3px">__BOT_HANDLE__</div></div>
    <div class="muted" id="subStatus">Live Verified Store</div>
  </div>
  <div class="bal" id="balPill">₹0.00</div>
</div>

<div id="view"></div>

<nav class="nav">
  <button class="nt act" data-tab="buy"><span>🛒</span>Buy</button>
  <button class="nt" data-tab="orders"><span>📦</span>Orders</button>
  <button class="nt" data-tab="wallet"><span>💳</span>Wallet</button>
  <button class="nt" data-tab="profile"><span>👤</span>Profile</button>
</nav>

<script>
const tg = window.Telegram && window.Telegram.WebApp;
if (tg) { tg.ready(); tg.expand(); }
const initData = (tg && tg.initData) || "";
let state = { tab: "buy", user: null, upiId: "", supportUrl: "", country: null, cat: "all", qrAmt: 0 };

function toast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.style.display = "block";
  clearTimeout(window._tt);
  window._tt = setTimeout(() => { el.style.display = "none"; }, 2800);
}
function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  if (attrs) for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") el.className = v;
    else if (k === "onclick") el.addEventListener("click", v);
    else if (k === "oninput") el.addEventListener("input", v);
    else el.setAttribute(k, v);
  }
  for (const c of children) {
    if (c === null || c === undefined || c === false) continue;
    el.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
  }
  return el;
}
function copyText(txt, label) {
  if (navigator.clipboard) navigator.clipboard.writeText(txt).catch(()=>{});
  toast((label || "Copied") + ": " + txt);
}
async function api(path, opts) {
  const res = await fetch(path, Object.assign({}, opts, {
    headers: Object.assign({ "Content-Type": "application/json", "X-Telegram-Init-Data": initData }, (opts && opts.headers) || {})
  }));
  return res.json();
}
function setBal(v) {
  document.getElementById("balPill").textContent = "₹" + Number(v || 0).toFixed(2);
}

async function loadMe() {
  const d = await api("/api/webapp/me");
  if (!d.ok) {
    document.getElementById("view").replaceChildren(
      h("div", { class: "card" }, h("div", { class: "cname" }, "Open inside Telegram"), h("div", { class: "muted", style: "margin-top:6px" }, "Please launch this Mini App from the bot button inside Telegram."))
    );
    return false;
  }
  state.user = d.user;
  state.upiId = d.upi_id || "";
  state.supportUrl = d.support_url || "";
  setBal(d.user.balance);
  document.getElementById("subStatus").textContent = d.panel_ok ? "● Live Working Stock" : "● Store Online";
  return true;
}

async function renderBuy(q) {
  const view = document.getElementById("view");
  if (state.country) return renderCountryItems(state.country, state.cat);
  const search = h("input", { class: "search", placeholder: "🔎 Search country (e.g. India, US, IN)...", value: q || "" });
  const grid = h("div", { class: "grid" }, h("div", { class: "muted" }, "Loading countries..."));
  search.addEventListener("input", () => {
    clearTimeout(window._sq);
    window._sq = setTimeout(() => fetchCountries(search.value, grid), 220);
  });
  view.replaceChildren(search, grid);
  await fetchCountries(q || "", grid);
}
async function fetchCountries(q, grid) {
  const d = await api("/api/webapp/countries?q=" + encodeURIComponent(q || ""));
  if (!d.ok) { grid.replaceChildren(h("div", { class: "muted" }, d.error || "Failed")); return; }
  grid.replaceChildren(...d.countries.map(c =>
    h("div", { class: "card ctry", onclick: () => { state.country = c.code; state.cat = "all"; renderCountryItems(c.code, "all"); } },
      h("div", { class: "flag" }, c.flag),
      h("div", { class: "cname" }, c.name),
      h("div", { class: "price" }, c.price ? "From ₹" + Number(c.price).toFixed(0) : "Tap to view")
    )
  ));
}
async function renderCountryItems(cc, cat) {
  const view = document.getElementById("view");
  const back = h("button", { class: "btn", style: "margin-bottom:10px", onclick: () => { state.country = null; renderBuy(""); } }, "⬅️ All Countries");
  const cats = [["all","✅ Working"],["premium","👑 Premium"],["old","📅 Old"],["star","⭐ Star"]];
  const chips = h("div", { class: "chips" }, ...cats.map(([k, l]) =>
    h("button", { class: "chip" + (cat === k ? " act" : ""), onclick: () => { state.cat = k; renderCountryItems(cc, k); } }, l)
  ));
  const list = h("div", null, h("div", { class: "muted" }, "Loading verified accounts..."));
  view.replaceChildren(back, chips, list);
  const d = await api("/api/webapp/items?country=" + encodeURIComponent(cc) + "&cat=" + encodeURIComponent(cat));
  if (!d.ok) { list.replaceChildren(h("div", { class: "card" }, d.error || "Unavailable")); return; }
  if (!d.items.length) { list.replaceChildren(h("div", { class: "card" }, "No verified accounts in stock right now.")); return; }
  list.replaceChildren(...d.items.map(it =>
    h("div", { class: "card item" },
      h("div", { class: "row", style: "margin-bottom:6px" },
        h("div", null,
          h("span", { class: "badge ok" }, it.spam ? "Spam" : "Clean"),
          h("span", { class: "badge" }, it.has_2fa ? "2FA" : "Direct"),
          it.premium ? h("span", { class: "badge prem" }, "Premium") : null
        ),
        h("div", { class: "price" }, "₹" + Number(it.price).toFixed(0))
      ),
      h("div", { class: "muted", style: "margin-bottom:8px" }, `Origin: ${it.origin} · ${it.channels} Ch · ${it.groups} Grp`),
      h("button", { class: "btn green", onclick: async (ev) => {
        const b = ev.target; b.disabled = true; b.textContent = "Buying...";
        const r = await api("/api/webapp/buy", { method: "POST", body: JSON.stringify({ item_id: it.item_id }) });
        if (!r.ok) { b.disabled = false; b.textContent = "Buy ₹" + Number(it.price).toFixed(0); toast(r.error || "Failed"); return; }
        setBal(r.balance);
        toast("✅ Purchased! Check credentials below.");
        showOrderModal(r.order);
      } }, "Buy Now · ₹" + Number(it.price).toFixed(0))
    )
  ));
}
function showOrderModal(o) {
  const view = document.getElementById("view");
  const otpOut = h("div", { class: "codebox" }, "Tap 'Get Live OTP' after requesting code in Telegram");
  const otpBtn = h("button", { class: "btn green", onclick: async () => {
    otpBtn.disabled = true; otpBtn.textContent = "Checking OTP...";
    const r = await api("/api/webapp/otp?order_id=" + encodeURIComponent(o.id));
    otpBtn.disabled = false; otpBtn.textContent = "🔄 Get Live OTP";
    if (r.ok && r.status === "ok") {
      otpOut.textContent = "OTP CODE: " + r.code;
      copyText(r.code, "OTP Copied");
    } else {
      otpOut.textContent = r.message || r.error || "Waiting for OTP...";
    }
  } }, "📩 Get Live OTP");
  view.replaceChildren(
    h("div", { class: "card" },
      h("div", { class: "cname" }, "✅ Account Ready for Login"),
      h("div", { class: "muted", style: "margin-top:4px" }, (o.flag || "") + " " + (o.country || "")),
      h("div", { class: "codebox" }, "Phone: " + o.number),
      h("button", { class: "btn", style: "margin-bottom:8px", onclick: () => copyText(o.number, "Phone") }, "📋 Copy Phone"),
      o.password ? h("div", { class: "codebox" }, "2FA: " + o.password) : h("div", { class: "muted", style: "margin-bottom:8px" }, "No 2FA Password (Direct Login)"),
      o.password ? h("button", { class: "btn", style: "margin-bottom:8px", onclick: () => copyText(o.password, "2FA") }, "🔑 Copy 2FA") : null,
      otpOut, otpBtn,
      h("button", { class: "btn", style: "margin-top:10px", onclick: () => switchTab("orders") }, "📦 View All Orders")
    )
  );
}

async function renderOrders() {
  const view = document.getElementById("view");
  view.replaceChildren(h("div", { class: "muted" }, "Loading orders..."));
  const d = await api("/api/webapp/orders");
  if (!d.ok || !d.orders.length) {
    view.replaceChildren(h("div", { class: "card" }, "No orders yet. Buy your first verified account!"));
    return;
  }
  view.replaceChildren(...d.orders.map(o => {
    const otpBox = h("div", { class: "muted", style: "margin-top:6px" }, o.code ? ("Last OTP: " + o.code) : "");
    return h("div", { class: "card item" },
      h("div", { class: "row" }, h("div", { class: "cname" }, o.title), h("div", { class: "price" }, "₹" + Number(o.price).toFixed(0))),
      h("div", { class: "codebox" }, o.number + (o.password ? ("\n2FA: " + o.password) : "")),
      h("div", { class: "muted", style: "margin-bottom:8px" }, o.date),
      h("div", { class: "row" },
        h("button", { class: "btn", onclick: () => copyText(o.number, "Phone") }, "📋 Copy"),
        o.source !== "other" ? h("button", { class: "btn green", onclick: async () => {
          otpBox.textContent = "Checking OTP...";
          const r = await api("/api/webapp/otp?order_id=" + encodeURIComponent(o.id));
          if (r.ok && r.status === "ok") { otpBox.textContent = "✅ OTP: " + r.code; copyText(r.code, "OTP"); }
          else otpBox.textContent = r.message || r.error || "Waiting...";
        } }, "📩 Get OTP") : null
      ),
      otpBox
    );
  }));
}

async function renderWallet() {
  const view = document.getElementById("view");
  const amtIn = h("input", { class: "search", type: "number", placeholder: "Enter amount in ₹ (e.g. 100)" });
  const box = h("div");
  const genBtn = h("button", { class: "btn green", onclick: async () => {
    const amt = Number(amtIn.value || 0);
    if (!amt || amt < 5) { toast("Enter minimum ₹5"); return; }
    genBtn.disabled = true; genBtn.textContent = "Generating QR...";
    const r = await api("/api/webapp/deposit", { method: "POST", body: JSON.stringify({ amount: amt }) });
    genBtn.disabled = false; genBtn.textContent = "Generate UPI QR";
    if (!r.ok) { toast(r.error || "Error"); return; }
    const utrIn = h("input", { class: "search", placeholder: "Enter 12-digit UTR / FamPay Txn ID", style: "margin-top:10px" });
    const subBtn = h("button", { class: "btn green", onclick: async () => {
      const utr = (utrIn.value || "").trim();
      if (utr.length < 6) { toast("Enter valid UTR"); return; }
      subBtn.disabled = true; subBtn.textContent = "Verifying...";
      const v = await api("/api/webapp/utr", { method: "POST", body: JSON.stringify({ amount: amt, utr }) });
      subBtn.disabled = false; subBtn.textContent = "Verify & Auto-Approve";
      if (!v.ok) { toast(v.error || "Failed"); return; }
      if (v.status === "approved") { setBal(v.balance); toast("✅ Payment Auto-Approved!"); box.replaceChildren(h("div", { class: "card" }, "✅ Added ₹" + amt + "!")); }
      else { toast(v.message || "Queued!"); }
    } }, "Verify & Auto-Approve");
    box.replaceChildren(
      h("div", { class: "card", style: "margin-top:12px;text-align:center" },
        h("div", { class: "cname" }, "Pay exactly ₹" + Number(r.amount).toFixed(2)),
        r.qr ? h("img", { class: "qrimg", src: r.qr }) : null,
        h("div", { class: "codebox" }, r.upi_id),
        h("button", { class: "btn", onclick: () => copyText(r.upi_id, "UPI ID") }, "📋 Copy UPI ID"),
        utrIn, subBtn
      )
    );
  } }, "Generate UPI QR");
  view.replaceChildren(h("div", { class: "card" }, h("div", { class: "cname", style: "margin-bottom:8px" }, "💳 Instant UPI Deposit"), amtIn, genBtn), box);
}

async function renderProfile() {
  const view = document.getElementById("view");
  const u = state.user || {};
  view.replaceChildren(
    h("div", { class: "card" },
      h("div", { class: "cname" }, u.name || "User"),
      h("div", { class: "muted", style: "margin-top:6px" }, "ID: " + (u.id || "")),
      h("div", { class: "muted", style: "margin-top:4px" }, "Username: @" + (u.username || "N/A")),
      h("div", { class: "price", style: "margin-top:10px;font-size:16px" }, "Balance: ₹" + Number(u.balance || 0).toFixed(2)),
      h("div", { class: "muted", style: "margin-top:4px" }, "Total Orders: " + (u.orders_count || 0)),
      state.supportUrl ? h("a", { href: state.supportUrl, class: "btn", style: "display:block;text-align:center;text-decoration:none;margin-top:12px" }, "👨‍💻 Contact Support") : null
    )
  );
}

function switchTab(t) {
  state.tab = t;
  state.country = null;
  document.querySelectorAll(".nt").forEach(b => b.classList.toggle("act", b.dataset.tab === t));
  if (t === "buy") renderBuy("");
  else if (t === "orders") renderOrders();
  else if (t === "wallet") renderWallet();
  else renderProfile();
}
document.querySelectorAll(".nt").forEach(b => b.addEventListener("click", () => switchTab(b.dataset.tab)));
(async () => { if (await loadMe()) renderBuy(""); })();
</script>
</body>
</html>
"""
