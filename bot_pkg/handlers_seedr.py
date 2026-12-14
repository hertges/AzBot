"""Full-featured Seedr account login, settings, cloud manager, and file browser."""
import os
import threading
import time

from pyrogram import filters, enums
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from . import config, state, drive, seedr_driver, log
from .core import app
from .handlers_core import Authorized, AdminOnly, cancel_kb
from .utils import esc, fmtsz, pbar, guarded, safe_edit, safe_answer, new_task_id

logger = log.get(__name__)

PER_PAGE = 8

_pending_logins = {}  # token -> {"device_code", "name", "chat_id", "msg_id", "ts"}
# Per-chat Seedr navigation history: (chat_id, acct) -> [(folder_id_or_None, label), ...]
_sd_nav = {}
_sd_nav_lock = threading.Lock()
# Item cache per (chat_id, acct, fid_str) for instant file/folder detail views
_sd_item_cache = {}   # (acct, kind, item_id) -> dict


def _is_admin(user):
    return bool(config.ADMIN_ID) and bool(user) and str(user.id) == config.ADMIN_ID


def _nav_get(chat_id, acct):
    with _sd_nav_lock:
        return list(_sd_nav.setdefault((chat_id, acct), [(None, "🏠 Root")]))


def _nav_reset(chat_id, acct):
    with _sd_nav_lock:
        _sd_nav[(chat_id, acct)] = [(None, "🏠 Root")]


def _nav_push(chat_id, acct, fid, name):
    with _sd_nav_lock:
        stack = _sd_nav.setdefault((chat_id, acct), [(None, "🏠 Root")])
        if not stack or stack[-1][0] != fid:
            stack.append((fid, name))


def _nav_pop(chat_id, acct):
    with _sd_nav_lock:
        stack = _sd_nav.setdefault((chat_id, acct), [(None, "🏠 Root")])
        if len(stack) > 1:
            stack.pop()
        return stack[-1][0]


def _nav_cur(chat_id, acct):
    stack = _nav_get(chat_id, acct)
    return stack[-1][0] if stack else None


def _cache_item(acct, kind, item_id, data):
    _sd_item_cache[(acct, kind, str(item_id))] = data
    if len(_sd_item_cache) > 400:
        _sd_item_cache.pop(next(iter(_sd_item_cache)), None)


def _storage_line(used, smax):
    pct = (used / smax * 100.0) if smax > 0 else 0.0
    free = max(0, smax - used)
    return f"💾 {pbar(pct, 10)} <b>{pct:.0f}%</b> • <code>{fmtsz(used)}</code> / <code>{fmtsz(smax)}</code> (<code>{fmtsz(free)}</code> free)"


# ── /seedrlogin [name | email pass [name] | token <tok> [name]] (AdminOnly) ─
@app.on_message(filters.command("seedrlogin") & AdminOnly)
@guarded
def cmd_seedrlogin(client, message):
    parts = (message.text or message.caption or "").split()[1:]
    # /seedrlogin token <b64_or_json> [name]
    if len(parts) >= 2 and parts[0].lower() == "token":
        tok_str = parts[1].strip()
        name = parts[2].strip() if len(parts) > 2 else f"seedr{len(seedr_driver.list_account_names()) + 1}"
        try:
            message.delete()
        except Exception:
            pass
        try:
            saved = seedr_driver.token_login(tok_str, name)
            return client.send_message(
                message.chat.id,
                f"✅ Seedr account <code>{esc(saved)}</code> verified, saved, and mirrored to Drive.",
            )
        except Exception as e:
            return client.send_message(
                message.chat.id,
                f"❌ Seedr token login failed: <code>{esc(str(e)[:200])}</code>",
            )

    # /seedrlogin <email> <password> [name]
    if len(parts) >= 2 and "@" in parts[0]:
        email, password = parts[0].strip(), parts[1].strip()
        name = parts[2].strip() if len(parts) > 2 else f"seedr{len(seedr_driver.list_account_names()) + 1}"
        try:
            message.delete()
        except Exception:
            pass
        wait_msg = client.send_message(message.chat.id, f"🌱 Logging into Seedr as <code>{esc(name)}</code>…")
        try:
            saved = seedr_driver.password_login(email, password, name)
            return safe_edit(
                client, message.chat.id, wait_msg.id,
                f"✅ Seedr account <code>{esc(saved)}</code> verified, saved, and mirrored to Drive.",
            )
        except Exception as e:
            return safe_edit(
                client, message.chat.id, wait_msg.id,
                f"❌ Seedr login failed: <code>{esc(str(e)[:200])}</code>",
            )

    # /seedrlogin [name] — device-code flow
    name = parts[0].strip() if parts else f"seedr{len(seedr_driver.list_account_names()) + 1}"
    _start_login_flow(client, message.chat.id, name, reply_msg=message)


