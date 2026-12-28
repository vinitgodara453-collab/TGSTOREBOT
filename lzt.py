"""Marketplace API client for Server 2 Telegram accounts."""
import asyncio
import re
import ssl
import time
import aiohttp
import certifi
from config import LSZ_LOW_BAL_ALERT
from db import get_lsz_config, profit_pct, get_country_price, get_all_country_prices, get_lsz_extra_inr
from flags import flag_for, country_name_for
from flows import with_profit
from utils import strip_html
import notify

_session = None
_fx_cache = {"t": 0.0, "usd_inr": 88.0, "rub_inr": 0.95, "eur_inr": 92.0}
_balance_id_cache = {"t": 0.0, "id": 327311}
PANEL_STATUS = {
    "ok": False,
    "balance": 0.0,
    "currency": "",
    "last_sync_at": 0.0,
    "fx_updated_at": 0.0,
    "last_err": "",
}
_LOW_BAL_WORDS = ("not enough money", "insufficient", "add credit", "low balance", "недостаточно", "balance", "deposit?amount")


def _is_low_balance_msg(msg):
    low = str(msg or "").lower()
    return any(w in low for w in _LOW_BAL_WORDS)

# Comprehensive catalog of Telegram countries with active stock on marketplace
CATALOG_COUNTRIES = [
    ("IN", "India", 10.0),
    ("US", "USA", 9.0),
    ("ID", "Indonesia", 10.0),
    ("NG", "Nigeria", 10.0),
    ("BD", "Bangladesh", 10.0),
    ("PH", "Philippines", 10.0),
    ("CO", "Colombia", 10.0),
    ("UZ", "Uzbekistan", 17.0),
    ("CA", "Canada", 9.0),
    ("BR", "Brazil", 10.0),
    ("KZ", "Kazakhstan", 22.0),
    ("MX", "Mexico", 10.0),
    ("TH", "Thailand", 10.0),
    ("GB", "United Kingdom", 20.0),
    ("CL", "Chile", 10.0),
    ("GH", "Ghana", 13.0),
    ("EG", "Egypt", 11.0),
    ("TR", "Turkey", 21.0),
    ("IR", "Iran", 13.0),
    ("DZ", "Algeria", 11.0),
    ("PL", "Poland", 25.0),
    ("KE", "Kenya", 10.0),
    ("FR", "France", 13.0),
    ("PK", "Pakistan", 11.0),
    ("UA", "Ukraine", 95.0),
    ("VN", "Vietnam", 10.0),
    ("MY", "Malaysia", 11.0),
    ("ES", "Spain", 21.0),
    ("ZA", "South Africa", 13.0),
    ("MA", "Morocco", 13.0),
    ("SA", "Saudi Arabia", 11.0),
    ("AR", "Argentina", 10.0),
    ("DE", "Germany", 31.0),
    ("AE", "UAE", 21.0),
    ("IT", "Italy", 29.0),
    ("NL", "Netherlands", 24.0),
    ("PE", "Peru", 11.0),
    ("IQ", "Iraq", 13.0),
    ("AU", "Australia", 35.0),
    ("SL", "Sierra Leone", 9.0),
]

CATALOG_DICT = {cc: (name, base_inr) for cc, name, base_inr in CATALOG_COUNTRIES}

