import collections, json, os, re, shutil, subprocess, time, threading

from pyrogram import filters, enums
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from . import config, state, drive, log, ui
from .core import app
from .utils import new_task_id, throttled_edit, autoclean_if_enabled, guarded, safe_edit, safe_answer, esc, fmt_time, topic_root_id
from .dispatcher import LiveDispatcher
from .handlers_core import Authorized, cancel_kb

logger = log.get(__name__)

POST_RE = re.compile(
    r"instagram\.com/(?:(?:[A-Za-z0-9._]+/)?(?:p|reel|reels|tv)/|share/(?:(?:p|reel|reels)/)?[A-Za-z0-9_-]+|stories/[A-Za-z0-9._]+/\d+)"
)
PROFILE_RE = re.compile(
    r"instagram\.com/(?:stories/)?([A-Za-z0-9._]+)(?:/(?:posts|reels|stories|highlights|tagged))?/?(?:\?.*)?$"
)

ARCHIVE_URLS = {
    # Explicit sub-extractor URLs — verified against gallery-dl 1.32 source:
    # the bare profile URL dispatches ONLY "posts" by default (Dispatch's
    # include list), and the old `-o instagram.highlights=true` options no
    # longer exist. Pointing each type at its own sub-extractor endpoint is
    # the only reliable way to get the right content.
    "posts": "https://www.instagram.com/{u}/posts/",
    "reels": "https://www.instagram.com/{u}/reels/",
    "stories": "https://www.instagram.com/stories/{u}/",
    "highlights": "https://www.instagram.com/{u}/highlights/",
    "tagged": "https://www.instagram.com/{u}/tagged/",
}
ARCHIVE_LABEL = {
    "posts": "🖼 Posts", "reels": "🎬 Reels", "stories": "⏳ Stories",
    "highlights": "⭐ Highlights", "tagged": "🏷 Tagged",
}

# Ported from the older (Bot-API, non-Pyrogram) version of this bot, whose
# gallery-dl invocation was noticeably more reliable at not getting
# rate-limited/blocked by Instagram mid-archive. It ran gallery-dl in-process
# via its Python API with these settings applied through gdl_config.set(...);
# we still shell out to the gallery-dl CLI as a separate subprocess (keeps
# gallery-dl's own memory footprint OS-managed and freed the moment each job
# ends, rather than permanently resident inside this long-running bot
# process — worth preserving given how tight memory already is on small
# hosts), so the same tuning is passed as -o KEY=VALUE overrides instead.
GDL_TUNING_ARGS = [
    "-o", "downloader.retries=6",
    "-o", "downloader.timeout=30",
    "-o", "downloader.part=true",
    "-o", "downloader.part-filter=true",
    "-o", "extractor.retries=6",
    "-o", "extractor.timeout=30",
    # gallery-dl 1.32.x has NO curl-cffi impersonation upstream (verified in
    # its source — the option does not exist). Its real browser-emulation
    # knob is `extractor.<cat>.browser=chrome`: gallery-dl then sends the
    # maintained Chrome header set + Chrome TLS cipher order instead of our
    # old hardcoded Chrome/125 UA (a stale UA over a Python TLS stack is a
    # fingerprint mismatch Cloudflare/IG reject with 403 despite cookies).
    # NOTE the option name is `browser`, NOT `browser-impersonation`.
    # Never let gallery-dl write its (possibly stripped) jar back anywhere.
    "-o", "extractor.cookies-update=false",
    "-o", "extractor.instagram.sleep-request=2.5",
    "-o", "extractor.sleep-extractor=1.5",
    "-o", "extractor.instagram.videos=true",
]

def gdl_subprocess_env(scope="ig"):
    """Child process env carrying HTTPS_PROXY/HTTP_PROXY from /proxy or IG_PROXY."""
    try:
        from . import proxy_mgr
        return proxy_mgr.subprocess_env(scope)
    except Exception:
        _igp = os.environ.get("IG_PROXY", "").strip()
        if not _igp:
            return None
        env = dict(os.environ)
        env["HTTPS_PROXY"] = _igp
        env["HTTP_PROXY"] = _igp
        return env


