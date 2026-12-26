import os, re, shutil, time
from urllib.parse import urlparse

from pyrogram import filters, enums
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton, Message

from . import config, state, engine, uploader, drive, log, ui
from .core import app
from .utils import (new_task_id, throttled_edit, fmtsz, fix_unknown_ext, cancel_kb, bar,
                    smooth_speed, autoclean_if_enabled, guarded, safe_edit, safe_answer, esc, fmt_time,
                    file_anchor, done_kb as mk_kb, progress_line)
from .dispatcher import LiveDispatcher

logger = log.get(__name__)

URL_RE = config.URL_RE


def _auth_gate(_, __, message: Message):
    return bool(message.from_user) and state.is_authorized(message.from_user.id)

Authorized = filters.create(_auth_gate)


def _admin_gate(_, __, message: Message):
    return bool(message.from_user) and str(message.from_user.id) == config.ADMIN_ID

AdminOnly = filters.create(_admin_gate)


def _is_admin(user):
    return bool(user) and str(user.id) == config.ADMIN_ID


def _not_command(_, __, message: Message):
    return not (message.text or "").startswith("/")

NotCommand = filters.create(_not_command)


# ── Authorization gate for EVERY inline-button tap ──────────────────────
# Message handlers are all behind `Authorized`, but callback handlers were
# not: in a group, any member who can SEE the bot's cards could tap
# 🗑 Delete (Drive files), 🌐 Make public, ⚙️ settings, cookie/account
# management, 🛑 Stop on someone else's job, and so on. This one handler runs
# in group -1 (before every normal handler) and swallows taps from users who
# aren't allowed, so no individual callback needs its own check. The /help
# menu stays public, exactly like the /help command itself.
@app.on_callback_query(group=-1)
async def _callback_auth_gate(client, cq):
    data = cq.data or ""
    if isinstance(data, bytes):
        data = data.decode("utf-8", "ignore")
    if data.startswith("help:"):
        return
    user = cq.from_user
    if user and state.is_authorized(user.id):
        return
    try:
        await cq.answer("🚫 You're not authorized to use this bot.", show_alert=True)
    except Exception:
        pass
    cq.stop_propagation()


def _host_of(url):
    try:
        h = urlparse(url).netloc.lower()
        return h[4:] if h.startswith("www.") else h
    except Exception:
        return ""


# ── Basic commands ────────────────────────────────────────────────────

@app.on_message(filters.command("start") & filters.private)
@guarded
def cmd_start(client, message):
    render_help(message.chat.id, is_admin=_is_admin(message.from_user))


@app.on_message(filters.command(["id", "whoami"]))
@guarded
def cmd_id(client, message):
    # Public on purpose: it's how a not-yet-allowed user tells the admin
    # their id, so it must answer before Authorized kicks in.
    u = message.from_user
    uid_str = str(u.id) if u else "anonymous"
    allowed = bool(u) and state.is_authorized(u.id)
    message.reply_text(
        f"🆔 Your id: <code>{uid_str}</code>\n"
        f"This chat: <code>{message.chat.id}</code>\n"
        f"Access: <b>{'✅ allowed' if allowed else '🚫 not allowed yet'}</b>")


@app.on_message(filters.command("help"))
@guarded
def cmd_help(client, message):
    # /help (unlike /start) isn't private-only, so it can be typed inside a
    # forum-group topic. Thread the reply to message.id — WZML-X-style
    # anchoring — so it lands in the same topic instead of the group's
    # General topic (this Pyrogram fork has no message_thread_id param, so
    # replying to something already in the topic is the only way to land
    # there).
    reply_to = message.id if message.chat.type != enums.ChatType.PRIVATE else None
    render_help(message.chat.id, reply_to=reply_to, is_admin=_is_admin(message.from_user))


@app.on_callback_query(filters.regex(r"^uiclose$"))
@guarded
def cb_ui_close(client, cq):
    safe_answer(cq)
    try:
        cq.message.delete()
    except Exception:
        pass


def render_help(chat_id, msg_id=None, reply_to=None, is_admin=None):
    show_admin = is_admin is not False
    ckind, ctarget = state.get_cloud_target(chat_id)
    cloud_lbl = f"rclone:{ctarget}" if ckind == "rclone" else (ctarget or "not set")
    ck_path = state.resolve_cookie_path(chat_id)
    ck_lbl = os.path.basename(ck_path) if ck_path else "off"
    tmode = state.get_torrent_mode(chat_id).upper()
    with state.jobs_lock:
        n_jobs = len(state.ACTIVE_JOBS)

    status_rows = [
        ("☁️ <b>Cloud</b>", f"<code>{esc(cloud_lbl)}</code>"),
        ("🍪 <b>Cookies</b>", f"<code>{esc(ck_lbl)}</code>"),
        ("🧲 <b>Torrent</b>", f"<code>{esc(tmode)}</code>"),
        ("⚙️ <b>Active</b>", f"<code>{n_jobs}</code> job(s)"),
    ]
    text = (
        ui.card("⚡ AzLeechBot — Command Center", status_rows, quote_rows=True)
        + "\n\n<b>Quick Commands</b>\n"
        "├ <b>Auto-Leech:</b> Paste any link or magnet directly\n"
        "├ <code>/l</code> · <code>/m</code> — Leech to Telegram / Mirror to Cloud\n"
        "├ <code>/zl</code> · <code>/zm</code> — Zip first, then deliver\n"
        "└ <b>Power Syntax:</b> <code>/m &lt;url&gt; | Name #Folder -s 500m</code>"
    )
    rows = [
        [InlineKeyboardButton("⬇️ Downloads", callback_data="help:dl"),
         InlineKeyboardButton("🗃 Zip & Unpack", callback_data="help:zip")],
        [InlineKeyboardButton("📷 Instagram", callback_data="help:ig"),
         InlineKeyboardButton("🍪 Cookies", callback_data="ckopen")],
        [InlineKeyboardButton("🗂 Cloud & Hosts", callback_data="help:files"),
         InlineKeyboardButton("ℹ️ Tips & Grammar", callback_data="help:misc")],
        [InlineKeyboardButton("⚙️ Settings", callback_data="settingsback"),
         InlineKeyboardButton("☁️ Drive", callback_data="drvrefresh")],
        [InlineKeyboardButton("🌱 Seedr", callback_data="sdaccts"),
         InlineKeyboardButton("📊 Live Stats", callback_data="stats:refresh")],
    ]
    if show_admin:
        rows.append([
            InlineKeyboardButton("👑 Account", callback_data="help:account"),
            InlineKeyboardButton("🔧 Admin", callback_data="help:admin"),
        ])
    else:
        rows.append([InlineKeyboardButton("👑 Account", callback_data="help:account")])
    rows.append([ui.close_btn()])
    kb = InlineKeyboardMarkup(rows)
    if msg_id:
        safe_edit(app, chat_id, msg_id, text, reply_markup=kb)
    else:
        app.send_message(chat_id, text, reply_markup=kb, reply_to_message_id=reply_to)


HELP = {
    "dl": ("⬇️ <b>Downloads</b>\n\n"
           "Paste a link — auto-<b>leeched</b> to Telegram, no command needed.\n\n"
           "<b>Every download command supports:</b>\n"
           "• multiple links → one job per link (batch)\n"
           "• <code>| name</code> after a link → saved as that name (extension untouched)\n"
           "• <code>#folder</code> → Drive uploads go into that folder (subfolders preserved)\n"
           "• <code>-z</code> / <code>--zip</code> → pack output into one zip (works on every command)\n"
           "• <code>-e</code> / <code>--unzip</code> → extract downloaded archive(s) (works on every command)\n"
           "• <code>-p password</code> → archive password • <code>-s 500m</code> → per-job split size\n\n"
           "<code>/m &lt;link&gt; | name #folder</code> — mirror to Drive\n"
           "<code>/l &lt;link&gt;</code> — leech to Telegram\n"
           "<code>/zm</code> / <code>/zl</code> — same, zipped into one file first\n"
           "<code>/yt &lt;link&gt;</code>, <code>/y</code>/<code>/ytdl</code>, "
           "<code>/yl</code>/<code>/ytdlleech</code> — WZML-X-style aliases (quality picker)\n\n"
           "<code>/torrent &lt;magnet or .torrent url&gt;</code> — force aria2c (or Seedr cloud per /settings mode)\n"
           "<code>/seedr</code> — browse &amp; manage Seedr cloud files (leech, mirror, direct link, delete)\n"
           "<code>/gallery &lt;url&gt;</code> / <code>/g</code> — gallery-dl (files to chat)\n"
           "<code>/gm</code> / <code>/gallerym</code> — gallery-dl, files to Drive (<code>#folder</code> works)\n"
           "<code>/galleryz</code> / <code>/galleryzm</code> — one zip → chat / Drive\n"
           "<code>/galleryu</code> (<code>/gu</code>) / <code>/galleryum</code> (<code>/gum</code>) — download &amp; unpack archives → chat / Drive\n"
           "<code>/clone &lt;url&gt;</code> / <code>/clonem</code> — wget mirror to chat / Drive\n"
           "<i>Raw binary flags after</i> <code>--</code> <i>pass straight through:</i> "
           "<code>/gallery &lt;url&gt; -- --range 1-5 --verbose</code>\n"
           "<code>/zipl</code> · <code>/zipm</code> · <code>/unzip</code> · "
           "<code>/unzipm</code> · <code>/unzipmulti</code> — see the 🗃 Zip section\n\n"
           "<code>/drive</code> — browse Drive: get links, send files here, rename/delete, "
           "make public 🔓 / private 🔒, new folders • <code>/drivesearch &lt;q&gt;</code>\n\n"
           "<code>/px</code> — reply to a file: upload it to pixeldrain and get a public "
           "download link back (tries every <code>PIXELDRAIN_API_KEYS</code> account) • "
           "<code>/pxlist</code> — files across all accounts\n"
           "<code>/ua &lt;url&gt;</code> — upload.am fetches the URL into your cloud, "
           "no local disk used. Replying to a video/file also works (staged through "
           "a temporary Drive copy, deleted afterwards) • <code>/ualist</code> — "
           "newest upload.am files (tries every <code>UA_TOKENS</code> account)\n\n"
           "<b>Instagram DMs</b> — <code>/directdownload</code> connects an Instagram "
           "account to this chat; after that, DM any post, carousel, reel, story or "
           "highlight link to the bot's Instagram account and the files arrive here. "
           "No password ever asked for. The screen shows the token's remaining life; "
           "if it says expired, an admin can fix it with <code>/igtoken</code>.\n\n"
           "Magnet links are auto-detected in plain messages too. Reply to any file or link instead of typing a URL."),
    "ig": ("📷 <b>Instagram</b>\n\n"
           "<code>&lt;post/reel url&gt;</code> — just paste it, leeched like any other link "
           "(always via gallery-dl — never the yt-dlp picker)\n"
           "<code>/ig &lt;profile_url&gt;</code> — multi-select picker: Posts/Reels/Stories/"
           "Highlights/Tagged, then ▶️ Start (Stories on by default). Leeches to Telegram.\n"
           "<code>/igm &lt;profile&gt;</code> — same, but archives go to Drive sorted into "
           "<code>Instagram/&lt;user&gt;/&lt;type&gt;/</code> folders\n"
           "<code>/igl &lt;profile&gt;</code> — same as /ig (explicit leech)\n\n"
           "<b>Indexes</b> (what's already fetched) are stored per user/type — mirrored to Drive.\n"
           "<code>/igindex</code> — view + delete indexes per user or per type. "
           "Deleting an index makes the next run re-fetch everything.\n\n"
           "Stories &amp; Highlights need a logged-in cookie profile (<code>/cookie</code>)."),
    "misc": ("ℹ️ <b>Good to know</b>\n\n"
             "🖼 <b>Thumbnails</b>: fully automatic — every video gets its real "
             "dimensions/duration shown, and the thumbnail is the source's own "
             "cover (YouTube etc.) or a frame grabbed from the file itself. "
             "No setup needed.\n\n"
             "♻️ <b>Duplicate guard</b>: sending the exact same link while it's still "
             "downloading is rejected instead of downloading it twice."),
    "zip": ("🗃 <b>Zip leech / mirror / unpack</b>\n\n"
            "<code>/zipl</code> — gather files into ONE archive, sent to this chat:\n"
            "• reply to a file → zip it\n"
            "• pass direct links: <code>/zipl link1 link2 | myname.zip</code>\n"
            "<code>/zipm</code> — same but the archive goes to Drive (<code>#folder</code> works)\n"
            "<code>/zipmulti</code> / <code>/zipmultim</code> — interactive collector: send/forward "
            "files, photos, videos or links one by one, then tap a destination button. "
            "Replying to an album zips the whole group; <code>| name.zip</code> always applies.\n\n"
            "<code>/unzip</code> / <code>/unzipl</code> — reply to an archive "
            "(<code>.zip .rar .7z .tar…</code>) or pass its link: every inner file is "
            "sent to this chat. If the reply is already a .zip it's sent as-is (no double-zip).\n"
            "<code>/unzipm</code> — unpack and MIRROR: every inner file goes to Drive "
            "(<code>#folder</code> works), links collected in the summary.\n\n"
            "<code>/unzipmulti</code> — MULTIPART session: send the parts one by one "
            "(<code>.001</code>/<code>.part1.rar</code>/…), each is collected with a live "
            "counter, then ✅ <b>Done</b> extracts and ✖ <b>Cancel</b> aborts. "
            "<code>#folder</code> works for Drive.\n\n"
            "All support batch links + <code>| name</code>. "
            "gallery-dl equivalents: <code>/galleryz</code> (zip → chat), "
            "<code>/galleryzm</code> (zip → Drive)."),
    "cookies": ("🍪 <b>Cookies (MLTB-style)</b>\n\n"
                "• <code>/cookie</code> — view active cookie file &amp; switch profiles\n"
                "• Reply to a Netscape/JSON <code>cookies.txt</code> with <code>/cookie</code> (saves as <code>global</code>) or <code>/cookie &lt;name&gt;</code>\n"
                "• <code>/cookie &lt;name&gt;</code> — switch active profile\n"
                "• <code>/cookie off</code> — disable cookies for this chat without deleting files\n\n"
                "Also supports <code>cookies.txt</code> in the bot root or <code>YT_COOKIES_URL</code> in <code>.env</code>."),
    "files": ("🗂 <b>Upload targets &amp; chat settings</b>\n\n"
              "<code>/px</code> — reply to a file: upload it to pixeldrain and get a "
              "public download link back (rotates through every "
              "<code>PIXELDRAIN_API_KEYS</code> account)\n"
              "• <code>/pxlist</code> — newest pixeldrain files across all accounts "
              "(<code>/px del &lt;id&gt;</code> deletes one)\n"
              "<code>/ua &lt;url&gt;</code> — upload.am fetches the URL into your cloud, "
              "no local disk used. Replying to a video/file works too: it's staged "
              "through a temporary Drive copy that's deleted afterwards. "
              "• <code>/ualist</code> — newest upload.am files "
              "(<code>/ua del &lt;id&gt;</code> deletes one)\n\n"
              "<code>/settings</code> — per-chat switches: auto-clean, media albums, "
              "send as document, Drive account, cloud target (Drive / rclone remote), "
              "cookies\n"
              "<code>/setname</code> — auto-rename rules applied to downloads\n"
              "<code>/stats</code> — disk, RAM, crypto mode, active jobs\n"
              "<code>/cancel &lt;id&gt;</code> or the 🛑 button — stop a job\n\n"
              "<b>Instagram DMs</b> — <code>/directdownload</code> connects an Instagram "
              "account to this chat; after that, DM any post, carousel, reel, story or "
              "highlight link to the bot's Instagram account and the files arrive here. "
              "No password is ever asked for; the screen shows the token's remaining life."),
    "account": ("👑 <b>Your account</b>\n\n"
                "<code>/start</code> — this screen\n"
                "<code>/settings</code> — everything you can switch per chat: auto-clean, "
                "media albums, send as document, Drive account, cloud target, cookies\n"
                "<code>/setname</code> — auto-rename rules for your downloads\n"
                "<code>/cookie</code> — saved logins for age-gated / private sites\n"
                "<code>/driveaccounts</code> — which Google Drive accounts exist; "
                "<code>/drivelogin</code> (admin) adds one\n"
                "<code>/stats</code> — disk, RAM, active jobs in this chat\n"
                "<code>/cancel &lt;id&gt;</code> or the 🛑 button on any job — stop it\n\n"
                "<i>Access</i> — if someone else needs the bot, the admin runs "
                "<code>/allow &lt;their id&gt;</code>. You can always get your own id by "
                "typing <code>/id</code>."),
    "admin": ("🔧 <b>Admin</b>\n\n"
              "<code>/stats</code> — disk, RAM, active jobs\n<code>/clean</code> — purge stale temp files\n"
              "<code>/cancel &lt;id&gt;</code> / 🛑 button — stop a job\n<code>/cancelall</code> — stop everything\n"
              "<code>/sh</code> — live persistent shell terminal (arrow keys, history, Ctrl+C button; <code>/shexit</code> quits)\n"
              "<code>/allow &lt;id&gt;</code> / <code>/ban &lt;id&gt;</code> — access control\n"
              "<code>/igtoken &lt;token&gt;</code> — replace the Instagram token (validated, "
              "message deleted) · <code>/igtoken refresh</code> · <code>/igtoken status</code>\n"
              "<code>/seedrlogin [name]</code> — link Seedr via device code (saved to Drive)\n"
              "<code>/seedrlogin &lt;email&gt; &lt;pass&gt; [name]</code> — direct Seedr login (msg auto-deleted)\n"
              "<code>/seedrlogin token &lt;tok&gt; [name]</code> — import a Seedr token\n"
              "<code>/proxy</code> — live proxy, FlareSolverr solver, User-Agent &amp; WAF tester"),
}


