import collections, os, re, time, shutil, subprocess, threading

from pyrogram import filters
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from . import config, state, drive, uploader, log, ui
from .core import app
from .utils import bar, throttled_edit, new_task_id, zip_dir, fmtsz, fmt_time, autoclean_if_enabled, guarded, safe_edit, safe_answer, esc, split_dash_args, file_anchor, done_kb as mk_kb
from .dispatcher import LiveDispatcher
from .handlers_core import Authorized, AdminOnly, cancel_kb

logger = log.get(__name__)

# Percentage is OPTIONAL: while aria2c fetches magnet metadata it prints
# "[#abc 0B/0B CN:8 DL:0B]" with no "(NN%)" — requiring it made the whole
# metadata phase invisible. CN/SD/UL are peers/seeds/upload-speed when
# aria2c prints them (torrent downloads); absent for plain HTTP.
ARIA2_PROGRESS_RE = re.compile(
    r"\[#\w+\s+([\d.]+\w+)/([\d.]+\w+)(?:\((\d+)%\))?"
    r"(?:\s+CN:(\d+))?(?:\s+SD:(\d+))?.*?DL:([\d.]+\w+)(?:\s+UL:([\d.]+\w+))?"
)
ETA_RE = re.compile(r"ETA:(\S+)")
FILE_RE = re.compile(r"^\s*FILE:\s*(.+)$")

_TRACKER_CACHE = {"ts": 0.0, "val": ""}


def _bt_trackers():
    """Fresh public tracker list (ngosang/trackerslist), cached 6h.
    Many magnets carry no/weak trackers — without these, DHT-only
    discovery is slow and zero-peer torrents look dead."""
    now = time.time()
    if _TRACKER_CACHE["val"] and now - _TRACKER_CACHE["ts"] < 6 * 3600:
        return _TRACKER_CACHE["val"]
    try:
        import requests as _rq
        r = _rq.get(
            "https://raw.githubusercontent.com/ngosang/trackerslist/master/trackers_best.txt",
            timeout=10,
        )
        if r.ok:
            lst = [ln.strip() for ln in r.text.splitlines() if ln.strip()]
            if lst:
                _TRACKER_CACHE.update(ts=now, val=",".join(lst))
    except Exception as e:
        logger.debug(f"tracker fetch skipped: {e}")
    return _TRACKER_CACHE["val"]


_YTDLP_PREFER_HOSTS = (
    "youtube.com", "youtu.be", "music.youtube.com",
    "vimeo.com", "dailymotion.com", "twitch.tv", "clips.twitch.tv",
    "soundcloud.com", "bilibili.com", "nicovideo.jp",
    "streamable.com", "rumble.com", "odysee.com", "tiktok.com",
    "facebook.com", "fb.watch",
)