def _start_login_flow(client, chat_id, name, reply_msg=None):
    try:
        info = seedr_driver.start_device_login()
    except Exception as e:
        txt = f"❌ Seedr login error: <code>{esc(str(e)[:200])}</code>"
        return reply_msg.reply_text(txt) if reply_msg else client.send_message(chat_id, txt)

    tok = new_task_id()
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ I entered the code", callback_data=f"sdloginok:{tok}"),
        InlineKeyboardButton("✖ Cancel", callback_data=f"sdlogincancel:{tok}"),
    ]])
    text = (
        f"🌱 <b>Seedr Login</b> (account: <code>{esc(name)}</code>)\n\n"
        f"1. Open: {info['verification_url']}\n"
        f"2. Enter code: <code>{esc(info['user_code'])}</code>\n"
        f"3. Tap <b>✅ I entered the code</b> below.\n\n"
        f"<i>Or use direct login (auto-deleted):</i>\n"
        f"<code>/seedrlogin email@example.com password {esc(name)}</code>\n"
        f"<i>Saved to Drive (AzBotData/seedr_tokens.json) so you only log in once.</i>"
    )
    msg = reply_msg.reply_text(text, reply_markup=kb, disable_web_page_preview=True) if reply_msg \
        else client.send_message(chat_id, text, reply_markup=kb, disable_web_page_preview=True)
    now = time.time()
    for _k in [k for k, v in list(_pending_logins.items()) if now - v.get("ts", 0) > 1800]:
        _pending_logins.pop(_k, None)
    stop_ev = threading.Event()
    _pending_logins[tok] = {
        "device_code": info["device_code"], "name": name,
        "chat_id": chat_id, "msg_id": msg.id, "ts": now, "stop": stop_ev,
    }
    # Auto-poll in the background for up to 10 minutes so the moment
    # Seedr approves the code, the account is saved automatically even
    # without tapping the button repeatedly.
    def _auto_poll(t=tok, dcode=info["device_code"], acct_name=name,
                   cid=chat_id, mid=msg.id, ev=stop_ev):
        end_t = time.time() + 600
        while not ev.is_set() and time.time() < end_t:
            ev.wait(5)
            if ev.is_set() or t not in _pending_logins:
                return
            try:
                token_obj = seedr_driver.poll_device_once(dcode)
                if token_obj is not None:
                    Seedr, _ = seedr_driver._import_seedrcc()
                    with Seedr(token=token_obj) as sc:
                        sc.list_contents()
                        saved = seedr_driver.save_account(acct_name, sc.token)
                    _pending_logins.pop(t, None)
                    ev.set()
                    safe_edit(app, cid, mid,
                              f"✅ Seedr account <code>{esc(saved)}</code> linked, saved, and mirrored to Drive!")
                    return
            except RuntimeError as e:
                _pending_logins.pop(t, None)
                ev.set()
                safe_edit(app, cid, mid,
                          f"❌ Seedr device login stopped: <code>{esc(str(e)[:220])}</code>\n"
                          f"Fallback: <code>/seedrlogin email password {esc(acct_name)}</code>")
                return
            except Exception:
                pass
    threading.Thread(target=_auto_poll, daemon=True, name="seedr-login-poll").start()


@app.on_callback_query(filters.regex(r"^sdloginok:"))
@guarded
def cb_seedr_login_ok(client, cq):
    tok = cq.data.split(":", 1)[1]
    sess = _pending_logins.get(tok)
    if not sess:
        return safe_answer(cq, "Login session expired — run /seedrlogin again.", show_alert=True)
    safe_answer(cq, "Checking with Seedr…")
    try:
        saved = seedr_driver.finish_device_login(sess["device_code"], sess["name"], wait=20)
    except seedr_driver.SeedrPending as e:
        try:
            client.send_message(cq.message.chat.id, f"⏳ {esc(str(e))}",
                                reply_to_message_id=cq.message.id)
        except Exception:
            pass
        return
    except Exception as e:
        logger.warning(f"seedr device login failed: {e}")
        try:
            client.send_message(cq.message.chat.id,
                                f"❌ Seedr login failed: <code>{esc(str(e)[:250])}</code>\n"
                                f"Fallback: <code>/seedrlogin email password name</code>",
                                reply_to_message_id=cq.message.id)
        except Exception:
            pass
        return
    if sess.get("stop"):
        sess["stop"].set()
    _pending_logins.pop(tok, None)
    safe_edit(app, cq.message.chat.id, cq.message.id,
              f"✅ Seedr account <code>{esc(saved)}</code> saved and mirrored to Drive.")


@app.on_callback_query(filters.regex(r"^sdlogincancel:"))
@guarded
def cb_seedr_login_cancel(client, cq):
    tok = cq.data.split(":", 1)[1]
    _s = _pending_logins.pop(tok, None)
    if _s and _s.get("stop"):
        _s["stop"].set()
    safe_answer(cq, "Cancelled")
    safe_edit(app, cq.message.chat.id, cq.message.id, "🛑 Seedr login cancelled.")


# ── /settings → 🌱 Seedr & Torrent Mode sub-menu ──────────────────────────
def _render_seedr_settings(cq):
    chat_id = cq.message.chat.id
    mode = state.get_torrent_mode(chat_id)
    accts = seedr_driver.list_account_names()
    lines = [
        "🌱 <b>Seedr &amp; Torrent Settings</b>",
        f"🧲 Torrent mode: <b>{esc(mode.upper())}</b>",
        "• <code>AUTO</code> — uses Seedr if an account is saved, else aria2c",
        "• <code>SEEDR</code> — always use Seedr cloud (HTTPS port 443)",
        "• <code>ARIA2</code> — always use local aria2c (needs open P2P ports)",
        "",
        f"<b>Saved accounts ({len(accts)}):</b>",
    ]
    rows = [[
        InlineKeyboardButton(("✅ " if mode == m else "") + m.upper(), callback_data=f"sdmode:{m}")
        for m in ("auto", "seedr", "aria2")
    ]]
    for name in accts:
        try:
            info = seedr_driver.list_contents(name)
            free = max(0, info["space_max"] - info["space_used"])
            tr = len(info["transfers"])
            tr_note = f" • ⏳ {tr}" if tr else ""
            usage = f"🟢 {fmtsz(info['space_used'])} / {fmtsz(info['space_max'])} ({fmtsz(free)} free){tr_note}"
        except Exception:
            usage = "🔴 offline/expired"
        lines.append(f"• <code>{esc(name)}</code> — {usage}")
        row = [
            InlineKeyboardButton(f"📂 {name}", callback_data=f"sdbr:{name}:0:0"),
            InlineKeyboardButton("👤", callback_data=f"sdinfo:{name}"),
        ]
        if seedr_driver.is_saved_account(name):
            row.append(InlineKeyboardButton("🗑", callback_data=f"sddelacct:{name}"))
        rows.append(row)
    if not accts:
        lines.append("<i>none — add one below or run /seedrlogin</i>")
    rows.append([InlineKeyboardButton("➕ Add Seedr account", callback_data="sdaddacct")])
    rows.append([InlineKeyboardButton("⬅️ Back to settings", callback_data="settingsback")])
    safe_edit(app, chat_id, cq.message.id, "\n".join(lines), reply_markup=InlineKeyboardMarkup(rows))