@app.on_callback_query(filters.regex(r"^help:"))
@guarded
def cb_help(client, cq):
    section = cq.data.split(":", 1)[1]
    cq.answer()
    if section == "back":
        return render_help(cq.message.chat.id, cq.message.id)
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("⬅️ Home", callback_data="help:back"),
        ui.close_btn(),
    ]])
    safe_edit(app, cq.message.chat.id, cq.message.id, HELP.get(section, "?"), reply_markup=kb)


@app.on_message(filters.command("cookie") & Authorized)
@guarded
def cmd_cookie(client, message):
    parts = (message.text or message.caption or "").split(maxsplit=1)
    doc_msg = message if message.document else (message.reply_to_message if (message.reply_to_message and message.reply_to_message.document) else None)
    if doc_msg:
        # Same sanitising cookie_path() applies to the FILE name — the stored
        # pointer must match it, or the "active" profile never matches a real
        # file. Capped at 32 chars: profile names ride in callback_data
        # (Telegram's hard limit is 64 bytes) — a long name used to make the
        # whole /cookie list keyboard invalid.
        name = (re.sub(r"[^\w\-]", "_", parts[1].strip())[:32] if len(parts) > 1 else "global") or "global"
        path = state.cookie_path(name)
        client.download_media(doc_msg, file_name=path)
        ok, st = state.normalize_cookie_file(path)
        if not ok:
            # Don't activate (or keep) a profile tools parse as zero
            # cookies — that was the silent "cookies not sent" failure.
            try:
                os.remove(path)
            except OSError:
                pass
            return message.reply_text(
                "❌ Couldn't parse any valid cookies from that file.\n"
                "Export a Netscape <code>cookies.txt</code> (or JSON array from Cookie-Editor) and retry.")
        state.set_pref(message.chat.id, "active_cookie", name)
        state.mirror_cookie(name)   # persist to Drive datastore
        logger.info(f"chat {message.chat.id} saved cookie profile '{name}' ({st['count']} cookies)")
        exp_note = (f"\n⚠️ <code>{st['expired']}</code> expired cookie(s) detected."
                    if st["expired"] else "")
        dom_sample = ", ".join(st["domains"][:5])
        return message.reply_text(
            f"🍪 Saved cookie profile <code>{esc(name)}</code> (<b>{st['count']}</b> cookies: <code>{esc(dom_sample)}</code>) and made it active.{exp_note}\n"
            f"☁️ Mirrored to Drive: <code>AzBotData/cookies/{esc(os.path.basename(path))}</code>")
    if len(parts) > 1:
        name = parts[1].strip()
        if name.lower() in ("off", "none", "disable", "disabled"):
            state.set_pref(message.chat.id, "active_cookie", "off")
            return message.reply_text("🚫 Cookies disabled for this chat. Use <code>/cookie global</code> to re-enable.")
        if os.path.exists(state.cookie_path(name)):
            state.set_pref(message.chat.id, "active_cookie", name)
            return message.reply_text(f"🍪 Switched to cookie profile <code>{esc(name)}</code>.")
        if name == "global" and os.path.exists(config.ROOT_COOKIES_FILE):
            state.set_pref(message.chat.id, "active_cookie", "global")
            return message.reply_text("🍪 Switched to root <code>cookies.txt</code>.")
        return message.reply_text(
            f"No cookie profile named <code>{esc(name)}</code>. Reply to a cookies.txt file with "
            f"<code>/cookie {esc(name)}</code> to create it.")
    if not state.list_cookie_profiles() and not os.path.exists(config.ROOT_COOKIES_FILE):
        return message.reply_text(
            "🍪 No cookie files found yet.\n\n"
            "Send (or reply to) a Netscape/JSON <code>cookies.txt</code> with <code>/cookie</code> "
            "(or <code>/cookie &lt;name&gt;</code>) to add one — or place <code>cookies.txt</code> in the bot root."
        )
    message.reply_text(_cookie_list_text(message.chat.id), reply_markup=_cookie_list_kb(message.chat.id))


def _cookie_list_text(chat_id):
    active = state.get_prefs(chat_id).get("active_cookie", "global")
    resolved = state.resolve_cookie_path(chat_id)
    rel = os.path.relpath(resolved, config._BASE_DIR) if resolved else "none (off)"
    health_line = ""
    if resolved:
        h = state.cookie_health(resolved)
        exp_warn = f" • ⚠️ <code>{h['expired']}</code> expired" if h["expired"] else ""
        health_line = f"\n📊 Cookies: <code>{h['valid']}</code> active{exp_warn}"
    return (
        f"🍪 <b>Cookie profiles</b> — active: <code>{esc(active)}</code>\n"
        f"📄 Using file: <code>{esc(rel)}</code>{health_line}\n\n"
        "Tap a profile to switch, or ⚙️ to rename/delete."
    )

def _cookie_list_kb(chat_id):
    active = state.get_prefs(chat_id).get("active_cookie", "global")
    profiles = state.list_cookie_profiles()
    rows = [
        [InlineKeyboardButton(("✅ " if p == active else "") + p, callback_data=f"ck:{p}"),
         InlineKeyboardButton("⚙️", callback_data=f"ckmgr:{p}")]
        for p in profiles
    ]
    off_label = ("✅ " if active.lower() in ("off", "none", "disabled") else "") + "🚫 Off (no cookies)"
    rows.append([InlineKeyboardButton(off_label, callback_data="ck:off")])
    rows.append([
        InlineKeyboardButton("⚙️ Settings", callback_data="settingsback"),
        ui.close_btn(),
    ])
    return InlineKeyboardMarkup(rows)


@app.on_callback_query(filters.regex(r"^ckopen$"))
@guarded
def cb_cookie_open(client, cq):
    safe_answer(cq)
    safe_edit(app, cq.message.chat.id, cq.message.id,
              _cookie_list_text(cq.message.chat.id),
              reply_markup=_cookie_list_kb(cq.message.chat.id))


@app.on_callback_query(filters.regex(r"^ck:"))
@guarded
def cb_switch_cookie(client, cq):
    name = cq.data.split(":", 1)[1]
    state.set_pref(cq.message.chat.id, "active_cookie", name)
    logger.info(f"chat {cq.message.chat.id} switched to cookie profile '{name}' via button")
    cq.answer(f"Switched to {name}")
    safe_edit(cq, _cookie_list_text(cq.message.chat.id), reply_markup=_cookie_list_kb(cq.message.chat.id))


@app.on_callback_query(filters.regex(r"^ckback$"))
@guarded
def cb_cookie_back(client, cq):
    safe_answer(cq)
    safe_edit(app, cq.message.chat.id, cq.message.id, _cookie_list_text(cq.message.chat.id), reply_markup=_cookie_list_kb(cq.message.chat.id))


@app.on_callback_query(filters.regex(r"^ckmgr:"))
@guarded
def cb_cookie_manage(client, cq):
    safe_answer(cq)
    name = cq.data.split(":", 1)[1]
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Use this profile", callback_data=f"ck:{name}")],
        [InlineKeyboardButton("✏️ Rename", callback_data=f"ckren:{name}"),
         InlineKeyboardButton("🗑 Delete", callback_data=f"ckdel:{name}")],
        [InlineKeyboardButton("⬅️ Back", callback_data="ckback")],
    ])
    safe_edit(app, cq.message.chat.id, cq.message.id, f"🍪 Managing profile <code>{esc(name)}</code>", reply_markup=kb)


@app.on_callback_query(filters.regex(r"^ckdel:"))
@guarded
def cb_cookie_delete_confirm(client, cq):
    safe_answer(cq)
    name = cq.data.split(":", 1)[1]
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Yes, delete", callback_data=f"ckdelok:{name}"),
        InlineKeyboardButton("❌ Cancel", callback_data=f"ckmgr:{name}"),
    ]])
    safe_edit(app, cq.message.chat.id, cq.message.id, f"🗑 Delete cookie profile <code>{esc(name)}</code>? This can't be undone.", reply_markup=kb)


@app.on_callback_query(filters.regex(r"^ckdelok:"))
@guarded
def cb_cookie_delete(client, cq):
    name = cq.data.split(":", 1)[1]
    ok = state.delete_cookie_profile(cq.message.chat.id, name)
    cq.answer("🗑 Deleted." if ok else "❌ Not found.", show_alert=not ok)
    if not state.list_cookie_profiles():
        return safe_edit(cq, "🍪 No cookie profiles left. Send a <code>cookies.txt</code> with <code>/cookie &lt;name&gt;</code> to add one.")
    safe_edit(cq, _cookie_list_text(cq.message.chat.id), reply_markup=_cookie_list_kb(cq.message.chat.id))


@app.on_callback_query(filters.regex(r"^ckren:"))
@guarded
def cb_cookie_rename_prompt(client, cq):
    safe_answer(cq)
    name = cq.data.split(":", 1)[1]
    state.set_awaiting_input(cq.message.chat.id, "cookie_rename", name)
    safe_edit(app, cq.message.chat.id, cq.message.id, f"✏️ Reply with the new name for cookie profile <code>{esc(name)}</code> (or wait 2 minutes to cancel).")


def handle_cookie_rename(client, message, old_name):
    """Called from auto_leech when a chat has a pending cookie-rename
    waiting on the next text message."""
    new_name = (message.text or "").strip()
    if not new_name:
        return message.reply_text("⚠️ Empty name, rename cancelled.")
    ok, err = state.rename_cookie_profile(message.chat.id, old_name, new_name)
    if ok:
        message.reply_text(f"✅ Renamed <code>{esc(old_name)}</code> → <code>{esc(new_name)}</code>.")
    else:
        message.reply_text(f"❌ {esc(err)}")


# ── /settings — per-chat toggles ─────────────────────────────────────────
# Destination (mirror/leech) is chosen per-command, not stored here — see
# /m, /l. These are the settings that ARE persistent per chat.

def _settings_kb(chat_id):
    clean_on = state.get_autoclean(chat_id)
    doc_on = state.get_as_document(chat_id)
    media_on = state.get_media_group(chat_id)
    subs_on = bool(state.get_prefs(chat_id).get("embed_subs", False))
    from . import seedr_driver
    _tmode = state.get_torrent_mode(chat_id).upper()
    _n_sd = len(seedr_driver.list_account_names())
    rows = [
        [
            InlineKeyboardButton("🧹 Auto-clean: " + ("✅" if clean_on else "⬜"), callback_data="toggle_autoclean"),
            InlineKeyboardButton("📄 As Doc: " + ("✅" if doc_on else "⬜"), callback_data="toggle_as_document"),
        ],
        [
            InlineKeyboardButton("🖼 Albums: " + ("✅" if media_on else "⬜"), callback_data="toggle_albums"),
            InlineKeyboardButton("💬 Subtitles: " + ("✅" if subs_on else "⬜"), callback_data="toggle_subs_settings"),
        ],
        [
            InlineKeyboardButton("➖", callback_data="splitstep:-1"),
            InlineKeyboardButton(f"✂️ Split: {state.get_split_size_mb(chat_id)} MB", callback_data="splitsize_custom"),
            InlineKeyboardButton("➕", callback_data="splitstep:1"),
        ],
        [
            InlineKeyboardButton("✏️ Custom Split", callback_data="splitsize_custom"),
            InlineKeyboardButton("♻️ Max (2000M)", callback_data="splitstep:max"),
        ],
        [
            InlineKeyboardButton(f"☁️ Cloud ({len(config.DRIVE_ACCOUNTS)}) ▸", callback_data="acctmenu"),
            InlineKeyboardButton("🍪 Cookies ▸", callback_data="ckopen"),
        ],
        [
            InlineKeyboardButton(f"🌱 Seedr ({_n_sd}) • {_tmode} ▸", callback_data="seedrmenu"),
        ],
        [
            InlineKeyboardButton("🏠 Home", callback_data="help:back"),
            ui.close_btn(),
        ],
    ]
    return InlineKeyboardMarkup(rows)

def _settings_text(chat_id):
    clean_on = state.get_autoclean(chat_id)
    doc_on = state.get_as_document(chat_id)
    media_on = state.get_media_group(chat_id)
    subs_on = bool(state.get_prefs(chat_id).get("embed_subs", False))
    ckind, ctarget = state.get_cloud_target(chat_id)
    cloud_val = f"🌐 <code>rclone:{esc(ctarget)}</code>" if ckind == "rclone" else f"☁️ <code>{esc(ctarget or '—')}</code>"
    ck_prof = state.get_prefs(chat_id).get("active_cookie", "global")
    ck_path = state.resolve_cookie_path(chat_id)
    ck_val = f"<code>{esc(ck_prof)}</code>" + ("" if ck_path else " (<i>off</i>)")
    from . import seedr_driver
    t_val = f"<code>{esc(state.get_torrent_mode(chat_id).upper())}</code> ({len(seedr_driver.list_account_names())} Seedr)"
    rows = [
        ("🧹 <b>Auto-clean</b>", "🟢 ON" if clean_on else "⚪ OFF"),
        ("📄 <b>As document</b>", "🟢 ON" if doc_on else "⚪ OFF"),
        ("🖼 <b>Photo albums</b>", "🟢 ON (up to 10)" if media_on else "⚪ OFF"),
        ("💬 <b>Embed subtitles</b>", "🟢 ON" if subs_on else "⚪ OFF"),
        ("✂️ <b>Telegram split</b>", f"<code>{state.get_split_size_mb(chat_id)} MB</code> (or <code>-s 500m</code>)"),
        ("☁️ <b>Cloud target</b>", cloud_val),
        ("🍪 <b>Cookie profile</b>", ck_val),
        ("🧲 <b>Torrent engine</b>", t_val),
    ]
    return ui.card(
        "⚙️ Chat Settings",
        rows,
        subtitle="<i>Preferences apply to this chat only.</i>",
        quote_rows=True,
    )


