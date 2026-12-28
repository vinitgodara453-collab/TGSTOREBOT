import os
import certifi

os.environ["SSL_CERT_FILE"] = certifi.where()
os.environ["REQUESTS_CA_BUNDLE"] = certifi.where()

import asyncio
import hashlib
import hmac
import json
import logging
from aiohttp import web
from aiogram import Bot, Dispatcher, BaseMiddleware
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import Message, CallbackQuery, MenuButtonWebApp, WebAppInfo

from config import BOT_TOKEN, BOT_TITLE, ADMIN_IDS, PORT, PAYMENT_WEBHOOK_SECRET, PANEL_SYNC_INTERVAL, WEBAPP_URL
from db import users, init_indexes, get_settings, get_force_channels, is_admin, utcnow
import notify
import payments
import qc
import lzt
import admin
import recharge
import tg
import otp
import smm
import home
import webapp
from utils import esc, fmt_curr, fmt_ist

logging.basicConfig(level=logging.INFO)


class UserMiddleware(BaseMiddleware):
    """Ensure every user gets a wallet the first time we see them and enforce channel join."""

    async def __call__(self, handler, event, data):
        u = getattr(event, "from_user", None)
        if u and not u.is_bot:
            doc = await users.find_one({"_id": u.id}, {"username": 1})
            if doc is None:
                try:
                    await users.insert_one({
                        "_id": u.id,
                        "balance": 0.0,
                        "username": u.username,
                        "name": u.full_name,
                        "joined": utcnow(),
                    })
                    uname = f"@{esc(u.username)}" if u.username else "N/A"
                    await notify.alert_admins(
                        f"👤 <b>New User Started Bot</b>\n"
                        f"• <b>Name:</b> <a href='tg://user?id={u.id}'>{esc(u.full_name)}</a>\n"
                        f"• <b>Username:</b> {uname}\n"
                        f"• <b>ID:</b> <code>{u.id}</code>"
                    )
                except Exception:
                    pass
            elif doc.get("username") != u.username:
                await users.update_one({"_id": u.id}, {"$set": {"username": u.username, "name": u.full_name}})

            if not await is_admin(u.id) and await get_force_channels():
                if isinstance(event, CallbackQuery) and event.data == "verify_join":
                    return await handler(event, data)
                if not await home.is_member(data["bot"], u.id):
                    text, kb = await home.join_prompt()
                    if isinstance(event, CallbackQuery):
                        await event.answer("❌ Please join our channels first!", show_alert=True)
                        try:
                            await event.message.answer(text, reply_markup=kb, parse_mode="HTML")
                        except Exception:
                            pass
                    elif isinstance(event, Message):
                        await event.answer(text, reply_markup=kb, parse_mode="HTML")
                    return

        return await handler(event, data)


async def panel_sync_loop():
    """Keep Server 2 FX rates, countries, balance, and low-balance alerts fresh automatically."""
    await asyncio.sleep(5)
    while True:
        try:
            await lzt.sync_panel_state(force=True)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[panel_sync] error: {e!r}")
        await asyncio.sleep(PANEL_SYNC_INTERVAL)


def _verify_webhook_auth(request, raw_body: bytes) -> bool:
    secret = PAYMENT_WEBHOOK_SECRET
    if not secret:
        return False
    auth = request.headers.get("Authorization", "").strip()
    if auth.startswith("Bearer "):
        token = auth[7:].strip()
        if hmac.compare_digest(token, secret):
            return True
    sig = request.headers.get("X-Signature", "").strip().lower()
    if sig.startswith("sha256="):
        sig = sig[7:].strip()
    if sig:
        expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        if hmac.compare_digest(sig, expected):
            return True
    return False


