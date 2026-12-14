"""Seedr account login, settings management, and cloud file browser."""
import threading
import time

from pyrogram import filters
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from . import config, state, drive, seedr_driver, log
from .core import app
from .handlers_core import Authorized, AdminOnly, cancel_kb
from .utils import esc, fmtsz, guarded, safe_edit, safe_answer, new_task_id

logger = log.get(__name__)

_pending_logins = {}  # token -> {"device_code", "name", "chat_id", "msg_id", "ts"}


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
        f"<i>Saved to Drive (AzBotData/seedr_tokens.json) so you only log in once.</i>"
    )
    msg = reply_msg.reply_text(text, reply_markup=kb, disable_web_page_preview=True) if reply_msg \
        else client.send_message(chat_id, text, reply_markup=kb, disable_web_page_preview=True)
    now = time.time()
    for _k in [k for k, v in list(_pending_logins.items()) if now - v.get("ts", 0) > 1800]:
        _pending_logins.pop(_k, None)
    _pending_logins[tok] = {
        "device_code": info["device_code"], "name": name,
        "chat_id": chat_id, "msg_id": msg.id, "ts": now,
    }


@app.on_callback_query(filters.regex(r"^sdloginok:"))
@guarded
def cb_seedr_login_ok(client, cq):
    tok = cq.data.split(":", 1)[1]
    sess = _pending_logins.get(tok)
    if not sess:
        return cq.answer("Login session expired — run /seedrlogin again.", show_alert=True)
    cq.answer("Checking with Seedr…")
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
    _pending_logins.pop(tok, None)
    safe_edit(cq, f"✅ Seedr account <code>{esc(saved)}</code> saved and mirrored to Drive.")


@app.on_callback_query(filters.regex(r"^sdlogincancel:"))
@guarded
def cb_seedr_login_cancel(client, cq):
    tok = cq.data.split(":", 1)[1]
    _pending_logins.pop(tok, None)
    cq.answer("Cancelled")
    safe_edit(cq, "🛑 Seedr login cancelled.")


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
            usage = f"🟢 {fmtsz(info['space_used'])} / {fmtsz(info['space_max'])} ({fmtsz(free)} free)"
        except Exception:
            usage = "🔴 offline/expired"
        lines.append(f"• <code>{esc(name)}</code> — {usage}")
        row = [InlineKeyboardButton(f"📂 {name}", callback_data=f"sdbr:{name}:0")]
        if seedr_driver.is_saved_account(name):
            row.append(InlineKeyboardButton("🗑", callback_data=f"sddelacct:{name}"))
        rows.append(row)
    if not accts:
        lines.append("<i>none — add one below or run /seedrlogin</i>")
    rows.append([InlineKeyboardButton("➕ Add Seedr account", callback_data="sdaddacct")])
    rows.append([InlineKeyboardButton("⬅️ Back to settings", callback_data="settingsback")])
    safe_edit(app, cq.message.chat.id, cq.message.id, "\n".join(lines), reply_markup=InlineKeyboardMarkup(rows))
    safe_answer(cq)


@app.on_callback_query(filters.regex(r"^seedrmenu$"))
@guarded
def cb_seedr_menu(client, cq):
    _render_seedr_settings(cq)


@app.on_callback_query(filters.regex(r"^sdmode:(auto|seedr|aria2)$"))
@guarded
def cb_seedr_mode(client, cq):
    mode = cq.data.split(":", 1)[1]
    state.set_torrent_mode(cq.message.chat.id, mode)
    _render_seedr_settings(cq)


@app.on_callback_query(filters.regex(r"^sdaddacct$"))
@guarded
def cb_seedr_add_acct(client, cq):
    if config.ADMIN_ID and (not cq.from_user or str(cq.from_user.id) != config.ADMIN_ID):
        return cq.answer("Admin only.", show_alert=True)
    name = f"seedr{len(seedr_driver.list_account_names()) + 1}"
    cq.answer("Starting login…")
    _start_login_flow(client, cq.message.chat.id, name)


@app.on_callback_query(filters.regex(r"^sddelacct:"))
@guarded
def cb_seedr_del_acct(client, cq):
    if config.ADMIN_ID and (not cq.from_user or str(cq.from_user.id) != config.ADMIN_ID):
        return cq.answer("Admin only.", show_alert=True)
    name = cq.data.split(":", 1)[1]
    ok = seedr_driver.remove_account(name)
    cq.answer("🗑 Removed." if ok else "Cannot remove .env account.", show_alert=not ok)
    _render_seedr_settings(cq)


# ── /seedr — Browse & manage Seedr account files ──────────────────────────
@app.on_message(filters.command(["seedr", "seedrfiles"]) & Authorized)
@guarded
def cmd_seedr(client, message):
    accts = seedr_driver.list_account_names()
    if not accts:
        return message.reply_text("🌱 No Seedr accounts saved. Admin can add one with <code>/seedrlogin</code>.")
    if len(accts) == 1:
        text, kb = _browse_view(accts[0], None)
        return message.reply_text(text, reply_markup=kb)
    rows = [[InlineKeyboardButton(f"📂 {a}", callback_data=f"sdbr:{a}:0")] for a in accts]
    message.reply_text("🌱 <b>Choose a Seedr account to manage:</b>", reply_markup=InlineKeyboardMarkup(rows))