def build_gdl_args(task_dir, url, *, cookie_file=None, archive_db=None,
                   extra_args=None, is_ig=False):
    """Build gallery-dl CLI args respecting user's gallery-dl.conf (/gdlconf),
    GALLERY_DL_OPTIONS env overrides, cookies, and per-site defaults without
    letting default -o flags clobber user-configured browser/tls12/proxy keys."""
    args = ["gallery-dl", "--dest", task_dir]
    if archive_db:
        args += ["--download-archive", archive_db]
    user_cfg = {}
    gdl_cfg = state.resolve_gdl_config()
    if gdl_cfg:
        args += ["--config", gdl_cfg]
        try:
            with open(gdl_cfg, encoding="utf-8-sig") as fh:
                parsed = json.load(fh)
                if isinstance(parsed, dict):
                    user_cfg = parsed
        except Exception:
            pass
    args += list(GDL_TUNING_ARGS)
    # Apply Chrome browser emulation for Instagram ONLY if user did not set
    # a custom browser/user-agent in gallery-dl.conf or GALLERY_DL_OPTIONS.
    ext_cfg = user_cfg.get("extractor") if isinstance(user_cfg.get("extractor"), dict) else {}
    ig_cfg = ext_cfg.get("instagram") if isinstance(ext_cfg.get("instagram"), dict) else {}
    env_opts = config.GALLERY_DL_OPTIONS or {}
    if is_ig and not any(k in ig_cfg for k in ("browser", "user-agent")) \
            and not any(k in ext_cfg for k in ("browser", "user-agent")) \
            and not any("browser" in k or "user-agent" in k for k in env_opts):
        args += ["-o", "extractor.instagram.browser=chrome"]
    for k, v in env_opts.items():
        val_s = json.dumps(v) if isinstance(v, (bool, int, float, list, dict)) else str(v)
        args += ["-o", f"{k}={val_s}"]
    if cookie_file:
        args += ["--cookies", cookie_file, "-o", "extractor.cookies-update=false"]
    if extra_args:
        args += list(extra_args)
    args.append(url)
    return args
# Small pacing gap between archive types (posts → reels → stories → …) so a
# multi-type run doesn't look like one continuous burst of requests to
# Instagram — same spirit as the older bot's 1s gap between phases.
GDL_INTER_TYPE_PAUSE_S = 1.0


def dispatch_instagram(client, message, url, dest, extra_args=None, folder=None, zip_output=False):
    """Entry point used both by /ig and by the universal /m /l /zl /zm dispatcher."""
    if POST_RE.search(url):
        from .handlers_subproc import queue_subprocess_job
        return queue_subprocess_job(client, message, "gallery", url, dest,
                                    zip_output=zip_output,
                                    extra_args=extra_args, folder=folder)

    m = PROFILE_RE.search(url)
    if not m:
        return message.reply_text("❌ Couldn't parse that as an Instagram post, reel, story, or profile link.")
    username = m.group(1)
    if username.lower() in ("p", "reel", "reels", "tv", "stories", "explore", "share", "accounts"):
        return message.reply_text("❌ Couldn't parse that as a profile link.")

    token = state.new_ig_picker_session(
        username, dest, folder=folder, extra_args=extra_args, zip_output=zip_output
    )
    message.reply_text(_ig_picker_text(username, dest), reply_markup=_ig_picker_kb(token))


def _ig_picker_text(username, dest):
    return (
        f"📷 <b>@{esc(username)}</b> — pick what to archive (→ {config.DEST_LABEL[dest]}):\n\n"
        f"Tap to select/deselect, then ▶️ Start. Stories are on by default. "
        f"Stories &amp; Highlights need a logged-in cookie profile (<code>/cookie</code>), "
        f"since Instagram doesn't serve those to logged-out requests."
    )


def _ig_picker_kb(token):
    s = state.get_ig_picker_session(token)
    selected = s["selected"] if s else set()

    def btn(t):
        mark = "✅ " if t in selected else "⬜ "
        return InlineKeyboardButton(mark + ARCHIVE_LABEL[t], callback_data=f"igtoggle:{token}:{t}")

    rows = [
        [btn("posts"), btn("reels")],
        [btn("stories"), btn("highlights")],
        [InlineKeyboardButton("🗑 Indexes", callback_data="igidx"), btn("tagged")],
        [InlineKeyboardButton("▶️ Start", callback_data=f"igstart:{token}"),
         InlineKeyboardButton("❌ Cancel", callback_data=f"igcancel:{token}")],
    ]
    return InlineKeyboardMarkup(rows)


