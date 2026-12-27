"""Wallet recharge: Auto UPI (instant local QR + real UTR auto-verification) and Manual UPI (admin approval)."""
import asyncio
import urllib.parse
from io import BytesIO

from aiogram import Router, F
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message, CallbackQuery, BufferedInputFile, URLInputFile
from bson import ObjectId

from db import get_settings, get_admins, is_admin, txns, users, utcnow
import payments
from payments import MIN_AUTO_UPI, MAX_AUTO_UPI, VERIFY_ATTEMPTS, VERIFY_GAP
from notify import get_bot, log_event
from utils import B, KB, esc, fmt_curr, fmt_ist, edit, SEP

router = Router()


class RC(StatesGroup):
    auto_amount = State()
    auto_utr = State()
    claim_shot = State()
    manual_amount = State()
    manual_shot = State()


def _make_qr_bytes(data):
    try:
        import qrcode

        qr = qrcode.QRCode(version=1, box_size=8, border=2)
        qr.add_data(data)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        buf = BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()
    except Exception:
        return None


async def _replace(cq, text=None, kb=None, photo=None):
    msg = cq.message
    try:
        if photo:
            await msg.delete()
            return await msg.answer_photo(photo, caption=text, reply_markup=kb, parse_mode="HTML")
        return await msg.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        try:
            await msg.delete()
        except Exception:
            pass
        if photo:
            return await msg.answer_photo(photo, caption=text, reply_markup=kb, parse_mode="HTML")
        return await msg.answer(text, reply_markup=kb, parse_mode="HTML")


def parse_amount(text):
    try:
        a = float(str(text or "").strip().replace("₹", "").replace(",", ""))
        return round(a, 2) if a > 0 else None
    except Exception:
        return None


@router.callback_query(F.data == "recharge")
async def recharge_menu(cq: CallbackQuery, state: FSMContext):
    await state.clear()
    s = await get_settings()
    if not s.get("auto_upi_active", True) and not s.get("manual_upi_active", True):
        return await cq.answer("⚠️ Deposits are temporarily paused. Please try again later.", show_alert=True)
    upi_id = s.get("AUTO_UPI_ID") or s.get("MANUAL_UPI_ID") or ""
    if not upi_id:
        return await cq.answer("⚠️ UPI ID is not configured yet. Contact support.", show_alert=True)
    await cq.answer()
    text = (
        f"💳 <b>Deposit Funds via UPI QR</b>\n{SEP}\n"
        f"• <b>UPI ID:</b> <code>{esc(upi_id)}</code>\n"
        f"• <b>Min / Max:</b> {fmt_curr(MIN_AUTO_UPI)} – {fmt_curr(MAX_AUTO_UPI)}\n\n"
        "<i>Send the exact amount you want to deposit (e.g. <code>100</code>, <code>500</code>):</i>"
    )
    await state.set_state(RC.auto_amount)
    await _replace(cq, text, KB([B("❌ Cancel", "back_main", style="danger")]))


@router.message(StateFilter(RC.auto_amount), F.text, ~F.text.startswith("/"))
async def auto_amount(msg: Message, state: FSMContext):
    amt = parse_amount(msg.text)
    if amt is None or amt < MIN_AUTO_UPI or amt > MAX_AUTO_UPI:
        return await msg.answer(f"❌ Enter a valid amount between {fmt_curr(MIN_AUTO_UPI)} and {fmt_curr(MAX_AUTO_UPI)}.")
    await state.update_data(amount=amt)
    s = await get_settings()
    upi_id = s.get("AUTO_UPI_ID") or s.get("MANUAL_UPI_ID") or ""
    title = str(s.get("BOT_TITLE") or "TGSTORE")
    auto_on = bool(s.get("auto_upi_active", True))
    manual_on = bool(s.get("manual_upi_active", True))

    upi_uri = f"upi://pay?pa={urllib.parse.quote(upi_id)}&pn={urllib.parse.quote(title)}&am={amt:.2f}&cu=INR"
    text = (
        f"💳 <b>Scan &amp; Pay via UPI QR</b>\n{SEP}\n"
        f"• <b>Amount:</b> <b>{fmt_curr(amt)}</b>\n"
        f"• <b>UPI ID:</b> <code>{esc(upi_id)}</code>\n\n"
        "<i>1. Scan the QR code with GPay, PhonePe, Paytm, or FamPay.\n"
        f"2. Pay exactly <b>{fmt_curr(amt)}</b>.\n"
        "3. After payment, tap <b>I Have Paid (Enter UTR)</b> for real-time auto-approval, or send a screenshot.</i>"
    )
    row1 = []
    if auto_on:
        row1.append(B("✅ I Have Paid (Enter UTR)", "rc:utr", style="success"))
    if manual_on:
        row1.append(B("📸 Send Screenshot", "rc:already", style="primary"))
    if not row1:
        row1.append(B("✅ I Have Paid (Enter UTR)", "rc:utr", style="success"))
    kb = KB(row1, [B("⬅️ Cancel", "recharge", style="danger")])

    qr_bytes = await asyncio.to_thread(_make_qr_bytes, upi_uri)
    if qr_bytes:
        try:
            await msg.answer_photo(BufferedInputFile(qr_bytes, filename="upi_qr.png"), caption=text, parse_mode="HTML", reply_markup=kb)
            return
        except Exception:
            pass
    qr_url = f"https://api.qrserver.com/v1/create-qr-code/?size=320x320&data={urllib.parse.quote(upi_uri)}"
    try:
        await msg.answer_photo(URLInputFile(qr_url), caption=text, parse_mode="HTML", reply_markup=kb)
    except Exception:
        await msg.answer(f"{text}\n\nUPI Link: <code>{esc(upi_uri)}</code>", parse_mode="HTML", reply_markup=kb)


