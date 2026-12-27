"""Recharge logic: Real Auto UPI verification (UTR API + direct TLS IMAP email alert + signed webhook), manual approval, and single-use UTR protection."""
import asyncio
import email
import email.header
import imaplib
import re
import ssl
from datetime import datetime, timedelta, timezone

import aiohttp
import certifi
from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from config import IMAP_HOST, IMAP_PORT
from db import users, txns, used_utrs, get_settings, utcnow
from utils import esc, fmt_curr, fmt_ist

MIN_AUTO_UPI = 5
MAX_AUTO_UPI = 100000
VERIFY_ATTEMPTS = 3
VERIFY_GAP = 4
AUTO_VERIFY_WINDOW_MINUTES = 30
AUTO_VERIFY_INTERVAL_SEC = 20

_AMOUNT_RE = re.compile(r"(?:₹|rs\.?|inr)\s*([\d,]+(?:\.\d{1,2})?)", re.IGNORECASE)
_CREDIT_WORDS = ("received", "credited", "paid you", "sent you", "payment successful", "credit alert", "deposit")
_DEBIT_WORDS = ("debited", "sent to", "you paid", "failed", "declined", "pending", "collect request", "reversed")


def clean_id(v):
    v = re.sub(r"\s+", "", str(v or "")).upper()
    return "" if v in ("NONE", "NULL", "NA", "N/A") else v


def _amount_matches(expected, found_val):
    if found_val is None or found_val == "":
        return True
    try:
        f_num = float(str(found_val).replace(",", "").replace("₹", "").strip())
        return abs(f_num - float(expected)) <= 0.01
    except Exception:
        return False


def _decode_header_val(val):
    if not val:
        return ""
    parts = []
    for chunk, enc in email.header.decode_header(str(val)):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(enc or "utf-8", errors="ignore"))
        else:
            parts.append(str(chunk))
    return " ".join(parts)


def _extract_email_body(msg):
    bodies = []
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype in ("text/plain", "text/html"):
                payload = part.get_payload(decode=True)
                if payload:
                    bodies.append(payload.decode(part.get_content_charset() or "utf-8", errors="ignore"))
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            bodies.append(payload.decode(msg.get_content_charset() or "utf-8", errors="ignore"))
    raw = "\n".join(bodies)
    # Strip tags for clean regex search
    return re.sub(r"<[^>]+>", " ", raw)


def _imap_lookup_sync(host, port, mail_user, mail_pass, utr, expected_amount):
    """Search recent bank/UPI alert emails over TLS IMAP for exact UTR + exact received amount."""
    clean_utr = clean_id(utr)
    if not (host and mail_user and mail_pass and clean_utr):
        return "skip", None

    since_str = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%d-%b-%Y")
    ctx = ssl.create_default_context(cafile=certifi.where())
    conn = None
    try:
        conn = imaplib.IMAP4_SSL(host, int(port or 993), ssl_context=ctx, timeout=15)
        conn.login(mail_user, mail_pass)
        status, _ = conn.select("INBOX", readonly=True)
        if status != "OK":
            return "error", None

        # Search emails mentioning the exact UTR first; fall back to recent 60 emails
        typ, data = conn.search(None, "SINCE", since_str, "TEXT", f'"{clean_utr}"')
        ids = data[0].split() if (typ == "OK" and data and data[0]) else []
        if not ids:
            typ, data = conn.search(None, "SINCE", since_str)
            ids = (data[0].split() if (typ == "OK" and data and data[0]) else [])[-60:]

        for mid in reversed(ids[-60:]):
            typ, msg_data = conn.fetch(mid, "(RFC822)")
            if typ != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                continue
            em = email.message_from_bytes(msg_data[0][1])
            subj = _decode_header_val(em.get("Subject"))
            body = _extract_email_body(em)
            full_text = f"{subj}\n{body}"
            upper_text = re.sub(r"\s+", "", full_text.upper())
            if clean_utr not in upper_text:
                continue

            lower_text = full_text.lower()
            has_credit = any(w in lower_text for w in _CREDIT_WORDS)
            # Reject explicit failure/reversal/debit alerts unless strong credit phrasing is present
            if not has_credit:
                continue
            if any(w in lower_text for w in ("failed", "declined", "reversed", "collect request")):
                continue

            amounts = []
            for m in _AMOUNT_RE.finditer(full_text):
                try:
                    amounts.append(float(m.group(1).replace(",", "")))
                except Exception:
                    pass
            if amounts and any(abs(a - float(expected_amount)) <= 0.01 for a in amounts):
                return "found", {
                    "status": "found",
                    "source": "imap",
                    "utr": clean_utr,
                    "transaction_id": clean_utr,
                    "amount": float(expected_amount),
                }
        return "notfound", None
    except Exception as e:
        print(f"[IMAP verify] error: {e!r}")
        return "error", None
    finally:
        if conn is not None:
            try:
                conn.logout()
            except Exception:
                pass