@app.on_callback_query(filters.regex(r"^toggle_subs_settings$"))
@guarded
def cb_toggle_subs_settings(client, cq):
    chat_id = cq.message.chat.id
    new_val = not bool(state.get_prefs(chat_id).get("embed_subs", False))
    state.set_pref(chat_id, "embed_subs", new_val)
    safe_answer(cq, "Subtitles " + ("enabled" if new_val else "disabled"))
    safe_edit(app, chat_id, cq.message.id, _settings_text(chat_id), reply_markup=_settings_kb(chat_id))

@app.on_message(filters.command("settings") & Authorized)
@guarded
def cmd_settings(client, message):
    message.reply_text(_settings_text(message.chat.id), reply_markup=_settings_kb(message.chat.id))


@app.on_message(filters.command("setname") & Authorized)
@guarded
def cmd_setname(client, message):
    """Configure per-chat auto-renaming rules:
      /setname prefix [AzBot]
      /setname suffix  - @MyChannel
      /setname strip [rarbg], www.example.com
      /setname clear"""
    parts = (message.text or message.caption or "").split(maxsplit=2)
    chat_id = message.chat.id
    if len(parts) < 2:
        tpl = state.get_name_template(chat_id)
        return message.reply_text(
            "🏷 <b>Auto-Rename Template</b>\n\n"
            f"• <b>Prefix:</b> <code>{esc(tpl['prefix'] or 'none')}</code>\n"
            f"• <b>Suffix:</b> <code>{esc(tpl['suffix'] or 'none')}</code>\n"
            f"• <b>Strip words:</b> <code>{esc(', '.join(tpl['strip']) or 'none')}</code>\n\n"
            "<b>Commands:</b>\n"
            "<code>/setname prefix [MyTag] </code>\n"
            "<code>/setname suffix  @Channel</code>\n"
            "<code>/setname strip word1, word2</code>\n"
            "<code>/setname clear</code>"
        )
    sub = parts[1].lower()
    val = parts[2] if len(parts) > 2 else ""
    if sub == "clear":
        state.set_pref(chat_id, "name_prefix", "")
        state.set_pref(chat_id, "name_suffix", "")
        state.set_pref(chat_id, "name_strip", [])
        return message.reply_text("🧹 Auto-rename template cleared.")
    if sub == "prefix":
        state.set_pref(chat_id, "name_prefix", val)
    elif sub == "suffix":
        state.set_pref(chat_id, "name_suffix", val)
    elif sub == "strip":
        words = [w.strip() for w in val.split(",") if w.strip()]
        state.set_pref(chat_id, "name_strip", words)
    else:
        return message.reply_text("⚠️ Use <code>prefix</code>, <code>suffix</code>, <code>strip</code>, or <code>clear</code>.")
    message.reply_text("✅ Auto-rename template updated!")


def _render_drive_accounts(cq):
    """Sync body of the ☁️ Drive management screen — shared by the button
    handler AND by add/delete/switch flows that re-render after acting
    (handlers must never call each other directly now that guarded()
    wraps them in coroutines)."""
    chat_id = cq.message.chat.id
    current = state.get_drive_account(chat_id)
    kind_now, target_now = state.get_cloud_target(chat_id)
    lines = []
    rows = []
    for name in sorted(config.DRIVE_ACCOUNTS):
        mark = "✅ " if name == current and kind_now == "gdrive" else ""
        lines.append(f"{mark}<code>{esc(name)}</code>")
        row = [InlineKeyboardButton(("🟢 " if name == current and kind_now == "gdrive" else "") + name,
                                     callback_data=f"acctset:{name}")]
        # only Telegram-registered accounts can be removed here
        if name in _tg_registered_accounts():
            row.append(InlineKeyboardButton("🗑", callback_data=f"acctdel:{name}"))
        rows.append(row)

    from . import rclone_driver
    for rem in rclone_driver.list_remotes():
        is_sel = kind_now == "rclone" and target_now == rem
        lines.append(f"{'✅ ' if is_sel else ''}🌐 <code>rclone:{esc(rem)}</code>")
        rows.append([InlineKeyboardButton(
            ("🟢 " if is_sel else "🌐 ") + f"rclone: {rem}",
            callback_data=f"rclset:{rem}")])

    cloud_line = (
        f"\n\n☁️ <b>Cloud</b>: {len(config.DRIVE_ACCOUNTS)} Drive account(s), "
        f"{len(rclone_driver.list_remotes())} rclone remote(s). "
        f"This chat uploads to: <b>{esc((target_now or current) or '—')}</b>")
    text = ("☁️ <b>Drive accounts</b>" + cloud_line + "\n\n"
            + ("\n".join(lines) if lines else "_none configured_")
            + "\n\n➕ adds a new Google account via a sign-in code — no console needed. "
              "🗑 removes an account added through Telegram (.env accounts are managed in .env). "
              "Use /rclone to import an rclone.conf (Mega, OneDrive, Dropbox, S3…).")
    rows.append([InlineKeyboardButton("➕ Add account", callback_data="acctadd")])
    rows.append([InlineKeyboardButton("⬅️ Back to settings", callback_data="settingsback")])
    safe_edit(app, cq.message.chat.id, cq.message.id, text, reply_markup=InlineKeyboardMarkup(rows))
    safe_answer(cq)


@app.on_callback_query(filters.regex(r"^acctmenu$"))
@guarded
def cb_acct_menu(client, cq):
    """☁️ Drive management section: list accounts, add via OAuth device
    flow, remove Telegram-registered ones, pick the active one."""
    _render_drive_accounts(cq)


@app.on_callback_query(filters.regex(r"^rclset:"))
@guarded
def cb_rclset(client, cq):
    rem = cq.data.split(":", 1)[1]
    state.set_cloud_target(cq.message.chat.id, f"rclone:{rem}")
    cq.answer(f"☁️ Cloud → rclone:{rem}")
    _render_drive_accounts(cq)


def _tg_registered_accounts():
    """Account names whose tokens came from Telegram /drivelogin."""
    try:
        from . import handlers_driveauth
        data = state._load_json(handlers_driveauth.OVERRIDES_FILE, {})
        return {k[len("GDrive_"):-len("_REFRESH_TOKEN")]
                for k in data if k.startswith("GDrive_") and k.endswith("_REFRESH_TOKEN")}
    except Exception:
        return set()


@app.on_callback_query(filters.regex(r"^acctadd$"))
@guarded
def cb_acct_add(client, cq):
    if not _is_admin(cq.from_user):
        return cq.answer("🔒 Admin only — same as /drivelogin.", show_alert=True)
    state.set_awaiting_input(cq.message.chat.id, "drive_acct_name", None)
    safe_edit(cq, "✏️ Reply with a <b>name</b> for the new Drive account "
                  "(letters/digits/-/_, e.g. <code>work</code> or <code>backup2</code>). "
                  "Send /cancel to abort.")
    cq.answer()


@app.on_callback_query(filters.regex(r"^acctdel:"))
@guarded
def cb_acct_del(client, cq):
    if not _is_admin(cq.from_user):
        return cq.answer("🔒 Admin only.", show_alert=True)
    name = cq.data.split(":", 1)[1]
    if name not in _tg_registered_accounts():
        return cq.answer(".env-defined accounts can't be removed here.", show_alert=True)
    try:
        from . import handlers_driveauth
        handlers_driveauth.remove_account(name)
        cq.answer(f"🗑 {name} removed.")
        _render_drive_accounts(cq)   # re-render (handlers can't call handlers anymore)
    except Exception as e:
        cq.answer(f"❌ {e}", show_alert=True)


@app.on_callback_query(filters.regex(r"^acctset:"))
@guarded
def cb_acct_set(client, cq):
    name = cq.data.split(":", 1)[1]
    ok = state.set_drive_account(cq.message.chat.id, name)
    cq.answer(f"Switched to {name}" if ok else "Unknown account.", show_alert=not ok)
    if ok:
        _render_drive_accounts(cq)   # re-render with new selection

@app.on_callback_query(filters.regex(r"^settingsback$"))
@guarded
def cb_settings_back(client, cq):
    safe_answer(cq)
    chat_id = cq.message.chat.id
    safe_edit(app, chat_id, cq.message.id, _settings_text(chat_id), reply_markup=_settings_kb(chat_id))

@app.on_callback_query(filters.regex(r"^acctback$"))
@guarded
def cb_acct_back(client, cq):
    safe_answer(cq)
    chat_id = cq.message.chat.id
    safe_edit(app, chat_id, cq.message.id, _settings_text(chat_id), reply_markup=_settings_kb(chat_id))

@app.on_callback_query(filters.regex(r"^toggle_autoclean$"))
@guarded
def cb_toggle_autoclean(client, cq):
    chat_id = cq.message.chat.id
    new_val = not state.get_autoclean(chat_id)
    state.set_autoclean(chat_id, new_val)
    logger.info(f"chat {chat_id} auto-clean set to {new_val}")
    cq.answer("Auto-clean " + ("enabled" if new_val else "disabled"))
    safe_edit(cq, _settings_text(chat_id), reply_markup=_settings_kb(chat_id))

@app.on_callback_query(filters.regex(r"^toggle_as_document$"))
@guarded
def cb_toggle_as_document(client, cq):
    chat_id = cq.message.chat.id
    new_val = not state.get_as_document(chat_id)
    state.set_as_document(chat_id, new_val)
    logger.info(f"chat {chat_id} as_document set to {new_val}")
    cq.answer("Send as document " + ("enabled" if new_val else "disabled"))
    safe_edit(cq, _settings_text(chat_id), reply_markup=_settings_kb(chat_id))


@app.on_callback_query(filters.regex(r"^toggle_albums$"))
@guarded
def cb_toggle_albums(client, cq):
    chat_id = cq.message.chat.id
    new_val = not state.get_media_group(chat_id)
    state.set_media_group(chat_id, new_val)
    logger.info(f"chat {chat_id} media_group set to {new_val}")
    cq.answer("Albums " + ("enabled" if new_val else "disabled"))
    safe_edit(cq, _settings_text(chat_id), reply_markup=_settings_kb(chat_id))


SPLIT_SIZES_MB = [10, 50, 100, 250, 500, 700, 1000, 1500, 1900, 2000]


@app.on_callback_query(filters.regex(r"^splitsize_menu$"))
@guarded
def cb_splitsize_menu(client, cq):
    chat_id = cq.message.chat.id
    cur = state.get_split_size_mb(chat_id)
    nxt = next((s for s in SPLIT_SIZES_MB if s > cur), SPLIT_SIZES_MB[0])
    state.set_split_size_mb(chat_id, nxt)
    cq.answer(f"Split size {nxt} MB")
    safe_edit(cq, _settings_text(chat_id), reply_markup=_settings_kb(chat_id))


@app.on_callback_query(filters.regex(r"^splitstep:"))
@guarded
def cb_splitstep(client, cq):
    """➖/➕ walk the preset list; 'max' jumps to 2000 MB."""
    chat_id = cq.message.chat.id
    cur = state.get_split_size_mb(chat_id)
    arg = cq.data.split(":", 1)[1]
    if arg == "max":
        new = SPLIT_SIZES_MB[-1]
    elif arg == "1":
        new = next((s for s in SPLIT_SIZES_MB if s > cur), SPLIT_SIZES_MB[-1])
    else:
        new = next((s for s in reversed(SPLIT_SIZES_MB) if s < cur), SPLIT_SIZES_MB[0])
    if new == cur:
        return cq.answer("Already at the " + ("maximum" if new >= cur and arg != "-1" else "minimum"))
    state.set_split_size_mb(chat_id, new)
    cq.answer(f"Split size {new} MB")
    safe_edit(cq, _settings_text(chat_id), reply_markup=_settings_kb(chat_id))


@app.on_callback_query(filters.regex(r"^splitsize_custom$"))
@guarded
def cb_splitsize_custom(client, cq):
    chat_id = cq.message.chat.id
    state.set_awaiting_input(chat_id, "split_size_mb", None)
    safe_edit(cq, "✂️ Reply with the split size in MB (10–2000), e.g. <code>500</code> (or wait 2 minutes to cancel).")
    cq.answer()


def handle_split_size_input(client, message):
    """Pending 'split_size_mb' text from /settings → custom split size."""
    raw = (message.text or "").strip().lower().replace(" ", "")
    mult = 1
    if raw.endswith(("gb", "g")):
        mult, raw = 1024, raw.rstrip("gb")
    else:
        raw = raw.rstrip("mb")
    try:
        mb = int(round(float(raw) * mult))
    except (TypeError, ValueError):
        return message.reply_text("❌ That doesn't look like a size — try <code>700</code>, <code>700mb</code> or <code>1.5g</code>. Split size unchanged.")
    if mb < 10 or mb > 2000:
        return message.reply_text("❌ Split size must be between <b>10</b> and <b>2000</b> MB. Unchanged.")
    state.set_split_size_mb(message.chat.id, mb)
    real = state.get_split_size_mb(message.chat.id)
    return message.reply_text(
        f"✂️ Split size set to <code>{real} MB</code>. Tap /settings to change it again.",
        reply_markup=_settings_kb(message.chat.id))


@app.on_message(filters.command(["allow", "ban"]) & AdminOnly)
@guarded
def cmd_access(client, message):
    if message.chat.type.name != "PRIVATE":
        return message.reply_text("⚠️ <code>/allow</code> and <code>/ban</code> only work in a private chat with me.")
    parts = (message.text or message.caption or "").split()
    if len(parts) != 2:
        return message.reply_text("Usage: <code>/allow &lt;user_id&gt;</code> or <code>/ban &lt;user_id&gt;</code>")
    if parts[0] == "/allow":
        state.allow_user(parts[1]); message.reply_text(f"✅ <code>{esc(parts[1])}</code> authorized.")
    else:
        state.ban_user(parts[1]); message.reply_text(f"🚫 <code>{esc(parts[1])}</code> banned.")


@app.on_callback_query(filters.regex(r"^cancel:"))
@guarded
def cb_cancel(client, cq):
    task_id = cq.data.split(":", 1)[1]
    ok = state.cancel_task(task_id)
    cq.answer("Stopping…" if ok else "Already finished.")
    if ok:
        # Flip the button row so the tap visibly did something (and can't
        # be tapped twice) — v15/v16 left the old 🛑 in place, so a slow
        # job made it look like the button was dead.
        try:
            cq.message.edit_text("🛑 Stop requested — waiting for the job to halt…",
                                 reply_markup=None)
        except Exception:
            pass


# ── Universal mirror/leech dispatcher: /m, /l, /zm, /zl ─────────────────
# Mirrors the original bot's design — one pair of commands that sniff the
# link type and route it to the right downloader, with the command itself
# (m=Drive vs l=Telegram) choosing the destination.
#
# Aliases: "yt" is ours (leech, like "l" — documented in /help already).
# "y"/"ytdl" (mirror) and "yl"/"ytdlleech" (leech) are WZML-X's actual
# command names for the same thing, added to match it — note "y" mirrors
# while "yt" leeches, which is worth remembering since they look similar.

YT_DEDICATED_CMDS = ("yt", "y", "ytdl", "ytdlleech", "yl", "ytm", "ytl")
IG_DEDICATED_CMDS = ("igm", "igl")

@app.on_message(filters.command(["m", "l", "zm", "zl", "yt", "y", "ytdl", "ytdlleech",
                                 "yl", "ym", "ytm", "ytl", "torrent", "igm", "igl"]) & Authorized)