ALL_LZT_COUNTRIES = [
    "IN", "US", "BD", "NG", "PH", "ID", "CO", "ET", "BR", "CA", "UZ", "KZ", "MX", "YE", "MM",
    "TH", "EG", "CL", "IR", "GH", "GB", "KE", "TR", "DZ", "PL", "FR", "UA", "PK", "MY", "SY",
    "VN", "VE", "ES", "ZA", "NP", "SA", "AR", "LK", "SO", "MA", "IQ", "DE", "CI", "PT", "KH",
    "RO", "AM", "IT", "AE", "UG", "NL", "AF", "PE", "IL", "CM", "CZ", "EE", "GR", "MG", "EC",
    "GE", "CN", "AU", "TN", "MD", "SN", "GT", "AT", "JP", "DO", "BF", "KG", "CU", "AZ", "RW",
    "BO", "CD", "BG", "HU", "TZ", "TJ", "NZ", "NE", "LB", "IE", "SE", "NI", "LY", "HT", "TM",
    "SD", "AO", "LT", "PA", "JO", "ML", "BE", "HR", "SK", "LV", "FI", "BT", "TG", "CG", "ZW",
    "MR", "HN", "PG", "CR", "SV", "BJ", "JM", "SI", "ZM", "GY", "MZ", "RS", "MK", "UY", "DK",
    "AL", "CH", "NA", "PY", "MW", "TW", "MQ", "KR", "DJ", "BA", "MV", "BW", "GN", "BI", "MU",
    "SG", "OM", "MN", "TD", "BN", "QA", "NO", "RE", "GL", "SZ", "HK", "KW", "LA", "PS", "TT",
    "GA", "GM", "FJ", "XK", "LU", "GP", "PR", "LR", "CY", "SL", "BS", "PF", "BH", "MC", "YT",
    "SR", "NC", "SS", "MT", "GG", "IS", "GF", "GU", "ME", "DM", "CF", "TO", "GQ", "CW", "BZ",
    "LS", "BB", "TC", "KI", "LC", "SC", "AG", "VU", "MO", "GD", "KY", "WS", "KN", "TL", "VI",
    "CV", "KM", "VC", "AD", "ST", "VG", "BM", "AW", "GI", "AI", "GW", "SX", "IM", "BQ",
]
_params_cache = {"t": 0.0, "codes": None}
_country_min_cache = {}  # {cc: (inr_cost, ts)}


def _known_base_cost(cc):
    cc_up = str(cc).upper().strip()
    cached = _country_min_cache.get(cc_up)
    if cached and (time.time() - cached[1] < 600):
        return cached[0]
    entry = CATALOG_DICT.get(cc_up)
    return entry[1] if entry else None


def _catalog_base_cost(cc):
    val = _known_base_cost(cc)
    return val if val is not None else 10.0


def _catalog_name(cc):
    entry = CATALOG_DICT.get(str(cc).upper().strip())
    return entry[0] if entry else country_name_for(cc)


async def get_all_country_codes(force=False):
    now = time.time()
    if not force and _params_cache["codes"] and (now - _params_cache["t"] < 1800):
        return _params_cache["codes"]
    merged = list(ALL_LZT_COUNTRIES)
    seen = set(merged)
    try:
        st, d = await request("GET", "/telegram/params", timeout=10)
        if st == 200 and isinstance(d, dict):
            for p in (d.get("params") or []):
                if isinstance(p, dict) and p.get("name") == "country" and isinstance(p.get("values"), list):
                    live_codes = []
                    for code in p["values"]:
                        c_up = str(code).upper().strip()
                        if len(c_up) == 2 and c_up.isalpha():
                            live_codes.append(c_up)
                    if live_codes:
                        _params_cache["codes"] = live_codes
                        _params_cache["t"] = now
                        return live_codes
    except Exception:
        pass
    for c in merged:
        if c not in seen:
            seen.add(c)
    _params_cache["codes"] = merged
    _params_cache["t"] = now
    return merged



async def _sess():
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=20),
            connector=aiohttp.TCPConnector(
                ssl=ssl.create_default_context(cafile=certifi.where()),
                limit=25,
                ttl_dns_cache=300,
            ),
        )
    return _session


async def close_session():
    global _session
    if _session is not None and not _session.closed:
        await _session.close()
        _session = None


async def is_configured():
    _url, token, _rate = await get_lsz_config()
    return bool(token)


async def _fx_rates(force=False):
    now = time.time()
    if not force and (now - _fx_cache["t"] < 1800):
        return _fx_cache
    try:
        s = await _sess()
        async with s.get("https://open.er-api.com/v6/latest/USD", timeout=aiohttp.ClientTimeout(total=6)) as r:
            d = await r.json(content_type=None)
            rates = (d or {}).get("rates") or {}
            usd_inr = float(rates.get("INR") or 0)
            usd_rub = float(rates.get("RUB") or 0)
            usd_eur = float(rates.get("EUR") or 0)
            if usd_inr > 10:
                _fx_cache["usd_inr"] = usd_inr
                if usd_rub > 1:
                    _fx_cache["rub_inr"] = usd_inr / usd_rub
                if usd_eur > 0.1:
                    _fx_cache["eur_inr"] = usd_inr / usd_eur
                _fx_cache["t"] = now
                PANEL_STATUS["fx_updated_at"] = now
    except Exception:
        pass
    return _fx_cache