@app.on_message(filters.command("ig") & Authorized)
@guarded
def cmd_ig(client, message):
    from .utils import parse_payload, split_dash_args
    parts = (message.text or message.caption or "").split(maxsplit=1)
    raw = parts[1].strip() if len(parts) > 1 else ""
    if not raw and message.reply_to_message:
        raw = (message.reply_to_message.text or message.reply_to_message.caption or "").strip()
    raw, extra_args = split_dash_args(raw)
    if extra_args and (not message.from_user or str(message.from_user.id) != config.ADMIN_ID):
        return message.reply_text("🔒 Passing raw CLI flags after <code>--</code> is restricted to the bot admin.")
    links, _, folder = parse_payload(raw)
    if not links:
        return message.reply_text(
            "⚠️ <code>/ig &lt;post_or_profile_url&gt;</code> [<code>-- raw gallery-dl flags</code>]\n"
            "(leeches to Telegram — use <code>/igm &lt;url&gt;</code> or <code>/m &lt;url&gt;</code> for Drive)")
    for u in links:
        dispatch_instagram(client, message, u, "telegram", extra_args=extra_args, folder=folder)


# ── /igindex — per-user index manager ────────────────────────────────────
# Index ledgers live under data/indexes/<user>.<type>.txt — flat, shared
# across chats, and mirrored into AzBotData/indexes/ when Drive is configured
# (see datastore.py). Re-running an archive only fetches what's new; deleting
# an index makes the next run re-fetch everything for that user+type.

@app.on_message(filters.command(["igindex", "igindexes"]) & Authorized)
@guarded
def cmd_igindex(client, message):
    reply_to = message.id if message.chat.type != enums.ChatType.PRIVATE else None
    _send_index_manager(message.chat.id, reply_to=reply_to)


def _send_index_manager(chat_id, edit_msg=None, reply_to=None):
    entries = state.list_ig_indexes()
    total_kb = 0
    lines = []
    by_user = {}
    for u, t in entries:
        p = state.index_path(chat_id, u, t)
        try:
            with open(p, encoding="utf-8", errors="replace") as fh:
                n = sum(1 for _ in fh)
            total_kb += os.path.getsize(p) // 1024
        except OSError:
            n = 0
        by_user.setdefault(u, []).append((t, n))
    for u in sorted(by_user):
        types = ", ".join(f"{ARCHIVE_LABEL.get(t, t)}: {n}" for t, n in by_user[u])
        lines.append(f"• <b>{esc(u)}</b> — {types}")
    text = ("🗂 <b>Instagram indexes</b>\n\n"
            + ("\n".join(lines) if lines else "<i>No indexes yet — they're created on your first /ig archive.</i>")
            + f"\n\nTotal: {len(entries)} ledger(s), ~{total_kb} KB • shared across chats, mirrored to Drive")

    rows = []
    for u in sorted(by_user):
        rows.append([InlineKeyboardButton(f"🗑 {u[:24]}", callback_data=f"igidxuser:{u}")])
    rows.append([InlineKeyboardButton("💥 Wipe ALL my indexes", callback_data="igidxwipe")])
    kb = InlineKeyboardMarkup(rows) if len(entries) else None

    if edit_msg is not None:
        safe_edit(app, chat_id, edit_msg, text, reply_markup=kb)
    else:
        # reply_to anchors this into the right forum topic (WZML-X-style —
        # see the note on _launch_status_and_job in handlers_core.py).
        app.send_message(chat_id, text, reply_markup=kb, reply_to_message_id=reply_to)


@app.on_callback_query(filters.regex(r"^igidx$"))
@guarded
def cb_igidx_open(client, cq):
    safe_answer(cq)
    _send_index_manager(cq.message.chat.id)


@app.on_callback_query(filters.regex(r"^igidxuser:"))
@guarded
def cb_igidx_user(client, cq):
    safe_answer(cq)
    username = cq.data.split(":", 1)[1]
    entries = [t for u, t in state.list_ig_indexes() if u == username]
    rows = [[InlineKeyboardButton(f"🗑 {ARCHIVE_LABEL.get(t, t)} ({t})",
                                  callback_data=f"igidxt:{username}:{t}")]
            for t in sorted(entries)]
    rows.append([InlineKeyboardButton("🗑 ALL of this user", callback_data=f"igidxt:{username}:all")])
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data="igidxback")])
    safe_edit(app, cq.message.chat.id, cq.message.id, f"🗑 Delete indexes for <b>{esc(username)}</b>:",
              reply_markup=InlineKeyboardMarkup(rows))


@app.on_callback_query(filters.regex(r"^igidxt:"))
@guarded
def cb_igidx_delete(client, cq):
    payload = cq.data.split(":", 1)[1]
    username, atype = payload.rsplit(":", 1)
    # Keep username scoped even when atype == "all" so deleting one user
    # NEVER wipes every other profile's archive indexes.
    n = state.delete_ig_index(username=username,
                              archive_type=None if atype == "all" else atype)
    label = f"ALL of @{username}" if atype == "all" else atype
    safe_answer(cq, f"🗑 Deleted {n} ledger(s) ({label}).", show_alert=True)
    _send_index_manager(cq.message.chat.id, edit_msg=cq.message.id)