@router.callback_query(F.data == "rc:utr")
async def utr_prompt(cq: CallbackQuery, state: FSMContext):
    await cq.answer()
    await state.set_state(RC.auto_utr)
    await _replace(
        cq,
        f"💬 <b>Send your UTR / UPI Reference Number</b>\n{SEP}\n"
        "<i>Example: 12-digit UPI Ref ID (e.g. <code>432198765432</code>) or FamPay Txn ID (<code>FMP...</code>)</i>",
        KB([B("❌ Cancel", "recharge", style="danger")]),
    )


@router.message(StateFilter(RC.auto_utr), F.text, ~F.text.startswith("/"))
async def auto_utr(msg: Message, state: FSMContext):
    data = await state.get_data()
    amt = data.get("amount")
    if not amt:
        await state.clear()
        return await msg.answer("⌛ Session expired. Start the recharge again.")
    utr = payments.clean_id(msg.text)
    if not utr or len(utr) < 6 or len(utr) > 40:
        return await msg.answer("❌ Invalid UTR. Send the 12-digit UPI reference number (or FamPay Txn ID).")

    if await payments.id_in_use([utr]):
        return await msg.answer("❌ This UTR / Transaction ID has already been used.")

    wait = await msg.answer("⏳ <i>Verifying your real payment with bank... Please wait.</i>", parse_mode="HTML")
    last_status = "notfound"
    for attempt in range(VERIFY_ATTEMPTS):
        status, res = await payments.utr_lookup(utr, amt)
        last_status = status
        if status == "found":
            r, bal = await payments.auto_upi_credit(
                msg.from_user.id, msg.from_user.username, msg.from_user.full_name, amt, utr, res
            )
            if r == "ok":
                await state.clear()
                await log_event(
                    f"💳 <b>Auto UPI Deposit Approved</b>\n"
                    f"• <b>User:</b> {esc(msg.from_user.full_name)} (<code>{msg.from_user.id}</code>)\n"
                    f"• <b>Amount:</b> {fmt_curr(amt)}\n"
                    f"• <b>UTR:</b> <code>{esc(utr)}</code>\n"
                    f"• <b>Time:</b> {fmt_ist(utcnow(), short_fmt=True)}"
                )
                return await edit(
                    wait,
                    f"✅ <b>Payment Auto-Approved!</b>\n{SEP}\n"
                    f"• <b>Added:</b> <b>{fmt_curr(amt)}</b>\n"
                    f"• <b>UTR:</b> <code>{esc(utr)}</code>\n"
                    f"• <b>New Balance:</b> <b>{fmt_curr(bal)}</b>\n"
                    f"• <b>Time:</b> {fmt_ist(utcnow(), short_fmt=True)}",
                    KB([B("🛒 Buy Telegram Account", "buy", style="success")], [B("🏠 Main Menu", "back_main", style="primary")]),
                )
            if r == "claimed":
                await state.clear()
                return await edit(wait, "❌ <b>This payment was already credited.</b>", KB([B("⬅️ Back", "recharge", style="primary")]))
            return await edit(wait, "⚠️ <b>Something went wrong while crediting. Please contact support.</b>", KB([B("⬅️ Back", "recharge", style="primary")]))
        if attempt + 1 < VERIFY_ATTEMPTS:
            await asyncio.sleep(VERIFY_GAP)

    # Keep the UTR safely in pending auto-verify queue so background loop approves the moment bank alert arrives
    existing = await txns.find_one({"utr": utr, "status": "pending", "user_id": msg.from_user.id})
    if existing:
        pending_oid = str(existing["_id"])
    else:
        ins = await txns.insert_one({
            "user_id": msg.from_user.id,
            "username": msg.from_user.username,
            "full_name": msg.from_user.full_name,
            "amount": float(amt),
            "method": "auto_upi_pending",
            "utr": utr,
            "status": "pending",
            "created_at": utcnow(),
        })
        pending_oid = str(ins.inserted_id)

    await state.update_data(utr=utr, pending_oid=pending_oid)
    msg_note = (
        "<i>Verification service is temporarily slow — your UTR is queued and will auto-approve as soon as the real payment confirms.</i>"
        if last_status == "error"
        else "<i>Bank confirmation can take 1–2 minutes. We are auto-checking every 20 seconds and will credit your wallet automatically once received!</i>"
    )
    await edit(
        wait,
        f"⏳ <b>Payment Verification Queued</b>\n{SEP}\n"
        f"• <b>Amount:</b> <b>{fmt_curr(amt)}</b>\n"
        f"• <b>UTR:</b> <code>{esc(utr)}</code>\n"
        f"• <b>Submitted:</b> {fmt_ist(utcnow(), short_fmt=True)}\n\n"
        f"{msg_note}",
        KB(
            [B("🔄 Check Again Now", f"rc:recheck:{pending_oid}", style="success")],
            [B("📸 Send Screenshot", "rc:already", style="primary"), B("🏠 Main Menu", "back_main", style="primary")],
        ),
    )