@app.on_callback_query(filters.regex(r"^seedrmenu$"))
@guarded
def cb_seedr_menu(client, cq):
    safe_answer(cq)
    _render_seedr_settings(cq)


@app.on_callback_query(filters.regex(r"^sdmode:(auto|seedr|aria2)$"))
@guarded
def cb_seedr_mode(client, cq):
    safe_answer(cq)
    mode = cq.data.split(":", 1)[1]
    state.set_torrent_mode(cq.message.chat.id, mode)
    _render_seedr_settings(cq)


@app.on_callback_query(filters.regex(r"^sdaddacct$"))
@guarded
def cb_seedr_add_acct(client, cq):
    if config.ADMIN_ID and not _is_admin(cq.from_user):
        return safe_answer(cq, "Admin only.", show_alert=True)
    name = f"seedr{len(seedr_driver.list_account_names()) + 1}"
    safe_answer(cq, "Starting login…")
    _start_login_flow(client, cq.message.chat.id, name)


@app.on_callback_query(filters.regex(r"^sddelacct:"))
@guarded
def cb_seedr_del_acct(client, cq):
    if config.ADMIN_ID and not _is_admin(cq.from_user):
        return safe_answer(cq, "Admin only.", show_alert=True)
    name = cq.data.split(":", 1)[1]
    ok = seedr_driver.remove_account(name)
    safe_answer(cq, "🗑 Removed." if ok else "Cannot remove .env account.", show_alert=not ok)
    _render_seedr_settings(cq)