def is_gallery_dl_url(url):
    """True when gallery-dl has a dedicated (non-generic) extractor for `url`
    and the host isn't better served by yt-dlp (YouTube/TikTok/Twitch/etc.)."""
    if not url or not url.startswith(("http://", "https://")):
        return False
    try:
        from urllib.parse import urlparse
        host = (urlparse(url).hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        if any(host == h or host.endswith("." + h) for h in _YTDLP_PREFER_HOSTS):
            return False
        if host in ("drive.google.com", "drive.usercontent.google.com", "docs.google.com"):
            return False
    except Exception:
        return False
    try:
        from gallery_dl import extractor as _gdl_ext
        ext = _gdl_ext.find(url)
        if ext is None:
            return False
        cat = (getattr(ext, "category", "") or "").lower()
        return bool(cat) and cat not in ("generic", "directlink", "recursive", "oauth", "noop")
    except Exception:
        return False


def _gdl_env_for(url, cmd="gallery"):
    try:
        from . import proxy_mgr
        if cmd == "clone":
            return proxy_mgr.subprocess_env("all")
        scope = "ig" if "instagram.com" in (url or "").lower() else "gdl"
        return proxy_mgr.subprocess_env(scope)
    except Exception:
        return None


def _gdl_verbose_diag(args, env=None):
    """Fast 15s --simulate -v --retries 0 diagnostic when gallery-dl
    produces 0 files with completely empty stdout/stderr, so we capture
    the real hidden HTTP status / redirect / auth reason."""
    try:
        diag_args = [args[0], "--simulate", "-v", "-o", "extractor.retries=0"] + list(args[1:])
        r = subprocess.run(
            diag_args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, timeout=15, env=env,
        )
        lines = [ln.rstrip() for ln in (r.stdout or "").splitlines() if ln.strip()]
        interesting = [
            ln for ln in lines
            if any(k in ln.lower() for k in (
                "[error]", "[warning]", "http", "403", "401", "404", "429", "302",
                "login", "auth", "cookie", "challenge", "cloudflare", "ddos",
                "redirect", "unsupported", "exception", "empty",
            ))
        ]
        return (interesting or lines)[-12:]
    except Exception as e:
        return [f"[diag] verbose probe failed: {e}"]


def _delete_gdl_config():
    from . import datastore
    removed_local = False
    for p in (config.GDL_CONFIG_FILE, config.ROOT_GDL_CONFIG):
        if p and os.path.exists(p):
            try:
                os.remove(p)
                removed_local = True
            except OSError:
                pass
    removed_drive = False
    try:
        removed_drive = bool(datastore.delete_remote_datafile("gallery-dl.conf"))
    except Exception:
        pass
    return removed_local, removed_drive


def _gdlconf_view():
    cfg = state.resolve_gdl_config()
    status = f"<code>{esc(os.path.relpath(cfg, config._BASE_DIR))}</code>" if cfg else "<i>none</i>"
    text = ui.card(
        "🖼 gallery-dl Configuration",
        [
            ("📄 <b>Active file</b>", status),
            ("⚙️ <b>Env overrides</b>", f"<code>{len(config.GALLERY_DL_OPTIONS)}</code> key(s)"),
        ],
        footer="\nReply to a JSON <code>gallery-dl.conf</code> with <code>/gdlconf</code> to install, or use <code>/gdlconf del</code> to remove.",
        quote_rows=True,
    )
    rows = []
    if cfg:
        rows.append([
            InlineKeyboardButton("📄 View JSON", callback_data="gdlconf:view"),
            InlineKeyboardButton("🗑 Remove Config", callback_data="gdlconf:del"),
        ])
    rows.append([ui.close_btn()])
    return text, InlineKeyboardMarkup(rows)


@app.on_message(filters.command("gdlconf") & AdminOnly)
@guarded
def cmd_gdlconf(client, message):
    """Upload, inspect, or delete gallery-dl.conf (anasty17 MLTB style)."""
    from . import datastore
    parts = (message.text or message.caption or "").split(maxsplit=1)
    arg = parts[1].strip().lower() if len(parts) > 1 else ""
    if arg in ("del", "rm", "delete", "clear", "remove"):
        loc, drv = _delete_gdl_config()
        return message.reply_text(
            f"🗑 <b>gallery-dl.conf removed</b> (local={loc}, Drive={drv})."
            if (loc or drv) else "ℹ️ No <code>gallery-dl.conf</code> is currently installed."
        )
    doc_msg = message if message.document else (
        message.reply_to_message if (message.reply_to_message and message.reply_to_message.document) else None
    )
    if doc_msg:
        import json as _j
        tmp = config.GDL_CONFIG_FILE + ".tmp"
        client.download_media(doc_msg, file_name=tmp)
        try:
            with open(tmp, encoding="utf-8-sig") as fh:
                parsed = _j.load(fh)
            if not isinstance(parsed, dict):
                raise ValueError("gallery-dl.conf must be a JSON object")
            os.replace(tmp, config.GDL_CONFIG_FILE)
            try:
                os.chmod(config.GDL_CONFIG_FILE, 0o600)
            except OSError:
                pass
            try:
                datastore.push_datafile(config.GDL_CONFIG_FILE, "gallery-dl.conf")
            except Exception:
                pass
            return message.reply_text(
                f"✅ <b>gallery-dl.conf saved &amp; mirrored to Drive!</b>\n"
                f"Sections: <code>{esc(', '.join(sorted(parsed.keys())))}</code>"
            )
        except Exception as e:
            try:
                os.remove(tmp)
            except OSError:
                pass
            return message.reply_text(f"❌ Invalid JSON in gallery-dl.conf: <code>{esc(str(e)[:200])}</code>")
    text, kb = _gdlconf_view()
    message.reply_text(text, reply_markup=kb)


@app.on_callback_query(filters.regex(r"^gdlconf:(view|del|back)$"))
@guarded
def cb_gdlconf(client, cq):
    if config.ADMIN_ID and (not cq.from_user or str(cq.from_user.id) != config.ADMIN_ID):
        return safe_answer(cq, "🔒 Admin only.", show_alert=True)
    action = cq.data.split(":", 1)[1]
    if action == "del":
        loc, drv = _delete_gdl_config()
        safe_answer(cq, "🗑 Removed" if (loc or drv) else "Already empty")
        text, kb = _gdlconf_view()
        return safe_edit(app, cq.message.chat.id, cq.message.id, text, reply_markup=kb)
    if action == "view":
        safe_answer(cq)
        cfg = state.resolve_gdl_config()
        if not cfg:
            text, kb = _gdlconf_view()
            return safe_edit(app, cq.message.chat.id, cq.message.id, text, reply_markup=kb)
        try:
            raw = open(cfg, encoding="utf-8", errors="replace").read()[:3200]
        except OSError as e:
            raw = f"Error reading file: {e}"
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("⬅️ Back", callback_data="gdlconf:back"),
            InlineKeyboardButton("🗑 Remove", callback_data="gdlconf:del"),
        ]])
        return safe_edit(app, cq.message.chat.id, cq.message.id,
                         f"📄 <b>gallery-dl.conf</b>\n<pre>{esc(raw)}</pre>", reply_markup=kb)
    safe_answer(cq)
    text, kb = _gdlconf_view()
    safe_edit(app, cq.message.chat.id, cq.message.id, text, reply_markup=kb)


def _build_args(cmd, url, task_dir, cookie_file, extra_args=None):
    if cmd == "torrent":
        # WZML-X-style BT tuning: DHT (persisted across runs so the routing
        # table is warm), PEX/LPD discovery, unlimited peers, and
        # --bt-request-peer-speed-limit raised from aria2's 50K default
        # (past 50KB/s aria2 otherwise stops asking peers for more pieces).
        # --max-connection-per-server is HTTP-only and useless here.
        try:
            os.makedirs(config.DATA_DIR, exist_ok=True)
        except OSError:
            pass
        args = ["aria2c", "--seed-time=0", "--file-allocation=none",
                "--allow-overwrite=true", "--follow-torrent=true",
                "--enable-dht=true",
                f"--dht-file-path={os.path.join(config.DATA_DIR, 'dht.dat')}",
                "--enable-peer-exchange=true", "--bt-enable-lpd=true",
                "--bt-max-peers=0", "--bt-request-peer-speed-limit=50M",
                "--bt-tracker-connect-timeout=15", "--bt-tracker-timeout=15",
                "--bt-stop-timeout=300",
                "--summary-interval=2",
                "-d", task_dir]
        _trk = _bt_trackers()
        if _trk:
            args.append(f"--bt-tracker={_trk}")
        if cookie_file:
            # Login-walled .torrent URLs (tracker/http seeds) need the jar;
            # aria2c matches cookies per-domain itself.
            args += ["--load-cookies", cookie_file]
        if extra_args:
            args += list(extra_args)
        args.append(url)
        return args
    if cmd == "gallery":
        from .handlers_instagram import build_gdl_args
        is_ig = "instagram.com" in (url or "").lower()
        return build_gdl_args(
            task_dir, url, cookie_file=cookie_file,
            extra_args=extra_args, is_ig=is_ig,
        )
    if cmd == "clone":
        args = ["wget", "--mirror", "--convert-links", "--adjust-extension",
                "--page-requisites", "--no-parent", "-e", "robots=off",
                "-P", task_dir]
        if cookie_file:
            args += ["--load-cookies", cookie_file]
        if extra_args:
            args += list(extra_args)
        args.append(url)
        return args
    return []