@guarded
def cmd_mirror_leech(client, message):
    """Universal mirror/leech entry. Payload grammar (all commands):
        /m <link> [<link2> …]          batch — one job per link
        /m <link> | myname             rename — saved as `myname`, extension untouched
        /m <link> #folder              Drive: upload into folder `folder` (auto-created)
    Reply mode still works: reply to a file/link with no args.

    /igm <profile> — Instagram archive → Drive (per-type subfolders)
    /igl <profile> — Instagram archive → Telegram"""
    from .utils import parse_payload, extract_global_flags
    cmd = message.command[0]
    dest = "drive" if cmd in ("m", "zm", "y", "ytdl", "ym", "ytm") else "telegram"
    if dest == "drive" and not drive.enabled():
        return message.reply_text("☁️ Drive isn't configured on this bot (missing GCP credentials in <code>.env</code>).")

    raw = ""
    parts = (message.text or message.caption or "").split(maxsplit=1)
    if len(parts) > 1 and parts[1].strip():
        raw = parts[1].strip()
    elif message.reply_to_message and (message.reply_to_message.text or message.reply_to_message.caption):
        raw = message.reply_to_message.text or message.reply_to_message.caption

    raw, flags = extract_global_flags(raw)
    extra_cli_args = flags["extra_args"]
    if extra_cli_args and not _is_admin(message.from_user):
        return message.reply_text("🔒 Passing raw CLI flags after <code>--</code> is restricted to the bot admin.")
    ytdlp_format = flags["format_selector"]
    split_bytes = flags["split_bytes"]
    zip_output = (cmd in ("zm", "zl")) or bool(flags["zip"])
    unzip_output = bool(flags["unzip"])
    password = flags["password"]

    links, rename, folder = parse_payload(raw)

    # Instagram archive commands (/igm /igl): route to the IG picker with
    # the right destination — never through the yt-dlp quality picker.
    if cmd in IG_DEDICATED_CMDS:
        if not links:
            return message.reply_text(
                f"⚠️ Usage: <code>/{esc(cmd)} &lt;profile_or_post_url&gt;</code> [links…]")
        from .handlers_instagram import dispatch_instagram
        dest_ig = "drive" if cmd == "igm" else "telegram"
        if dest_ig == "drive" and not drive.enabled():
            return message.reply_text("☁️ Drive isn't configured — use <code>/igl</code> for Telegram delivery.")
        for u in links:
            dispatch_instagram(client, message, u, dest_ig, extra_args=extra_cli_args, folder=folder)
        return

    if not links:
        reply = message.reply_to_message
        # `/l` typed as the CAPTION of an uploaded file → that file is the
        # target (same as replying to it).
        if not (reply and reply.media) and (message.document or message.video
                                            or message.audio or message.photo):
            reply = message
        reply_text = (reply.text or reply.caption) if reply and reply is not message else None
        if reply and reply.media:
            # ANY of /torrent /m /l … replied to an uploaded .torrent FILE
            # (not a magnet/URL): download the .torrent itself and hand
            # the local path to aria2c (job deletes it in its finally) —
            # the generic branch below would just re-upload the .torrent
            # file back untouched.
            doc = getattr(reply, "document", None)
            tname = (getattr(doc, "file_name", "") or "") if doc else ""
            if tname.lower().endswith(".torrent"):
                os.makedirs(config.DOWNLOAD_DIR, exist_ok=True)
                tpath = os.path.join(config.DOWNLOAD_DIR,
                                     f"{new_task_id()}.torrent")
                try:
                    path = client.download_media(reply, file_name=tpath)
                except Exception as e:
                    return message.reply_text(
                        f"❌ Couldn't download that .torrent file: {esc(str(e)[:140])}")
                if not path or not os.path.exists(path):
                    return message.reply_text("❌ Couldn't download that .torrent file.")
                from .handlers_subproc import queue_subprocess_job
                return queue_subprocess_job(client, message, "torrent", tname,
                                             dest=dest, zip_output=zip_output,
                                             unzip_output=unzip_output, rename=rename,
                                             password=password, split_bytes=split_bytes,
                                             extra_args=extra_cli_args, folder=folder,
                                             input_file=path)
            # "/m #folder" / "/m | name" as a REPLY to a file: the args
            # apply to the re-uploaded media — they used to be silently
            # dropped here, so #folder mirrored to Drive root.
            return queue_telegram_media_job(client, message, reply, dest, zip_output=zip_output,
                                             unzip_output=unzip_output, password=password,
                                             split_bytes=split_bytes,
                                             rename=rename, folder=folder)
        if reply and reply_text:
            # "/m #folder" replied to a message containing LINKS: the args
            # apply to those links too
            rlinks, rrename, rfolder = parse_payload(reply_text)
            if rlinks:
                links = rlinks
                rename = rename or rrename
                folder = folder or rfolder
    if not links:
        return message.reply_text(
            f"⚠️ Usage: <code>/{esc(cmd)} &lt;link&gt;</code> [links…] [ | name] [#folder]\n"
            f"or reply to a link/file with <code>/{esc(cmd)}</code>.")

    # Batch: when 2+ links are given, ONE batch job processes them
    # sequentially with a unified progress view (Drive-folder look — header
    # tracks "2/5 done", each link's bar renders underneath). Rename only
    # applies to a single link.
    skipped_dupes = []
    if len(links) >= 2:
        kept = []
        for url in links:
            # WZML-X parity: skip a second download of the SAME url while
            # one is still active (prevents double-leeched duplicates) —
            # but only that link, not the whole batch.
            active = state.find_active_url(url)
            if active and active in state.ACTIVE_JOBS:
                skipped_dupes.append(url)
                continue
            kept.append(url)
        if not kept:
            return message.reply_text(
                "⚠️ Every link in this batch is already being downloaded. "
                "Use /cancel first if you really want them again.")
        links = kept
        task_id = new_task_id()
        tag = f" 📦→{config.DEST_LABEL[dest]}" if zip_output else f" →{config.DEST_LABEL[dest]}"
        dupe_note = (f" — skipped {len(skipped_dupes)} duplicate(s) already downloading"
                     if skipped_dupes else "")
        status = message.reply_text(
            f"🔎 Batch of {len(links)} queued{tag}{dupe_note} — <code>{esc(task_id)}</code>",
            reply_markup=cancel_kb(task_id))
        task_dir = os.path.join(config.DOWNLOAD_DIR, task_id)
        state.register_job(task_id, message.chat.id, status.id, "batch", task_dir)
        for url in links:
            state.register_url(url, task_id)
        state.task_queue.put((run_batch_leech_job,
                               (client, message.chat.id, status.id, links, task_id,
                                message.id, dest, zip_output, ytdlp_format, folder,
                                file_anchor(message), extra_cli_args, unzip_output,
                                password, split_bytes)))
        return

    url = links[0]
    # WZML-X parity: reject a second download of the SAME url while one
    # is still active (prevents double-leeched duplicates).
    active = state.find_active_url(url)
    if active and active in state.ACTIVE_JOBS:
        return message.reply_text(
            f"⚠️ This exact link is already being downloaded (<code>{esc(active)}</code>). "
            f"Use /cancel {esc(active)} first if you really want it again.")
    _dispatch_one(client, message, cmd, url, dest, zip_output, rename, folder,
                  format_selector=ytdlp_format, extra_args=extra_cli_args,
                  unzip_output=unzip_output, password=password, split_bytes=split_bytes)


def _dispatch_one(client, message, cmd, url, dest, zip_output, rename=None, folder=None,
                  format_selector=None, extra_args=None, unzip_output=False,
                  password=None, split_bytes=None):
    if cmd == "torrent":
        from .handlers_subproc import queue_subprocess_job
        return queue_subprocess_job(client, message, "torrent", url,
                                     dest=dest, zip_output=zip_output,
                                     unzip_output=unzip_output, rename=rename,
                                     password=password, split_bytes=split_bytes,
                                     extra_args=extra_args, folder=folder)

    host = _host_of(url)
    if any(host == h or host.endswith("." + h) for h in config.IG_HOSTS):
        from .handlers_instagram import dispatch_instagram
        return dispatch_instagram(client, message, url, dest,
                                  extra_args=extra_args, folder=folder)

    if format_selector:
        return queue_leech_job(client, message, url, dest, zip_output,
                                rename=rename, folder=folder,
                                format_selector=format_selector,
                                unzip_output=unzip_output, password=password,
                                split_bytes=split_bytes)
    is_media_page = any(host == h or host.endswith("." + h) for h in config.YTDLP_AUTO_HOSTS)
    if is_media_page:
        return show_quality_picker(client, message, url, dest, zip_output,
                                    rename=rename, folder=folder,
                                    unzip_output=unzip_output, password=password,
                                    split_bytes=split_bytes)
    dispatch_link(client, message, url, dest, zip_output=zip_output,
                  rename=rename, folder=folder, format_selector=format_selector,
                  extra_args=extra_args, unzip_output=unzip_output,
                  password=password, split_bytes=split_bytes)


def show_quality_picker(client, message, url, dest, zip_output, rename=None, folder=None,
                        unzip_output=False, password=None, split_bytes=None):
    status = message.reply_text("🔎 Checking available qualities…")
    import concurrent.futures as _cf
    _ex = _cf.ThreadPoolExecutor(max_workers=1)
    try:
        # HARD 45s bound on the probe. yt-dlp extraction can hang for
        # minutes on a hostile/throttled network — with no timeout, /m
        # stayed silent forever ("no response"). NOTE: the executor is
        # deliberately NOT used as a context manager — `with` waits for the
        # still-running probe on exit, which silently turned this 45s
        # timeout into "block the handler thread for as long as yt-dlp
        # feels like". shutdown(wait=False) leaves the doomed probe to
        # finish in the background instead of blocking this handler.
        fut = _ex.submit(engine.probe_qualities, url, message.chat.id)
        try:
            title, options, is_playlist = fut.result(timeout=45)
        except _cf.TimeoutError:
            fut.cancel()
            logger.warning(f"quality probe timed out after 45s for {url}")
            _best_tok = state.new_quality_session(url, dest, zip_output, message.id, file_anchor(message))
            state.QualityExtra.save(_best_tok, rename=rename, folder=folder)
            client.edit_message_text(
                message.chat.id, status.id,
                "⏱ Format check took too long (site slow or blocking me).\n"
                "Tap below to download <b>best-available</b> directly, or retry:",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("⚡ Best-available now",
                                         callback_data=f"ytq:{_best_tok}:bv*+ba/b"),
                    InlineKeyboardButton("🔄 Retry check",
                                         callback_data=f"ytretry:{state.new_retry_token(url, dest, zip_output, rename, folder)}"),
                ]]))
            return
    except Exception as e:
        # Tell the user WHY there's no picker instead of silently grabbing
        # a low-quality merged format (the "360p with black thumbnail"
        # report = probe failed and auto-best ran with a degraded format
        # list). Most of these are transient extraction walls — the retry
        # button helps (and a bot restart picks up a newer yt-dlp).
        logger.warning(f"quality probe failed for {url}: {e}")
        from pyrogram.types import InlineKeyboardMarkup as _IKM, InlineKeyboardButton as _IKB
        _best_tok = state.new_quality_session(url, dest, zip_output, message.id, file_anchor(message))
        state.QualityExtra.save(_best_tok, rename=rename, folder=folder)
        kb = _IKM([[
            _IKB("⚡ Best-available now",
                 callback_data=f"ytq:{_best_tok}:bv*+ba/b"),
            _IKB("🔄 Retry",
                 callback_data=f"ytretry:{state.new_retry_token(url, dest, zip_output, rename, folder)}"),
        ]])
        client.edit_message_text(
            message.chat.id, status.id,
            f"⚠️ Couldn't read this video's formats ({esc(str(e)[:140])}).\n"
            f"You can retry, or I'll download best-available directly:",
            reply_markup=kb,
        )
        return
    finally:
        _ex.shutdown(wait=False)
    # WZML-X parity: a menu is only worth showing when there IS a choice.
    # One real option → grab it directly for SINGLE videos. PLAYLISTS
    # ALWAYS show the menu (even BEST-only): silently downloading an
    # entire playlist without asking was the complaint.
    video_opts = [o for o in options[1:] if "🎵" not in o["label"]]
    # ==1, not <=1: ZERO video formats (restricted cookie/SABR table) must
    # not be mislabelled "one quality available" and auto-grabbed — that
    # just dies inside yt-dlp with "format is not available". With 0 the
    # picker (BEST button) is shown instead so the user can still proceed.
    used_ck = bool(options[0].get("use_cookies", True)) if options else True
    if not is_playlist and len(video_opts) == 1:
        throttled_edit(client, message.chat.id, status.id,
                        f"🎬 <b>{esc(title[:70])}</b>\nOne quality available — grabbing it…",
                        force=True)
        return queue_leech_job(client, message, url, dest, zip_output,
                                rename=rename, folder=folder,
                                unzip_output=unzip_output, password=password,
                                split_bytes=split_bytes, use_cookies=used_ck)
    try:
        _do_picker(client, message, status.id, url, dest, zip_output, rename, folder, title, options,
                   unzip_output=unzip_output, password=password, split_bytes=split_bytes, use_cookies=used_ck)
    except Exception:
        logger.exception("picker render failed")
        dispatch_link(client, message, url, dest, zip_output=zip_output,
                      rename=rename, folder=folder, unzip_output=unzip_output,
                      password=password, split_bytes=split_bytes)


def _do_picker(client, message, status_id, url, dest, zip_output, rename, folder, title, options,
               token=None, unzip_output=False, password=None, split_bytes=None, use_cookies=True):
    """WZML-X-style menu: one button per real format. Video-only formats
    auto-merge best audio on pick. The menu message STAYS after selection
    (user preference — the fresh job status message appears separately).

    token — when re-rendering an EXISTING menu (💬 subtitles toggle, back),
    pass its token: the session, its |rename / #folder tags and its original
    reply anchor are kept. Without it every re-render minted a brand-new
    session from the BOT'S OWN picker message — dropping rename/folder and
    pointing autoclean + file anchoring at the wrong message."""
    if token is None:
        token = state.new_quality_session(url, dest, zip_output, message.id, file_anchor(message))
        state.QualityExtra.save(token, rename=rename, folder=folder, unzip=unzip_output,
                                password=password, split_bytes=split_bytes, use_cookies=use_cookies)
        state.PickerFormats.save(token, title, options)
    else:
        sess = state.get_quality_session(token)
        if sess:
            sess["ts"] = time.time()   # keep the menu alive while it's in use
    rows = []

    def add_btn(label, data):
        nonlocal row            # v15 bug: assignment made Python treat `row`
        row.append(InlineKeyboardButton(label[:60], callback_data=data))  # as a fresh local → UnboundLocalError on every tap
        if len(row) == 2:
            rows.append(row); row = []

    row = []
    for i, opt in enumerate(options):
        add_btn(opt["label"], f"ytf:{token}:{i}")
    if row:
        rows.append(row)
    subs_on = state.get_prefs(message.chat.id).get("embed_subs", False)
    rows.append([
        InlineKeyboardButton(
            "💬 Subtitles: " + ("✅ ON" if subs_on else "⬜ OFF"),
            callback_data=f"ytsubs:{token}"
        ),
        InlineKeyboardButton("❌ Cancel", callback_data=f"ytqcancel:{token}"),
    ])

    client.edit_message_text(
        message.chat.id, status_id,
        f"🎬 <b>{esc(title[:70])}</b>\n<i>Choose video quality:</i>",
        reply_markup=InlineKeyboardMarkup(rows),
    )


@app.on_callback_query(filters.regex(r"^ytf:"))
@guarded
def cb_format_pick(client, cq):
    """A concrete format was chosen. Video-only formats get BEST audio
    merged automatically (the old second "🎚 Merge which audio?" step is
    gone — nobody ever wants a silent video; the rare no-audio case is
    covered by the 🔇-labeled buttons which already skip merging)."""
    _, token, idx = cq.data.split(":", 2)
    session = state.get_quality_session(token)
    if not session:
        return cq.answer("Expired — send the link again.", show_alert=True)
    title, options = state.PickerFormats.load(token)
    if not options or int(idx) >= len(options):
        return cq.answer("Menu expired.", show_alert=True)
    opt = options[int(idx)]

    selector = opt["selector"]
    if opt.get("needs_audio"):
        selector = f"{selector}+ba/b"   # auto-merge best audio
    cq.answer()
    _launch_leech_from_menu(client, cq, token, session, selector)