# ── /seedr — Full Seedr Account & File Manager ────────────────────────────
def _account_picker_view():
    accts = seedr_driver.list_account_names()
    lines = [f"🌱 <b>Seedr Cloud Manager</b> ({len(accts)} account{'s' if len(accts) != 1 else ''})", ""]
    rows = []
    for name in accts:
        try:
            info = seedr_driver.list_contents(name)
            free = max(0, info["space_max"] - info["space_used"])
            tr = len(info["transfers"])
            tr_txt = f" • ⏳{tr}" if tr else ""
            lines.append(
                f"• <code>{esc(name)}</code> — 🟢 <code>{fmtsz(info['space_used'])}</code> / "
                f"<code>{fmtsz(info['space_max'])}</code> (<code>{fmtsz(free)}</code> free){tr_txt}"
            )
            btn_lbl = f"📂 {name} ({fmtsz(free)} free)"
        except Exception:
            lines.append(f"• <code>{esc(name)}</code> — 🔴 offline/expired")
            btn_lbl = f"🔴 {name}"
        rows.append([
            InlineKeyboardButton(btn_lbl, callback_data=f"sdbr:{name}:0:0"),
            InlineKeyboardButton("👤 Info", callback_data=f"sdinfo:{name}"),
        ])
    rows.append([
        InlineKeyboardButton("➕ Add Account", callback_data="sdaddacct"),
        InlineKeyboardButton("⚙️ Torrent Mode", callback_data="seedrmenu"),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


@app.on_message(filters.command(["seedr", "seedrfiles"]) & Authorized)
@guarded
def cmd_seedr(client, message):
    accts = seedr_driver.list_account_names()
    if not accts:
        return message.reply_text(
            "🌱 No Seedr accounts saved. Admin can add one with <code>/seedrlogin</code> "
            "or <code>/seedrlogin email password [name]</code>."
        )
    parts = (message.text or message.caption or "").split(maxsplit=2)
    sub = parts[1].lower() if len(parts) > 1 else ""
    arg = parts[2].strip() if len(parts) > 2 else ""

    # Quick CLI: /seedr add <magnet_or_url> (or reply to a .torrent file / magnet text)
    if sub == "add":
        acct, _ = seedr_driver.pick_best_account()
        acct = acct or accts[0]
        src = arg
        tmp_torrent = None
        reply = message.reply_to_message
        if not src and reply:
            if reply.document and (reply.document.file_name or "").lower().endswith(".torrent"):
                tmp_torrent = client.download_media(
                    reply, file_name=os.path.join(config.DOWNLOAD_DIR, f"sd_{new_task_id()}.torrent")
                )
                src = tmp_torrent or ""
            else:
                src = (reply.text or reply.caption or "").strip()
        if not src:
            return message.reply_text(
                "🌱 Usage: <code>/seedr add &lt;magnet or .torrent URL&gt;</code> "
                "(or reply to a .torrent file / magnet link)."
            )
        try:
            res = seedr_driver.add_torrent_cloud(acct, src)
            kb = InlineKeyboardMarkup([[InlineKeyboardButton(f"📂 Open {acct}", callback_data=f"sdbr:{acct}:0:0")]])
            return message.reply_text(
                f"✅ Added to Seedr <code>{esc(acct)}</code>: <code>{esc(res['title'][:80])}</code>",
                reply_markup=kb,
            )
        except Exception as e:
            return message.reply_text(f"❌ Seedr add failed: <code>{esc(str(e)[:200])}</code>")
        finally:
            if tmp_torrent and os.path.exists(tmp_torrent):
                try:
                    os.remove(tmp_torrent)
                except OSError:
                    pass

    # Quick CLI: /seedr search <query>
    if sub == "search" and arg:
        acct = accts[0]
        notice = message.reply_text(f"🔍 Searching Seedr <code>{esc(acct)}</code> for <code>{esc(arg)}</code>…")
        text, kb = _search_view(acct, arg)
        return safe_edit(client, message.chat.id, notice.id, text, reply_markup=kb)

    if len(accts) == 1:
        _nav_reset(message.chat.id, accts[0])
        notice = message.reply_text(f"🌱 Opening Seedr <code>{esc(accts[0])}</code>…")
        text, kb = _browse_view(message.chat.id, accts[0], None, 0)
        return safe_edit(client, message.chat.id, notice.id, text, reply_markup=kb)

    notice = message.reply_text("🌱 Loading Seedr accounts…")
    text, kb = _account_picker_view()
    safe_edit(client, message.chat.id, notice.id, text, reply_markup=kb)


def _browse_view(chat_id, acct, folder_id=None, page=0):
    fid = None if folder_id in (None, "", "0") else str(folder_id)
    fid_str = fid or "0"
    try:
        info = seedr_driver.list_contents(acct, folder_id=fid)
    except Exception as e:
        err_text = (
            f"🌱 <b>Seedr: {esc(acct)}</b>\n\n"
            f"❌ <b>Authentication / API error:</b>\n"
            f"<code>{esc(str(e)[:200])}</code>\n\n"
            f"Run <code>/seedrlogin</code> (or <code>/seedrlogin &lt;email&gt; &lt;password&gt;</code>) "
            f"to re-authenticate this account."
        )
        rows = [[
            InlineKeyboardButton("🔄 Retry", callback_data=f"sdbr:{acct}:{fid_str}:0"),
            InlineKeyboardButton("⚙️ Settings", callback_data="seedrmenu"),
        ]]
        if seedr_driver.is_saved_account(acct):
            rows.append([InlineKeyboardButton(f"🗑 Remove {acct}", callback_data=f"sddelacct:{acct}")])
        return err_text, InlineKeyboardMarkup(rows)

    stack = _nav_get(chat_id, acct)
    crumb = " › ".join(lbl[:18] for _, lbl in stack[-3:])

    lines = [
        f"🌱 <b>Seedr: {esc(acct)}</b>",
        _storage_line(info["space_used"], info["space_max"]),
        f"📍 {esc(crumb)}",
    ]

    rows = []
    transfers = info["transfers"]
    if transfers:
        lines.append("")
        lines.append(f"<b>⏳ Active Transfers ({len(transfers)}):</b>")
        for t in transfers[:4]:
            tid = str(t.get("id"))
            pct = float(t.get("progress") or 0)
            tname = str(t.get("name") or "torrent")
            tsize = int(t.get("size") or 0)
            sz_s = f" • {fmtsz(tsize)}" if tsize else ""
            lines.append(f"• <code>{esc(tname[:40])}</code> — {pbar(pct, 8)} <b>{pct:.0f}%</b>{sz_s}")
            rows.append([InlineKeyboardButton(
                f"🛑 Cancel: {tname[:26]} ({pct:.0f}%)",
                callback_data=f"sddel:{acct}:torrent:{tid}",
            )])

    # Combine folders first, then files, and paginate cleanly
    items = []
    for fl in info["folders"]:
        fl_id = str(fl.get("id"))
        _cache_item(acct, "folder", fl_id, fl)
        items.append(("folder", fl_id, fl))
    for f in info["files"]:
        f_id = str(f.get("folder_file_id") or f.get("id"))
        _cache_item(acct, "file", f_id, f)
        items.append(("file", f_id, f))

    total = len(items)
    pages = max(1, -(-total // PER_PAGE))
    page = max(0, min(int(page or 0), pages - 1))
    chunk = items[page * PER_PAGE:(page + 1) * PER_PAGE]

    lines.append(
        f"📂 {len(info['folders'])} folder(s) • 📄 {len(info['files'])} file(s)"
        + (f" — page {page + 1}/{pages}" if pages > 1 else "")
    )
    if not items and not transfers:
        lines.append("\n<i>Empty folder.</i>")

    for kind, iid, obj in chunk:
        name = str(obj.get("name") or iid)
        sz = fmtsz(int(obj.get("size") or 0))
        if kind == "folder":
            rows.append([
                InlineKeyboardButton(f"📁 {name[:26]} ({sz})", callback_data=f"sdopen:{acct}:{iid}"),
                InlineKeyboardButton("⚙️", callback_data=f"sdfinfo:{acct}:{iid}"),
                InlineKeyboardButton("🗑", callback_data=f"sddel:{acct}:folder:{iid}"),
            ])
        else:
            rows.append([
                InlineKeyboardButton(f"📄 {name[:24]} ({sz})", callback_data=f"sdfile:{acct}:{iid}"),
                InlineKeyboardButton("⬇️", callback_data=f"sdl:{acct}:{iid}"),
                InlineKeyboardButton("☁️", callback_data=f"sdm:{acct}:{iid}"),
                InlineKeyboardButton("🗑", callback_data=f"sddel:{acct}:file:{iid}"),
            ])

    if pages > 1:
        nav_pg = []
        if page > 0:
            nav_pg.append(InlineKeyboardButton("◀ Prev", callback_data=f"sdbr:{acct}:{fid_str}:{page - 1}"))
        nav_pg.append(InlineKeyboardButton(f"{page + 1}/{pages}", callback_data="sdnoop"))
        if page < pages - 1:
            nav_pg.append(InlineKeyboardButton("Next ▶", callback_data=f"sdbr:{acct}:{fid_str}:{page + 1}"))
        rows.append(nav_pg)

    # Full management controls
    rows.append([
        InlineKeyboardButton("➕ Add Magnet", callback_data=f"sdadd:{acct}:{fid_str}"),
        InlineKeyboardButton("📁 New Folder", callback_data=f"sdmkdir:{acct}:{fid_str}"),
        InlineKeyboardButton("🔍 Search", callback_data=f"sdsearch:{acct}"),
    ])
    rows.append([
        InlineKeyboardButton("👤 Account", callback_data=f"sdinfo:{acct}"),
        InlineKeyboardButton("🧹 Clear All", callback_data=f"sdclear:{acct}"),
        InlineKeyboardButton("🔄 Refresh", callback_data=f"sdbr:{acct}:{fid_str}:{page}"),
    ])

    bottom = []
    if fid:
        bottom.append(InlineKeyboardButton("⬆️ Up", callback_data=f"sdup:{acct}"))
        bottom.append(InlineKeyboardButton("🏠 Root", callback_data=f"sdroot:{acct}"))
    if len(seedr_driver.list_account_names()) > 1:
        bottom.append(InlineKeyboardButton("🔀 Accounts", callback_data="sdaccts"))
    if bottom:
        rows.append(bottom)

    return "\n".join(lines), InlineKeyboardMarkup(rows)


def _search_view(acct, query):
    try:
        res = seedr_driver.search_files(acct, query)
    except Exception as e:
        return (
            f"🔍 <b>Seedr Search ({esc(acct)})</b>\n❌ <code>{esc(str(e)[:200])}</code>",
            InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data=f"sdbr:{acct}:0:0")]]),
        )
    folders = res.get("folders") or []
    files = res.get("files") or []
    lines = [
        f"🔍 <b>Seedr Search:</b> <code>{esc(query)}</code> ({esc(acct)})",
        f"Found {len(folders)} folder(s), {len(files)} file(s)",
    ]
    rows = []
    for fl in folders[:8]:
        fl_id = str(fl.get("id"))
        _cache_item(acct, "folder", fl_id, fl)
        name = str(fl.get("name") or fl_id)
        rows.append([
            InlineKeyboardButton(f"📁 {name[:26]}", callback_data=f"sdopen:{acct}:{fl_id}"),
            InlineKeyboardButton("⚙️", callback_data=f"sdfinfo:{acct}:{fl_id}"),
        ])
    for f in files[:10]:
        f_id = str(f.get("folder_file_id") or f.get("id"))
        _cache_item(acct, "file", f_id, f)
        name = str(f.get("name") or f_id)
        sz = fmtsz(int(f.get("size") or 0))
        rows.append([
            InlineKeyboardButton(f"📄 {name[:24]} ({sz})", callback_data=f"sdfile:{acct}:{f_id}"),
            InlineKeyboardButton("⬇️", callback_data=f"sdl:{acct}:{f_id}"),
            InlineKeyboardButton("☁️", callback_data=f"sdm:{acct}:{f_id}"),
        ])
    if not rows:
        lines.append("\n<i>No matches found.</i>")
    rows.append([
        InlineKeyboardButton("🔍 New Search", callback_data=f"sdsearch:{acct}"),
        InlineKeyboardButton("⬅️ Back to Root", callback_data=f"sdbr:{acct}:0:0"),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


# ── Callbacks: Navigation & Browsing ──────────────────────────────────────
@app.on_callback_query(filters.regex(r"^sdnoop$"))
@guarded
def cb_seedr_noop(client, cq):
    safe_answer(cq)


@app.on_callback_query(filters.regex(r"^sdaccts$"))
@guarded
def cb_seedr_accts(client, cq):
    safe_answer(cq)
    text, kb = _account_picker_view()
    safe_edit(app, cq.message.chat.id, cq.message.id, text, reply_markup=kb)


@app.on_callback_query(filters.regex(r"^sdbr:"))
@guarded
def cb_seedr_browse(client, cq):
    safe_answer(cq)
    parts = cq.data.split(":")
    acct = parts[1]
    fid = parts[2] if len(parts) > 2 else "0"
    page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
    if fid in ("", "0"):
        _nav_reset(cq.message.chat.id, acct)
    text, kb = _browse_view(cq.message.chat.id, acct, fid, page)
    safe_edit(app, cq.message.chat.id, cq.message.id, text, reply_markup=kb)


@app.on_callback_query(filters.regex(r"^sdopen:"))
@guarded
def cb_seedr_open_folder(client, cq):
    safe_answer(cq)
    _, acct, fid = cq.data.split(":", 2)
    cached = _sd_item_cache.get((acct, "folder", fid)) or {}
    fname = str(cached.get("name") or f"Folder {fid}")
    _nav_push(cq.message.chat.id, acct, fid, fname)
    text, kb = _browse_view(cq.message.chat.id, acct, fid, 0)
    safe_edit(app, cq.message.chat.id, cq.message.id, text, reply_markup=kb)


@app.on_callback_query(filters.regex(r"^sdup:"))
@guarded
def cb_seedr_up(client, cq):
    safe_answer(cq)
    acct = cq.data.split(":", 1)[1]
    fid = _nav_pop(cq.message.chat.id, acct)
    text, kb = _browse_view(cq.message.chat.id, acct, fid, 0)
    safe_edit(app, cq.message.chat.id, cq.message.id, text, reply_markup=kb)


@app.on_callback_query(filters.regex(r"^sdroot:"))
@guarded
def cb_seedr_root(client, cq):
    safe_answer(cq)
    acct = cq.data.split(":", 1)[1]
    _nav_reset(cq.message.chat.id, acct)
    text, kb = _browse_view(cq.message.chat.id, acct, None, 0)
    safe_edit(app, cq.message.chat.id, cq.message.id, text, reply_markup=kb)


# ── Callbacks: File & Folder Detail Cards ─────────────────────────────────
@app.on_callback_query(filters.regex(r"^sdfile:"))
@guarded
def cb_seedr_file_detail(client, cq):
    safe_answer(cq)
    _, acct, fid = cq.data.split(":", 2)
    cur_fid = _nav_cur(cq.message.chat.id, acct) or "0"
    item = _sd_item_cache.get((acct, "file", fid)) or {}
    name = str(item.get("name") or f"file_{fid}")
    size = fmtsz(int(item.get("size") or 0))
    text = f"📄 <b>{esc(name)}</b>\n📦 <code>{size}</code>\n🌱 Account: <code>{esc(acct)}</code>"
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("⬇️ Leech → Telegram", callback_data=f"sdl:{acct}:{fid}"),
         InlineKeyboardButton("☁️ Mirror → Drive", callback_data=f"sdm:{acct}:{fid}")],
        [InlineKeyboardButton("🔗 Direct Link", callback_data=f"sdurl:{acct}:{fid}"),
         InlineKeyboardButton("✏️ Rename", callback_data=f"sdren:{acct}:file:{fid}")],
        [InlineKeyboardButton("🗑 Delete", callback_data=f"sddel:{acct}:file:{fid}"),
         InlineKeyboardButton("⬅️ Back", callback_data=f"sdbr:{acct}:{cur_fid}:0")],
    ])
    safe_edit(app, cq.message.chat.id, cq.message.id, text, reply_markup=kb)