@router.callback_query(F.data.startswith("rc:recheck:"))
async def recheck_utr(cq: CallbackQuery, state: FSMContext):
    tid = cq.data.split(":", 2)[2]
    try:
        oid = ObjectId(tid)
    except Exception:
        return await cq.answer("Invalid request.", show_alert=True)
    t = await txns.find_one({"_id": oid, "user_id": cq.from_user.id})
    if not t:
        return await cq.answer("Request not found.", show_alert=True)
    if t.get("status") == "approved":
        u = await users.find_one({"_id": cq.from_user.id}) or {}
        await cq.answer("✅ Already approved!", show_alert=True)
        return await edit(
            cq,
            f"✅ <b>Payment Already Approved!</b>\n{SEP}\n"
            f"• <b>Added:</b> <b>{fmt_curr(t['amount'])}</b>\n"
            f"• <b>Balance:</b> <b>{fmt_curr(u.get('balance', 0))}</b>",
            KB([B("🏠 Main Menu", "back_main", style="primary")]),
        )
    if t.get("status") != "pending":
        return await cq.answer("This request was already closed.", show_alert=True)

    await cq.answer("🔄 Checking payment...")
    utr = payments.clean_id(t.get("utr"))
    amt = float(t.get("amount") or 0)
    status, res = await payments.utr_lookup(utr, amt)
    if status == "found":
        r, bal = await payments.auto_upi_credit(
            t["user_id"], t.get("username"), t.get("full_name"), amt, utr, res, pending_oid=oid, source="auto_upi_recheck"
        )
        if r == "ok":
            await state.clear()
            await log_event(
                f"💳 <b>Auto UPI Deposit Approved</b>\n"
                f"• <b>User:</b> {esc(t.get('full_name') or 'User')} (<code>{t['user_id']}</code>)\n"
                f"• <b>Amount:</b> {fmt_curr(amt)}\n"
                f"• <b>UTR:</b> <code>{esc(utr)}</code>\n"
                f"• <b>Time:</b> {fmt_ist(utcnow(), short_fmt=True)}"
            )
            return await edit(
                cq,
                f"✅ <b>Payment Auto-Approved!</b>\n{SEP}\n"
                f"• <b>Added:</b> <b>{fmt_curr(amt)}</b>\n"
                f"• <b>UTR:</b> <code>{esc(utr)}</code>\n"
                f"• <b>New Balance:</b> <b>{fmt_curr(bal)}</b>",
                KB([B("🛒 Buy Telegram Account", "buy", style="success")], [B("🏠 Main Menu", "back_main", style="primary")]),
            )
    await cq.answer("⏳ Still waiting for bank confirmation — auto-check is active!", show_alert=True)