@app.on_callback_query(filters.regex(r"^ytsubs:"))
@guarded
def cb_toggle_subs(client, cq):
    token = cq.data.split(":", 1)[1]
    session = state.get_quality_session(token)
    if not session:
        return cq.answer("Expired — send the link again.", show_alert=True)
    chat_id = cq.message.chat.id
    cur = bool(state.get_prefs(chat_id).get("embed_subs", False))
    state.set_pref(chat_id, "embed_subs", not cur)
    cq.answer("Subtitles " + ("enabled (will embed into video)" if not cur else "disabled"))
    title, options = state.PickerFormats.load(token)
    if options:
        _do_picker(client, cq.message, cq.message.id, session["url"], session["dest"],
                   session["zip_output"], None, None, title, options, token=token)


@app.on_callback_query(filters.regex(r"^ytback:"))
@guarded
def cb_format_back(client, cq):
    token = cq.data.split(":", 1)[1]
    session = state.get_quality_session(token)
    if session:
        try:
            status = cq.message
            title, options = state.PickerFormats.load(token)
            _do_picker(client, status, status.id, session["url"], session["dest"],
                       session["zip_output"], None, None, title, options, token=token)
            return cq.answer()
        except Exception:
            pass
    cq.answer("Expired — send the link again.", show_alert=True)


def _launch_leech_from_menu(client, cq, token, session, selector):
    extra = state.QualityExtra.take(token)
    state.pop_quality_session(token)
    cq.answer()
    _launch_status_and_job(client, cq.message.chat.id, cq.message.id, session,
                           selector, extra)


def _launch_status_and_job(client, chat_id, reply_msg_id_unused, session,
                           selector, extra):
    task_id = new_task_id()
    tag = f" 📦→{config.DEST_LABEL[session['dest']]}" if session["zip_output"] else f" →{config.DEST_LABEL[session['dest']]}"
    # Anchor to session["reply_to"] (the ORIGINAL command message, already
    # inside the right topic) — this Pyrogram fork has no message_thread_id
    # param, so (WZML-X-style) a new send needs reply_to_message_id pointing
    # at a message already in the topic, or it lands in the group's General
    # topic instead of the one the user is actually chatting in.
    _q_pos = state.task_queue.qsize() + 1
    _q_note = f" (queue #{_q_pos})" if len(state.ACTIVE_JOBS) >= config.QUEUE_WORKERS else ""
    status = client.send_message(
        chat_id,
        f"🔎 Queued{tag}{_q_note} — <code>{esc(task_id)}</code>",
        reply_to_message_id=session["reply_to"],
        reply_markup=cancel_kb(task_id))
    task_dir = os.path.join(config.DOWNLOAD_DIR, task_id)
    state.register_job(task_id, chat_id, status.id, "yt-dlp", task_dir)
    state.task_queue.put((run_leech_job,
                           (client, chat_id, status.id, session["url"], task_id,
                            session["reply_to"], session["dest"], session["zip_output"],
                            selector, extra.get("rename"), extra.get("folder"),
                            None, True, session.get("file_anchor"), None, None,
                            extra.get("unzip", False), extra.get("password"),
                            extra.get("split_bytes"), extra.get("use_cookies", True))))


# Legacy ytq: handler kept for the old bucket-style callbacks (in case an
# old message is still on screen) and the plain "Best" path.
@app.on_callback_query(filters.regex(r"^ytq:"))
@guarded
def cb_quality_pick(client, cq):
    _, token, selector = cq.data.split(":", 2)
    session = state.pop_quality_session(token)
    if not session:
        return cq.answer("This picker expired — send the link again.", show_alert=True)
    extra = state.QualityExtra.take(token)
    cq.answer()
    task_id = new_task_id()
    tag = f" 📦→{config.DEST_LABEL[session['dest']]}" if session["zip_output"] else f" →{config.DEST_LABEL[session['dest']]}"
    status = cq.message.reply_text(f"🔎 Queued{tag} — <code>{esc(task_id)}</code>", reply_markup=cancel_kb(task_id))
    task_dir = os.path.join(config.DOWNLOAD_DIR, task_id)
    state.register_job(task_id, cq.message.chat.id, status.id, "yt-dlp", task_dir)
    state.task_queue.put((run_leech_job,
                           (client, cq.message.chat.id, status.id, session["url"], task_id,
                            session["reply_to"], session["dest"], session["zip_output"], selector,
                            extra.get("rename"), extra.get("folder"),
                            None, True, session.get("file_anchor"), None, None,
                            extra.get("unzip", False), extra.get("password"),
                            extra.get("split_bytes"), extra.get("use_cookies", True))))


@app.on_callback_query(filters.regex(r"^ytqcancel:"))
@guarded
def cb_quality_cancel(client, cq):
    token = cq.data.split(":", 1)[1]
    state.pop_quality_session(token)
    safe_edit(cq, "Cancelled.")
    cq.answer()


@app.on_callback_query(filters.regex(r"^ytretry:"))
@guarded
def cb_quality_retry(client, cq):
    token = cq.data.split(":", 1)[1]
    t = state.pop_retry_token(token)
    if not t:
        return cq.answer("Expired — send the link again.", show_alert=True)
    cq.answer("Retrying…")
    safe_edit(cq, "🔎 Checking available qualities… (retry)")
    try:
        title, options, is_pl = engine.probe_qualities(t["url"], cq.message.chat.id)
        video_opts = [o for o in options[1:] if "🎵" not in o["label"]]
        if not is_pl and len(video_opts) == 1:
            return queue_leech_job(client, cq.message, t["url"], t["dest"],
                                   t["zip_output"], rename=t["rename"], folder=t["folder"])
        _do_picker(client, cq.message, cq.message.id, t["url"], t["dest"],
                   t["zip_output"], t["rename"], t["folder"], title, options)
    except Exception as e:
        logger.warning(f"retry probe still failing for {t['url']}: {e}")
        queue_leech_job(client, cq.message, t["url"], t["dest"],
                        zip_output=t["zip_output"], rename=t["rename"], folder=t["folder"])


def queue_telegram_media_job(client, message, media_msg, dest, zip_output=False,
                             rename=None, folder=None, unzip_output=False,
                             password=None, split_bytes=None):
    """Handles `/m`/`/l` (etc.) used as a reply to a file already in the
    chat — re-downloads that file via Pyrogram and re-uploads it to the
    requested destination, instead of requiring a URL."""
    if not state.ensure_free(config.MIN_FREE_MB):
        return message.reply_text("❌ Disk full, try again later.")
    task_id = new_task_id()
    tag = f"📦→{config.DEST_LABEL[dest]}" if zip_output else f"→{config.DEST_LABEL[dest]}"
    status = message.reply_text(f"🔎 Queued {tag} — <code>{esc(task_id)}</code>", reply_markup=cancel_kb(task_id))
    task_dir = os.path.join(config.DOWNLOAD_DIR, task_id)
    state.register_job(task_id, message.chat.id, status.id, "tg-media", task_dir)
    state.task_queue.put((run_telegram_media_job,
                           (client, message.chat.id, status.id, media_msg, task_id, message.id, dest,
                            zip_output, rename, folder, file_anchor(message),
                            unzip_output, password, split_bytes)))


def run_telegram_media_job(client, chat_id, msg_id, media_msg, task_id, reply_to, dest,
                           zip_output=False, rename=None, folder=None, file_anchor=None,
                           unzip_output=False, password=None, split_bytes=None):
    task_dir = os.path.join(config.DOWNLOAD_DIR, task_id)
    os.makedirs(task_dir, exist_ok=True)
    try:
        throttled_edit(client, chat_id, msg_id, "⬇️ Fetching from Telegram…", markup=cancel_kb(task_id), force=True)
        samples, last_edit = [], [0.0]

        def progress(current, total):
            if state.is_cancelled(task_id):
                raise state.CancelledError("cancelled by user")
            now = time.time()
            if now - last_edit[0] < 1.5 and current != total:
                return
            last_edit[0] = now
            samples.append((current, now))
            if len(samples) > 6:
                samples.pop(0)
            text = (f"⬇️ <b>Fetching from Telegram…</b>\n{bar(current, total)}\n"
                    f"<code>{fmtsz(current)} / {fmtsz(total)}</code>  •  ⚡ {smooth_speed(samples)}")
            throttled_edit(client, chat_id, msg_id, text, markup=cancel_kb(task_id))

        fpath = client.download_media(media_msg, file_name=os.path.join(task_dir, ""), progress=progress)
        if not fpath:
            return throttled_edit(client, chat_id, msg_id, "❌ Couldn't fetch that message's file.", force=True)

        if state.is_cancelled(task_id):
            return throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)

        fpath = fix_unknown_ext(fpath)

        if unzip_output:
            from . import archives as _arch
            if _arch.is_archive_file(fpath):
                from .handlers_zip import _finish_unzip
                return _finish_unzip(
                    client, chat_id, msg_id, task_id, fpath, task_dir, reply_to,
                    dest=dest, folder=folder, file_anchor=file_anchor,
                    password=password, split_bytes=split_bytes,
                )

        if zip_output and fpath.lower().endswith(".zip"):
            # source is ALREADY a zip — re-zipping would build zpath == fpath
            # and ZipFile("w") truncates the just-downloaded file before
            # reading it (the ENOENT-on-upload crash). Send as-is.
            pass
        elif zip_output:
            from .utils import zip_files as _zip_files
            zpath = os.path.join(task_dir, os.path.splitext(os.path.basename(fpath))[0] + ".zip")
            _zcb = ui.make_progress_cb(
                client, chat_id, msg_id, task_id,
                "📦", "Zipping", filename=os.path.basename(zpath),
                total_hint=os.path.getsize(fpath),
            )
            _zip_files([fpath], zpath, progress_cb=_zcb,
                       cancelled=lambda: state.is_cancelled(task_id))
            os.remove(fpath)
            fpath = zpath

        size = os.path.getsize(fpath)
        links = []
        file_kb = None
        if dest == "telegram":
            throttled_edit(client, chat_id, msg_id, f"☁️ Uploading… (<code>{fmtsz(size)}</code>)", markup=cancel_kb(task_id), force=True)
            uploader.upload_to_telegram(client, chat_id, fpath, msg_id,
                                        reply_to=file_anchor, task_id=task_id,
                                        split_bytes=split_bytes)
        else:
            _ucb = ui.make_progress_cb(
                client, chat_id, msg_id, task_id,
                "☁️", "Uploading to Drive", filename=rename or os.path.basename(fpath),
                total_hint=size,
            )
            _ucb(0, size)
            info = drive.upload_file_full(fpath, progress_cb=_ucb, task_id=task_id,
                                          rename=rename, folder=folder, chat_id=chat_id)
            if info:
                links.append(info["link"])
                file_kb = mk_kb(info, [[
                    InlineKeyboardButton("✏️ Rename", callback_data=f"qren:{info['id']}"),
                    InlineKeyboardButton("🗑 Delete", callback_data=f"qdel:{info['id']}"),
                ]])

        summary = f"✅ Done — <code>{fmtsz(size)}</code> → {config.DEST_LABEL[dest]}"
        if links:
            summary += "\n" + "\n".join(links)
        throttled_edit(client, chat_id, msg_id, summary, markup=file_kb, force=True)
        autoclean_if_enabled(client, chat_id, msg_id, reply_to, dest)

    except state.CancelledError:
        throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)
    except Exception as e:
        logger.exception(f"[{task_id}] telegram-media job failed")
        throttled_edit(client, chat_id, msg_id, f"❌ Failed: <code>{esc(str(e)[:300])}</code>", force=True)
    finally:
        state.drop_job(task_id)
        state.drop_url_by_task(task_id)
        shutil.rmtree(task_dir, ignore_errors=True)


# ── /setthumb removed — thumbnails are fully automatic now (natural):
#    the source video's own cover, else an ffmpeg frame grab. ────────────


GDRIVE_RE = re.compile(
    r"drive\.google\.com/(?:file/d/|drive/folders/|open\?id=|drive/u/\d+/folders/)([\w-]+)"
    r"|drive\.google\.com/uc\?(?:export=download&)?id=([\w-]+)"
    r"|drive\.usercontent\.google\.com/download\?id=([\w-]+)"
    r"|docs\.google\.com/uc\?(?:export=download&)?id=([\w-]+)"
    r"|drive\.google\.com/drive/(?:u/\d+/|mobile/)*folders/([\w-]+)"
)

def _gdrive_file_id(url):
    """file_id for ANY recognized Google Drive link form (file/folder/uc/
    usercontent download, mobile/u/ folder forms), else None. Used by the
    router so no Drive link variant can fall through to yt-dlp's generic
    extractor (the usercontent.google.com host form did exactly that — its
    host isn't drive.google.com, so the old host check missed it)."""
    m = GDRIVE_RE.search(url)
    if not m:
        return None
    # groups(): returns None for non-participating groups
    return next((g for g in m.groups() if g), None)


def dispatch_link(client, message, url, dest, zip_output=False, rename=None, folder=None,
                  format_selector=None, extra_args=None, unzip_output=False,
                  password=None, split_bytes=None):
    """Routes url to the right downloader carrying ALL global flags
    (dest, zip_output, unzip_output, password, split_bytes, rename, folder, -f)."""
    host = _host_of(url)

    if url.startswith("magnet:") or url.lower().endswith(".torrent"):
        from .handlers_subproc import queue_subprocess_job
        return queue_subprocess_job(client, message, "torrent", url, dest, zip_output,
                                     extra_args=extra_args, folder=folder,
                                     unzip_output=unzip_output, rename=rename,
                                     password=password, split_bytes=split_bytes)

    if host in ("drive.google.com", "drive.usercontent.google.com", "docs.google.com"):
        fid = _gdrive_file_id(url)
        if fid:
            return queue_gdrive_job(client, message, fid, dest, zip_output,
                                     rename=rename, folder=folder,
                                     unzip_output=unzip_output, password=password,
                                     split_bytes=split_bytes)
        return message.reply_text(
            "☁️ That's a Google Drive URL but I couldn't find a file/folder id in it.\n"
            "Open it in Drive and share the direct file or folder link "
            "(<code>drive.google.com/file/d/…</code> or <code>/folders/…</code>).")

    if any(host == h or host.endswith("." + h) for h in config.IG_HOSTS):
        from .handlers_instagram import dispatch_instagram
        return dispatch_instagram(client, message, url, dest,
                                  extra_args=extra_args, folder=folder)

    if not format_selector and not engine.is_direct_file_link(url):
        from .handlers_subproc import is_gallery_dl_url, queue_subprocess_job
        from . import net_helpers as _nh
        if _nh.is_gofile_url(url) or is_gallery_dl_url(url):
            logger.info(f"auto-routing gallery-dl supported site: {url}")
            return queue_subprocess_job(client, message, "gallery", url, dest, zip_output,
                                         extra_args=extra_args, folder=folder,
                                         unzip_output=unzip_output, rename=rename,
                                         password=password, split_bytes=split_bytes)

    queue_leech_job(client, message, url, dest, zip_output, rename=rename, folder=folder,
                    format_selector=format_selector, extra_args=extra_args,
                    unzip_output=unzip_output, password=password, split_bytes=split_bytes)