def _parse_aria2_error(lines):
    """First meaningful error line from aria2/gallery-dl/wget output.
    Cloudflare/challenge markers win over everything (they explain the
    failure; a bare HTTP code doesn't), then gallery-dl's HttpError /
    ChallengeError lines, then aria2 status=NNN, then generic errors."""
    joined = "\n".join(lines).lower()
    if "cloudflare" in joined or "challenge" in joined:
        for line in lines:
            low = line.lower()
            if "cloudflare" in low or "challenge" in low:
                return line.strip()[:180]
    for line in lines:
        if any(k in line for k in ("AuthRequired", "AuthenticationError", "HttpError", "ChallengeError", "NotFoundError")):
            return line.strip()[:180]
        m = re.search(r"status=(\d{3})", line)
        if m:
            return f"HTTP {m.group(1)}"
        if "[ERROR]" in line or "[error]" in line or "Exception:" in line:
            return line.strip()[:180]
    return None


@app.on_message(filters.command(["gallery", "g", "galleryl", "gm", "gallerym",
                                  "galleryz", "galleryzm", "clone", "clonem"]) & Authorized)
@guarded
def cmd_subprocess(client, message):
    """gallery-dl front-ends:
        /gallery /g /galleryl  — files to this chat (default)
        /gm /gallerym          — mirror files to Drive (#folder works)
        /galleryz              — one zip archive to this chat
        /galleryzm             — one zip archive to Drive (#folder works)
        /clone /clonem         — wget mirror to chat / Drive
    Raw binary flags after a '--' separator are passed verbatim:
        /gallery <url> -- --range 1-5 --verbose"""
    from .utils import parse_payload
    cmd = message.command[0]
    _cmd_text = (message.text or message.caption or "").split(maxsplit=1)
    raw = _cmd_text[1] if len(_cmd_text) > 1 else ""
    if not raw.strip() and message.reply_to_message:
        # reply mode, like /m: `/gallery` as a reply to a message holding links
        raw = message.reply_to_message.text or message.reply_to_message.caption or ""
    raw, extra_args = split_dash_args(raw)
    if extra_args and (not message.from_user or str(message.from_user.id) != config.ADMIN_ID):
        return message.reply_text("🔒 Passing raw CLI flags after <code>--</code> is restricted to the bot admin.")
    links, rename, folder = parse_payload(raw)
    if not links:
        return message.reply_text(
            f"⚠️ Usage: <code>/{esc(cmd)} &lt;url&gt;</code> [links…] [#folder]"
            f" <code>--</code> <code>[raw flags]</code>")

    if cmd in ("gallery", "g", "galleryl"):
        tool, dest, zip_output = "gallery", "telegram", False
    elif cmd in ("gm", "gallerym"):
        tool, dest, zip_output = "gallery", "drive", False
        if not drive.enabled():
            return message.reply_text("☁️ Drive isn't configured — use <code>/gallery</code> instead.")
    elif cmd == "galleryz":
        tool, dest, zip_output = "gallery", "telegram", True
    elif cmd == "galleryzm":
        tool, dest, zip_output = "gallery", "drive", True
        if not drive.enabled():
            return message.reply_text("☁️ Drive isn't configured — use <code>/galleryz</code> instead.")
    elif cmd == "clonem":
        tool, dest, zip_output = "clone", "drive", False
        if not drive.enabled():
            return message.reply_text("☁️ Drive isn't configured — use <code>/clone</code> instead.")
    else:  # clone
        tool, dest, zip_output = "clone", "telegram", False

    for url in links:
        queue_subprocess_job(client, message, tool, url, dest=dest,
                             zip_output=zip_output, extra_args=extra_args, folder=folder)


def queue_subprocess_job(client, message, cmd, url, dest="telegram", zip_output=False,
                         extra_args=None, folder=None, anchor=None, input_file=None):
    # input_file — a local .torrent downloaded from a replied Telegram file;
    # aria2c reads it directly and the job deletes it when done.
    def _drop_input():
        if input_file:
            try:
                os.remove(input_file)
            except OSError:
                pass
    if cmd == "gallery" and dest == "drive" and not drive.enabled():
        _drop_input()
        return message.reply_text("❌ Drive isn't configured on this bot.")
    if not state.ensure_free(config.MIN_FREE_MB):
        _drop_input()
        return message.reply_text("❌ Disk full, try again later.")
    task_id = new_task_id()
    task_dir = os.path.join(config.DOWNLOAD_DIR, task_id)
    tag = f"📦→{config.DEST_LABEL[dest]}" if zip_output else f"→{config.DEST_LABEL[dest]}"
    status = message.reply_text(
        f"⚡ Queued <code>/{esc(cmd)}</code> {tag} — <code>{esc(task_id)}</code>",
        reply_markup=cancel_kb(task_id),
        disable_web_page_preview=True,
    )
    state.register_job(task_id, message.chat.id, status.id, cmd, task_dir)
    state.register_url(url, task_id)
    state.task_queue.put((run_subprocess_job,
                           (client, message.chat.id, status.id, cmd, url, task_id, message.id,
                            dest, zip_output, extra_args, folder,
                            anchor if anchor is not None else file_anchor(message),
                            input_file)))
    return task_id   # callers (e.g. the leech-job IG handoff) show which job took over