async def id_in_use(ids):
    ids = [clean_id(i) for i in ids if clean_id(i)]
    if not ids:
        return False
    if await used_utrs.find_one({"_id": {"$in": ids}}):
        return True
    return await txns.find_one({
        "status": "approved",
        "$or": [{"utr": {"$in": ids}}, {"transaction_id": {"$in": ids}}],
    }) is not None


async def claim_ids(ids, meta):
    """Atomically block UTR / Txn IDs. False (and nothing blocked) if any is already blocked."""
    done = []
    for i in dict.fromkeys(clean_id(x) for x in ids if clean_id(x)):
        try:
            await used_utrs.insert_one({"_id": i, **meta, "at": utcnow()})
            done.append(i)
        except DuplicateKeyError:
            if done:
                await used_utrs.delete_many({"_id": {"$in": done}})
            return False
    return True


async def utr_lookup(utr, amount):
    """Verify real payment via configured UTR API, with automatic TLS IMAP fallback.
    Returns ('found', json) | ('notfound', json) | ('error', None).
    """
    clean_utr = clean_id(utr)
    try:
        expected_amt = round(float(amount), 2)
    except Exception:
        return "notfound", {"reason": "bad_amount"}
    if not clean_utr or expected_amt <= 0:
        return "notfound", {"reason": "invalid_input"}

    s = await get_settings()
    mail = str(s.get("UTR_API_MAIL") or "").strip()
    apppass = str(s.get("UTR_API_PASS") or "").strip()
    api_url = str(s.get("UTR_API_URL") or "https://subdict.qzz.io/check").strip()
    imap_host = str(s.get("IMAP_HOST") or IMAP_HOST or "imap.gmail.com").strip()

    api_status = "skip"
    if api_url and mail and apppass:
        params = {"mail": mail, "apppass": apppass, "amount": expected_amt}
        params["txnid" if clean_utr.startswith("FMP") else "utr"] = clean_utr
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=18),
                connector=aiohttp.TCPConnector(ssl=ssl.create_default_context(cafile=certifi.where())),
            ) as sess:
                async with sess.get(api_url, params=params) as resp:
                    res = await resp.json(content_type=None)
            if isinstance(res, dict):
                st_str = str(res.get("status", "")).lower()
                rs_str = str(res.get("result", "")).lower()
                if st_str == "found" or rs_str == "found":
                    api_amt = res.get("amount") or res.get("paid_amount")
                    if _amount_matches(expected_amt, api_amt):
                        return "found", res
                    return "notfound", {"reason": "amount_mismatch"}
                api_status = "notfound"
            else:
                api_status = "error"
        except Exception as e:
            print(f"[UTR API] error: {e!r}")
            api_status = "error"

    # Direct TLS IMAP verification fallback (works even if external UTR API is down or slow)
    if mail and apppass and imap_host:
        im_st, im_res = await asyncio.to_thread(
            _imap_lookup_sync, imap_host, IMAP_PORT, mail, apppass, clean_utr, expected_amt
        )
        if im_st == "found":
            return "found", im_res
        if im_st == "notfound" and api_status in ("skip", "error", "notfound"):
            return "notfound", None

    if api_status == "notfound":
        return "notfound", None
    return "error", None