def queue_gdrive_job(client, message, file_id, dest, zip_output=False, rename=None, folder=None,
                     unzip_output=False, password=None, split_bytes=None):
    if not drive.enabled():
        return message.reply_text(
            "☁️ That's a Google Drive link, but Drive isn't configured on this bot "
            "(missing GCP credentials in <code>.env</code>) — I can't fetch it without API access."
        )
    if not state.ensure_free(config.MIN_FREE_MB):
        return message.reply_text("❌ Disk full, try again later.")
    task_id = new_task_id()
    mode_icon = "📂" if unzip_output else ("📦" if zip_output else "")
    tag = f" {mode_icon}→{config.DEST_LABEL[dest]}"
    status = message.reply_text(f"🔎 Queued{tag} — <code>{esc(task_id)}</code>", reply_markup=cancel_kb(task_id))
    task_dir = os.path.join(config.DOWNLOAD_DIR, task_id)
    state.register_job(task_id, message.chat.id, status.id, "gdrive", task_dir)
    state.task_queue.put((run_gdrive_job,
                           (client, message.chat.id, status.id, file_id, task_id, message.id,
                            dest, zip_output, rename, folder, file_anchor(message),
                            unzip_output, password, split_bytes)))


def run_gdrive_job(client, chat_id, msg_id, file_id, task_id, reply_to, dest,
                   zip_output=False, rename=None, folder=None, file_anchor=None,
                   unzip_output=False, password=None, split_bytes=None, cleanup=True):
    task_dir = os.path.join(config.DOWNLOAD_DIR, task_id)
    os.makedirs(task_dir, exist_ok=True)
    try:
        throttled_edit(client, chat_id, msg_id, "🔎 Checking Drive link…", markup=cancel_kb(task_id), force=True)
        src_acct = state.get_drive_account(chat_id)
        meta = drive.get_file_any(file_id, account=src_acct)
        if isinstance(meta, dict) and meta.get("_account"):
            src_acct = meta["_account"]
        if not meta:
            return throttled_edit(
                client, chat_id, msg_id,
                "❌ Couldn't read that Drive link — it may be private (not shared with "
                "this bot's Drive account) or deleted.",
                force=True,
            )

        if meta.get("mimeType") == "application/vnd.google-apps.folder":
            # Overview FIRST (pure API, no downloads): what's inside, how big.
            ov = _drive_folder_overview(meta["id"], account=src_acct)
            lines = [f"📂 <b>{esc(meta.get('name', 'folder'))}</b> — overview",
                     f"📄 {ov['files']} file(s) • 📦 {fmtsz(ov['bytes'])}"]
            bits = []
            if ov["video"]:
                bits.append(f"🎬 {ov['video']} video")
            if ov["image"]:
                bits.append(f"🖼 {ov['image']} image")
            if ov["audio"]:
                bits.append(f"🎵 {ov['audio']} audio")
            if ov["other"]:
                bits.append(f"📎 {ov['other']} other")
            if bits:
                lines.append(" · ".join(bits))

            # Fast server-side recursive Drive-to-Drive folder mirror!
            # Preserves the EXACT source folder name and full nested subfolder tree.
            _ckind, _ = state.get_cloud_target(chat_id)
            if dest == "drive" and not zip_output and not unzip_output and _ckind == "gdrive":
                lines.append("⚡ Mirroring folder tree inside Google Drive (preserving structure)…")
                throttled_edit(client, chat_id, msg_id, "\n".join(lines),
                               markup=cancel_kb(task_id), force=True)
                last_cb = [0.0]
                def _fprog(copied, cbytes, cur_name):
                    now = time.time()
                    if now - last_cb[0] < 2.0 and copied < ov["files"]:
                        return
                    last_cb[0] = now
                    throttled_edit(
                        client, chat_id, msg_id,
                        ui.transfer_card(
                            "⚡", f"Mirroring {meta.get('name', 'folder')[:40]}",
                            cur_name, copied, ov["files"],
                            size_text=f"<code>{copied}</code> / <code>{ov['files'] or '?'}</code> files • <code>{fmtsz(cbytes)}</code>",
                        ),
                        markup=cancel_kb(task_id),
                    )
                res = drive.copy_folder_recursive(
                    meta["id"], src_folder_name=meta.get("name"),
                    folder=folder, rename=rename, chat_id=chat_id,
                    src_account=src_acct, task_id=task_id,
                    progress_cb=_fprog, fallback_dir=os.path.join(task_dir, "_fb"),
                )
                done_kb = mk_kb({"id": res["id"]}, [[
                    InlineKeyboardButton("🔗 Get link", callback_data=f"qlink:{res['id']}"),
                    InlineKeyboardButton("✏️ Rename", callback_data=f"qren:{res['id']}"),
                ], [
                    InlineKeyboardButton("🗑 Delete", callback_data=f"qdel:{res['id']}"),
                ]])
                summary = (
                    f"⚡ <b>{esc(res['name'])}</b> (folder mirrored — structure preserved)\n"
                    f"📄 <code>{res['copied']}</code> file(s) • 📁 <code>{res['folders']}</code> folder(s) • "
                    f"📦 <code>{fmtsz(res['bytes'])}</code> → {config.DEST_LABEL[dest]}"
                )
                if folder:
                    summary += f" 📁<code>{esc(folder)}</code>"
                if res["errors"]:
                    summary += f"\n⚠️ {len(res['errors'])} failed"
                summary += f"\n{res['link']}"
                throttled_edit(client, chat_id, msg_id, summary, markup=done_kb, force=True)
                autoclean_if_enabled(client, chat_id, msg_id, reply_to, dest)
                return

            lines.append("⏳ Starting — every file is sent the moment it's downloaded "
                         "and deleted right after its upload…")
            throttled_edit(client, chat_id, msg_id, "\n".join(lines), force=True)

            if unzip_output and not zip_output:
                from .handlers_zip import run_unzip_drive_job
                return run_unzip_drive_job(
                    client, chat_id, msg_id, meta["id"], task_id, reply_to,
                    dest=dest, folder=folder, file_anchor=file_anchor,
                    password=password, split_bytes=split_bytes,
                )

            if zip_output:
                _download_gdrive_folder(client, chat_id, msg_id, task_id, meta, task_dir, account=src_acct)
            else:
                disp = LiveDispatcher(client, chat_id, msg_id, task_dir, dest,
                                      reply_to=file_anchor, task_id=task_id, folder=folder,
                                      title=meta.get("name", "folder"),
                                      total_files=ov["files"], total_bytes=ov["bytes"],
                                      preserve_tree=True, split_bytes=split_bytes)
                try:
                    _download_gdrive_folder(client, chat_id, msg_id, task_id, meta, task_dir,
                                            disp=disp, account=src_acct)
                    if state.is_cancelled(task_id):
                        # route through finalize (not just stop()) so the
                        # executor threads shut down deterministically —
                        # pending workers see the cancel flag and discard
                        # themselves, and their finally-block deletes the
                        # partial files they were holding.
                        try:
                            disp.finalize(timeout=60)
                        except Exception:
                            disp.stop()   # timeout waiting on stragglers — just stop
                        return throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)
                    sent, errors = disp.finalize(timeout=1800)
                except BaseException:
                    disp.stop()   # never leak the watcher thread on error paths
                    raise
                if sent == 0 and not errors:
                    return throttled_edit(client, chat_id, msg_id,
                                          "❌ Nothing to upload — the folder may be empty.", force=True)
                summary = f"✅ Done — {sent} file(s) → {config.DEST_LABEL[dest]}"
                if errors:
                    summary += f"\n⚠️ {len(errors)} failed."
                throttled_edit(client, chat_id, msg_id, summary, force=True)
                autoclean_if_enabled(client, chat_id, msg_id, reply_to, dest)
                return
        else:
            # Instant server-side Drive-to-Drive copy when mirroring to Google Drive
            # (0 bytes local transfer, completes in <1s). Falls back to fast download+upload
            # if target is an rclone remote, zip is requested, or cross-account copy is denied.
            _ckind, _ = state.get_cloud_target(chat_id)
            if dest == "drive" and not zip_output and not unzip_output and _ckind == "gdrive":
                try:
                    throttled_edit(client, chat_id, msg_id, "⚡ Copying server-side inside Google Drive…", force=True)
                    cinfo = drive.copy_file(
                        meta["id"], rename=rename, folder=folder,
                        chat_id=chat_id, orig_name=meta.get("name"),
                    )
                    if cinfo:
                        done_kb = mk_kb(cinfo, [[
                            InlineKeyboardButton("🔗 Get link", callback_data=f"qlink:{cinfo['id']}"),
                            InlineKeyboardButton("📥 Send to Telegram", callback_data=f"qsnd:{cinfo['id']}"),
                        ], [
                            InlineKeyboardButton("✏️ Rename", callback_data=f"qren:{cinfo['id']}"),
                            InlineKeyboardButton("🗑 Delete", callback_data=f"qdel:{cinfo['id']}"),
                        ]])
                        sz_txt = fmtsz(cinfo.get("size") or int(meta.get("size") or 0))
                        summary = (f"⚡ <b>{esc(cinfo['name'])}</b> (instant Drive copy)\n"
                                   f"📦 <code>{sz_txt}</code> → {config.DEST_LABEL[dest]}")
                        if folder:
                            summary += f" 📁<code>{esc(folder)}</code>"
                        summary += f"\n{cinfo['link']}"
                        throttled_edit(client, chat_id, msg_id, summary, markup=done_kb, force=True)
                        autoclean_if_enabled(client, chat_id, msg_id, reply_to, dest)
                        return
                except Exception as ce:
                    logger.info(f"[{task_id}] server-side Drive copy skipped ({ce}) — downloading instead")
            _download_gdrive_single(client, chat_id, msg_id, task_id, meta, task_dir)

        if state.is_cancelled(task_id):
            return throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)

        entries = [os.path.join(r, f) for r, _, fs in os.walk(task_dir) for f in fs]
        if not entries:
            return throttled_edit(client, chat_id, msg_id, "❌ Nothing to upload — the file may be empty.", force=True)

        if unzip_output and not zip_output:
            from . import archives as _arch
            if len(entries) == 1 and _arch.is_archive_file(entries[0]):
                from .handlers_zip import _finish_unzip
                return _finish_unzip(
                    client, chat_id, msg_id, task_id, entries[0], task_dir, reply_to,
                    dest=dest, folder=folder, file_anchor=file_anchor,
                    password=password, split_bytes=split_bytes,
                )

        if zip_output:
            from .utils import zip_files as _zip_files
            zpath = os.path.join(config.DOWNLOAD_DIR, f"{task_id}.zip")
            try:
                _zcb = ui.make_progress_cb(
                    client, chat_id, msg_id, task_id,
                    "📦", "Zipping", filename=rename or f"{meta.get('name', task_id)}.zip",
                )
                _zip_files(entries, zpath, base_dir=task_dir, progress_cb=_zcb,
                           cancelled=lambda: state.is_cancelled(task_id))
                size = os.path.getsize(zpath)
                info = None
                done_kb = None
                if dest == "telegram":
                    uploader.upload_to_telegram(client, chat_id, zpath, msg_id,
                                                reply_to=file_anchor, task_id=task_id,
                                                split_bytes=split_bytes)
                else:
                    _ucb = ui.make_progress_cb(
                        client, chat_id, msg_id, task_id,
                        "☁️", "Uploading to Drive", filename=rename or os.path.basename(zpath),
                        total_hint=size,
                    )
                    _ucb(0, size)
                    info = drive.upload_file_full(zpath, progress_cb=_ucb, task_id=task_id,
                                                  rename=rename, folder=folder, chat_id=chat_id)
                    if info:   # was the only Drive card with no buttons at all
                        done_kb = mk_kb(info, [[
                            InlineKeyboardButton("🔗 Get link", callback_data=f"qlink:{info['id']}"),
                        ], [
                            InlineKeyboardButton("✏️ Rename", callback_data=f"qren:{info['id']}"),
                            InlineKeyboardButton("🗑 Delete", callback_data=f"qdel:{info['id']}"),
                        ]])
                summary = f"✅ Done — <code>{fmtsz(size)}</code> → {config.DEST_LABEL[dest]}"
                if info and info.get("link"):
                    summary += f"\n{info['link']}"
                throttled_edit(client, chat_id, msg_id, summary, markup=done_kb, force=True)
            finally:
                # zpath lives OUTSIDE task_dir (so zip_dir can't zip itself) —
                # without this finally, any upload error leaked the archive
                # in downloads/ forever (purge_stale only scans dirs).
                try:
                    os.remove(zpath)
                except OSError:
                    pass
        else:
            fpath = fix_unknown_ext(entries[0])
            size = os.path.getsize(fpath)
            done_kb = None
            link = None
            final_name = os.path.basename(fpath)
            if dest == "telegram":
                if rename:
                    rename = rename.strip()
                    ext = os.path.splitext(fpath)[1]
                    if ext and not rename.lower().endswith(ext.lower()):
                        rename = rename + ext
                    new_path = os.path.join(os.path.dirname(fpath), rename)
                    try:
                        os.rename(fpath, new_path)
                        fpath = new_path
                    except OSError:
                        pass
                    size = os.path.getsize(fpath)
                throttled_edit(client, chat_id, msg_id, f"☁️ Uploading… (<code>{fmtsz(size)}</code>)", markup=cancel_kb(task_id), force=True)
                uploader.upload_to_telegram(client, chat_id, fpath, msg_id,
                                            reply_to=file_anchor, task_id=task_id)
            else:
                _ucb = ui.make_progress_cb(
                    client, chat_id, msg_id, task_id,
                    "☁️", "Uploading to Drive", filename=rename or os.path.basename(fpath),
                    total_hint=size,
                )
                _ucb(0, size)
                info = drive.upload_file_full(fpath, progress_cb=_ucb, task_id=task_id,
                                              rename=rename, folder=folder, chat_id=chat_id)
                if info:
                    link = info["link"]
                    done_kb = mk_kb(info, [[
                        InlineKeyboardButton("🔗 Get link", callback_data=f"qlink:{info['id']}"),
                        InlineKeyboardButton("📥 Send to Telegram", callback_data=f"qsnd:{info['id']}"),
                    ], [
                        InlineKeyboardButton("✏️ Rename", callback_data=f"qren:{info['id']}"),
                        InlineKeyboardButton("🗑 Delete", callback_data=f"qdel:{info['id']}"),
                    ]])
            summary = (f"✅ <b>{esc(final_name)}</b>\n"
                       f"📦 <code>{fmtsz(size)}</code> → {config.DEST_LABEL[dest]}")
            if folder and dest == "drive":
                summary += f" 📁<code>{esc(folder)}</code>"
            if link:
                summary += f"\n{link}"
            throttled_edit(client, chat_id, msg_id, summary, markup=done_kb, force=True)

        autoclean_if_enabled(client, chat_id, msg_id, reply_to, dest)

    except state.CancelledError:
        throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)
    except Exception as e:
        logger.exception(f"[{task_id}] gdrive job failed")
        throttled_edit(client, chat_id, msg_id, f"❌ Failed: <code>{esc(str(e)[:300])}</code>", force=True)
    finally:
        if cleanup:
            state.drop_job(task_id)
            shutil.rmtree(task_dir, ignore_errors=True)


def _drive_folder_overview(folder_id, account=None):
    """Cheap API-only walk (no downloads): counts files, sums bytes and
    buckets them by broad type, so the user gets an overview of what's
    inside a Drive folder link BEFORE anything is fetched. Capped at the
    same 2000-item limit the downloader uses."""
    FOLDER_MIME = "application/vnd.google-apps.folder"
    stats = {"files": 0, "bytes": 0, "video": 0, "image": 0, "audio": 0, "other": 0}

    def _bucket(mime):
        mime = mime or ""
        for k in ("video", "image", "audio"):
            if mime.startswith(k + "/"):
                return k
        return "other"

    def walk(fid, depth):
        if depth > 8 or stats["files"] >= 2000:
            return
        for f in drive.list_folder_any(fid, account=account):
            if f.get("mimeType") == FOLDER_MIME:
                walk(f["id"], depth + 1)
            else:
                stats["files"] += 1
                stats["bytes"] += int(f.get("size") or 0)
                stats[_bucket(f.get("mimeType"))] += 1

    try:
        walk(folder_id, 0)
    except Exception as e:
        logger.warning(f"folder overview walk failed: {e}")
    return stats