@router.callback_query(F.data == "rc:already")
async def already_paid(cq: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if not data.get("amount"):
        return await cq.answer("⌛ Session expired. Start the recharge again.", show_alert=True)
    await cq.answer()
    await state.set_state(RC.claim_shot)
    await _replace(
        cq,
        "📸 <b>Send a screenshot of your payment</b> (showing the UTR and amount).\n<i>An admin will verify it shortly.</i>",
        KB([B("❌ Cancel", "recharge", style="danger")]),
    )


@router.message(StateFilter(RC.claim_shot, RC.manual_shot), F.photo)
async def claim_shot(msg: Message, state: FSMContext):
    data = await state.get_data()
    amt = data.get("amount")
    if not amt:
        await state.clear()
        return await msg.answer("⌛ Session expired. Start the recharge again.")
    photo = msg.photo[-1].file_id
    utr = payments.clean_id(data.get("utr"))
    pending_oid = data.get("pending_oid")
    tid = None
    if pending_oid:
        try:
            oid = ObjectId(pending_oid)
            upd = await txns.find_one_and_update(
                {"_id": oid, "status": "pending", "user_id": msg.from_user.id},
                {"$set": {"screenshot": photo, "method": "auto_upi_claim"}},
            )
            if upd:
                tid = str(oid)
        except Exception:
            pass
    if not tid:
        res = await txns.insert_one({
            "user_id": msg.from_user.id,
            "username": msg.from_user.username,
            "full_name": msg.from_user.full_name,
            "amount": float(amt),
            "method": "auto_upi_claim",
            "utr": utr or None,
            "screenshot": photo,
            "status": "pending",
            "created_at": utcnow(),
        })
        tid = str(res.inserted_id)
    await state.clear()
    cap = (
        f"💳 <b>New UPI Payment Claim</b>\n{SEP}\n"
        f"• <b>User:</b> {esc(msg.from_user.full_name)} (<code>{msg.from_user.id}</code>)\n"
        f"• <b>Amount:</b> {fmt_curr(amt)}\n"
        + (f"• <b>UTR:</b> <code>{esc(utr)}</code>\n" if utr else "")
        + f"• <b>Time:</b> {fmt_ist(utcnow(), short_fmt=True)}"
    )
    kb = KB([B("✅ Approve", f"rc:ok:{tid}", style="success"), B("❌ Decline", f"rc:no:{tid}", style="danger")])
    for a in await get_admins():
        try:
            await get_bot().send_photo(a, photo, caption=cap, parse_mode="HTML", reply_markup=kb)
        except Exception:
            pass
    await msg.answer(
        "✅ <b>Request submitted.</b>\nAn admin will verify your payment shortly.",
        parse_mode="HTML",
        reply_markup=KB([B("🏠 Main Menu", "back_main", style="primary")]),
    )


@router.callback_query(F.data.startswith("rc:ok:") | F.data.startswith("rc:no:"))
async def decide(cq: CallbackQuery):
    if not await is_admin(cq.from_user.id):
        return await cq.answer("Not allowed.", show_alert=True)
    _, action, tid = cq.data.split(":", 2)
    bot = get_bot()
    if action == "ok":
        st, txn = await payments.approve_txn(tid, cq.from_user.id)
        if st == "ok":
            await cq.answer("Approved ✅")
            try:
                await cq.message.edit_caption(
                    caption=(cq.message.caption or "") + f"\n\n✅ <b>Approved</b> by <code>{cq.from_user.id}</code> · {fmt_ist(utcnow(), short_fmt=True)}",
                    parse_mode="HTML",
                    reply_markup=None,
                )
            except Exception:
                pass
            await log_event(
                f"✅ <b>Deposit Approved</b>\n"
                f"• <b>User ID:</b> <code>{txn['user_id']}</code>\n"
                f"• <b>Amount:</b> {fmt_curr(txn['amount'])}\n"
                f"• <b>Time:</b> {fmt_ist(utcnow(), short_fmt=True)}"
            )
            try:
                u = await users.find_one({"_id": txn["user_id"]}) or {}
                await bot.send_message(
                    txn["user_id"],
                    f"✅ <b>Payment Approved!</b>\n"
                    f"• <b>Added:</b> <b>{fmt_curr(txn['amount'])}</b>\n"
                    f"• <b>New Balance:</b> <b>{fmt_curr(u.get('balance', 0))}</b>\n"
                    f"• <b>Time:</b> {fmt_ist(utcnow(), short_fmt=True)}",
                    parse_mode="HTML",
                )
            except Exception:
                pass
        elif st == "dup_utr":
            await cq.answer("⚠️ Duplicate UTR blocked! Declined automatically.", show_alert=True)
        else:
            await cq.answer("Already handled.", show_alert=True)
        return
    txn = await payments.decline_txn(tid, cq.from_user.id)
    if not txn:
        return await cq.answer("Already handled.", show_alert=True)
    await cq.answer("Declined")
    try:
        await cq.message.edit_caption(
            caption=(cq.message.caption or "") + f"\n\n❌ <b>Declined</b> by <code>{cq.from_user.id}</code> · {fmt_ist(utcnow(), short_fmt=True)}",
            parse_mode="HTML",
            reply_markup=None,
        )
    except Exception:
        pass
    try:
        await bot.send_message(
            txn["user_id"],
            f"❌ <b>Your payment of {fmt_curr(txn['amount'])} was declined.</b>\n<i>Contact support if you think this is a mistake.</i>",
            parse_mode="HTML",
        )
    except Exception:
        pass