@app.on_callback_query(filters.regex(r"^igidxwipe$"))
@guarded
def cb_igidx_wipe(client, cq):
    n = state.delete_ig_index()
    safe_answer(cq, f"💥 Wiped {n} ledger(s). Next archives start fresh.", show_alert=True)
    _send_index_manager(cq.message.chat.id, edit_msg=cq.message.id)


@app.on_callback_query(filters.regex(r"^igidxback$"))
@guarded
def cb_igidx_back(client, cq):
    safe_answer(cq)
    _send_index_manager(cq.message.chat.id, edit_msg=cq.message.id)


@app.on_callback_query(filters.regex(r"^igtoggle:"))
@guarded
def cb_ig_toggle(client, cq):
    _, token, archive_type = cq.data.split(":", 2)
    s = state.toggle_ig_picker_type(token, archive_type)
    if not s:
        return safe_answer(cq, "This picker expired — send the link again.", show_alert=True)
    safe_answer(cq)
    safe_edit(app, cq.message.chat.id, cq.message.id, _ig_picker_text(s["username"], s["dest"]), reply_markup=_ig_picker_kb(token))


@app.on_callback_query(filters.regex(r"^igcancel:"))
@guarded
def cb_ig_cancel(client, cq):
    safe_answer(cq)
    token = cq.data.split(":", 1)[1]
    state.pop_ig_picker_session(token)
    safe_edit(app, cq.message.chat.id, cq.message.id, "Cancelled.")


@app.on_callback_query(filters.regex(r"^igstart:"))
@guarded
def cb_ig_start(client, cq):
    token = cq.data.split(":", 1)[1]
    s = state.pop_ig_picker_session(token)
    if not s:
        return safe_answer(cq, "This picker expired — send the link again.", show_alert=True)
    if not s["selected"]:
        return safe_answer(cq, "Select at least one option first.", show_alert=True)

    username, dest = s["username"], s["dest"]
    custom_folder = s.get("folder")
    extra_args = s.get("extra_args")
    types = sorted(s["selected"], key=["posts", "reels", "stories", "highlights", "tagged"].index)
    safe_answer(cq, f"Queued {len(types)} archive(s) for @{username}")
    safe_edit(app, cq.message.chat.id, cq.message.id, f"⚡ Queued <b>{esc(', '.join(types))}</b> for @{esc(username)} → {config.DEST_LABEL[dest]}…")

    if not state.ensure_free(config.MIN_FREE_MB):
        return cq.message.reply_text("❌ Disk full.")

    chat_id = cq.message.chat.id
    # One status message + one Cancel button for the WHOLE selection, not
    # one per archive type — previously each type got its own message and
    # its own fully-independent job, which also meant several gallery-dl
    # subprocesses + LiveDispatchers running at once (see the resource/OOM
    # note that used to be here). run_ig_multi_archive_job now runs every
    # selected type sequentially, in a single job, updating this one
    # message throughout and rolling everything into one final summary.
    task_id = new_task_id()
    # Topic anchoring WITHOUT a visible reply header: resolve the forum
    # topic's ROOT id from the picker message (which lives in the topic),
    # then anchor every send (status, files, summary) to it. Telegram
    # renders replies-to-topic-root as plain posts inside that topic —
    # so in topics everything lands IN the thread, and in PV (no topic
    # header) anchor resolves to 0 and every send is completely plain.
    # This replaces pass #4's "no anchoring at all", which dropped the
    # status message and live view into the forum's General topic.
    anchor = topic_root_id(cq.message)
    status = client.send_message(
        chat_id,
        f"⚡ Queued <b>{esc(', '.join(types))}</b> for @{esc(username)} — <code>{esc(task_id)}</code>",
        reply_markup=cancel_kb(task_id), reply_to_message_id=anchor or None)
    task_dir = os.path.join(config.DOWNLOAD_DIR, task_id)
    state.register_job(task_id, chat_id, status.id, f"ig:{'+'.join(types)}", task_dir)
    # Both scaffolding messages (the edited picker "Queued…" reply and the
    # job status/live-view message) get DELETED once the job completes and
    # the final summary is sent — the chat is left with just the files and
    # the summary. The picker's id is threaded through for that cleanup.
    state.task_queue.put((run_ig_multi_archive_job,
                           (client, chat_id, status.id, username, types, task_id, dest,
                            anchor, cq.message.id, custom_folder, extra_args)))


