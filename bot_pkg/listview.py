"""Shared paged file-list UI for /pxlist (pixeldrain) and /ualist (upload.am).

One implementation, two hosts: paging (◀ 2/5 ▶), live search filter
(`/pxlist movie`), per-file 🗑 with a confirm step, 📋 copy-all-links for the
current page, 🔄 refresh, ✖ close — plus a header with file count, total size
and per-file size/age/account. Callback data stays well under Telegram's
64-byte limit (`<prefix>del:<fp12>:<uuid36>` = 55 B).
"""
import html
import re
import threading
import time
from datetime import datetime, timezone

from pyrogram import filters
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from . import log
from .utils import esc, fmtsz, safe_edit

logger = log.get(__name__)

PER_PAGE = 8


def age(iso):
    """'2026-12-01T10:00:00.123456789Z' → '13d ago' ('' if unparseable)."""
    if not iso:
        return ""
    try:
        s = re.sub(r"(\.\d{6})\d+", r"\1", str(iso).strip().replace("Z", "+00:00"))
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        sec = max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))
    except Exception:
        return ""
    for unit, n in (("y", 31536000), ("mo", 2592000), ("d", 86400), ("h", 3600), ("m", 60)):
        if sec >= n:
            return f"{sec // n}{unit} ago"
    return "just now"


def _href(url):
    return html.escape(str(url), quote=True)