def _download_gdrive_single(client, chat_id, msg_id, task_id, meta, task_dir):
    from .utils import safe_filename
    fname = safe_filename(meta.get("name"), "file")
    fpath = os.path.join(task_dir, fname)
    src_acct = meta.get("_account") or state.get_drive_account(chat_id)
    expected_total = int(meta.get("size") or 0)
    samples = []
    last_edit = [0.0]

    def _prog(done, ctotal):
        now = time.time()
        tot = ctotal or expected_total
        if now - last_edit[0] < 2.0 and (not tot or done < tot):
            return
        last_edit[0] = now
        samples.append((done, now))
        if len(samples) > 6:
            samples.pop(0)
        text = ui.transfer_card(
            "⬇️", "Downloading from Drive", fname, done, tot,
            speed=smooth_speed(samples),
        )
        throttled_edit(client, chat_id, msg_id, text, markup=cancel_kb(task_id))

    throttled_edit(
        client, chat_id, msg_id,
        f"⬇️ <b>Downloading from Drive…</b>\n📄 <code>{esc(fname)}</code>"
        + (f" ({fmtsz(expected_total)})" if expected_total else ""),
        markup=cancel_kb(task_id), force=True,
    )
    drive.download_file_content(
        meta["id"], fpath, task_id=task_id,
        mime_type=meta.get("mimeType"), progress_cb=_prog, account=src_acct,
    )


def _download_gdrive_folder(client, chat_id, msg_id, task_id, folder_meta, task_dir,
                            disp=None, account=None):
    """Walks a Drive folder, downloading each file. disp (the streaming
    dispatcher) makes download progress LIVE and unambiguous during the
    overlap: its header shows sent X/N, and a callback updates the
    current-download line with per-chunk byte progress — so during the
    'file 2 uploads while file 3 downloads' phase BOTH sides are visible."""
    root = os.path.join(task_dir, folder_meta.get("name", "folder"))
    os.makedirs(root, exist_ok=True)

    def walk(folder_id, local_dir, depth=0):
        if state.is_cancelled(task_id) or depth > 8:
            return
        for f in drive.list_folder_any(folder_id, account=account):
            if state.is_cancelled(task_id):
                return
            if f.get("mimeType") == "application/vnd.google-apps.folder":
                from .utils import safe_filename
                sub = os.path.join(local_dir, safe_filename(f.get("name"), "folder"))
                os.makedirs(sub, exist_ok=True)
                walk(f["id"], sub, depth + 1)
            else:
                from .utils import safe_filename
                fname = safe_filename(f.get("name"), f["id"])
                expected_total = int(f.get("size") or 0)

                if disp is not None:
                    def _dprog(done, ctotal, _n=[0], _fname=fname, _total=expected_total):
                        now = time.time()
                        if now - _n[0] < 1.5 and done != _total:
                            return
                        _n[0] = now
                        disp._set_download(_fname, done, ctotal or _total)
                    disp._set_download(fname, 0, expected_total, force=True)
                else:
                    _dprog = ui.make_progress_cb(
                        client, chat_id, msg_id, task_id,
                        "⬇️", "Downloading from Drive",
                        filename=fname, total_hint=expected_total,
                    )
                    _dprog(0, expected_total)
                try:
                    drive.download_file_content(
                        f["id"], os.path.join(local_dir, fname),
                        task_id=task_id, mime_type=f.get("mimeType"),
                        progress_cb=_dprog, account=account)
                except state.CancelledError:
                    raise
                except Exception as e:
                    logger.warning(f"[{task_id}] gdrive folder item failed: {f.get('name')}: {e}")
                finally:
                    if disp is not None:
                        disp._set_download(None, 0, 0)

    walk(folder_meta["id"], root)



def queue_leech_job(client, message, url, dest, zip_output=False, format_selector=None,
                    rename=None, folder=None, extra_args=None, unzip_output=False,
                    password=None, split_bytes=None, use_cookies=True):
    task_id = new_task_id()
    mode_icon = "📂" if unzip_output else ("📦" if zip_output else "")
    tag = f" {mode_icon}→{config.DEST_LABEL[dest]}"
    status = message.reply_text(f"🔎 Queued{tag} — <code>{esc(task_id)}</code>", reply_markup=cancel_kb(task_id))
    task_dir = os.path.join(config.DOWNLOAD_DIR, task_id)
    state.register_job(task_id, message.chat.id, status.id, "yt-dlp", task_dir)
    state.register_url(url, task_id)
    state.task_queue.put((run_leech_job,
                           (client, message.chat.id, status.id, url, task_id, message.id, dest,
                            zip_output, format_selector, rename, folder,
                            None, True, file_anchor(message), None, extra_args,
                            unzip_output, password, split_bytes, use_cookies)))


def run_batch_leech_job(client, chat_id, msg_id, urls, task_id, reply_to, dest,
                        zip_output=False, format_selector=None, folder=None,
                        file_anchor=None, extra_args=None, unzip_output=False,
                        password=None, split_bytes=None):
    """Batch links in ONE job with the Drive-folder look: a single status
    message whose header tracks the batch (📂 Batch — 2/5 processed) while
    each link's own download/upload bar renders underneath it. Links are
    processed SEQUENTIALLY in one worker so their progress edits can't
    fight each other (the flicker bug), files stream out per link, and a
    final batch summary lands as its own message."""
    task_dir = os.path.join(config.DOWNLOAD_DIR, task_id)
    os.makedirs(task_dir, exist_ok=True)
    t_start = time.time()
    total = len(urls)
    batch = {"i": 0, "failed": 0, "files": 0, "bytes": 0}

    def prefix_fn():
        left = total - batch["i"]
        return (f"📂 <b>Batch</b> — {batch['i']}/{total} done • {left} left • "
                f"{fmtsz(batch['bytes'])} sent")

    def bump(path, size):
        batch["files"] += 1
        batch["bytes"] += size

    try:
        for url in urls:
            if state.is_cancelled(task_id):
                break
            batch["i"] += 1
            try:
                run_leech_job(client, chat_id, msg_id, url, task_id, reply_to, dest,
                              zip_output, format_selector, None, folder,
                              progress_prefix_fn=prefix_fn, cleanup=False,
                              file_anchor=file_anchor, on_sent=bump,
                              extra_args=extra_args, unzip_output=unzip_output,
                              password=password, split_bytes=split_bytes)
            except Exception as e:
                batch["failed"] += 1
                logger.warning(f"[{task_id}] batch link failed: {e}")
                throttled_edit(client, chat_id, msg_id,
                               f"{prefix_fn()}\n⚠️ One link failed: <code>{esc(str(e)[:120])}</code>",
                               force=True)
        if state.is_cancelled(task_id):
            summary = (f"🛑 Batch cancelled — {max(0, batch['i'] - 1 - batch['failed'])}/{total} "
                       f"links finished before the stop")
        else:
            summary = (f"✅ Batch complete — {total - batch['failed']}/{total} links → "
                       f"{config.DEST_LABEL[dest]}")
        if batch["failed"]:
            summary += f"\n⚠️ {batch['failed']} failed"
        summary += f"\n⏱ {fmt_time(int(time.time() - t_start))}"
        # final result as its own plain message (the status bubble keeps the
        # last progress state as a record)
        try:
            client.send_message(chat_id, summary, reply_to_message_id=file_anchor)
        except Exception as e:
            logger.warning(f"batch summary send failed, falling back to status edit: {e}")
            throttled_edit(client, chat_id, msg_id, summary, force=True)
        autoclean_if_enabled(client, chat_id, msg_id, reply_to, dest)
    finally:
        state.drop_job(task_id)
        state.drop_url_by_task(task_id)
        shutil.rmtree(task_dir, ignore_errors=True)