async def verify_utr(amount, utr):
    """Backward-compatible alias matching callers passing (amount, utr)."""
    return await utr_lookup(utr, amount)


async def auto_upi_credit(uid, username, full_name, amount, utr, res, pending_oid=None, source="auto_upi"):
    """Credit wallet exactly once after verified real payment.
    Returns ('ok', new_balance) | ('claimed', None) | ('error', None).
    """
    clean_u = clean_id(utr)
    found_utr = clean_id((res or {}).get("utr"))
    found_txn = clean_id((res or {}).get("transaction_id"))
    ids = [clean_u, found_utr, found_txn]
    if await id_in_use(ids) or not await claim_ids(ids, {"user_id": int(uid), "source": source}):
        return "claimed", None
    amt = round(float(amount), 2)
    try:
        if pending_oid is not None:
            upd = await txns.find_one_and_update(
                {"_id": pending_oid, "status": "pending"},
                {"$set": {
                    "status": "approved",
                    "method": source,
                    "utr": found_utr or clean_u,
                    "transaction_id": found_txn or clean_u,
                    "approved_at": utcnow(),
                    "approved_by": source,
                }},
            )
            if not upd:
                await used_utrs.delete_many({"_id": {"$in": [i for i in ids if i]}})
                return "claimed", None
        else:
            await txns.insert_one({
                "user_id": int(uid),
                "username": username,
                "full_name": full_name,
                "amount": amt,
                "method": source,
                "utr": found_utr or clean_u,
                "transaction_id": found_txn or clean_u,
                "status": "approved",
                "created_at": utcnow(),
                "approved_at": utcnow(),
                "approved_by": source,
            })
        await users.update_one({"_id": int(uid)}, {"$inc": {"balance": amt}})
    except Exception as e:
        print(f"[auto upi] credit error: {e!r}")
        await used_utrs.delete_many({"_id": {"$in": [i for i in ids if i]}})
        return "error", None
    u = await users.find_one({"_id": int(uid)}) or {}
    return "ok", float(u.get("balance", amt) or amt)


async def approve_pending_by_utr(utr, amount, res=None, source="webhook"):
    """Find matching pending deposit by exact UTR & amount, then approve atomically.
    Returns (status, txn_doc, new_balance).
    """
    clean_u = clean_id(utr)
    try:
        amt = round(float(amount), 2)
    except Exception:
        return "invalid_amount", None, None
    if not clean_u or amt <= 0:
        return "invalid", None, None

    if await id_in_use([clean_u]):
        return "already_used", None, None

    # Find matching pending transaction (exact UTR, amount within ₹0.01)
    pending = await txns.find_one({
        "status": "pending",
        "$or": [{"utr": clean_u}, {"transaction_id": clean_u}],
    })
    if not pending:
        return "not_found", None, None
    if not _amount_matches(pending.get("amount", 0), amt):
        return "amount_mismatch", pending, None

    st, new_bal = await auto_upi_credit(
        pending["user_id"],
        pending.get("username"),
        pending.get("full_name"),
        pending["amount"],
        clean_u,
        res or {"utr": clean_u, "transaction_id": clean_u, "amount": amt},
        pending_oid=pending["_id"],
        source=source,
    )
    if st == "ok":
        return "ok", pending, new_bal
    return st, pending, None


async def approve_txn(oid_str, admin_id):
    """-> (status, txn)  status: ok | invalid | done | dup_utr"""
    try:
        oid = ObjectId(oid_str)
    except Exception:
        return "invalid", None
    txn = await txns.find_one_and_update(
        {"_id": oid, "status": "pending"},
        {"$set": {"status": "approved", "approved_by": admin_id, "approved_at": utcnow()}},
    )
    if not txn:
        return "done", None
    utr = clean_id(txn.get("utr"))
    if utr and not await claim_ids([utr], {"user_id": txn["user_id"], "source": "admin_approved", "txn": str(oid)}):
        await txns.update_one({"_id": oid}, {"$set": {"status": "declined", "decline_reason": "duplicate_utr"}})
        return "dup_utr", txn
    await users.update_one({"_id": txn["user_id"]}, {"$inc": {"balance": txn["amount"]}})
    return "ok", txn


