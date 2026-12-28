import html as _html
import re
import time
from datetime import datetime, timedelta, timezone
from html import escape
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    CallbackQuery,
    CopyTextButton,
    LinkPreviewOptions,
)
from aiogram.exceptions import TelegramBadRequest

SEP = "–––––––––––––––––––––––•"
NOPREV = LinkPreviewOptions(is_disabled=True)
_HAS_STYLE = "style" in getattr(InlineKeyboardButton, "model_fields", {})
_IST = timezone(timedelta(hours=5, minutes=30))
_TAG_RE = re.compile(r"<\s*/?\s*[^>]+>")
_WS_RE = re.compile(r"\s+")


def esc(t):
    return escape(str(t if t is not None else ""))


def strip_html(t):
    """Strip HTML tags (including malformed tags like '</ b>') and normalize whitespace."""
    s = str(t if t is not None else "")
    s = _TAG_RE.sub(" ", s)
    s = _html.unescape(s)
    return _WS_RE.sub(" ", s).strip()


def fmt_ist(dt, short_fmt=False):
    """Format naive UTC or aware datetime in IST (UTC+05:30)."""
    if not dt:
        return "N/A"
    try:
        if isinstance(dt, (int, float)):
            d = datetime.fromtimestamp(float(dt), tz=timezone.utc).astimezone(_IST)
        elif isinstance(dt, datetime):
            d = (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt).astimezone(_IST)
        else:
            return str(dt)
        return d.strftime("%d %b %I:%M %p IST") if short_fmt else d.strftime("%d %b %Y, %I:%M %p IST")
    except Exception:
        return str(dt)


def fmt_ts_ist(ts):
    if not ts:
        return "N/A"
    return fmt_ist(ts, short_fmt=False)


def fmt_curr(v):
    return f"₹{float(v or 0):.2f}"


def fmt_short(v):
    return f"₹{float(v or 0):g}"


def short(t, n):
    t = str(t)
    return t if len(t) <= n else t[:n - 1] + "…"


_SC_MAP = str.maketrans(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ",
    "ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀsᴛᴜᴠᴡxʏᴢᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀsᴛᴜᴠᴡxʏᴢ",
)


def small_caps(text):
    """Stylize Latin letters in button labels into Unicode Small Caps (keeps digits/symbols/emojis)."""
    return str(text if text is not None else "").translate(_SC_MAP)


def B(text, cb=None, url=None, copy=None, style=None, web_app=None, raw=False):
    label = str(text if text is not None else "") if raw else small_caps(text)
    kw = {}
    if style and _HAS_STYLE:
        kw["style"] = style
    if web_app is not None:
        return InlineKeyboardButton(text=label, web_app=web_app, **kw)
    if url:
        return InlineKeyboardButton(text=label, url=url, **kw)
    if copy is not None:
        return InlineKeyboardButton(text=label, copy_text=CopyTextButton(text=str(copy)), **kw)
    return InlineKeyboardButton(text=label, callback_data=cb, **kw)


def KB(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[list(r) for r in rows if r])


def chunk(items, n):
    return [items[i:i + n] for i in range(0, len(items), n)]


def pager_row(page, pages, cb_fn, noop):
    if pages <= 1:
        return []
    row = []
    if page > 0:
        row.append(B("◂ Prev", cb_fn(page - 1), style="primary"))
    row.append(B(f"◇ {page + 1}/{pages}", noop, style="primary"))
    if page < pages - 1:
        row.append(B("Next ▸", cb_fn(page + 1), style="primary"))
    return row


async def edit(target, text, markup=None):
    """Edit the screen. If that is impossible (photo message, etc.) replace it."""
    msg = target.message if isinstance(target, CallbackQuery) else target
    try:
        return await msg.edit_text(text, reply_markup=markup, parse_mode="HTML", link_preview_options=NOPREV)
    except TelegramBadRequest as e:
        if "not modified" in str(e).lower():
            return msg
    except Exception:
        pass
    try:
        await msg.delete()
    except Exception:
        pass
    return await msg.answer(text, reply_markup=markup, parse_mode="HTML", link_preview_options=NOPREV)


_last = {}


def is_spamming(uid, key="x", cooldown=3.0):
    now = time.time()
    k = (uid, key)
    if now - _last.get(k, 0) < cooldown:
        return True
    _last[k] = now
    return False


def normalize_support(link):
    link = (link or "").strip()
    if not link:
        return ""
    if link.startswith("@"):
        return f"https://t.me/{link[1:]}"
    if link.startswith(("t.me/", "telegram.me/")):
        return "https://" + link
    if link.startswith(("http://", "https://", "tg://")):
        return link
    return f"https://t.me/{link}"