def run_leech_job(client, chat_id, msg_id, url, task_id, reply_to, dest, zip_output=False,
                  format_selector=None, rename=None, folder=None,
                  progress_prefix_fn=None, cleanup=True, file_anchor=None, on_sent=None,
                  extra_args=None, unzip_output=False, password=None,
                  split_bytes=None, use_cookies=True):
    task_dir = os.path.join(config.DOWNLOAD_DIR, task_id)
    _source_thumb_url = None   # original video's thumbnail (YouTube etc.)
    t_start = time.time()
    try:
        if not state.ensure_free(config.MIN_FREE_MB):
            return throttled_edit(client, chat_id, msg_id, "❌ Disk full, try again later.", force=True)

        pref = progress_prefix_fn() if progress_prefix_fn else ""
        if pref:
            pref += "\n"
        throttled_edit(client, chat_id, msg_id, f"{pref}🔎 Resolving link…", markup=cancel_kb(task_id), force=True)

        host = _host_of(url)
        known_site = any(host == h or host.endswith("." + h) for h in config.YTDLP_AUTO_HOSTS)
        # Instagram is gallery-dl territory, never yt-dlp (WZML-X parity).
        # v15 bug: this referenced `message`, which doesn't exist inside
        # run_leech_job (it runs from the queue with explicit args) — every
        # Instagram link that reached here crashed with NameError.
        if any(host == h or host.endswith("." + h) for h in config.IG_HOSTS):
            from .handlers_subproc import queue_subprocess_job

            class _MsgShim:
                """queue_subprocess_job expects a Message (chat.id/.id/
                reply_text); rebuild the minimum surface from our args.
                reply_text() must mimic real Pyrogram semantics (quote=True
                by default in groups, i.e. reply_to_message_id=self.id) or
                the status message it creates loses its topic anchor and
                lands in the group's General topic instead of msg_id's."""
                def __init__(self):
                    self.chat = type("C", (), {"id": chat_id})()
                    self.id = msg_id
                def reply_text(self, text, **kw):
                    kw.setdefault("reply_to_message_id", self.id)
                    return client.send_message(chat_id, text, **kw)

            sub_tid = queue_subprocess_job(client, _MsgShim(), "gallery", url,
                                            dest, zip_output,
                                            extra_args=extra_args, folder=folder,
                                            anchor=file_anchor)
            # Leave an explanatory breadcrumb in THIS status bubble instead
            # of a dead "Queued" message pointing at nothing.
            if sub_tid:
                throttled_edit(client, chat_id, msg_id,
                                f"📷 Instagram link — handed to <b>gallery-dl</b> "
                                f"(job <code>{esc(sub_tid)}</code>).", force=True)
            return

        # Batch support: if a Google Drive or Gofile/gallery-dl link arrived here
        # (via run_batch_leech_job), run it inline instead of feeding it to yt-dlp.
        _batch_fid = _gdrive_file_id(url)
        if _batch_fid:
            return run_gdrive_job(
                client, chat_id, msg_id, _batch_fid, task_id, reply_to,
                dest, zip_output=zip_output, rename=rename, folder=folder,
                file_anchor=file_anchor, unzip_output=unzip_output,
                password=password, split_bytes=split_bytes, cleanup=cleanup,
            )
        if not format_selector and not engine.is_direct_file_link(url):
            from .handlers_subproc import is_gallery_dl_url, run_subprocess_job
            from . import net_helpers as _nh_b
            if _nh_b.is_gofile_url(url) or is_gallery_dl_url(url):
                return run_subprocess_job(
                    client, chat_id, msg_id, "gallery", url, task_id, reply_to,
                    dest=dest, zip_output=zip_output, extra_args=extra_args,
                    folder=folder, file_anchor=file_anchor,
                    unzip_output=unzip_output, rename=rename,
                    password=password, split_bytes=split_bytes, cleanup=cleanup,
                )
        use_direct = engine.is_direct_file_link(url)
        probed_name = None
        if not use_direct and not known_site:
            probed_name, probed = engine.probe_direct(url)
            if probed:
                logger.info(f"[{task_id}] {host} isn't text/html — treating as a direct file, not a video page")
            use_direct = bool(probed)
            if not use_direct and probed is None and engine.looks_like_file_url(url):
                # probe inconclusive (slow/dead server) + the URL path ends
                # with a file extension → direct download, never yt-dlp
                logger.info(f"[{task_id}] {host} probe inconclusive but URL has a file extension — direct download")
                use_direct = True

        if use_direct:
            with state.jobs_lock:
                if task_id in state.ACTIVE_JOBS:
                    state.ACTIVE_JOBS[task_id]["kind"] = "direct"   # /stats truth
            fpath = engine.download_direct(url, chat_id, msg_id, task_id, client, task_dir,
                                            progress_prefix_fn=progress_prefix_fn,
                                            probed_name=probed_name)
            info = None
        else:
            # PLAYLIST (WZML-X style): the yt-dlp info-dict hook is the
            # SINGLE source of truth — each entry is handed over the moment
            # its final post-processed file exists; the dispatcher runs with
            # the filesystem watcher DISABLED (a watcher here sweeps up
            # yt-dlp's intermediate format files (.f137.mp4/.f140.m4a) and
            # .meta sidecars, causing double-sends and phantom failures).
            # Each entry gets the metadata re-tag + unknown-ext fix before
            # its send, then is deleted right after it's sent.
            # /zm /zl (zip_output) bypasses streaming entirely: every entry
            # is collected and sent as ONE zip — streaming + zipping are
            # mutually exclusive by definition.
            playlist_state = {"n": 0}
            disp_holder = {}
            if zip_output:
                result = engine.download(url, chat_id, msg_id, task_id, client, task_dir,
                                         format_selector=format_selector,
                                         use_cookies=use_cookies)
                if not isinstance(result, list):
                    files = []
                else:
                    files = [p for p in result if os.path.exists(p) and os.path.getsize(p) > 0]
                if not files:
                    return throttled_edit(client, chat_id, msg_id,
                                          "❌ Playlist had no downloadable entries.", force=True)
                from .utils import zip_files as _zip_files
                stem = re.sub(r"^\d+\s*[-.]\s*", "",
                              os.path.splitext(os.path.basename(files[0]))[0]) or task_id
                zpath = os.path.join(task_dir, f"{stem}.zip")
                _zcb = ui.make_progress_cb(
                    client, chat_id, msg_id, task_id,
                    "📦", f"Zipping {len(files)} item(s)", filename=f"{stem}.zip",
                )
                _zip_files(files, zpath, progress_cb=_zcb,
                           cancelled=lambda: state.is_cancelled(task_id))
                size = os.path.getsize(zpath)
                links = []
                file_kb = None
                if dest == "drive":
                    _ucb = ui.make_progress_cb(
                        client, chat_id, msg_id, task_id,
                        "☁️", "Uploading to Drive", filename=rename or os.path.basename(zpath),
                        total_hint=size,
                    )
                    _ucb(0, size)
                    dinfo = drive.upload_file_full(zpath, progress_cb=_ucb, task_id=task_id,
                                                   rename=rename, folder=folder, chat_id=chat_id)
                    if dinfo:
                        links.append(dinfo["link"])
                        file_kb = mk_kb(dinfo, [[InlineKeyboardButton("🔗 Get link", callback_data=f"qlink:{dinfo['id']}")]])
                else:
                    throttled_edit(client, chat_id, msg_id, f"☁️ Uploading… (<code>{fmtsz(size)}</code>)", markup=cancel_kb(task_id), force=True)
                    uploader.upload_to_telegram(client, chat_id, zpath, msg_id,
                                                reply_to=file_anchor, task_id=task_id)
                summary = (f"✅ Playlist zip — {len(files)} item(s), 📦 <code>{fmtsz(size)}</code> "
                           f"→ {config.DEST_LABEL[dest]}")
                if links:
                    summary += "\n" + "\n".join(links)
                summary += f"\n⏱ {fmt_time(int(time.time() - t_start))}"
                throttled_edit(client, chat_id, msg_id, summary, markup=file_kb, force=True)
                autoclean_if_enabled(client, chat_id, msg_id, reply_to, dest)
                return
            playlist_state = {"n": 0}
            disp_holder = {}

            def _finish_entry(path):
                """WZML-X per-entry pipeline: fix ext, re-tag metadata,
                THEN submit. Returns the final path (or None to skip)."""
                fixed = fix_unknown_ext(path)
                if fixed == path and not os.path.exists(path):
                    return None   # gone before we got to it — skip
                return engine.fix_media_metadata(fixed)

            def _on_entry(path):
                try:
                    final = _finish_entry(path)
                    if not final:
                        return
                    if "disp" not in disp_holder:
                        disp_holder["disp"] = LiveDispatcher(
                            client, chat_id, msg_id, task_dir, dest,
                            reply_to=file_anchor, task_id=task_id,
                            max_workers=config.UPLOAD_WORKERS,
                            watch=False,   # info-dict hook is the ONLY feed
                            on_sent=on_sent)
                        throttled_edit(client, chat_id, msg_id,
                                       f"📂 Playlist — streaming → {config.DEST_LABEL[dest]}",
                                       force=True)
                    playlist_state["n"] += 1
                    disp_holder["disp"].submit(final)
                except Exception as ex:
                    logger.warning(f"[{task_id}] playlist entry dispatch failed: {ex}")

            result = engine.download(url, chat_id, msg_id, task_id, client, task_dir,
                                     format_selector=format_selector,
                                     on_entry_done=_on_entry,
                                     progress_prefix_fn=progress_prefix_fn,
                                     use_cookies=use_cookies)
            if result is None:
                # playlist streamed — every entry already dispatched
                d = disp_holder.get("disp")
                if d is None:
                    return throttled_edit(client, chat_id, msg_id,
                                          "❌ Playlist had no downloadable entries.", force=True)
                sent, errors = d.finalize(timeout=7200)
                summary = f"✅ Playlist done — {sent} item(s) → {config.DEST_LABEL[dest]}"
                if errors:
                    summary += f"\n⚠️ {len(errors)} failed"
                summary += f"\n⏱ {fmt_time(int(time.time() - t_start))}"
                # final result as its own plain message (like the IG summary) —
                # the status bubble stays behind as the progress record
                try:
                    client.send_message(chat_id, summary, reply_to_message_id=d.reply_to)
                except Exception as e:
                    logger.warning(f"playlist summary send failed, falling back to status edit: {e}")
                    throttled_edit(client, chat_id, msg_id, summary, force=True)
                autoclean_if_enabled(client, chat_id, msg_id, reply_to, dest)
                return
            fpath, info = result
            # Remember the ORIGINAL video's thumbnail so the Telegram upload
            # shows exactly what the YouTube page shows (WZML-X parity).
            if isinstance(info, dict):
                _source_thumb_url = info.get("thumbnail")

        if state.is_cancelled(task_id):
            return throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)

        fpath = fix_unknown_ext(fpath)
        # Per-chat /setname auto-rename template (was never called anywhere).
        # Applied BEFORE any explicit `| rename` below, which still wins.
        fpath = state.apply_name_template(chat_id, fpath)
        # WZML-X-style metadata pass: yt-dlp's merge can drop the duration/
        # resolution tags Telegram needs (a missing duration is why uploads
        # showed up as "0 seconds" in the player). Re-tag from ffprobe.
        fpath = engine.fix_media_metadata(fpath)

        if unzip_output and not zip_output:
            from . import archives as _arch
            if _arch.is_archive_file(fpath):
                from .handlers_zip import _finish_unzip
                return _finish_unzip(
                    client, chat_id, msg_id, task_id, fpath, task_dir, reply_to,
                    dest=dest, folder=folder, file_anchor=file_anchor,
                    password=password, split_bytes=split_bytes,
                )

        if zip_output and fpath.lower().endswith(".zip"):
            # source is ALREADY a zip — re-zipping would build zpath == fpath
            # and ZipFile("w") truncates the just-downloaded file before
            # reading it (the ENOENT-on-upload crash). Send as-is.
            pass
        elif zip_output:
            from .utils import zip_files as _zip_files
            zpath = os.path.join(task_dir, os.path.splitext(os.path.basename(fpath))[0] + ".zip")
            _zcb = ui.make_progress_cb(
                client, chat_id, msg_id, task_id,
                "📦", "Zipping", filename=os.path.basename(zpath),
                total_hint=os.path.getsize(fpath),
            )
            _zip_files([fpath], zpath, progress_cb=_zcb,
                       cancelled=lambda: state.is_cancelled(task_id))
            os.remove(fpath)
            fpath = zpath

        size = os.path.getsize(fpath)
        links = []
        file_kb = None

        # Real resolution/duration of the finished file — shown in the
        # completion summary ("no quality is shown to me" fix). Gated to
        # actual media: ffprobe on a zip/pdf is just a wasted subprocess.
        vmeta = uploader.probe_meta_if_media(fpath)
        qline = ""
        if vmeta.get("width"):
            from .uploader import _quality_line
            qline = _quality_line(vmeta)

        if dest == "telegram":
            if rename:
                # Extension is NEVER replaced: append the real one if the
                # requested name doesn't already end with it ("my.video"
                # keeps ".mp4"; "clip.mp4" stays "clip.mp4").
                rename = rename.strip()
                ext = os.path.splitext(fpath)[1]
                if ext and not rename.lower().endswith(ext.lower()):
                    rename = rename + ext
                new_path = os.path.join(os.path.dirname(fpath), rename)
                try:
                    os.rename(fpath, new_path)
                    fpath = new_path
                except OSError:
                    pass
                size = os.path.getsize(fpath)
            pref = progress_prefix_fn() if progress_prefix_fn else ""
            if pref:
                pref += "\n"
            throttled_edit(client, chat_id, msg_id,
                           f"{pref}☁️ Uploading… (<code>{fmtsz(size)}</code>)",
                           markup=cancel_kb(task_id), force=True)
            uploader.upload_to_telegram(client, chat_id, fpath, msg_id,
                                        reply_to=file_anchor, task_id=task_id,
                                        video_meta=vmeta,
                                        thumb_url=_source_thumb_url,
                                        split_bytes=split_bytes)
            if on_sent:
                try:
                    on_sent(fpath, size)
                except Exception:
                    pass
        elif dest == "drive":
            _ucb = ui.make_progress_cb(
                client, chat_id, msg_id, task_id,
                "☁️", "Uploading to Drive", filename=rename or os.path.basename(fpath),
                total_hint=size, prefix_fn=progress_prefix_fn,
            )
            _ucb(0, size)
            dinfo = drive.upload_file_full(fpath, progress_cb=_ucb, task_id=task_id,
                                           rename=rename, folder=folder, chat_id=chat_id)
            if dinfo:
                links.append(dinfo["link"])
                file_kb = mk_kb(dinfo, [[
                    InlineKeyboardButton("🔗 Get link", callback_data=f"qlink:{dinfo['id']}"),
                    InlineKeyboardButton("📥 Send to Telegram", callback_data=f"qsnd:{dinfo['id']}"),
                ], [
                    InlineKeyboardButton("✏️ Rename", callback_data=f"qren:{dinfo['id']}"),
                    InlineKeyboardButton("🗑 Delete", callback_data=f"qdel:{dinfo['id']}"),
                ]])

        pref = progress_prefix_fn() if progress_prefix_fn else ""
        if pref:
            pref += "\n"
        title = (info or {}).get("title") if isinstance(info, dict) else None
        sum_rows = [
            ("📦 <b>Size</b>", f"<code>{fmtsz(size)}</code>"),
            ("🎬 <b>Quality</b>", f"<code>{esc(qline)}</code>" if qline else None),
            ("🎯 <b>Target</b>", config.DEST_LABEL[dest] + (f" / 📁 <code>{esc(folder)}</code>" if folder and dest == "drive" else "")),
            ("⏱ <b>Elapsed</b>", f"<code>{fmt_time(int(time.time() - t_start))}</code>"),
        ]
        head_title = f"✅ {esc(os.path.basename(fpath))}"
        sub = f"🎬 {esc(str(title)[:80])}" if (title and dest != "telegram") else None
        summary = f"{pref}" + ui.card(head_title, sum_rows, subtitle=sub)
        if links:
            summary += "\n\n" + "\n".join(links)
        # in batch mode the per-link completion is attached to the batch
        # log (with its Drive buttons when mirrored); the final batch
        # summary lands as its own message. A single link keeps the
        # classic in-place summary with its buttons.
        if cleanup:
            throttled_edit(client, chat_id, msg_id, summary, markup=file_kb, force=True)
            autoclean_if_enabled(client, chat_id, msg_id, reply_to, dest)
        elif file_kb:
            throttled_edit(client, chat_id, msg_id, summary, markup=file_kb, force=True)

    except engine.CancelledError:
        throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)
    except engine.DownloadError as e:
        throttled_edit(client, chat_id, msg_id, f"❌ Couldn't fetch that link:\n<code>{esc(str(e)[:300])}</code>", force=True)
    except Exception as e:
        logger.exception(f"[{task_id}] leech job failed")
        throttled_edit(client, chat_id, msg_id, f"❌ Failed: <code>{esc(str(e)[:300])}</code>", force=True)
    finally:
        state.drop_job(task_id)
        # was missing (unlike every other job type) — ACTIVE_URLS kept every
        # finished task's URL in RAM forever on this long-running process
        state.drop_url_by_task(task_id)
        if cleanup:
            shutil.rmtree(task_dir, ignore_errors=True)
        else:
            # Batch mode shares ONE task_dir across links. Nothing deletes a
            # file after a plain (non-playlist) upload, so every finished
            # link used to stay on disk until the whole batch ended — a
            # 10×1 GB batch needed 10 GB — and aria2c's "first file in the
            # dir" pick could hand link #2 the file of link #1. Links run
            # strictly one after another, so wiping the dir's CONTENTS here
            # (the dir itself stays for the next link) is safe.
            try:
                for _e in os.scandir(task_dir):
                    if _e.is_dir(follow_symlinks=False):
                        shutil.rmtree(_e.path, ignore_errors=True)
                    else:
                        os.remove(_e.path)
            except OSError:
                pass


# ── Auto-leech: any message containing a link, no command required ─────
# Always leeches to Telegram — use /m if you want it mirrored to Drive.

@app.on_message(filters.text & Authorized & NotCommand & ~filters.via_bot)
@guarded
def auto_leech(client, message):
    text = message.text or ""

    pending = state.pop_awaiting_input(message.chat.id)
    if pending:
        kind, target = pending
        if kind == "cookie_rename":
            return handle_cookie_rename(client, message, target)
        if kind == "drive_acct_name":
            from .handlers_driveauth import start_device_login
            return start_device_login(client, message, (message.text or "").strip())
        if isinstance(kind, tuple) and kind[0] == "drive_token":
            from .handlers_driveauth import _handle_token_input
            return _handle_token_input(client, message, kind[1])
        if isinstance(kind, tuple) and kind[0] == "drive_auth_code":
            from .handlers_driveauth import _exchange_auth_code
            return _exchange_auth_code(client, message, kind[1], message.text or "")
        if isinstance(kind, tuple) and kind[0] == "drive_rename":
            from .handlers_drive import handle_drive_rename
            return handle_drive_rename(client, message, kind[1], target)
        if kind == "drive_newfolder":
            from .handlers_drive import handle_drive_new_folder
            return handle_drive_new_folder(client, message, target)
        if kind == "drive_page":
            from .handlers_drive import handle_drive_page_jump
            return handle_drive_page_jump(client, message, target)
        if kind == "drive_search":
            from .handlers_drive import handle_drive_search_input
            return handle_drive_search_input(client, message, target)
        if kind == "unzipmulti_collect":
            from .handlers_zip import handle_multi_collect
            return handle_multi_collect(client, message, target)
        if kind == "split_size_mb":
            return handle_split_size_input(client, message)
        if isinstance(kind, tuple) and kind[0].startswith("seedr_"):
            from .handlers_seedr import handle_seedr_text_input
            return handle_seedr_text_input(client, message, kind, target)

    # Live shell owns plain text while a session is open (admin only) —
    # this is what makes /sh a continuous terminal instead of one-shot runs.
    from .handlers_shell import shell_feed_or_none
    if shell_feed_or_none(client, message.chat.id,
                          message.from_user.id if message.from_user else 0, text):
        return

    # Parse the /m grammar FIRST, then take the URL from the cleaned text.
    # The old order grabbed the URL from raw text before stripping
    # "| rename" / "-f <selector>", so "https://x/v|Name" captured "|Name"
    # inside the URL and 404'd. Same order as cmd_mirror_leech.
    from .utils import parse_payload, extract_global_flags, trim_url_tail
    text, _gflags = extract_global_flags(text)
    ytdlp_format = _gflags["format_selector"]
    _zip_flag = bool(_gflags["zip"])
    _unzip_flag = bool(_gflags["unzip"])
    _pw_flag = _gflags["password"]
    _sb_flag = _gflags["split_bytes"]
    _links, rename, folder = parse_payload(text)

    # Zip-multi / unzip-multi sessions: bare link texts are COLLECTED,
    # not leeched.
    if state.get_zip_multi(message.chat.id):
        from .handlers_zip import handle_zip_multi_collect
        if handle_zip_multi_collect(client, message):
            return
    if state.get_unzip_multi(message.chat.id):
        from .handlers_zip import handle_multi_collect
        if handle_multi_collect(client, message):
            return

    magnet = config.MAGNET_RE.search(text)
    if magnet:
        logger.info(f"chat {message.chat.id} auto-leech: magnet link")
        return dispatch_link(client, message, trim_url_tail(magnet.group(0)),
                             "telegram", zip_output=_zip_flag, rename=rename, folder=folder,
                             unzip_output=_unzip_flag, password=_pw_flag, split_bytes=_sb_flag)

    url = _links[0] if _links else None
    if not url:
        m = URL_RE.search(text)
        if not m:
            return
        url = trim_url_tail(m.group(0))
    logger.info(f"chat {message.chat.id} auto-leech: {url}")

    # Media pages get the quality picker exactly like /l (never a silent
    # degraded 360p download) — but Instagram is checked FIRST and always
    # goes to gallery-dl: instagram.com also sits in YTDLP_AUTO_HOSTS, so
    # without this check the bare paste was shadowed into the yt-dlp
    # picker (which then dies with "No video formats found!").
    host = _host_of(url)
    # Google Drive hosts route through dispatch_link's Drive branch — they
    # must NEVER reach the yt-dlp picker (a drive.usercontent.google.com
    # download link used to get grabbed by yt-dlp's generic extractor,
    # which was the "why is a Drive link managed by yt-dlp" report)
    if host in ("drive.google.com", "drive.usercontent.google.com", "docs.google.com"):
        return dispatch_link(client, message, url, "telegram", zip_output=_zip_flag,
                             rename=rename, folder=folder, format_selector=ytdlp_format,
                             unzip_output=_unzip_flag, password=_pw_flag, split_bytes=_sb_flag)
    if any(host == h or host.endswith("." + h) for h in config.IG_HOSTS):
        return dispatch_link(client, message, url, "telegram", zip_output=_zip_flag,
                             rename=rename, folder=folder, unzip_output=_unzip_flag,
                             password=_pw_flag, split_bytes=_sb_flag)
    is_media_page = any(host == h or host.endswith("." + h) for h in config.YTDLP_AUTO_HOSTS)
    if is_media_page:
        if ytdlp_format:
            return dispatch_link(client, message, url, "telegram", zip_output=_zip_flag,
                                 rename=rename, folder=folder, format_selector=ytdlp_format,
                                 unzip_output=_unzip_flag, password=_pw_flag, split_bytes=_sb_flag)
        return show_quality_picker(client, message, url, "telegram", _zip_flag,
                                    rename=rename, folder=folder,
                                    unzip_output=_unzip_flag, password=_pw_flag, split_bytes=_sb_flag)
    dispatch_link(client, message, url, "telegram", zip_output=_zip_flag,
                  rename=rename, folder=folder, format_selector=ytdlp_format,
                  unzip_output=_unzip_flag, password=_pw_flag, split_bytes=_sb_flag)