@app.on_callback_query(filters.regex(r"^sdfinfo:"))
@guarded
def cb_seedr_folder_detail(client, cq):
    safe_answer(cq)
    _, acct, fid = cq.data.split(":", 2)
    cur_fid = _nav_cur(cq.message.chat.id, acct) or "0"
    item = _sd_item_cache.get((acct, "folder", fid)) or {}
    name = str(item.get("name") or f"folder_{fid}")
    size = fmtsz(int(item.get("size") or 0))
    text = f"📁 <b>{esc(name)}</b>\n📦 <code>{size}</code>\n🌱 Account: <code>{esc(acct)}</code>"
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("📂 Open Folder", callback_data=f"sdopen:{acct}:{fid}")],
        [InlineKeyboardButton("📦 Zip → Telegram", callback_data=f"sdzl:{acct}:{fid}"),
         InlineKeyboardButton("☁️ Zip → Drive", callback_data=f"sdzm:{acct}:{fid}")],
        [InlineKeyboardButton("🔗 Folder Zip Link", callback_data=f"sdzurl:{acct}:{fid}"),
         InlineKeyboardButton("✏️ Rename", callback_data=f"sdren:{acct}:folder:{fid}")],
        [InlineKeyboardButton("🗑 Delete Folder", callback_data=f"sddel:{acct}:folder:{fid}"),
         InlineKeyboardButton("⬅️ Back", callback_data=f"sdbr:{acct}:{cur_fid}:0")],
    ])
    safe_edit(app, cq.message.chat.id, cq.message.id, text, reply_markup=kb)