async def request(method, path, params=None, json=None, timeout=12, token=None, base_url=None):
    cfg_url, cfg_tok, _ = await get_lsz_config()
    url = (base_url or cfg_url or "https://prod-api.lzt.market").rstrip("/")
    tok = (token if token is not None else cfg_tok).strip()
    if not tok:
        return 0, {"errors": ["Server 2 is not configured"]}
    headers = {
        "Authorization": f"Bearer {tok}",
        "Accept": "application/json",
    }
    try:
        s = await _sess()
        async with s.request(
            method,
            url + path,
            params=params,
            json=json,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as r:
            try:
                data = await r.json(content_type=None)
            except Exception:
                data = {"errors": [f"HTTP {r.status} invalid response"]}
            if not isinstance(data, dict):
                data = {"data": data}
            return r.status, data
    except asyncio.TimeoutError:
        return 0, {"errors": ["Server 2 timed out. Please try again."]}
    except Exception as e:
        return 0, {"errors": ["Server 2 is temporarily busy. Please try again."]}


def _err_msg(data, default="Server 2 request failed"):
    if not isinstance(data, dict):
        return strip_html(default)
    errs = data.get("errors")
    if isinstance(errs, list) and errs:
        raw = "; ".join(strip_html(x) for x in errs[:3] if strip_html(x))
        return raw or default
    if isinstance(errs, dict) and errs:
        raw = "; ".join(f"{k}: {strip_html(v)}" for k, v in list(errs.items())[:3])
        return raw or default
    return strip_html(data.get("error") or data.get("message") or default) or default


async def get_balance(token=None, base_url=None):
    st, d = await request("GET", "/me", token=token, base_url=base_url, timeout=10)
    if st in (401, 403):
        return False, 0.0, "", _err_msg(d, "Invalid token")
    if st == 0 or d.get("errors"):
        return False, 0.0, "", _err_msg(d)
    u = d.get("user") if isinstance(d.get("user"), dict) else d
    bal = float(u.get("balance") or 0)
    cur = str(u.get("currency") or d.get("currency") or "usd").upper()
    
    # Cache user balance_id for fast-buy
    balances = u.get("balances")
    if isinstance(balances, list) and balances:
        b0 = balances[0]
        if isinstance(b0, dict) and b0.get("balance_id"):
            _balance_id_cache["id"] = int(b0["balance_id"])
            _balance_id_cache["t"] = time.time()
            
    if token is None and base_url is None:
        PANEL_STATUS.update({"ok": True, "balance": bal, "currency": cur, "last_sync_at": time.time(), "last_err": ""})
    return True, bal, cur, ""


async def _get_balance_id():
    now = time.time()
    if now - _balance_id_cache["t"] < 3600 and _balance_id_cache["id"]:
        return _balance_id_cache["id"]
    st, d = await request("GET", "/me", timeout=8)
    if st == 200 and isinstance(d, dict):
        u = d.get("user") or {}
        bals = u.get("balances") or []
        if bals and isinstance(bals[0], dict) and bals[0].get("balance_id"):
            _balance_id_cache["id"] = int(bals[0]["balance_id"])
            _balance_id_cache["t"] = now
            return _balance_id_cache["id"]
    return _balance_id_cache["id"] or 327311


def _extract_country_code(item):
    raw = str(item.get("telegram_country") or item.get("country") or "").strip()
    if not raw:
        return "XX"
    if len(raw) == 2 and raw.isalpha():
        return raw.upper()
    return raw[:12].upper()


def _normalize_item(item, pct, custom_rate, fx, custom_price=None, base_cost=10.0, extra_inr=30.0, top_cur="usd"):
    iid = item.get("item_id")
    if not iid:
        return None
    lzt_price = float(item.get("price") or 0)
    cur = str(item.get("price_currency") or top_cur or "usd").lower()
    
    if custom_rate and float(custom_rate) > 0:
        inr_cost = lzt_price * float(custom_rate)
    elif cur == "inr":
        inr_cost = lzt_price
    elif cur == "usd":
        inr_cost = lzt_price * fx["usd_inr"]
    elif cur == "eur":
        inr_cost = lzt_price * fx["eur_inr"]
    else:
        inr_cost = lzt_price * fx["rub_inr"]
        
    if custom_price is not None and float(custom_price) > 0:
        c_price = float(custom_price)
        margin = max(0.0, c_price - base_cost)
        if inr_cost <= max(base_cost * 1.35, base_cost + 3.5) and inr_cost < c_price:
            sell_inr = round(c_price, 2)
        else:
            sell_inr = max(c_price, round(inr_cost + margin, 2))
    else:
        sell_inr = round(with_profit(inr_cost, pct, whole=True) + float(extra_inr or 0.0), 2)
    cc = _extract_country_code(item)
    cname = country_name_for(cc)
    flag = flag_for(cc if len(cc) == 2 else cname)

    title_lower = str(item.get("title_en") or item.get("title") or "").lower()
    is_prem = bool(item.get("telegram_premium")) or "premium" in title_lower
    has_star = "star" in title_lower or "⭐" in str(item.get("title") or "")
    
    sp = item.get("telegram_spam_block")
    is_spam_bool = (sp == 1 or sp == True or (isinstance(sp, int) and sp > 0) or "spam" in title_lower)
    is_old = "old" in title_lower or "year" in title_lower or "20" in title_lower or "aged" in title_lower
    is_reseller = "reseller" in title_lower or "shop" in title_lower or "store" in title_lower
    is_autolog = "autolog" in title_lower or "logger" in title_lower or "auto" in title_lower or "autoreg" in title_lower

    origin = str(item.get("item_origin") or "Autoreg").strip()
    resale_origin = str(item.get("resale_item_origin") or "").strip()
    last_seen_ts = int(item.get("telegram_last_seen") or 0)
    uploaded_ts = int(item.get("published_date") or 0)

    pw_val = item.get("telegram_password")
    has_2fa_bool = bool(pw_val and pw_val != 0 and pw_val != "0")
    has_email = bool(item.get("telegram_email"))

    ch_count = int(item.get("telegram_channels_count") or 0)
    grp_count = int(item.get("telegram_chats_count") or int(item.get("telegram_conversations_count") or 0))
    adm_count = int(item.get("telegram_admin_count") or 0)

    return {
        "item_id": int(iid),
        "title": str(item.get("title_en") or item.get("title") or "Telegram Account").strip(),
        "country_code": cc,
        "country_name": cname,
        "flag": flag,
        "lzt_price": lzt_price,
        "currency": cur,
        "inr_cost": round(inr_cost, 2),
        "my_price": sell_inr,
        "has_2fa": has_2fa_bool,
        "spam_block": is_spam_bool,
        "premium": is_prem,
        "star": has_star,
        "old": is_old,
        "reseller": is_reseller,
        "autolog": is_autolog,
        "origin": origin,
        "resale_origin": resale_origin,
        "uploaded_ts": uploaded_ts,
        "last_seen_ts": last_seen_ts,
        "channels": ch_count,
        "groups": grp_count,
        "admin": adm_count,
        "email": has_email,
    }


async def list_countries(force=False):
    pct = await profit_pct("s2")
    extra_inr = await get_lsz_extra_inr()
    custom_prices = await get_all_country_prices()
    codes = await get_all_country_codes(force=force)

    rows = []
    seen = set()
    for cc in codes:
        cc_up = str(cc).upper().strip()
        if not cc_up or cc_up in seen:
            continue
        seen.add(cc_up)
        name = _catalog_name(cc_up)
        fl = flag_for(cc_up if len(cc_up) == 2 else name)
        is_custom = cc_up in custom_prices and custom_prices[cc_up] > 0
        base_inr = _known_base_cost(cc_up)
        if is_custom:
            sell_inr = round(float(custom_prices[cc_up]), 2)
        elif base_inr is not None:
            sell_inr = round(with_profit(base_inr, pct, whole=True) + float(extra_inr or 0.0), 2)
        else:
            sell_inr = None
        rows.append({
            "country_code": cc_up,
            "name": f"{fl} {name}",
            "country_name": name,
            "my_price": sell_inr,
            "stock": "Live",
            "is_custom": is_custom,
        })
    rows.sort(key=lambda r: (r["country_name"].lower(), r["country_code"]))
    return rows, None


async def country_listings(cc, page=1, cat="all"):
    _, _, custom_rate = await get_lsz_config()
    pct = await profit_pct("s2")
    extra_inr = await get_lsz_extra_inr()
    fx = await _fx_rates()

    cc_upper = str(cc).upper().strip()
    custom_price = await get_country_price(cc_upper)
    base_cost = _catalog_base_cost(cc_upper)

    params = {"country[]": cc_upper, "order_by": "price_to_up", "page": int(page or 1)}
    if cat in ("all", "nonspam"):
        # Default to clean/working accounts only (users can still pick 'Spam' explicitly)
        params["spam"] = "no"
    elif cat == "spam":
        params["spam"] = "yes"
    elif cat == "premium":
        params["premium"] = "yes"
    elif cat == "star":
        params["min_stars"] = 1
    elif cat == "old":
        params["session_age"] = 30
        params["session_age_period"] = "day"
    elif cat == "reseller":
        params["origin[]"] = "resale"
    elif cat == "autolog":
        params["origin[]"] = "autoreg"

    st, d = await request("GET", "/telegram", params=params, timeout=12)
    if st in (401, 403):
        return None, 0, False, _err_msg(d, "Auth error")
    if st == 0 or not isinstance(d, dict) or d.get("errors"):
        return None, 0, False, _err_msg(d)

    top_cur = str(d.get("currency") or "usd").lower()
    raw_items = d.get("items") or []
    total_items = int(d.get("totalItems") or len(raw_items))
    has_next = bool(d.get("hasNextPage"))

    out = []
    seen = set()
    for it in raw_items:
        st_name = str(it.get("item_state") or "active").lower()
        if st_name not in ("active", ""):
            continue
        if it.get("canBuyItem") is False:
            continue
        norm = _normalize_item(
            it, pct, custom_rate, fx,
            custom_price=custom_price, base_cost=base_cost, extra_inr=extra_inr, top_cur=top_cur
        )
        if not norm or norm["item_id"] in seen or norm["my_price"] <= 0:
            continue
        if cat in ("all", "nonspam") and norm["spam_block"]:
            continue
        seen.add(norm["item_id"])
        out.append(norm)
    out.sort(key=lambda x: x["my_price"])

    if int(page or 1) == 1 and cat == "all" and out:
        _country_min_cache[cc_upper] = (out[0]["inr_cost"], time.time())

    return out, total_items, has_next, None


async def items_for_country(cc, page=1, cat="all"):
    out, _total, _has_next, err = await country_listings(cc, page=page, cat=cat)
    return out, err


def _extract_login_fields(item):
    if not isinstance(item, dict):
        return "", "", ""
    ld = item.get("loginData") if isinstance(item.get("loginData"), dict) else {}
    raw = str(ld.get("raw") or item.get("login") or "").strip()
    phone = (
        item.get("telegram_phone")
        or ld.get("phone")
        or ld.get("login")
        or item.get("phone")
        or ""
    )
    pw = (
        ld.get("password")
        or item.get("telegram_password_text")
        or item.get("telegram_password_value")
        or item.get("password")
        or ""
    )
    if isinstance(pw, (int, float, bool)):
        pw = ""
    # Fallback: parse phone/password from raw "phone:password" string if present
    if (not phone or not re.search(r"\d{6,}", str(phone))) and raw:
        m = re.search(r"(\+?\d{7,15})", raw)
        if m:
            phone = m.group(1)
        if not pw and ":" in raw:
            parts = raw.split(":", 1)
            if parts[1].strip():
                pw = parts[1].strip()
    phone = re.sub(r"[^\d+]", "", str(phone or "").strip())
    if phone and not phone.startswith("+") and phone.isdigit():
        phone = "+" + phone
    if len(re.sub(r"\D", "", phone)) < 6:
        phone = ""
    return phone, str(pw or "").strip(), raw


async def buy_item(item_id, expected_lzt_price):
    bal_id = await _get_balance_id()
    payload = {"price": float(expected_lzt_price)}
    if bal_id:
        payload["balance_id"] = int(bal_id)

    st, d = await request(
        "POST",
        f"/{int(item_id)}/fast-buy",
        json=payload,
        timeout=30,
    )
    if st >= 400 or d.get("errors"):
        msg = _err_msg(d, "Purchase failed on Server 2")
        # IMPORTANT: check low panel balance FIRST because LZT returns HTTP 403 with raw HTML "Add credit" link!
        if _is_low_balance_msg(msg):
            live_txt = ""
            try:
                bok, bbal, bcur, _ = await get_balance()
                if bok:
                    live_txt = f"\n• <b>Current Panel Balance:</b> <code>{bbal:g} {bcur}</code>"
            except Exception:
                pass
            await notify.alert_admins(
                f"🚨 <b>Low Server 2 Panel Balance!</b>\n"
                f"• <b>Item ID:</b> <code>{int(item_id)}</code>\n"
                f"• <b>Item Price:</b> <code>{float(expected_lzt_price):g}</code>"
                f"{live_txt}\n"
                f"<i>Please top up your Server 2 panel wallet so orders go through.</i>",
                key="lsz:funds",
                every=300,
            )
            return False, None, "This account is temporarily unavailable right now. Please try again in a few minutes or contact support."
        if st in (401, 403):
            await notify.alert_admins(f"🚨 <b>Marketplace auth error (HTTP {st}):</b> <code>{msg}</code>", key="lsz:auth", every=600)
            return False, None, "This server is temporarily unavailable. Please try again shortly."
        return False, None, msg

    item = d.get("item") if isinstance(d.get("item"), dict) else {}
    phone, pw, raw = _extract_login_fields(item)
    # Retry up to 3 times to pull real phone + 2FA login details directly from panel
    for attempt in range(3):
        if phone and (pw or not item.get("telegram_password")):
            break
        if attempt > 0:
            await asyncio.sleep(1.5)
        _, det = await request("GET", f"/{int(item_id)}", timeout=15)
        it2 = det.get("item") if isinstance(det.get("item"), dict) else (det if isinstance(det, dict) else {})
        if it2:
            p2, pw2, raw2 = _extract_login_fields(it2)
            phone = phone or p2
            pw = pw or pw2
            raw = raw or raw2
            if not item:
                item = it2

    if not phone:
        await notify.alert_admins(
            f"⚠️ <b>Bought Item Missing Phone</b>\n• <b>Item ID:</b> <code>{int(item_id)}</code>\n"
            f"<i>Auto-refunded user so they were not charged for a broken listing.</i>",
            key=f"lsz:nophone:{item_id}",
            every=600,
        )
        return False, None, "Account login details were not delivered by the panel. You were refunded automatically."

    return True, {
        "item_id": int(item_id),
        "phone": phone,
        "password": pw,
        "raw": raw,
        "country": country_name_for(_extract_country_code(item)) if item else "Telegram",
    }, ""


def _extract_otp_from_payload(d):
    if not isinstance(d, dict):
        return "", ""
    pw = str(d.get("password") or d.get("telegram_password") or "").strip()
    code = ""
    codes = d.get("codes")
    if isinstance(codes, list) and codes:
        # Prefer the newest entry (sort by date/timestamp if available, else check last/first)
        entries = [c for c in codes if c]
        def _ts(x):
            if isinstance(x, dict):
                for k in ("date", "timestamp", "created_at", "time"):
                    if x.get(k):
                        try: return float(x[k])
                        except Exception: pass
            return 0.0
        if any(_ts(x) > 0 for x in entries):
            entries.sort(key=_ts, reverse=True)
        for entry in entries:
            if isinstance(entry, dict):
                cand = str(entry.get("code") or entry.get("login_code") or "").strip()
                if not cand:
                    txt = str(entry.get("message") or entry.get("text") or "")
                    m = re.search(r"\b(\d{5,6})\b", txt)
                    if m: cand = m.group(1)
            else:
                cand = str(entry).strip()
            if cand and re.fullmatch(r"\d{4,8}", cand):
                code = cand
                break
    if not code:
        for k in ("code", "login_code", "otp"):
            val = str(d.get(k) or "").strip()
            if val and re.fullmatch(r"\d{4,8}", val):
                code = val
                break
    if not code and isinstance(d.get("data"), dict):
        for k in ("code", "login_code", "otp"):
            val = str(d["data"].get(k) or "").strip()
            if val and re.fullmatch(r"\d{4,8}", val):
                code = val
                break
    if not code:
        blob = " ".join(str(d.get(k) or "") for k in ("message", "text", "description"))
        m = re.search(r"(?:code|otp|login)[:\s]+(\d{4,8})|\b(\d{5})\b", blob, re.IGNORECASE)
        if m:
            code = m.group(1) or m.group(2) or ""
    return code, pw


async def get_login_code(item_id):
    st, d = await request("GET", f"/{int(item_id)}/telegram-login-code", timeout=20)
    if st in (404, 202):
        return "wait", "", "", "⏳ No login code found yet. Request OTP in Telegram app first."
    if st in (401, 403):
        msg = _err_msg(d, "Auth error")
        if "not found" in msg.lower() or "no code" in msg.lower() or "не найден" in msg.lower():
            return "wait", "", "", "⏳ No login code received yet."
        return "fail", "", "", msg
    if d.get("errors"):
        msg = _err_msg(d)
        if any(w in msg.lower() for w in ("not found", "не найден", "no code", "wait", "later", "retry", "try again")):
            return "wait", "", "", "⏳ No login code received yet."
        return "fail", "", "", msg

    code, pw = _extract_otp_from_payload(d)
    if not code:
        return "wait", "", pw, "⏳ Waiting for OTP code on Telegram..."
    return "ok", code, pw, ""


async def fetch_purchased_credentials(item_id):
    """Pull fresh phone + 2FA password + raw session directly from panel for an owned order."""
    st, d = await request("GET", f"/{int(item_id)}", timeout=15)
    if st != 200 or not isinstance(d, dict):
        return False, "", "", ""
    it = d.get("item") if isinstance(d.get("item"), dict) else d
    phone, pw, raw = _extract_login_fields(it)
    return bool(phone or pw or raw), phone, pw, raw

async def get_item(item_id):
    _, _, custom_rate = await get_lsz_config()
    pct = await profit_pct("s2")
    extra_inr = await get_lsz_extra_inr()
    fx = await _fx_rates()

    st, d = await request("GET", f"/{int(item_id)}", timeout=10)
    if st == 200 and isinstance(d, dict):
        item = d.get("item") or d
        top_cur = str(d.get("currency") or "usd").lower()
        cc = _extract_country_code(item)
        custom_price = await get_country_price(cc)
        base_cost = _catalog_base_cost(cc)
        return _normalize_item(
            item, pct, custom_rate, fx,
            custom_price=custom_price, base_cost=base_cost, extra_inr=extra_inr, top_cur=top_cur
        )
    return None


async def sync_panel_state(force=False):
    """Periodically sync FX rates, country codes, live balance, and alert admins if panel balance is low."""
    _url, tok, _rate = await get_lsz_config()
    await _fx_rates(force=force)
    if not tok:
        PANEL_STATUS.update({"ok": False, "last_sync_at": time.time(), "last_err": "Token not configured"})
        return PANEL_STATUS
    ok, bal, cur, err = await get_balance()
    now = time.time()
    if ok:
        PANEL_STATUS.update({"ok": True, "balance": bal, "currency": cur, "last_sync_at": now, "last_err": ""})
        try:
            await get_all_country_codes(force=force)
        except Exception:
            pass
        thresh = float(LSZ_LOW_BAL_ALERT or 1.0)
        if cur.upper() in ("RUB", "INR"):
            thresh = max(thresh, 80.0)
        if bal < thresh:
            await notify.alert_admins(
                f"⚠️ <b>Low Server 2 Panel Balance Alert</b>\n"
                f"• <b>Live Balance:</b> <code>{bal:g} {cur}</code>\n"
                f"<i>Top up your Server 2 panel wallet to keep auto-orders working smoothly.</i>",
                key="lsz:low_sync",
                every=1800,
            )
    else:
        PANEL_STATUS.update({"ok": False, "last_sync_at": now, "last_err": strip_html(err)})
    return PANEL_STATUS