async def start_health_server(bot):
    """Bind to $PORT when hosted on Railway Web Service (healthchecks + signed payment webhook)."""
    if not PORT:
        return None
    app = web.Application()

    async def health(_request):
        return web.json_response({
            "ok": True,
            "bot": BOT_TITLE,
            "panel_ok": bool(lzt.PANEL_STATUS.get("ok")),
            "panel_last_sync": lzt.PANEL_STATUS.get("last_sync_at") or 0,
        })

    async def payment_webhook(request):
        if not PAYMENT_WEBHOOK_SECRET:
            return web.json_response({"ok": False, "error": "webhook_not_configured"}, status=503)
        raw_body = await request.read()
        if len(raw_body) > 65536:
            return web.json_response({"ok": False, "error": "payload_too_large"}, status=413)
        if not _verify_webhook_auth(request, raw_body):
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except Exception:
            return web.json_response({"ok": False, "error": "invalid_json"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"ok": False, "error": "invalid_payload"}, status=400)

        p_status = str(payload.get("status", "success")).lower()
        if p_status not in ("success", "paid", "completed", "credited", "found", "ok"):
            return web.json_response({"ok": False, "error": "ignored_non_success"}, status=200)

        utr = payments.clean_id(payload.get("utr") or payload.get("rrn") or payload.get("transaction_id"))
        try:
            amt = round(float(payload.get("amount") or 0), 2)
        except Exception:
            amt = 0.0
        if not utr or amt <= 0:
            return web.json_response({"ok": False, "error": "missing_utr_or_amount"}, status=400)

        st, txn, new_bal = await payments.approve_pending_by_utr(
            utr,
            amt,
            res={
                "utr": utr,
                "transaction_id": payments.clean_id(payload.get("transaction_id") or utr),
                "amount": amt,
                "source": "webhook",
            },
            source="auto_upi_webhook",
        )
        if st == "ok" and txn:
            await notify.log_event(
                f"💳 <b>Webhook Auto-Approved Deposit</b>\n"
                f"• <b>User:</b> {esc(txn.get('full_name') or 'User')} (<code>{txn['user_id']}</code>)\n"
                f"• <b>Amount:</b> {fmt_curr(txn['amount'])}\n"
                f"• <b>UTR:</b> <code>{esc(utr)}</code>\n"
                f"• <b>Time:</b> {fmt_ist(utcnow(), short_fmt=True)}"
            )
            try:
                await bot.send_message(
                    txn["user_id"],
                    f"✅ <b>Payment Auto-Approved!</b>\n"
                    f"• <b>Added:</b> <b>{fmt_curr(txn['amount'])}</b>\n"
                    f"• <b>UTR:</b> <code>{esc(utr)}</code>\n"
                    f"• <b>New Balance:</b> <b>{fmt_curr(new_bal)}</b>\n"
                    f"• <b>Time:</b> {fmt_ist(utcnow(), short_fmt=True)}",
                    parse_mode="HTML",
                )
            except Exception:
                pass
            return web.json_response({"ok": True, "status": "approved", "utr": utr})
        return web.json_response({"ok": False, "status": st}, status=200)

    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    app.router.add_post("/webhook/payment", payment_webhook)
    webapp.register_routes(app)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    print(f"[bot] Health & webhook server listening on port {PORT}")
    return runner


async def main():
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.message.outer_middleware(UserMiddleware())
    dp.callback_query.outer_middleware(UserMiddleware())

    # admin first so its text prompts always win
    for r in (admin.router, recharge.router, tg.router, otp.router, smm.router, home.router):
        dp.include_router(r)

    health_runner = await start_health_server(bot)
    notify.set_bot(bot)
    await init_indexes()
    s = await get_settings()
    api_base = await qc.get_api_base()
    missing = [k for k, v in s["api_keys"].items() if not v]
    print(f"[bot] {BOT_TITLE} starting...")
    print(f"[bot] API Base: {api_base or 'NOT SET (configure QC_API_BASE or /admin)'}")
    if missing:
        print(f"[bot] API keys not set yet for: {', '.join(missing)} -> send /admin -> API Keys")
    bg = [
        asyncio.create_task(otp.otp_loop()),
        asyncio.create_task(smm.smm_loop()),
        asyncio.create_task(panel_sync_loop()),
        asyncio.create_task(payments.auto_verify_pending_loop(bot)),
    ]
    try:
        await bot.delete_webhook(drop_pending_updates=False)
        me = await bot.get_me()
        notify.set_bot_username(me.username)
        if WEBAPP_URL and WEBAPP_URL.startswith("https://"):
            try:
                await bot.set_chat_menu_button(
                    menu_button=MenuButtonWebApp(
                        text="Open Store",
                        web_app=WebAppInfo(url=f"{WEBAPP_URL}/webapp"),
                    )
                )
                print(f"[bot] Mini App ready at {WEBAPP_URL}/webapp")
            except Exception as e:
                print(f"[bot] set_chat_menu_button skipped: {e}")
        if me.first_name != BOT_TITLE:
            try:
                await bot.set_my_name(name=BOT_TITLE)
            except Exception as e:
                print(f"[bot] set_my_name skipped: {e}")
        print(f"[bot] @{me.username} is running. Admins: {ADMIN_IDS}")
        await dp.start_polling(bot)
    finally:
        for t in bg:
            t.cancel()
        if health_runner:
            await health_runner.cleanup()
        await qc.close_session()
        await lzt.close_session()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