# ── Callbacks: Account Info, Token Export, Clear All ──────────────────────
@app.on_callback_query(filters.regex(r"^sdinfo:"))
@guarded
def cb_seedr_account_info(client, cq):
    safe_answer(cq)
    acct = cq.data.split(":", 1)[1]
    try:
        info = seedr_driver.get_account_info(acct)
        lines = [
            f"👤 <b>Seedr Account: {esc(acct)}</b>",
            f"• <b>Username:</b> <code>{esc(info['username'])}</code>",
            f"• <b>Email:</b> <code>{esc(info['email'])}</code>",
            f"• <b>Plan:</b> <code>{esc(info['package'])}</code>"
            + (f" • Invites: <code>{info['invites']}</code>" if info["invites"] else ""),
            "",
            _storage_line(info["space_used"], info["space_max"]),
            f"📂 {info['folders']} folder(s) • 📄 {info['files']} file(s) • ⏳ {info['transfers']} transfer(s)",
        ]
    except Exception as e:
        lines = [f"👤 <b>Seedr Account: {esc(acct)}</b>", f"❌ <code>{esc(str(e)[:200])}</code>"]

    rows = [
        [InlineKeyboardButton("📂 Browse Files", callback_data=f"sdbr:{acct}:0:0"),
         InlineKeyboardButton("🧹 Clear All", callback_data=f"sdclear:{acct}")],
    ]
    if _is_admin(cq.from_user):
        admin_row = [InlineKeyboardButton("🔑 Export Token", callback_data=f"sdtok:{acct}")]
        if seedr_driver.is_saved_account(acct):
            admin_row.append(InlineKeyboardButton("🗑 Remove Account", callback_data=f"sddelacct:{acct}"))
        rows.append(admin_row)
    rows.append([InlineKeyboardButton("⚙️ Torrent Settings", callback_data="seedrmenu")])
    safe_edit(app, cq.message.chat.id, cq.message.id, "\n".join(lines), reply_markup=InlineKeyboardMarkup(rows))