def render(title, icon, entries, page, prefix, query=None, accounts=1,
           header_extra=None, extra_rows=None):
    """entries: dicts {name,size,url,created,acct,fp,id,extra}. → (text, markup)."""
    total = len(entries)
    pages = max(1, -(-total // PER_PAGE))
    page = min(max(page, 0), pages - 1)
    chunk = entries[page * PER_PAGE:(page + 1) * PER_PAGE]
    head = f"{icon} <b>{esc(title)}</b>\n{total} file(s) • {fmtsz(sum(e['size'] for e in entries))}"
    if accounts >= 1:
        head += f" • 🔑 {accounts} account{'s' if accounts != 1 else ''}"
    if header_extra:
        head += f"\n{header_extra}"
    if query:
        head += f"\n🔎 filter: <code>{esc(query)}</code>"
    lines, rows = [head, ""], []
    for n, e in enumerate(chunk, page * PER_PAGE + 1):
        meta = [fmtsz(e["size"])]
        if age(e.get("created")):
            meta.append("🕒 " + age(e["created"]))
        if accounts > 1:
            meta.append(f"#{e['acct']}")
        if e.get("extra"):
            meta.append(e["extra"])
        lines.append(f"<b>{n}.</b> <a href=\"{_href(e['url'])}\">{esc(e['name'])}</a>\n"
                     f"      {' • '.join(meta)}")
        rows.append([InlineKeyboardButton(f"🗑 {n}. {e['name'][:26]}",
                                          callback_data=f"{prefix}del:{e['fp']}:{e['id']}")])
    if not chunk:
        lines.append("<i>No files match.</i>" if query else "<i>Nothing here yet.</i>")
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton("◀ Prev", callback_data=f"{prefix}pg:{page - 1}"))
        nav.append(InlineKeyboardButton(f"{page + 1}/{pages}", callback_data=f"{prefix}noop:0"))
        if page < pages - 1:
            nav.append(InlineKeyboardButton("Next ▶", callback_data=f"{prefix}pg:{page + 1}"))
        rows.append(nav)
    if extra_rows:
        for r in extra_rows:
            rows.append(list(r))
    rows.append([InlineKeyboardButton("🔄 Refresh", callback_data=f"{prefix}pg:{page}"),
                 InlineKeyboardButton("📋 Links", callback_data=f"{prefix}links:{page}"),
                 InlineKeyboardButton("✖ Close", callback_data=f"{prefix}close:0")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


def register(app, guarded, *, prefix, command, auth_filter, title, icon,
             configured, not_configured_msg, fetch, adapt, delete, accounts,
             header_extra=None, extra_rows=None):
    """Wires `/<command> [search]` + its buttons onto `app`."""
    views = {}                 # (chat, msg) -> {"page", "q", "entries"}
    queries = {}               # chat -> last search text
    lock = threading.Lock()

    def _load(q):
        entries = [adapt(f) for f in fetch()]
        if q:
            ql = q.lower()
            entries = [e for e in entries if ql in e["name"].lower()]
        return entries

    def _show(client, chat_id, msg_id, page, q, entries=None):
        if entries is None:
            entries = _load(q)
        hx = header_extra(entries) if callable(header_extra) else header_extra
        xr = extra_rows() if callable(extra_rows) else extra_rows
        text, kb = render(title, icon, entries, page, prefix, q, accounts(),
                          header_extra=hx, extra_rows=xr)
        pages = max(1, -(-len(entries) // PER_PAGE))
        with lock:
            views[(chat_id, msg_id)] = {"page": min(max(page, 0), pages - 1),
                                        "q": q, "entries": entries}
            if len(views) > 100:
                views.pop(next(iter(views)))
        safe_edit(client, chat_id, msg_id, text, reply_markup=kb,
                  disable_web_page_preview=True)

    @app.on_message(filters.command(command) & auth_filter)
    @guarded
    def cmd(client, message):
        if not configured():
            return message.reply_text(not_configured_msg)
        parts = (message.text or message.caption or "").split(maxsplit=1)
        q = parts[1].strip() if len(parts) > 1 else ""
        queries[message.chat.id] = q
        status = message.reply_text("⏳ Loading your files…")
        try:
            _show(client, message.chat.id, status.id, 0, q)
        except Exception as e:
            logger.warning(f"{command} failed: {e}")
            safe_edit(client, message.chat.id, status.id,
                      f"❌ Couldn't load the list: <code>{esc(str(e)[:200])}</code>")

    @app.on_callback_query(filters.regex(rf"^{prefix}(?:pg|links|del|delok|close|noop):"))
    @guarded
    def cb(client, cq):
        chat_id, msg_id = cq.message.chat.id, cq.message.id
        action, _, arg = cq.data[len(prefix):].partition(":")
        view = views.get((chat_id, msg_id)) or {"page": 0, "q": queries.get(chat_id, ""),
                                               "entries": None}
        if action == "noop":
            return cq.answer()
        if action == "close":
            cq.answer()
            try:
                cq.message.delete()
            except Exception:
                pass
            return
        if action == "pg":
            cq.answer("Loading…")
            return _show(client, chat_id, msg_id, int(arg or 0), view["q"])
        if action == "links":
            entries = view["entries"] or _load(view["q"])
            page = min(int(arg or 0), max(0, (len(entries) - 1) // PER_PAGE))
            urls = [e["url"] for e in entries[page * PER_PAGE:(page + 1) * PER_PAGE]]
            if not urls:
                return cq.answer("Nothing to copy.", show_alert=True)
            cq.answer("Links sent ↓")
            from pyrogram.enums import ParseMode
            return client.send_message(chat_id, "\n".join(urls),
                                       reply_to_message_id=msg_id,
                                       disable_web_page_preview=True, parse_mode=ParseMode.DISABLED)
        fp, _, fid = arg.partition(":")
        if action == "del":
            e = next((x for x in (view["entries"] or []) if x["id"] == fid), None)
            label = f"<b>{esc(e['name'])}</b> ({fmtsz(e['size'])})" if e else f"<code>{esc(fid)}</code>"
            cq.answer()
            return safe_edit(
                cq, f"🗑 Delete {label}?\nThis can't be undone.",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ Yes, delete", callback_data=f"{prefix}delok:{fp}:{fid}"),
                    InlineKeyboardButton("❌ Keep", callback_data=f"{prefix}pg:{view['page']}")]]))
        if action == "delok":
            ok = delete(fid, fp or None)
            cq.answer("🗑 Deleted." if ok else "❌ Couldn't delete that file.", show_alert=not ok)
            return _show(client, chat_id, msg_id, view["page"], view["q"])