def _browse_view(acct, folder_id=None):
    fid = None if folder_id in (None, "", "0") else str(folder_id)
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
            InlineKeyboardButton("🔄 Retry", callback_data=f"sdbr:{acct}:{fid or 0}"),
            InlineKeyboardButton("⚙️ Settings", callback_data="seedrmenu"),
        ]]
        if seedr_driver.is_saved_account(acct):
            rows.append([InlineKeyboardButton(f"🗑 Remove {acct}", callback_data=f"sddelacct:{acct}")])
        return err_text, InlineKeyboardMarkup(rows)
    lines = [
        f"🌱 <b>Seedr: {esc(acct)}</b>",
        f"💾 <code>{fmtsz(info['space_used'])}</code> / <code>{fmtsz(info['space_max'])}</code>",
        "",
    ]
    rows = []
    for t in info["transfers"][:5]:
        tid = str(t.get("id"))
        pct = float(t.get("progress") or 0)
        lines.append(f"⏳ <code>{esc(str(t.get('name', 'torrent'))[:45])}</code> ({pct:.0f}%)")
        rows.append([InlineKeyboardButton(f"🗑 Stop {str(t.get('name', 'torrent'))[:22]}", callback_data=f"sddel:{acct}:torrent:{tid}")])
    for fl in info["folders"][:15]:
        fl_id = str(fl.get("id"))
        fl_name = str(fl.get("name") or fl_id)
        rows.append([
            InlineKeyboardButton(f"📁 {fl_name[:28]} ({fmtsz(fl.get('size', 0))})", callback_data=f"sdbr:{acct}:{fl_id}"),
            InlineKeyboardButton("🗑", callback_data=f"sddel:{acct}:folder:{fl_id}"),
        ])
    for f in info["files"][:15]:
        f_id = str(f.get("folder_file_id") or f.get("id"))
        f_name = str(f.get("name") or f_id)
        rows.append([
            InlineKeyboardButton(f"📄 {f_name[:24]} ({fmtsz(f.get('size', 0))})", callback_data=f"sdl:{acct}:{f_id}"),
            InlineKeyboardButton("☁️", callback_data=f"sdm:{acct}:{f_id}"),
            InlineKeyboardButton("🔗", callback_data=f"sdurl:{acct}:{f_id}"),
            InlineKeyboardButton("🗑", callback_data=f"sddel:{acct}:file:{f_id}"),
        ])
    if not (info["folders"] or info["files"] or info["transfers"]):
        lines.append("<i>Empty folder.</i>")
    nav = []
    if fid:
        nav.append(InlineKeyboardButton("⬆️ Root", callback_data=f"sdbr:{acct}:0"))
    nav.append(InlineKeyboardButton("🔄 Refresh", callback_data=f"sdbr:{acct}:{fid or 0}"))
    rows.append(nav)
    return "\n".join(lines), InlineKeyboardMarkup(rows)


@app.on_callback_query(filters.regex(r"^sdbr:"))
@guarded
def cb_seedr_browse(client, cq):
    safe_answer(cq)
    _, acct, fid = cq.data.split(":", 2)
    text, kb = _browse_view(acct, fid)
    safe_edit(app, cq.message.chat.id, cq.message.id, text, reply_markup=kb)


@app.on_callback_query(filters.regex(r"^sdurl:"))
@guarded
def cb_seedr_url(client, cq):
    _, acct, fid = cq.data.split(":", 2)
    url, name = seedr_driver.fetch_file_url(acct, fid)
    if not url:
        return cq.answer("Couldn't fetch direct link.", show_alert=True)
    cq.answer("Link sent")
    client.send_message(cq.message.chat.id, f"🔗 <b>{esc(name)}</b>\n{url}", reply_to_message_id=cq.message.id)


@app.on_callback_query(filters.regex(r"^sddel:"))
@guarded
def cb_seedr_delete(client, cq):
    _, acct, kind, item_id = cq.data.split(":", 3)
    try:
        seedr_driver.delete_item(acct, kind, item_id)
        cq.answer("🗑 Deleted.")
    except Exception as e:
        return cq.answer(f"❌ {str(e)[:120]}", show_alert=True)
    text, kb = _browse_view(acct, None)
    safe_edit(cq, text, reply_markup=kb)


@app.on_callback_query(filters.regex(r"^(sdl|sdm):"))
@guarded
def cb_seedr_fetch(client, cq):
    action, acct, fid = cq.data.split(":", 2)
    dest = "drive" if action == "sdm" else "telegram"
    if dest == "drive" and not drive.enabled():
        return cq.answer("Drive isn't configured.", show_alert=True)
    url, name = seedr_driver.fetch_file_url(acct, fid)
    if not url:
        return cq.answer("Couldn't get Seedr file URL.", show_alert=True)
    cq.answer(f"Queued → {dest}")
    from .handlers_core import queue_leech_job
    queue_leech_job(client, cq.message, url, dest)