@app.on_callback_query(filters.regex(r"^sdtok:"))
@guarded
def cb_seedr_export_token(client, cq):
    if not _is_admin(cq.from_user):
        return safe_answer(cq, "Admin only.", show_alert=True)
    if cq.message.chat.type != enums.ChatType.PRIVATE:
        return safe_answer(cq, "Open /seedr in a private chat with me to export tokens.", show_alert=True)
    acct = cq.data.split(":", 1)[1]
    tok = seedr_driver.get_token_string(acct)
    if not tok:
        return safe_answer(cq, "Token not found.", show_alert=True)
    safe_answer(cq, "Token sent below")
    client.send_message(
        cq.message.chat.id,
        f"🔑 <b>Seedr token for <code>{esc(acct)}</code></b> (keep private):\n<code>{esc(tok)}</code>",
    )


@app.on_callback_query(filters.regex(r"^sdclear:"))
@guarded
def cb_seedr_clear_confirm(client, cq):
    safe_answer(cq)
    acct = cq.data.split(":", 1)[1]
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Yes, wipe everything", callback_data=f"sdclearok:{acct}"),
        InlineKeyboardButton("❌ Cancel", callback_data=f"sdbr:{acct}:0:0"),
    ]])
    safe_edit(
        app, cq.message.chat.id, cq.message.id,
        f"🧹 <b>Clear Seedr account <code>{esc(acct)}</code>?</b>\n"
        f"This deletes ALL files, folders, and active transfers on this account.",
        reply_markup=kb,
    )


@app.on_callback_query(filters.regex(r"^sdclearok:"))
@guarded
def cb_seedr_clear_exec(client, cq):
    safe_answer(cq, "Clearing account…")
    acct = cq.data.split(":", 1)[1]
    try:
        c = seedr_driver.clear_account(acct)
        _nav_reset(cq.message.chat.id, acct)
        text, kb = _browse_view(cq.message.chat.id, acct, None, 0)
        banner = (
            f"🧹 Cleared {c['folders']} folder(s), {c['files']} file(s), "
            f"{c['transfers']} transfer(s).\n\n"
        )
        safe_edit(app, cq.message.chat.id, cq.message.id, banner + text, reply_markup=kb)
    except Exception as e:
        safe_edit(app, cq.message.chat.id, cq.message.id, f"❌ Clear failed: <code>{esc(str(e)[:200])}</code>")


# ── Callbacks: Add Magnet, New Folder, Rename, Search ─────────────────────
@app.on_callback_query(filters.regex(r"^sdadd:"))
@guarded
def cb_seedr_add_prompt(client, cq):
    safe_answer(cq)
    _, acct, fid = cq.data.split(":", 2)
    state.set_awaiting_input(cq.message.chat.id, ("seedr_add", acct), (fid, cq.message.id))
    safe_edit(
        app, cq.message.chat.id, cq.message.id,
        f"➕ <b>Add to Seedr (<code>{esc(acct)}</code>)</b>\n\n"
        f"Reply with a <b>magnet link</b> or <b>.torrent URL</b> (within 2 min).\n"
        f"<i>Or run <code>/seedr add &lt;magnet&gt;</code> anytime.</i>",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Cancel", callback_data=f"sdbr:{acct}:{fid}:0")]]),
    )


@app.on_callback_query(filters.regex(r"^sdmkdir:"))
@guarded
def cb_seedr_mkdir_prompt(client, cq):
    safe_answer(cq)
    _, acct, fid = cq.data.split(":", 2)
    state.set_awaiting_input(cq.message.chat.id, ("seedr_mkdir", acct), (fid, cq.message.id))
    safe_edit(
        app, cq.message.chat.id, cq.message.id,
        f"📁 <b>New Folder in Seedr (<code>{esc(acct)}</code>)</b>\n\n"
        f"Reply with the folder name (within 2 min).",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Cancel", callback_data=f"sdbr:{acct}:{fid}:0")]]),
    )


@app.on_callback_query(filters.regex(r"^sdren:"))
@guarded
def cb_seedr_rename_prompt(client, cq):
    safe_answer(cq)
    _, acct, kind, iid = cq.data.split(":", 3)
    cur_fid = _nav_cur(cq.message.chat.id, acct) or "0"
    state.set_awaiting_input(cq.message.chat.id, ("seedr_rename", acct, kind, iid), (cur_fid, cq.message.id))
    safe_edit(
        app, cq.message.chat.id, cq.message.id,
        f"✏️ <b>Rename {esc(kind)} in Seedr (<code>{esc(acct)}</code>)</b>\n\n"
        f"Reply with the new name (within 2 min).",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Cancel", callback_data=f"sdbr:{acct}:{cur_fid}:0")]]),
    )


@app.on_callback_query(filters.regex(r"^sdsearch:"))
@guarded
def cb_seedr_search_prompt(client, cq):
    safe_answer(cq)
    acct = cq.data.split(":", 1)[1]
    cur_fid = _nav_cur(cq.message.chat.id, acct) or "0"
    state.set_awaiting_input(cq.message.chat.id, ("seedr_search", acct), (cur_fid, cq.message.id))
    safe_edit(
        app, cq.message.chat.id, cq.message.id,
        f"🔍 <b>Search Seedr (<code>{esc(acct)}</code>)</b>\n\n"
        f"Reply with your search query (within 2 min).",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Cancel", callback_data=f"sdbr:{acct}:{cur_fid}:0")]]),
    )