def run_ig_multi_archive_job(client, chat_id, msg_id, username, types, task_id, dest,
                             anchor=0, picker_msg_id=None, custom_folder=None, extra_args=None):
    """Archives every selected type for one profile, one type at a time
    (bounded resource use — see cb_ig_start), reporting combined live
    progress and a single combined completion summary on ONE message.
    anchor = forum topic root id (0 for non-topic chats) — every send
    (files, summary) is anchored to it, landing in the thread as a plain
    post instead of a reply or a General-topic orphan."""
    task_dir = os.path.join(config.DOWNLOAD_DIR, task_id)
    os.makedirs(task_dir, exist_ok=True)
    # Per-job temp cookie file (system temp, 0o600) via ExitStack — never
    # the master profile (gallery-dl writes back to its cookie file).
    # MLTB-style direct cookie path (gallery-dl runs with cookies-update=false)
    cookie_file = state.resolve_cookie_path(chat_id, url="https://www.instagram.com/")
    t_start = time.time()
    icon = {"posts": "📸", "stories": "📖", "reels": "🎬",
            "highlights": "⭐", "tagged": "🏷️"}
    per_type = {}       # archive_type -> {downloaded, uploaded, bytes, errors, note}
    total_errors = []
    cancelled = False
    disp = None         # current type's LiveDispatcher (for error-path cleanup)
    cur = [None]        # archive_type currently being fetched
    live_disp = [None]  # its dispatcher (live ↓/☁ counts read straight off it)

    cur_skipped = [0]

    def _live_text(current_type=None, extra=""):
        """Rich structured live view for the whole IG archive run:
        per-type status + live photo/video/audio breakdown + volume + speed + elapsed."""
        from .utils import fmtsz
        ld = live_disp[0] if current_type else None
        snap = ld.stats_snapshot() if ld else None
        done_rows = []
        for t in types:
            st = per_type.get(t)
            ic = icon.get(t, "📷")
            if t == current_type:
                _dl = snap["downloaded"] if snap else 0
                _up = snap["uploaded"] if snap else 0
                _sk = cur_skipped[0]
                _sk_s = f" • <code>{_sk}</code> ⏭️" if _sk else ""
                done_rows.append((f"{ic} <b>{t.title()}</b>", f"<code>{_dl}</code> ↓ • <code>{_up}</code> ☁️{_sk_s} <i>(active)</i>"))
            elif st:
                if st.get("note") and not st["uploaded"]:
                    done_rows.append((f"{ic} {t.title()}", esc(st["note"])))
                else:
                    _sk = st.get("skipped", 0)
                    _sk_s = f" • <code>{_sk}</code> ⏭️" if _sk else ""
                    done_rows.append((f"{ic} {t.title()}", f"<code>{st['downloaded']}</code> ↓ • <code>{st['uploaded']}</code> ☁️{_sk_s}"))
            else:
                done_rows.append((f"{ic} {t.title()}", "⏳ <i>waiting</i>"))

        tot_dl = sum(s["downloaded"] for s in per_type.values()) + (snap["downloaded"] if snap else 0)
        tot_up = sum(s["uploaded"] for s in per_type.values()) + (snap["uploaded"] if snap else 0)
        tot_sk = sum(s.get("skipped", 0) for s in per_type.values()) + (cur_skipped[0] if current_type else 0)
        tot_fail = len(total_errors) + (snap["failed"] if snap else 0)
        tot_bytes = sum(s.get("bytes", 0) for s in per_type.values()) + (snap["bytes_sent"] if snap else 0)
        queued = max(0, tot_dl - tot_up - tot_fail)
        all_media = ui.merge_media_counts(
            *(s.get("media") for s in per_type.values()),
            snap["seen_counts"] if snap else None,
        )
        elapsed_s = max(0.0, time.time() - t_start)
        stage_txt = extra or (f"⬇️ Fetching <b>{current_type.title()}</b> &amp; streaming…" if current_type else "⚙️ Working…")
        sum_rows = [("⚙️ <b>Stage</b>", stage_txt)]
        cnt_bits = [f"📥 <code>{tot_dl}</code> dl", f"☁️ <code>{tot_up}</code> sent"]
        if queued:
            cnt_bits.append(f"⏳ <code>{queued}</code> queued")
        if tot_sk:
            cnt_bits.append(f"⏭️ <code>{tot_sk}</code> skipped")
        if tot_fail:
            cnt_bits.append(f"⚠️ <code>{tot_fail}</code> failed")
        sum_rows.append(("📈 <b>Totals</b>", " • ".join(cnt_bits)))
        m_line = ui.format_media_counts(all_media)
        if m_line:
            sum_rows.append(("🗂 <b>Media</b>", m_line))
        if tot_bytes:
            spd_s = f" • ⚡ <code>{fmtsz(tot_bytes / elapsed_s)}/s</code>" if elapsed_s >= 2 else ""
            sum_rows.append(("📦 <b>Volume</b>", f"<code>{fmtsz(tot_bytes)}</code>{spd_s}"))
        if snap and snap.get("last_file"):
            sum_rows.append(("📄 <b>Latest</b>", f"<code>{esc(snap['last_file'][:56])}</code>"))
        sum_rows.append(("⏱ <b>Elapsed</b>", f"<code>{fmt_time(int(elapsed_s))}</code> → {config.DEST_LABEL[dest]}"))
        return (
            ui.card(f"📷 @{esc(username)} Archive", sum_rows, quote_rows=True)
            + "\n\n<b>Sections</b>\n" + ui.kv_tree(done_rows)
        )

    def _edit_live(current_type=None, extra="", force=False):
        throttled_edit(client, chat_id, msg_id, _live_text(current_type, extra),
                       markup=cancel_kb(task_id), force=force)

    try:
        if not shutil.which("gallery-dl"):
            return throttled_edit(client, chat_id, msg_id,
                                   "❌ <code>gallery-dl</code> isn't installed on this host.", force=True)

        for archive_type in types:
            if state.is_cancelled(task_id):
                cancelled = True
                break

            if archive_type in ("stories", "highlights") and not cookie_file:
                per_type[archive_type] = {"downloaded": 0, "uploaded": 0, "bytes": 0, "errors": [],
                                          "note": "needs a cookie profile"}
                continue

            type_dir = os.path.join(task_dir, archive_type)
            os.makedirs(type_dir, exist_ok=True)

            drive_folder = None
            if dest == "drive" and drive.enabled():
                base_folder = custom_folder.strip("/") if custom_folder else "Instagram"
                drive_folder = f"{base_folder}/{username}/{archive_type}"

            archive_db = state.index_path(chat_id, username, archive_type)
            if not os.path.exists(archive_db):
                try:
                    from . import datastore
                    datastore.pull_index(chat_id, username, archive_type, archive_db)
                except Exception as e:
                    logger.warning(f"[{task_id}] index restore from Drive skipped: {e}")

            url = ARCHIVE_URLS[archive_type].format(u=username)
            args = build_gdl_args(
                type_dir, url, cookie_file=cookie_file,
                archive_db=archive_db, extra_args=extra_args, is_ig=True,
            )

            # Files land in the thread as plain posts: anchored to the
            # topic ROOT (no visible reply header), never to the bot's own
            # status message (no threaded replies). PV: anchor=0 → plain.
            # max_workers=2: gallery-dl DOWNLOADS stay sequential (Instagram
            # rate limits — parallel fetches are how accounts get blocked),
            # but UPLOADS are independent of that and can run 2-wide (IG
            # items are mostly small images; big reels stay RAM-gated).
            disp = LiveDispatcher(client, chat_id, msg_id, type_dir, dest, reply_to=anchor or None,
                                   task_id=task_id, folder=drive_folder,
                                   caption_prefix=f"{icon.get(archive_type, '📷')} {archive_type.title()}",
                                   quiet=True, max_workers=config.UPLOAD_WORKERS,
                                   on_sent=lambda fp, fs: _edit_live(cur[0]))

            logger.info(f"[{task_id}] /ig {archive_type} for @{username} starting (dest={dest})")
            cur[0] = archive_type
            cur_skipped[0] = 0
            live_disp[0] = disp
            per_type[archive_type] = {"downloaded": 0, "uploaded": 0, "bytes": 0,
                                      "errors": [], "skipped": 0, "media": ui.empty_media_counts()}
            _edit_live(archive_type, force=True)
            proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     universal_newlines=True, bufsize=1, start_new_session=True,
                                     env=gdl_subprocess_env())
            state.attach_proc(task_id, proc)

            last_activity = [time.time()]
            stalled = threading.Event()

            def _watchdog(proc=proc, last_activity=last_activity, stalled=stalled):
                while proc.poll() is None:
                    if state.is_cancelled(task_id):
                        return
                    if time.time() - last_activity[0] > config.STALL_TIMEOUT_S:
                        stalled.set()
                        logger.warning(f"[{task_id}] /ig stalled — no output for {config.STALL_TIMEOUT_S}s, stopping")
                        try:
                            proc.terminate()
                            proc.wait(timeout=5)
                        except Exception:
                            try:
                                proc.kill()
                            except Exception:
                                pass
                        return
                    time.sleep(5)

            threading.Thread(target=_watchdog, daemon=True).start()

            # Bounded ring buffer (saves RAM on multi-thousand-post archives)
            full_log = collections.deque(maxlen=30)
            skipped = 0
            last_count = [0]
            try:
                for line in iter(proc.stdout.readline, ""):
                    last_activity[0] = time.time()
                    if state.is_cancelled(task_id):
                        break
                    ln = line.rstrip()
                    if ln.startswith("# "):
                        skipped += 1
                        cur_skipped[0] = skipped
                        if skipped % 20 == 0:
                            _edit_live(archive_type)
                    full_log.append(ln)
                    with disp._scan_lock:
                        seen_now = len(disp.seen)
                    if seen_now != last_count[0]:
                        last_count[0] = seen_now
                        _edit_live(archive_type)
            except (AttributeError, ValueError):
                pass  # stdout closed by /cancel teardown — expected
            proc.wait()

            if stalled.is_set():
                disp.stop()
                mins = config.STALL_TIMEOUT_S // 60
                per_type[archive_type] = {"downloaded": len(disp.seen), "uploaded": 0, "bytes": 0, "errors": [],
                                          "skipped": 0, "note": f"stalled — no progress for {mins}m"}
                continue

            if state.is_cancelled(task_id):
                disp.stop()
                cancelled = True
                break

            _edit_live(archive_type, extra="⬆️ uploading new files…", force=True)
            sent, errors = disp.finalize(timeout=1800)

            if state.is_cancelled(task_id):
                cancelled = True
                break

            # "downloaded" = files the dispatcher actually picked up off disk
            # (gallery-dl also downloads already-archived items' metadata without
            # producing files, which stdout counting over-reported).
            with disp._scan_lock:
                downloaded = len(disp.seen)
            note = None
            if sent == 0 and downloaded == 0:
                _lines_log = [ln for ln in list(full_log) if ln.strip()]
                if not _lines_log and skipped == 0:
                    from .handlers_subproc import _gdl_verbose_diag
                    _lines_log = _gdl_verbose_diag(args, env=gdl_subprocess_env())
                tail_raw = "\n".join(_lines_log[-12:])
                tail = tail_raw.lower()
                if proc.returncode != 0 or _lines_log:
                    logger.warning(
                        f"[{task_id}] /ig {archive_type} @{username} 0 files "
                        f"(rc={proc.returncode}, skipped={skipped}): {tail_raw[:400]}"
                    )
                note = "nothing new"
                if "cloudflare" in tail or "challenge" in tail or "403" in tail or "ddos" in tail:
                    note = "blocked (403/WAF) — set proxy via /proxy set ig <url>"
                elif any(k in tail for k in ("login", "401", "checkpoint", "cookie", "authrequired", "302")):
                    note = "login/checkpoint required — refresh cookie (/cookie)"
                elif "429" in tail or "rate" in tail:
                    note = "rate-limited by Instagram (429) — wait and retry"
                elif proc.returncode != 0 or "error" in tail or "warning" in tail:
                    _err_ln = next((l for l in reversed(_lines_log) if "error" in l.lower() or "warning" in l.lower()), _lines_log[-1] if _lines_log else f"exit {proc.returncode}")
                    note = f"failed (rc={proc.returncode}): {_err_ln[:140]}"
            elif sent == 0 and downloaded > 0:
                note = f"{downloaded} file(s) failed to send"
            _snap_end = disp.stats_snapshot()
            per_type[archive_type] = {"downloaded": downloaded, "uploaded": sent,
                                      "bytes": _snap_end["bytes_sent"],
                                      "media": _snap_end["seen_counts"],
                                      "errors": errors, "skipped": skipped, "note": note}
            total_errors.extend(errors)
            cur[0] = None
            live_disp[0] = None
            _edit_live(force=True)

            try:
                from . import datastore
                datastore.push_index(chat_id, username, archive_type)
            except Exception as e:
                logger.warning(f"index Drive-mirror failed: {e}")

            # Small gap before the next type (ported from the older bot) —
            # otherwise switching straight from one type's requests into the
            # next looks like one continuous burst to Instagram, raising the
            # odds of a rate-limit/block partway through a multi-type run.
            if archive_type != types[-1]:
                time.sleep(GDL_INTER_TYPE_PAUSE_S)

        # ── ONE completion summary — same block the live view showed, ────
        # finalized. Sent as a NEW plain message (no reply) per request;
        # the status message is left showing the last live view.
        elapsed = int(time.time() - t_start)
        total_downloaded = sum(st["downloaded"] for st in per_type.values())
        total_uploaded = sum(st["uploaded"] for st in per_type.values())
        total_bytes = sum(st.get("bytes", 0) for st in per_type.values())
        total_skipped = sum(st.get("skipped", 0) for st in per_type.values())

        if cancelled:
            header = "🛑 <b>Cancelled</b>"
        elif total_uploaded == 0 and not any(
            st.get("note") for st in per_type.values()
            if st.get("note") not in (None, "nothing new", "needs a cookie profile")
        ):
            header = f"ℹ️ <b>Nothing new for @{esc(username)}</b>"
        else:
            header = f"✅ <b>@{esc(username)} archive complete!</b>"

        from .utils import fmtsz
        total_media = ui.merge_media_counts(*(st.get("media") for st in per_type.values()))
        summary_rows = []
        if total_downloaded or total_uploaded or total_skipped:
            cnt_bits = [f"📥 <code>{total_downloaded}</code> dl", f"☁️ <code>{total_uploaded}</code> sent"]
            if total_skipped:
                cnt_bits.append(f"⏭️ <code>{total_skipped}</code> skipped")
            if total_errors:
                cnt_bits.append(f"⚠️ <code>{len(total_errors)}</code> failed")
            summary_rows.append(("📈 <b>Items</b>", " • ".join(cnt_bits)))
        m_line = ui.format_media_counts(total_media)
        if m_line:
            summary_rows.append(("🗂 <b>Media</b>", m_line))
        if total_bytes:
            spd_s = f" • ⚡ <code>{fmtsz(total_bytes / max(elapsed, 1))}/s</code>" if elapsed >= 2 else ""
            summary_rows.append(("📦 <b>Volume</b>", f"<code>{fmtsz(total_bytes)}</code>{spd_s}"))
        summary_rows.append(("🎯 <b>Target</b>", config.DEST_LABEL[dest]))
        summary_rows.append(("⏱ <b>Elapsed</b>", f"<code>{fmt_time(elapsed)}</code>"))

        sec_rows = []
        for t in types:
            st = per_type.get(t)
            if not st:
                continue
            ic = icon.get(t, "📷")
            if st.get("note") and not st["uploaded"]:
                sec_rows.append((f"{ic} {t.title()}", esc(st["note"])))
            else:
                _m_s = ui.format_media_counts(st.get("media"))
                _extra = f" ({_m_s})" if _m_s else ""
                sec_rows.append((
                    f"{ic} {t.title()}",
                    f"<code>{st['downloaded']}</code> ↓ • <code>{st.get('skipped', 0)}</code> ⏭️ • <code>{st['uploaded']}</code> ☁️{_extra}",
                ))
        summary_text = ui.card(header, summary_rows, quote_rows=True)
        if sec_rows:
            summary_text += "\n\n<b>Breakdown by Section</b>\n" + ui.kv_tree(sec_rows)
        lines = [summary_text]

        try:
            client.send_message(chat_id, "\n".join(lines), reply_to_message_id=anchor or None)
        except Exception as e:
            logger.warning(f"summary send failed, falling back to status edit: {e}")
            throttled_edit(client, chat_id, msg_id, "\n".join(lines), force=True)
        else:
            # job done — the two scaffolding messages (Queued… reply and the
            # live-view status) are no longer needed; the summary above is
            # the permanent record. Left in place on the error path so
            # failures stay visible.
            for dmid in {i for i in (msg_id, picker_msg_id) if i}:
                try:
                    client.delete_messages(chat_id, [dmid])
                except Exception:
                    pass
        autoclean_if_enabled(client, chat_id, msg_id, None, dest)

    except Exception as e:
        logger.exception(f"[{task_id}] /ig job failed")
        throttled_edit(client, chat_id, msg_id, f"❌ <code>{esc(str(e)[:300])}</code>", force=True)
    finally:
        if disp is not None:
            # no-op when finalize() already stopped it; on an error exit the
            # watcher thread would otherwise spin forever over a deleted dir
            disp.stop()
        pass
        state.drop_job(task_id)
        shutil.rmtree(task_dir, ignore_errors=True)