async def decline_txn(oid_str, admin_id):
    try:
        oid = ObjectId(oid_str)
    except Exception:
        return None
    return await txns.find_one_and_update(
        {"_id": oid, "status": "pending"},
        {"$set": {"status": "declined", "declined_by": admin_id, "declined_at": utcnow()}},
    )


async def auto_verify_pending_loop(bot):
    """Background task: re-check pending Auto UPI UTR claims every 20s and auto-approve verified real payments."""
    from notify import alert_admins, log_event

    await asyncio.sleep(12)
    while True:
        try:
            s = await get_settings()
            if s.get("auto_upi_active", True) and s.get("auto_verify_enabled", True):
                cutoff = utcnow() - timedelta(minutes=AUTO_VERIFY_WINDOW_MINUTES)
                pending_list = await txns.find({
                    "status": "pending",
                    "method": "auto_upi_pending",
                }).sort("created_at", 1).limit(20).to_list(20)

                for t in pending_list:
                    utr = clean_id(t.get("utr"))
                    amt = float(t.get("amount") or 0)
                    created = t.get("created_at")
                    if not utr or amt <= 0:
                        continue
                    if created and created < cutoff:
                        # Expired auto-watch window — move to manual review once
                        await txns.update_one(
                            {"_id": t["_id"], "status": "pending"},
                            {"$set": {"method": "auto_upi_review"}},
                        )
                        await alert_admins(
                            f"⏳ <b>Manual Payment Review Needed</b>\n"
                            f"• <b>User:</b> <code>{t['user_id']}</code> ({esc(t.get('full_name') or 'User')})\n"
                            f"• <b>Amount:</b> {fmt_curr(amt)}\n"
                            f"• <b>UTR:</b> <code>{esc(utr)}</code>\n"
                            f"<i>Not auto-matched in {AUTO_VERIFY_WINDOW_MINUTES} min. Please verify manually.</i>",
                            key=f"payrev:{utr}",
                            every=3600,
                        )
                        continue

                    status, res = await utr_lookup(utr, amt)
                    if status == "found":
                        r, new_bal = await auto_upi_credit(
                            t["user_id"],
                            t.get("username"),
                            t.get("full_name"),
                            amt,
                            utr,
                            res,
                            pending_oid=t["_id"],
                            source="auto_upi_auto",
                        )
                        if r == "ok":
                            await log_event(
                                f"💳 <b>Auto UPI Deposit Approved</b>\n"
                                f"• <b>User:</b> {esc(t.get('full_name') or 'User')} (<code>{t['user_id']}</code>)\n"
                                f"• <b>Amount:</b> {fmt_curr(amt)}\n"
                                f"• <b>UTR:</b> <code>{esc(utr)}</code>\n"
                                f"• <b>Time:</b> {fmt_ist(utcnow(), short_fmt=True)}"
                            )
                            try:
                                await bot.send_message(
                                    t["user_id"],
                                    f"✅ <b>Payment Auto-Approved!</b>\n"
                                    f"• <b>Added:</b> <b>{fmt_curr(amt)}</b>\n"
                                    f"• <b>UTR:</b> <code>{esc(utr)}</code>\n"
                                    f"• <b>New Balance:</b> <b>{fmt_curr(new_bal)}</b>\n"
                                    f"• <b>Time:</b> {fmt_ist(utcnow(), short_fmt=True)}",
                                    parse_mode="HTML",
                                )
                            except Exception:
                                pass
                    await asyncio.sleep(0.6)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[auto_verify_loop] error: {e!r}")
        await asyncio.sleep(AUTO_VERIFY_INTERVAL_SEC)