def handle_seedr_text_input(client, message, kind, target):
    """Consumes pending text replies from auto_leech for Seedr actions."""
    chat_id = message.chat.id
    text_in = (message.text or "").strip()
    if not text_in:
        return message.reply_text("⚠️ Empty input — cancelled.")
    action = kind[0]
    acct = kind[1]
    fid, browser_msg_id = target if isinstance(target, tuple) else ("0", None)

    if action == "seedr_add":
        try:
            res = seedr_driver.add_torrent_cloud(acct, text_in, folder_id=fid)
            kb = InlineKeyboardMarkup([[InlineKeyboardButton(f"📂 Open {acct}", callback_data=f"sdbr:{acct}:{fid}:0")]])
            return message.reply_text(
                f"✅ Added to Seedr <code>{esc(acct)}</code>: <code>{esc(res['title'][:80])}</code>",
                reply_markup=kb,
            )
        except Exception as e:
            return message.reply_text(f"❌ Seedr add failed: <code>{esc(str(e)[:200])}</code>")

    if action == "seedr_mkdir":
        try:
            seedr_driver.create_folder(acct, text_in)
            kb = InlineKeyboardMarkup([[InlineKeyboardButton(f"📂 Open {acct}", callback_data=f"sdbr:{acct}:{fid}:0")]])
            return message.reply_text(
                f"✅ Created folder <code>{esc(text_in)}</code> in <code>{esc(acct)}</code>.",
                reply_markup=kb,
            )
        except Exception as e:
            return message.reply_text(f"❌ Couldn't create folder: <code>{esc(str(e)[:200])}</code>")

    if action == "seedr_rename":
        _, _, item_kind, item_id = kind
        try:
            seedr_driver.rename_item(acct, item_kind, item_id, text_in)
            kb = InlineKeyboardMarkup([[InlineKeyboardButton(f"📂 Back to {acct}", callback_data=f"sdbr:{acct}:{fid}:0")]])
            return message.reply_text(
                f"✅ Renamed {esc(item_kind)} to <code>{esc(text_in)}</code>.",
                reply_markup=kb,
            )
        except Exception as e:
            return message.reply_text(f"❌ Rename failed: <code>{esc(str(e)[:200])}</code>")

    if action == "seedr_search":
        res_text, kb = _search_view(acct, text_in)
        if browser_msg_id:
            return safe_edit(client, chat_id, browser_msg_id, res_text, reply_markup=kb)
        return message.reply_text(res_text, reply_markup=kb)


# ── Callbacks: Links, Delete, Leech/Mirror File & Folder ZIP ──────────────
@app.on_callback_query(filters.regex(r"^sdurl:"))
@guarded
def cb_seedr_url(client, cq):
    safe_answer(cq, "Fetching link…")
    _, acct, fid = cq.data.split(":", 2)
    url, name = seedr_driver.fetch_file_url(acct, fid)
    if not url:
        return client.send_message(cq.message.chat.id, "❌ Couldn't fetch direct link.", reply_to_message_id=cq.message.id)
    client.send_message(cq.message.chat.id, f"🔗 <b>{esc(name)}</b>\n{url}", reply_to_message_id=cq.message.id)


@app.on_callback_query(filters.regex(r"^sdzurl:"))
@guarded
def cb_seedr_folder_zip_url(client, cq):
    safe_answer(cq, "Creating folder archive…")
    _, acct, fid = cq.data.split(":", 2)
    url = seedr_driver.fetch_folder_archive_url(acct, fid)
    if not url:
        return client.send_message(cq.message.chat.id, "❌ Couldn't create folder ZIP link.", reply_to_message_id=cq.message.id)
    item = _sd_item_cache.get((acct, "folder", fid)) or {}
    name = str(item.get("name") or f"folder_{fid}")
    client.send_message(cq.message.chat.id, f"📦 <b>{esc(name)}.zip</b>\n{url}", reply_to_message_id=cq.message.id)


@app.on_callback_query(filters.regex(r"^sddel:"))
@guarded
def cb_seedr_delete(client, cq):
    _, acct, kind, item_id = cq.data.split(":", 3)
    try:
        seedr_driver.delete_item(acct, kind, item_id)
        safe_answer(cq, "🗑 Deleted.")
    except Exception as e:
        return safe_answer(cq, f"❌ {str(e)[:120]}", show_alert=True)
    cur_fid = _nav_cur(cq.message.chat.id, acct)
    if kind == "folder" and cur_fid == item_id:
        cur_fid = _nav_pop(cq.message.chat.id, acct)
    text, kb = _browse_view(cq.message.chat.id, acct, cur_fid, 0)
    safe_edit(app, cq.message.chat.id, cq.message.id, text, reply_markup=kb)


@app.on_callback_query(filters.regex(r"^(sdl|sdm|sdzl|sdzm):"))
@guarded
def cb_seedr_fetch(client, cq):
    action, acct, fid = cq.data.split(":", 2)
    dest = "drive" if action in ("sdm", "sdzm") else "telegram"
    is_zip = action in ("sdzl", "sdzm")
    if dest == "drive" and not drive.enabled():
        return safe_answer(cq, "Drive isn't configured.", show_alert=True)
    safe_answer(cq, f"Preparing → {dest}…")
    if is_zip:
        url = seedr_driver.fetch_folder_archive_url(acct, fid)
        item = _sd_item_cache.get((acct, "folder", fid)) or {}
        rename = str(item.get("name") or f"folder_{fid}") + ".zip"
    else:
        url, rename = seedr_driver.fetch_file_url(acct, fid)
    if not url:
        return client.send_message(cq.message.chat.id, "❌ Couldn't get Seedr download URL.", reply_to_message_id=cq.message.id)
    from .handlers_core import queue_leech_job
    queue_leech_job(client, cq.message, url, dest, rename=rename)