def run_subprocess_job(client, chat_id, msg_id, cmd, url, task_id, reply_to,
                       dest="telegram", zip_output=False, extra_args=None, folder=None,
                       file_anchor=None, input_file=None):
    task_dir = os.path.join(config.DOWNLOAD_DIR, task_id)
    os.makedirs(task_dir, exist_ok=True)
    # Per-job temp cookie file via ExitStack (same lifetime as this job):
    # system-temp 0o600 file, never the master profile (tools write their
    # jar back) and never inside task_dir (dispatcher would upload it).
    # Cookies apply to ALL THREE tools incl. torrent (--load-cookies).
    # MLTB-style domain-aware direct cookie path (read-only for gallery-dl/aria2c/wget)
    cookie_file = state.resolve_cookie_path(chat_id, url=url)
    # per-URL download-archive ledger (IG-index mechanism, generic): mounted
    # by _build_args for gallery jobs; mirrored to Drive after the run so it
    # survives redeploys — re-running the same URL fetches only NEW items.
    import hashlib as _hl
    archive_db = os.path.join(config.INDEX_DIR,
                              f"g_{_hl.md5(url.encode()).hexdigest()}.txt")
    # gallery-dl records an item in its archive the moment it FETCHES it. With
    # the real ledger mounted, a cancelled / stalled / upload-failed run left
    # every fetched item marked "done" forever — re-running the URL then
    # downloaded nothing and there was no way to reset it. Mount a per-job
    # COPY instead; it replaces the real ledger only when the job succeeds.
    job_archive = f"{archive_db}.{task_id}.tmp"
    had_ledger = os.path.exists(archive_db)

    def _commit_archive():
        try:
            if os.path.exists(job_archive):
                os.replace(job_archive, archive_db)
        except OSError as _e:
            logger.warning(f"[{task_id}] couldn't commit gallery ledger: {_e}")
    # Zipped output waits for the whole job then uploads one file, so it
    # doesn't make sense to also live-stream individual files as they land.
    # Torrent: NO live watching — BitTorrent writes pieces out-of-order
    # into final filenames, so a >2s peer pause made the watcher upload
    # a half-downloaded file and DELETE it under aria2c. Torrent files
    # are submitted explicitly after the process exits (below).
    t_job_start = time.time()
    skipped_count = [0]
    last_line_ref = [""]

    def _render_gallery_live(stage=None):
        elapsed = max(0.0, time.time() - t_job_start)
        if disp is not None:
            snap = disp.stats_snapshot()
            dl_n = snap["downloaded"]
            up_n = snap["uploaded"]
            q_n = snap["queued"]
            fail_n = snap["failed"]
            b_done = max(snap["bytes_seen"], snap["bytes_sent"])
            m_counts = snap["seen_counts"]
            cur_f = snap["last_file"] or (os.path.basename(last_line_ref[0]) if last_line_ref[0] else "")
        else:
            disk_files = [
                os.path.join(r, f) for r, _, fs in os.walk(task_dir) for f in fs
                if not f.endswith((".part", ".aria2", ".tmp"))
            ]
            fc = ui.count_files_by_type(disk_files)
            dl_n, up_n, q_n, fail_n = fc["total"], 0, 0, 0
            b_done = fc["bytes"]
            m_counts = fc
            cur_f = os.path.basename(last_line_ref[0]) if last_line_ref[0] else ""
        st_txt = stage or ("⬇️ Downloading (zip mode)…" if zip_output else "⬇️ Fetching & streaming…")
        return ui.batch_card(
            "🖼️", "gallery-dl",
            stage=st_txt,
            downloaded=dl_n, uploaded=up_n, queued=q_n,
            skipped=skipped_count[0], failed=fail_n,
            bytes_done=b_done, media_counts=m_counts,
            current_file=cur_f or None,
            dest_label=config.DEST_LABEL[dest],
            elapsed_s=elapsed,
        )

    def _on_subproc_sent(_fp, _fs):
        if cmd == "gallery":
            throttled_edit(client, chat_id, msg_id, _render_gallery_live(), markup=cancel_kb(task_id))

    disp = None if zip_output else LiveDispatcher(
        client, chat_id, msg_id, task_dir, dest, reply_to=file_anchor,
        task_id=task_id, folder=folder, watch=(cmd != "torrent"),
        quiet=(cmd == "gallery"),
        on_sent=_on_subproc_sent if cmd == "gallery" else None)
    full_log = collections.deque(maxlen=40)
    try:
        seedr_ran = False
        _proc_rc = None
        _proc_args = None
        _sub_env = None
        if cmd == "torrent":
            from . import seedr_driver
            _tmode = state.get_torrent_mode(chat_id)
            _use_seedr = (_tmode == "seedr") or (_tmode == "auto" and seedr_driver.enabled())
            if _use_seedr:
                if not seedr_driver.enabled():
                    return throttled_edit(
                        client, chat_id, msg_id,
                        "❌ Torrent mode is set to <b>Seedr</b>, but no Seedr account is logged in. "
                        "Run <code>/seedrlogin</code> or switch to <b>aria2</b> in <code>/settings</code>.",
                        force=True,
                    )
                try:
                    seedr_driver.download_via_seedr(
                        client, chat_id, msg_id, input_file or url, task_id, task_dir,
                        progress_edit_fn=lambda txt, force=False: throttled_edit(
                            client, chat_id, msg_id, txt, markup=cancel_kb(task_id), force=force
                        ),
                        cancel_kb_fn=cancel_kb,
                    )
                except state.CancelledError:
                    return throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)
                seedr_ran = True
        if not seedr_ran:
            args = _build_args(cmd, input_file or url, task_dir, cookie_file, extra_args)
            # Only attach --download-archive for gallery when it's NOT a single
            # Instagram post/reel (else re-leeching the same post/reel downloads
            # 0 items via the archive ledger and errors "❌ Nothing downloaded"),
            # and the user didn't already pass --download-archive in extra_args.
            from .handlers_instagram import POST_RE as _IG_POST_RE
            if cmd == "gallery" and not _IG_POST_RE.search(url) and "--download-archive" not in (extra_args or []):
                if had_ledger:
                    try:
                        shutil.copyfile(archive_db, job_archive)
                    except OSError as _e:
                        logger.warning(f"[{task_id}] couldn't stage ledger copy: {_e}")
                args += ["--download-archive", job_archive]
            if not shutil.which(args[0]):
                return throttled_edit(client, chat_id, msg_id,
                                       f"❌ <code>{esc(args[0])}</code> isn't installed on this host.", force=True)

            logger.info(f"[{task_id}] /{cmd} starting — {url} (dest={dest}, zip={zip_output})")
            throttled_edit(client, chat_id, msg_id, f"⬇️ <code>/{esc(cmd)}</code>…\n<code>{esc(url[:60])}</code>",
                           markup=cancel_kb(task_id), force=True)
            _sub_env = _gdl_env_for(url, cmd=cmd) if cmd in ("gallery", "clone") else None
            _proc_rc = None
            _proc_args = args
            proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     universal_newlines=True, bufsize=1, start_new_session=True,
                                     env=_sub_env)
            state.attach_proc(task_id, proc)

            last_activity = [time.time()]
            stalled = threading.Event()

            def _watchdog():
                while proc.poll() is None:
                    if state.is_cancelled(task_id):
                        return
                    if time.time() - last_activity[0] > config.STALL_TIMEOUT_S:
                        stalled.set()
                        logger.warning(f"[{task_id}] /{cmd} stalled — no output for {config.STALL_TIMEOUT_S}s, stopping")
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

            last_edit = 0.0
            last_walk = [0.0]
            t_start = time.time()
            torrent_name = ""
            try:
                for line in iter(proc.stdout.readline, ""):
                    last_activity[0] = time.time()
                    if state.is_cancelled(task_id):
                        break
                    _raw_ln = line.rstrip()
                    full_log.append(_raw_ln)
                    if cmd == "gallery":
                        if _raw_ln.startswith("# "):
                            skipped_count[0] += 1
                        elif _raw_ln and not _raw_ln.startswith("["):
                            last_line_ref[0] = _raw_ln
                    now = time.time()
                    if cmd == "torrent":
                        # FILE: lines sit OUTSIDE the summary blocks — capture
                        # them regardless of the edit throttle so the status
                        # card can show the torrent/file name.
                        fm = FILE_RE.match(line)
                        if fm:
                            torrent_name = os.path.basename(fm.group(1).strip())
                            continue
                    if now - last_edit < 3:
                        continue
                    m = ARIA2_PROGRESS_RE.search(line) if cmd == "torrent" else None
                    if cmd == "torrent" and not m:
                        # aria2c's summary block starts with header lines
                        # ("*** Download Progress Summary ***", blanks) BEFORE
                        # the "[#… DL:…]" line. Burning the 3s cooldown on the
                        # header skipped the progress line every single block —
                        # last_edit may only be set once a line actually matched.
                        continue
                    last_edit = now
                    if cmd == "torrent":
                        done, total, pct, cn, sd, dl_spd, ul_spd = m.groups()
                        eta_m = ETA_RE.search(line)
                        eta = eta_m.group(1) if eta_m else "—"
                        elapsed = fmt_time(int(now - t_start))
                        is_meta = total == "0B" and pct is None
                        stage = ("🧲 <b>Fetching magnet metadata…</b>" if is_meta
                                 else "⬇️ <b>Torrent Downloading</b>")
                        name_line = f"📄 <code>{esc(torrent_name[:80])}</code>\n" if torrent_name else ""
                        pct_val = float(pct) if pct is not None else 0.0
                        t_rows = [
                            ("📄 <b>Name</b>", f"<code>{esc(torrent_name[:68])}</code>") if torrent_name else (None, None),
                            ("📊 <b>Progress</b>", f"{ui.meter(pct_val, 100, 12)}"),
                            ("📦 <b>Size</b>", f"<code>{esc(done)}</code> / <code>{esc(total)}</code>"),
                            ("🚀 <b>Speed</b>", f"⬇️ <code>{esc(dl_spd)}/s</code> • ⬆️ <code>{esc(ul_spd or '0B')}/s</code>"),
                            ("🌱 <b>Swarm</b>", f"<code>{sd or '0'}</code> seeds • <code>{cn or '0'}</code> peers"),
                            ("⏳ <b>Time</b>", f"ETA <code>{esc(eta)}</code> • ⏱ <code>{esc(elapsed)}</code>"),
                        ]
                        throttled_edit(
                            client, chat_id, msg_id,
                            ui.card(stage, t_rows, quote_rows=True),
                            markup=cancel_kb(task_id),
                        )
                    elif cmd == "gallery":
                        # gallery-dl emits NO percentage (total unknown), so a
                        # fake bar would lie — show a live count+size tracker
                        # straight from the download dir instead (cheap walk).
                        if time.time() - last_walk[0] < 3:
                            continue
                        last_walk[0] = time.time()
                        # DISK BACKPRESSURE: when Drive-upload (1 concurrent)
                        # lags the downloader, the backlog eats disk. If free
                        # space is critical, PAUSE progress polling (the
                        # process keeps running; this loop just stops
                        # pretending everything is fine) and keep warning until
                        # the upload side drains enough of the backlog. Killing
                        # the job would waste hours of fetch work; waiting is
                        # correct because uploads delete files as they go.
                        waited = 0
                        while (state.disk_free_mb() < config.MIN_FREE_MB
                               and not state.is_cancelled(task_id)):
                            waited += 5
                            # keep the stall watchdog fed while we pause —
                            # gallery-dl blocking on a full pipe is intended
                            # backpressure, not a stall
                            last_activity[0] = time.time()
                            if waited % 30 == 5:
                                throttled_edit(client, chat_id, msg_id,
                                               f"⏸️ Disk almost full ({state.disk_free_mb()} MB free) — "
                                               f"waiting for uploads to drain the backlog…",
                                               markup=cancel_kb(task_id), force=True)
                            time.sleep(5)
                        throttled_edit(
                            client, chat_id, msg_id,
                            _render_gallery_live(),
                            markup=cancel_kb(task_id),
                        )
                    elif cmd == "clone":
                        clone_files = [os.path.join(r, f) for r, _, fs in os.walk(task_dir) for f in fs]
                        fc = ui.count_files_by_type(clone_files)
                        throttled_edit(
                            client, chat_id, msg_id,
                            ui.batch_card(
                                "🌐", "Website Mirror (wget)",
                                stage="⬇️ Mirroring pages & assets…",
                                downloaded=fc["total"],
                                uploaded=disp.sent if disp else 0,
                                bytes_done=fc["bytes"] + (disp.bytes_sent if disp else 0),
                                media_counts=fc,
                                current_file=line.strip()[:64] or None,
                                elapsed_s=now - t_job_start,
                            ),
                            markup=cancel_kb(task_id),
                        )
            except (AttributeError, ValueError):
                pass  # stdout closed by /cancel teardown — expected

            proc.wait()
            _proc_rc = proc.returncode
            logger.info(f"[{task_id}] /{cmd} process exited with code {proc.returncode}")
            if full_log and proc.returncode != 0:
                _err_preview = " | ".join(ln for ln in list(full_log)[-8:] if ln.strip())[:400]
                if _err_preview:
                    logger.warning(f"[{task_id}] /{cmd} error output: {_err_preview}")

            if stalled.is_set():
                if disp:
                    disp.stop()
                mins = config.STALL_TIMEOUT_S // 60
                return throttled_edit(
                    client, chat_id, msg_id,
                    f"⏱️ Stopped — no progress for {mins} minutes. The site/tracker may be "
                    f"unresponsive, blocking automated access, or (for torrents) has no peers.",
                    force=True,
                )

            if state.is_cancelled(task_id):
                if disp:
                    disp.stop()
                return throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)

        # ── Single IG post/reel fallback: gallery-dl → yt-dlp ─────────────
        # gallery-dl rides Python's TLS stack; when Cloudflare/IG 403s it
        # (fingerprint/IP reputation) a single post/reel often still comes
        # through yt-dlp (+curl-cffi impersonation) via its IG extractor.
        # Runs BEFORE finalize/the zip branch: `disp` (watcher) is still
        # live for the non-zip path and picks the new file up, and the zip
        # path just sees files on disk. Photo-only posts will fail here
        # (yt-dlp has no video formats) — logged and falls through to the
        # original gallery-dl error below.
        if cmd == "gallery" and not state.is_cancelled(task_id):
            try:
                from .handlers_instagram import POST_RE as _POST_RE
                from . import proxy_mgr as _pm
                _tail = "\n".join(list(full_log)[-15:]).lower()
                _has_real = any(
                    os.path.getsize(os.path.join(r, f)) > 0
                    and not f.endswith((".part", ".aria2"))
                    for r, _, fs in os.walk(task_dir) for f in fs)
                _is_waf = any(k in _tail for k in ("403", "cloudflare", "challenge", "ddos", "429"))
                # 0) If gallery-dl produced 0 files AND completely empty output
                #    (e.g. silent IG redirect / empty JSON), capture a fast verbose trace.
                if not _has_real and not list(full_log) and _proc_args and not skipped_count[0]:
                    _dlines = _gdl_verbose_diag(_proc_args, env=_sub_env)
                    for _dl in _dlines:
                        full_log.append(_dl)
                    _tail = "\n".join(list(full_log)[-15:]).lower()
                    _is_waf = any(k in _tail for k in ("403", "cloudflare", "challenge", "ddos", "429"))
                    if _dlines:
                        logger.warning(f"[{task_id}] gallery-dl verbose diag: " + " | ".join(_dlines[-5:])[:400])
                # 1) Non-IG WAF retry: try firefox TLS profile + optional FlareSolverr cookies
                if not _has_real and _is_waf and not _POST_RE.search(url):
                    solver_ck_path = None
                    solver_ua = ""
                    try:
                        solver_ck_path, solver_ua = _pm.solve_to_cookie_file(
                            url, base_cookie_file=cookie_file, scope="gdl"
                        )
                        retry_extra = list(extra_args or []) + ["-o", "extractor.browser=firefox", "-o", "extractor.tls12=false"]
                        if solver_ua:
                            retry_extra += ["-o", f"extractor.user-agent={solver_ua}"]
                        retry_args = _build_args("gallery", url, task_dir, solver_ck_path or cookie_file, retry_extra)
                        throttled_edit(client, chat_id, msg_id,
                                       "🛡️ WAF/403 detected — retrying gallery-dl with alternate TLS profile…",
                                       markup=cancel_kb(task_id), force=True)
                        rproc = subprocess.Popen(retry_args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                                 universal_newlines=True, bufsize=1, start_new_session=True,
                                                 env=_gdl_env_for(url))
                        state.attach_proc(task_id, rproc)
                        for rln in iter(rproc.stdout.readline, ""):
                            if state.is_cancelled(task_id):
                                break
                            full_log.append(rln.rstrip())
                        rproc.wait()
                        _proc_rc = rproc.returncode
                    except Exception as _re:
                        logger.warning(f"[{task_id}] gallery-dl WAF retry failed: {_re}")
                        full_log.append(f"[retry] gallery-dl WAF retry error: {_re}")
                    finally:
                        if solver_ck_path:
                            try:
                                os.remove(solver_ck_path)
                            except OSError:
                                pass
                # 2) Single IG post/reel fallback: ALWAYS try yt-dlp (+curl_cffi chrome)
                #    whenever gallery-dl produced 0 files (even on silent exit-0 / empty output!)
                _has_real = any(
                    os.path.getsize(os.path.join(r, f)) > 0
                    and not f.endswith((".part", ".aria2"))
                    for r, _, fs in os.walk(task_dir) for f in fs)
                if not _has_real and _POST_RE.search(url):
                    logger.warning(f"[{task_id}] gallery-dl yielded 0 files for IG post (rc={_proc_rc}) — trying yt-dlp fallback")
                    throttled_edit(client, chat_id, msg_id,
                                   "🔄 gallery-dl returned no media — retrying via yt-dlp (Chrome TLS)…",
                                   markup=cancel_kb(task_id), force=True)
                    try:
                        from . import engine as _engine
                        _engine.download(url, chat_id, msg_id, task_id, client, task_dir,
                                         impersonate="chrome")
                        full_log.append("[fallback] yt-dlp download succeeded after gallery-dl returned 0 files")
                    except Exception as _fe:
                        logger.warning(f"[{task_id}] yt-dlp IG fallback failed: {_fe}")
                        full_log.append(f"[yt-dlp fallback] {str(_fe)[:300]}")
            except Exception as _e:
                logger.warning(f"[{task_id}] gallery fallback check failed: {_e}")

        if zip_output:
            _zip_files = [
                os.path.join(r, f) for r, _, fs in os.walk(task_dir) for f in fs
                if os.path.getsize(os.path.join(r, f)) > 0 and not f.endswith((".part", ".aria2"))
            ]
            if not _zip_files:
                _logs = [l for l in list(full_log) if l.strip()]
                log_tail = "\n".join(_logs[-15:])
                err = _parse_aria2_error(_logs)
                _ck_lbl = os.path.basename(cookie_file) if cookie_file else "none"
                _px_lbl = "yes" if _sub_env else "direct"
                logger.warning(
                    f"[{task_id}] /{cmd} (zip) downloaded 0 files (rc={_proc_rc}, "
                    f"cookie={_ck_lbl}, proxy={_px_lbl}, err={err}): {log_tail[:400]}"
                )
                body = f"❌ <b>Nothing downloaded.</b> (exit=<code>{_proc_rc}</code> • cookie=<code>{esc(_ck_lbl)}</code> • proxy=<code>{_px_lbl}</code>)"
                if err:
                    body += f"\n<code>{esc(err)}</code>"
                if log_tail:
                    body += f"\n<pre>{esc(log_tail[-1200:])}</pre>"
                else:
                    body += "\n<i>Downloader exited with no output — check cookies (/cookie) or link validity.</i>"
                return throttled_edit(client, chat_id, msg_id, body, force=True)
            _zip_stats = ui.count_files_by_type(_zip_files)
            _m_zip = ui.format_media_counts(_zip_stats)
            throttled_edit(
                client, chat_id, msg_id,
                f"📦 <b>Zipping {_zip_stats['total']} file(s)</b> (<code>{fmtsz(_zip_stats['bytes'])}</code>)…"
                + (f"\n🗂 {_m_zip}" if _m_zip else ""),
                force=True,
            )
            zpath = os.path.join(config.DOWNLOAD_DIR, f"{task_id}.zip")
            try:
                zip_dir(task_dir, zpath)
                zip_size = os.path.getsize(zpath)
                throttled_edit(client, chat_id, msg_id, f"☁️ Uploading… (<code>{fmtsz(zip_size)}</code>)", markup=cancel_kb(task_id), force=True)
                done_kb = None
                link = None
                if dest == "telegram":
                    uploader.upload_to_telegram(client, chat_id, zpath, msg_id,
                                                reply_to=file_anchor, task_id=task_id)
                elif dest == "drive" and drive.enabled():
                    info = drive.upload_file_full(zpath, task_id=task_id,
                                                  folder=folder, chat_id=chat_id)
                    if info:
                        link = info["link"]
                        done_kb = mk_kb(info, [[
                            InlineKeyboardButton("✏️ Rename", callback_data=f"qren:{info['id']}"),
                            InlineKeyboardButton("🗑 Delete", callback_data=f"qdel:{info['id']}"),
                        ]])
                else:
                    # Defensive: dest=="drive" should already be blocked upstream
                    # (cmd_mirror_leech checks drive.enabled() before queueing)
                    # but if that guard is ever bypassed, don't silently delete
                    # the finished archive and report "success" with nothing
                    # actually uploaded anywhere.
                    return throttled_edit(
                        client, chat_id, msg_id,
                        "❌ Drive isn't configured on this bot — can't deliver the archive.",
                        force=True,
                    )
                _elapsed_z = max(1, int(time.time() - t_job_start))
                summary = ui.batch_card(
                    "✅", f"{esc(os.path.basename(zpath))} (Zipped)",
                    downloaded=_zip_stats["total"],
                    skipped=skipped_count[0],
                    bytes_done=zip_size,
                    media_counts=_zip_stats,
                    dest_label=config.DEST_LABEL[dest] + (f" / 📁 <code>{esc(folder)}</code>" if folder and dest == "drive" else ""),
                    elapsed_s=_elapsed_z,
                    extra_rows=[("📐 <b>Raw size</b>", f"<code>{fmtsz(_zip_stats['bytes'])}</code> → <code>{fmtsz(zip_size)}</code>")],
                )
                if link:
                    summary += f"\n\n{link}"
                throttled_edit(client, chat_id, msg_id, summary, markup=done_kb, force=True)
                autoclean_if_enabled(client, chat_id, msg_id, reply_to, dest)
                if cmd == "gallery":
                    _commit_archive()
                return
            finally:
                # zpath lives OUTSIDE task_dir (so zip_dir can't zip itself);
                # without this finally, any upload error leaked the archive
                # in downloads/ forever (purge_stale only scans dirs).
                try:
                    os.remove(zpath)
                except OSError:
                    pass

        if cmd == "gallery":
            throttled_edit(client, chat_id, msg_id, _render_gallery_live(stage="⬆️ Finalizing uploads…"), markup=cancel_kb(task_id), force=True)
        else:
            throttled_edit(client, chat_id, msg_id, "☁️ Uploading results…", markup=cancel_kb(task_id), force=True)
        if cmd == "torrent":
            # watch=False job: nothing submitted itself while aria2c ran.
            # The process has exited — every file left is complete. Submit
            # them all now (finalize() only waits + flushes submissions;
            # its force-scan runs only when a watcher thread exists).
            for _r, _, _fs in os.walk(task_dir):
                for _fn in _fs:
                    if _fn.lower().endswith((".aria2", ".torrent")):
                        continue
                    _fp = os.path.join(_r, _fn)
                    try:
                        if os.path.getsize(_fp) > 0:
                            disp.submit(_fp)
                    except OSError:
                        pass
        sent, errors = disp.finalize(timeout=1800)

        if state.is_cancelled(task_id):
            return throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)

        if sent == 0 and errors:
            # Files WERE downloaded — every upload failed. "Nothing downloaded"
            # (with an empty log) sent people hunting in the wrong place.
            return throttled_edit(
                client, chat_id, msg_id,
                f"❌ Downloaded, but delivery failed ({len(errors)} file(s)):\n"
                f"<code>{esc(errors[0][:300])}</code>",
                force=True,
            )
        if sent == 0:
            _logs = [l for l in list(full_log) if l.strip()]
            err = _parse_aria2_error(_logs)
            log_tail = "\n".join(_logs[-15:])
            _ck_lbl = os.path.basename(cookie_file) if cookie_file else "none"
            _px_lbl = "yes" if _sub_env else "direct"
            logger.warning(
                f"[{task_id}] /{cmd} downloaded 0 files (rc={_proc_rc}, cookie={_ck_lbl}, "
                f"proxy={_px_lbl}, err={err}): {log_tail[:500]}"
            )
            if cmd == "gallery" and had_ledger and skipped_count[0] > 0 and not err:
                return throttled_edit(
                    client, chat_id, msg_id,
                    f"ℹ️ Nothing new — <code>{skipped_count[0]}</code> item(s) at this link were already fetched on an "
                    "earlier run.\nTo fetch everything again add "
                    "<code>-- --download-archive /tmp/fresh.db</code> to the command.",
                    force=True,
                )
            hint = ""
            low_tail = log_tail.lower()
            if "403" in low_tail or "cloudflare" in low_tail or "ddos" in low_tail or "challenge" in low_tail:
                _pscope = "ig" if "instagram.com" in (url or "").lower() else "gdl"
                hint = (
                    "\n💡 <b>403 / WAF block:</b> This server's datacenter IP is blocked by DDoS-Guard/Cloudflare. "
                    f"Set an unblocked proxy with <code>/proxy set {_pscope} &lt;proxy_url&gt;</code> "
                    "or FlareSolverr with <code>/proxy solver &lt;url&gt;</code> (test with <code>/proxy test &lt;url&gt;</code>)."
                )
            elif any(k in low_tail for k in ("authrequired", "authenticationerror", "logged-in", "login", "checkpoint", "cookie", "empty media", "302")):
                hint = "\n💡 Login/session required — export fresh Netscape cookies while logged in and upload via <code>/cookie &lt;site&gt;</code>."
            elif "429" in low_tail or "rate" in low_tail:
                hint = "\n💡 Rate-limited (HTTP 429) — wait a few minutes or set a proxy via <code>/proxy</code>."
            elif not log_tail:
                hint = "\n💡 Downloader exited silently with 0 files — check your cookie profile (<code>/cookie</code>) or verify the link is public/accessible."
            body = f"❌ <b>Nothing downloaded.</b> (exit=<code>{_proc_rc}</code> • cookie=<code>{esc(_ck_lbl)}</code> • proxy=<code>{_px_lbl}</code>)"
            if err:
                body += f"\n<code>{esc(err)}</code>"
            if log_tail:
                body += f"\n<pre>{esc(log_tail[-1200:])}</pre>"
            return throttled_edit(client, chat_id, msg_id, body + hint, force=True)

        _snap_final = disp.stats_snapshot()
        _elapsed_s = max(1, int(time.time() - t_job_start))
        _cmd_title = {"gallery": "gallery-dl Complete", "torrent": "Torrent Complete", "clone": "Website Mirror Complete"}.get(cmd, f"/{cmd} Complete")
        summary = ui.batch_card(
            "✅", _cmd_title,
            downloaded=_snap_final["downloaded"],
            uploaded=sent,
            skipped=skipped_count[0],
            failed=len(errors),
            bytes_done=_snap_final["bytes_sent"],
            media_counts=_snap_final["seen_counts"],
            dest_label=config.DEST_LABEL[dest] + (f" / 📁 <code>{esc(folder)}</code>" if folder and dest == "drive" else ""),
            elapsed_s=_elapsed_s,
        )
        throttled_edit(client, chat_id, msg_id, summary, force=True)
        autoclean_if_enabled(client, chat_id, msg_id, reply_to, dest)
        if cmd == "gallery":
            _commit_archive()
        if cmd == "gallery" and os.path.exists(archive_db):
            try:
                from . import datastore
                datastore.push_datafile(archive_db, f"indexes/{os.path.basename(archive_db)}")
            except Exception as e:
                logger.warning(f"gallery index Drive-mirror failed: {e}")

    except Exception as e:
        logger.exception(f"[{task_id}] /{cmd} job failed")
        throttled_edit(client, chat_id, msg_id, f"❌ <code>{esc(str(e)[:300])}</code>", force=True)
    finally:
        if input_file:
            try:
                os.remove(input_file)
            except OSError:
                pass
        pass
        try:
            if os.path.exists(job_archive):
                os.remove(job_archive)     # staged ledger of a failed/cancelled run
        except OSError:
            pass
        if disp is not None:
            # stop() is a no-op when finalize() already stopped it — but on
            # an error exit (no finalize) the watcher thread would otherwise
            # spin forever over a deleted task_dir.
            disp.stop()
        state.drop_job(task_id)
        state.drop_url_by_task(task_id)
        shutil.rmtree(task_dir, ignore_errors=True)
