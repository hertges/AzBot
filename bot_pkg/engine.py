import contextlib, os, time, re, subprocess, shutil, requests, mimetypes

from yt_dlp import YoutubeDL

from . import config, state, log, ui
from .utils import fmtsz, fmt_time, smooth_speed, throttled_edit, cancel_kb, progress_line, esc

logger = log.get(__name__)

CancelledError = state.CancelledError

# Percentage optional: aria2c omits "(NN%)" during magnet-metadata fetch.
ARIA2_PROGRESS_RE = re.compile(r"\[#\w+\s+([\d.]+\w+)/([\d.]+\w+)(?:\((\d+)%\))?(?:.*?DL:([\d.]+\w+))?")

_ARIA2_UNITS = {"B": 1, "KIB": 1024, "MIB": 1024 ** 2, "GIB": 1024 ** 3,
                "TIB": 1024 ** 4, "KB": 1000, "MB": 1000 ** 2,
                "GB": 1000 ** 3, "TB": 1000 ** 4}

def _parse_aria2_size(s):
    """'10MiB'/'1.2GiB'/'512B' → bytes. Raises ValueError when unknown."""
    m = re.match(r"([\d.]+)\s*([A-Za-z]+)", (s or "").strip())
    if not m:
        raise ValueError(f"bad aria2 size: {s!r}")
    return float(m.group(1)) * _ARIA2_UNITS[m.group(2).upper()]

# Content-Types that mean "this is a webpage, let yt-dlp parse it for an
# embedded video" rather than "this IS the file, just download it".
_PAGE_CONTENT_TYPES = ("text/html", "application/xhtml+xml")

class DownloadError(Exception):
    pass

# yt-dlp auto-update removed (user request — restart the bot to update
# instead; pip install -U yt-dlp in the image/deploy is the update path).
# The 6h in-process updater was deleted: it ran pip (a network + CPU
# spike) and could os.execv-restart the process mid-idle, which looked
# exactly like the random restarts we've been hunting.

def _curl_cffi_available():
    """True when curl-cffi (browser TLS impersonation) is importable.
    Cached — probed once per process, not per download."""
    try:
        return _curl_cffi_available._ok
    except AttributeError:
        try:
            import curl_cffi  # noqa: F401
            _curl_cffi_available._ok = True
        except Exception:
            _curl_cffi_available._ok = False
        return _curl_cffi_available._ok


class _YdlLogger:
    """Forwards yt-dlp warnings/errors into the bot log — filtered:
    warnings only when cookie-related (extractor noise stays hidden, as
    no_warnings used to), errors always. Without this, a cookie file
    yt-dlp fails to parse loads ZERO cookies and the warning vanished,
    looking exactly like 'cookies were never sent'."""

    def debug(self, msg, *a, **k):
        logger.debug(f"yt-dlp: {msg}")

    def info(self, msg, *a, **k):
        logger.debug(f"yt-dlp: {msg}")

    def warning(self, msg, *a, **k):
        low = str(msg).lower()
        if any(k in low for k in (
            "cookie", "bot", "sign in", "po token", "pot", "sabr",
            "ejs", "deno", "node", "javascript", "js runtime",
            "403", "429", "cloudflare", "challenge", "captcha",
        )):
            logger.warning(f"yt-dlp: {msg}")

    def error(self, msg, *a, **k):
        logger.error(f"yt-dlp: {msg}")


def _is_youtube_url(url):
    low = (url or "").lower()
    return any(h in low for h in ("youtube.com", "youtu.be", "music.youtube.com"))


def _detect_js_runtimes():
    """Detect installed JS runtimes yt-dlp uses to solve YouTube EJS challenges."""
    found = {}
    for rt in ("deno", "node", "bun", "qjs"):
        p = shutil.which(rt)
        if p:
            found[rt] = {"path": p}
    return found


def _ydl_base_opts(chat_id, outtmpl, impersonate=None, cookie_path=None,
                   url="", extra_headers=None, player_clients=None):
    opts = {
        "quiet": True, "no_warnings": False, "noprogress": True,
        "logger": _YdlLogger(),
        "nocheckcertificate": True, "geo_bypass": True,
        "socket_timeout": 30, "retries": 10, "fragment_retries": 10,
        "outtmpl": outtmpl,
        # False, not True: "restrict" mode strips non-ASCII characters,
        # which mangles perfectly valid filenames (Persian/Arabic/etc. in
        # particular) into underscores. Keep the real name; Telegram and
        # the filesystem both handle Unicode fine.
        "restrictfilenames": False,
        "windowsfilenames": False,
        "trim_file_name": 150,
        # NO hardcoded User-Agent (was Chrome/125, frozen in 2024): a stale
        # UA over Python's TLS stack is itself a fingerprint mismatch.
        # yt-dlp's own maintained default headers are used instead, and
        # curl-cffi impersonation (see `impersonate` below) sends a matched
        # UA+TLS profile when a caller asks for it.
        # Robust, standard yt-dlp selector: best video+audio (any codec/
        # container) merged, falling back to best combined.
        "format": "bv*+ba/b",
        "merge_output_format": "mp4",
        # WZML-X parity (verified against their yt_dlp_download.py): they
        # force NEITHER a player_client list NOR an external downloader.
        # v15-v17 did both, and on 2026 YouTube that backfires — pinned
        # clients hit the SABR/PO-token wall and return thin format tables
        # ("only one quality"), while handing googlevideo URLs to aria2c
        # stalls mid-download. yt-dlp ships fixes near-daily; trust its
        # defaults like WZML-X does. YT_DLP_OPTIONS
        # in .env remains the escape hatch for anything site-specific.
        # 8 concurrent fragment connections: fragment buffers are modest
        # (~1MB each) and this is the main DASH-stream download speed
        # lever. The old 4 was an OOM-era revert; every real OOM source
        # (Drive chunk buffers, ungated ffmpeg) is individually gated now.
        "concurrent_fragment_downloads": config.YT_CONCURRENT_FRAGMENTS,
        # WZML-X-style fast, bounded retry sleeps instead of yt-dlp's
        # exponential backoff (which looks exactly like "stuck").
        "retry_sleep_functions": {
            "http": lambda n: 3,
            "fragment": lambda n: 3,
            "file_access": lambda n: 3,
            "extractor": lambda n: 3,
        },
        # Black thumbnails: some clients return storyboards instead of real
        # thumbs. Prefer an embedded thumbnail when converting.
        "postprocessors": [{"key": "FFmpegMetadata", "add_metadata": True}],
    }
    # Cookies: a per-job TEMP FILE (state.temp_cookie_file), never the
    # master data/cookies/*.txt (yt-dlp writes its jar back on close and
    # would corrupt it) and never a StringIO (same write-back leaves the
    # stream mangled for a second YoutubeDL). Callers own the file's
    # lifetime via the context manager.
    if cookie_path and os.path.isfile(cookie_path):
        opts["cookiefile"] = cookie_path
    if config.YT_DLP_OPTIONS:
        opts.update(config.YT_DLP_OPTIONS)
    # Browser impersonation — OPT-IN per caller, never global: yt-dlp warns
    # forcing it on ALL requests hurts download speed/stability (big media
    # downloads don't need it; Cloudflare-fronted API pages do). The IG
    # gallery-dl→yt-dlp fallback passes impersonate="chrome". Also picks up
    # IG_PROXY for that same IG-only path. Requires curl-cffi installed.
    # JS runtime & EJS remote challenge solver (needed by modern yt-dlp for YouTube)
    _js_rts = _detect_js_runtimes()
    if _js_rts:
        opts.setdefault("js_runtimes", _js_rts)
        opts.setdefault("remote_components", ["ejs:github"])

    # Proxy resolution: IG_PROXY / YT_PROXY / PROXY_URL
    from . import net_helpers as _nh
    _px = _nh.proxy_for(url, tool="yt")
    if _px and "proxy" not in opts:
        opts["proxy"] = _px

    # YouTube extractor args: optional PO-token server + fallback player_client
    _ext_args = dict(opts.get("extractor_args") or {})
    if config.YT_POT_SERVER:
        _ext_args.setdefault("youtubepot-bgutilhttp", {})["base_url"] = [config.YT_POT_SERVER]
    if player_clients:
        _yt_ea = dict(_ext_args.get("youtube") or {})
        _yt_ea["player_client"] = list(player_clients)
        _ext_args["youtube"] = _yt_ea
    if _ext_args:
        opts["extractor_args"] = _ext_args

    if extra_headers:
        hdrs = dict(opts.get("http_headers") or {})
        hdrs.update(extra_headers)
        opts["http_headers"] = hdrs

    if impersonate:
        if _curl_cffi_available():
            try:
                from yt_dlp.networking.impersonate import ImpersonateTarget
                opts["impersonate"] = ImpersonateTarget.from_str(impersonate) if isinstance(impersonate, str) else impersonate
            except Exception:
                opts["impersonate"] = impersonate
        else:
            logger.debug("impersonation requested but curl-cffi missing — continuing without")
    # Soft-subtitle embedding (per-chat toggle via /settings → 💬 Subtitles).
    # yt-dlp writes subtitles and FFmpegEmbedSubtitle muxes them into the
    # merged .mp4 as a soft track — Telegram then shows the CC button.
    if state.get_prefs(chat_id).get("embed_subs", False):
        opts["writesubtitles"] = True
        opts["writeautomaticsub"] = True
        opts["subtitleslangs"] = ["en", "fa", "ar", "es", "fr", "de", "ru", "hi"]
        opts["postprocessors"] = opts.get("postprocessors", []) + [
            {"key": "FFmpegEmbedSubtitle", "already_have_subtitle": False}
        ]
    return opts

def probe(url, chat_id, use_cookies=True):
    """Lightweight metadata-only probe with anti-bot client fallback,
    curl-cffi impersonation, and FlareSolverr challenge retry."""
    from . import net_helpers as _nh
    with state.temp_cookie_file(chat_id, use_cookies=use_cookies, url=url) as ck_path:
        def _run_probe(impersonate=None, cookie=ck_path, headers=None, clients=None):
            opts = _ydl_base_opts(
                chat_id, "%(id)s.%(ext)s",
                impersonate=impersonate, cookie_path=cookie,
                url=url, extra_headers=headers, player_clients=clients,
            )
            opts.pop("format", None)
            opts["skip_download"] = True
            opts["ignore_no_formats_error"] = True
            with YoutubeDL(opts) as ydl:
                return ydl.extract_info(url, download=False)

        try:
            return _run_probe()
        except Exception as e:
            low = str(e).lower()
            # 1. YouTube anti-bot / PO-token / client-wall fallback
            if _is_youtube_url(url) and any(k in low for k in (
                "sign in to confirm", "not a bot", "cookies are no longer valid",
                "po token", "429", "403", "no video formats", "format is not available",
            )):
                alt_clients = ["tv", "web_creator", "mweb"] if ck_path else ["android_vr", "tv_embedded", "ios", "mweb"]
                logger.info(f"yt-dlp YouTube probe fallback (clients={alt_clients}, cookies={bool(ck_path)})")
                try:
                    return _run_probe(cookie=ck_path, clients=alt_clients)
                except Exception:
                    if ck_path:
                        # Last chance: cookie-less mobile/VR clients
                        try:
                            return _run_probe(cookie=None, clients=["android_vr", "tv_embedded", "ios"])
                        except Exception:
                            pass
                    raise

            # 2. Cloudflare / 403 TLS impersonation fallback
            if _curl_cffi_available() and any(k in low for k in ("403", "cloudflare", "challenge", "impersonat")):
                logger.info(f"yt-dlp probe 403/CF — retrying with chrome impersonation: {url}")
                try:
                    return _run_probe(impersonate="chrome")
                except Exception as e2:
                    low = str(e2).lower()
                    e = e2

            # 3. FlareSolverr CAPTCHA/Cloudflare solver fallback
            if _nh.flaresolverr_enabled() and any(k in low for k in ("403", "cloudflare", "challenge", "turnstile", "captcha", "ddos")):
                cf_ck, cf_ua = _nh.solve_challenge(url, existing_cookie_file=ck_path)
                if cf_ck:
                    try:
                        hdrs = {"User-Agent": cf_ua} if cf_ua else None
                        return _run_probe(cookie=cf_ck, headers=hdrs)
                    finally:
                        try:
                            os.remove(cf_ck)
                        except OSError:
                            pass
            raise e

# ── WZML-X-style format listing ──────────────────────────────────────────
# WZML-X never guesses resolution buckets: it extracts the REAL format table
# and renders one button per usable format (exact size, container, fps),
# then asks which audio track to merge into video-only formats. This module
# mirrors that flow.

def _fmt_size(b):
    if not b:
        return ""
    b = float(b)
    for unit in ("B", "KB", "MB", "GB"):
        if b < 1024:
            return f"{b:.0f}{unit}" if unit == "B" else f"{b:.1f}{unit}"
        b /= 1024
    return f"{b:.1f}TB"


def _est_bytes(f, duration):
    """Exact size when reported; otherwise bitrate × duration estimate."""
    s = f.get("filesize") or f.get("filesize_approx")
    if s:
        return int(s)
    br = f.get("tbr") or 0
    return int(br * 1000 / 8 * duration) if br and duration else 0


def probe_qualities(url, chat_id, allow_retry_without_cookies=True):
    """Returns (title, options, is_playlist) where options is a list of dicts:
      {label, selector, needs_audio}
    built straight from the extractor's format table — WZML-X style. For
    PLAYLISTS, the menu is built from the first entry that actually has
    formats, and is_playlist=True tells the caller to ALWAYS show the menu
    (silently auto-grabbing a whole playlist as "best" without asking was
    the complaint — one tap on BEST costs nothing).

    v17: every format id gets its own button (v15/v16 deduplicated by
    resolution and hid real options), and if the table comes back with
    only low resolutions while a logged-in cookie profile is active
    (cookies commonly pin yt-dlp to a basic client → 360p-only tables),
    it automatically re-probes WITHOUT cookies once."""
    def _extract(use_cookies=True):
        info = probe(url, chat_id, use_cookies=use_cookies)
        if info.get("_type") == "playlist":
            # first entry that actually HAS formats (entries[0] can be a
            # deleted/private video with none — that used to trip the
            # "one quality → auto-grab" path and skip asking entirely)
            for e in (info.get("entries") or []):
                if e and e.get("formats"):
                    e["_playlist_title"] = info.get("title") or ""
                    return e, True
        return info, False

    used_cookies = bool(state.resolve_cookie_path(chat_id, url=url))
    try:
        info, is_playlist = _extract(use_cookies=True)
    except Exception:
        # A cookie profile can pin yt-dlp to a client whose extraction
        # fails outright (no usable formats). One cookie-less retry
        # before giving up — the same rescue the thin-table path below
        # applies, just earlier.
        if not (allow_retry_without_cookies
                and state.has_cookies(chat_id)):
            raise
        logger.info("probe failed with active cookie — re-probing without cookies")
        info, is_playlist = _extract(use_cookies=False)
        used_cookies = False

    def build(info):
        formats = [f for f in (info.get("formats") or [])
                   if f.get("format_id")
                   and f.get("vcodec") != "mhtml"          # storyboards
                   and not (f.get("vcodec") == "none" and f.get("acodec") == "none")]
        duration = info.get("duration") or 0

        # ── video formats: one BUTTON PER REAL FORMAT ID (exact size,
        #    container, codec, fps) sorted high→low bitrate — what WZML-X
        #    shows. v15/16 merged everything into one button per height.
        vids, auds = [], []
        for f in formats:
            if f.get("vcodec", "none") != "none" and f.get("height"):
                vids.append(f)
            elif f.get("acodec", "none") != "none":
                auds.append(f)

        options = [{"label": "⚡ BEST (V+A)", "selector": "bv*+ba/b",
                    "needs_audio": False}]

        def codec_tag(c):
            c = (c or "").split(".")[0]
            return {"av01": "av1", "vp9": "vp9", "vp09": "vp9",
                    "h264": "h264", "mp4a": "aac"}.get(c, c[:4])

        for f in sorted(vids,
                        key=lambda x: (_est_bytes(x, duration) or 0), reverse=True):
            fps = f.get("fps")
            fps_s = f"{fps}@ " if fps and fps not in (25, 30) else ""
            sz = _est_bytes(f, duration)
            tag = codec_tag(f.get("vcodec"))
            note = "" if f.get("acodec") != "none" else " 🔇"
            label = (f"{f['height']}p{fps_s} {f.get('ext', '?')} "
                     f"{_fmt_size(sz)} {tag}{note}").strip()
            options.append({
                "label": label[:60],
                "selector": f["format_id"],
                "needs_audio": f.get("acodec") == "none",
                "vid_id": f["format_id"],
            })

        for f in sorted(auds, key=lambda x: x.get("abr") or 0, reverse=True)[:6]:
            abr = int(f.get("abr") or 0)
            sz = _est_bytes(f, duration)
            lang = f.get("language") or ""
            lang_tag = f" [{lang}]" if lang else ""
            options.append({
                "label": f"🎵 {abr}K {f.get('ext', '?')}{lang_tag} {_fmt_size(sz)}".strip(),
                "selector": f["format_id"],
                "needs_audio": False,
            })
        return options

    options = build(info)

    # Thin/empty-table retry: only-low-res (or no video formats at all) +
    # an active cookie profile → try once more without it before showing
    # a starved menu. This is the classic reason another bot offers 1080p
    # where we offered 360p.
    heights = {int(o["label"].split("p", 1)[0]) for o in options[1:]
               if "p" in o["label"] and "🎵" not in o["label"]
               and o["label"].split("p", 1)[0].isdigit()}
    has_video_fmt = any(f.get("vcodec") not in (None, "none")
                        for f in (info.get("formats") or []))
    if (allow_retry_without_cookies
            and state.has_cookies(chat_id)
            and (not has_video_fmt or (heights and max(heights) <= 480))):
        logger.info(f"thin format table ({sorted(heights)}) with active cookie — re-probing without cookies")
        try:
            info2, _ = _extract(use_cookies=False)
            options2 = build(info2)
            h2 = [int(o["label"].split("p", 1)[0]) for o in options2[1:]
                  if "p" in o["label"] and "🎵" not in o["label"]
                  and o["label"].split("p", 1)[0].isdigit()]
            if h2 and max(h2) > (max(heights) if heights else 0):
                for _o in options2:
                    _o["use_cookies"] = False
                return info2.get("title", info.get("title", "video")), options2, is_playlist
        except Exception as e:
            logger.warning(f"cookie-less re-probe failed: {e}")

    for _o in options:
        _o["use_cookies"] = used_cookies
    return info.get("title", "video"), options, is_playlist


def download(url, chat_id, msg_id, task_id, client, dest_dir, format_selector=None,
             on_entry_done=None, progress_prefix_fn=None, impersonate=None,
             use_cookies=True):
    """Downloads url via yt-dlp into dest_dir, editing the status message
    with progress. format_selector overrides the default "best" pick —
    used by the /yt-family quality picker. Pass "audio" for an
    audio-only extraction (converted to mp3).

    PLAYLISTS: on_entry_done(path) is called the moment each entry is
    fully downloaded — the caller streams it (send immediately, delete
    right after the send) while later entries are still downloading.
    Returns a LIST of paths when on_entry_done is None (paths collected
    for a post-download batch), else None. Deduplicates entries by video
    id (yt-dlp can yield the same video twice, which used to double-send
    an item) and resolves each entry's REAL file (prepare_filename lies
    about extensions post-merge)."""
    os.makedirs(dest_dir, exist_ok=True)
    # ONE template handles both cases: %(playlist_index|)s is empty for
    # single videos (bare "Title.ext" — the clean source name, no
    # " [id]" suffix to strip downstream) and "NN - " for playlist
    # entries — so a playlist never collides names and never produces the
    # ".NA" placeholder prepare_filename used to return.
    outtmpl = os.path.join(
        dest_dir,
        "%(playlist_index|)s%(playlist_index& - |)s%(title).150B.%(ext)s")
    # ONE per-job temp cookie file for BOTH the flat pre-check and the main
    # extraction (both re-read it from byte 0 — a real file, never a
    # StringIO that yt-dlp's write-back would mangle for the second run).
    _ck_stack = contextlib.ExitStack()
    _ck = _ck_stack.enter_context(state.temp_cookie_file(chat_id, use_cookies=use_cookies, url=url))
    opts = _ydl_base_opts(chat_id, outtmpl, impersonate=impersonate, cookie_path=_ck, url=url)

    if format_selector == "audio":
        opts["format"] = "ba/b"
        opts["postprocessors"] = opts.get("postprocessors", []) + [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}
        ]
    elif format_selector:
        opts["format"] = format_selector

    samples = []
    last_edit = [0.0]

    def hook(d):
        if state.is_cancelled(task_id):
            raise CancelledError("cancelled by user")
        if d["status"] == "downloading":
            now = time.time()
            if now - last_edit[0] < 1.5:
                return
            last_edit[0] = now
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes") or 0
            samples.append((done, now))
            if len(samples) > 6:
                samples.pop(0)
            speed = smooth_speed(samples)
            eta = d.get("eta")
            fname = os.path.basename(d.get("filename") or "")
            # progress_prefix_fn lets batch jobs inject their own header
            # ('📂 Batch — 2/5 • …') so every bar carries batch context —
            # the same look as Drive-folder streaming
            prefix = progress_prefix_fn() if progress_prefix_fn else ""
            if prefix:
                prefix += "\n"
            info_d = d.get("info_dict") or {}
            pl_idx = info_d.get("playlist_index")
            n = info_d.get("n_entries")
            pos_line = f"Playlist item <code>#{pl_idx}</code> / <code>{n if n else '?'}</code>" if pl_idx else None
            text = ui.transfer_card(
                "⬇️", "Downloading", fname, done, total,
                speed=speed,
                eta=fmt_time(eta) if eta else None,
                extra_line=pos_line,
                prefix=prefix.rstrip("\n") if prefix else None,
            )
            throttled_edit(client, chat_id, msg_id, text, markup=cancel_kb(task_id))
        elif d["status"] == "finished":
            throttled_edit(client, chat_id, msg_id, "⚙️ Processing…", force=True)

    def _resolve(fpath):
        """prepare_filename often disagrees with post-processed reality
        (merge ext change, mp3 extraction, playlist '.NA' quirk) — find
        the actual file for the same stem."""
        if fpath and os.path.exists(fpath):
            return fpath
        if not fpath:
            return None
        base, _ = os.path.splitext(fpath)
        for ext in (".mp4", ".mkv", ".webm", ".mp3", ".m4a", ".opus"):
            if os.path.exists(base + ext):
                return base + ext
        return None

    def _on_entry(e, p):
        if on_entry_done and p:
            try:
                on_entry_done(p)
            except Exception as ex:
                logger.warning(f"[{task_id}] on_entry_done callback failed: {ex}")

    def _on_pp(d):
        """after_move = the final post-processed file for ONE entry is in
        place (fires once per entry after merge/move — the download
        'finished' event fires once per FORMAT and double-fired merged
        videos). Fires the per-entry callback immediately so the caller
        sends while the rest of the playlist is still downloading.
        Deduped by video id: yt-dlp can yield the same video twice."""
        if d.get("status") != "finished" or d.get("postprocessor") != "MoveFiles":
            return
        info_d = d.get("info_dict") or {}
        eid = str(info_d.get("id") or "")
        if eid and eid in _streamed_ids:
            return
        if eid:
            _streamed_ids.add(eid)
        p = _resolve(info_d.get("filepath") or info_d.get("filename"))
        if p:
            _on_entry(info_d, p)

    _streamed_ids = set()

    logger.info(f"[{task_id}] yt-dlp download starting — {url}")
    try:
        if on_entry_done:
            # CHEAP playlist pre-check (flat extraction — no per-video
            # metadata requests). CRITICAL: postprocessor_hooks must be in
            # opts BEFORE YoutubeDL() is constructed — the constructor
            # consumes them (add_postprocessor_hook runs in __init__ and
            # wires each PP's progress reporting); setting the key after
            # construction is a silent no-op, the hook never fires, and no
            # entry ever streams (the 'NoneType.finalize' crash).
            try:
                with YoutubeDL(opts) as _flat_ydl:
                    flat = _flat_ydl.extract_info(url, download=False, process=False)
                is_playlist = bool(flat) and flat.get("_type") in ("playlist", "multi_video")
            except Exception as e:
                logger.debug(f"[{task_id}] flat pre-check skipped: {e}")
                is_playlist = False
            if is_playlist:
                opts["postprocessor_hooks"] = [_on_pp]
                logger.info(f"[{task_id}] playlist detected — streaming entries as they finish")
        # (No stream rewind needed: cookiefile is a real per-job temp
        # file; the main extraction re-reads it from byte 0.)
        opts["progress_hooks"] = [hook]
        try:
            with YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
        except CancelledError:
            raise
        except Exception as e:
            from . import net_helpers as _nh
            low = str(e).lower()
            recovered = False

            # 1. YouTube anti-bot / rotated-cookie / format-unavailable cascade
            if _is_youtube_url(url) and any(k in low for k in (
                "sign in to confirm", "not a bot", "cookies are no longer valid",
                "format is not available", "po token", "403", "429",
            )):
                attempts = []
                if opts.get("cookiefile"):
                    attempts.append(("tv/mweb with cookies", True, ["tv", "web_creator", "mweb"]))
                    attempts.append(("android_vr/ios without cookies", False, ["android_vr", "tv_embedded", "ios", "mweb"]))
                else:
                    attempts.append(("android_vr/ios clients", False, ["android_vr", "tv_embedded", "ios", "mweb"]))
                for desc, keep_ck, clients in attempts:
                    try:
                        logger.warning(f"[{task_id}] YouTube retry ({desc})")
                        retry_opts = dict(opts)
                        if not keep_ck:
                            retry_opts.pop("cookiefile", None)
                        ea = dict(retry_opts.get("extractor_args") or {})
                        yt_ea = dict(ea.get("youtube") or {})
                        yt_ea["player_client"] = clients
                        ea["youtube"] = yt_ea
                        retry_opts["extractor_args"] = ea
                        if not format_selector:
                            retry_opts["format"] = "bv*+ba/b"
                        with YoutubeDL(retry_opts) as ydl:
                            info = ydl.extract_info(url, download=True)
                        recovered = True
                        break
                    except CancelledError:
                        raise
                    except Exception as re_e:
                        e = re_e
                        low = str(re_e).lower()

            # 2. Cloudflare / 403 TLS impersonation (curl-cffi)
            if not recovered and not opts.get("impersonate") and _curl_cffi_available() and (
                "403" in low or "cloudflare" in low or "challenge" in low or "impersonat" in low
            ):
                logger.warning(f"[{task_id}] yt-dlp 403/CF — retrying with chrome TLS impersonation")
                try:
                    from yt_dlp.networking.impersonate import ImpersonateTarget
                    opts["impersonate"] = ImpersonateTarget.from_str("chrome")
                except Exception:
                    opts["impersonate"] = "chrome"
                try:
                    with YoutubeDL(opts) as ydl:
                        info = ydl.extract_info(url, download=True)
                    recovered = True
                except CancelledError:
                    raise
                except Exception as e2:
                    e = e2
                    low = str(e2).lower()

            # 3. FlareSolverr CAPTCHA/Cloudflare solver retry
            if not recovered and _nh.flaresolverr_enabled() and any(
                k in low for k in ("403", "cloudflare", "challenge", "turnstile", "captcha", "ddos")
            ):
                cf_ck, cf_ua = _nh.solve_challenge(url, existing_cookie_file=opts.get("cookiefile"))
                if cf_ck:
                    try:
                        logger.warning(f"[{task_id}] yt-dlp retrying with FlareSolverr cookies")
                        cf_opts = dict(opts)
                        cf_opts["cookiefile"] = cf_ck
                        if cf_ua:
                            hdrs = dict(cf_opts.get("http_headers") or {})
                            hdrs["User-Agent"] = cf_ua
                            cf_opts["http_headers"] = hdrs
                        with YoutubeDL(cf_opts) as ydl:
                            info = ydl.extract_info(url, download=True)
                        recovered = True
                    except CancelledError:
                        raise
                    except Exception as e3:
                        e = e3
                    finally:
                        try:
                            os.remove(cf_ck)
                        except OSError:
                            pass

            # 4. Generic cookie-less retry on format unavailable
            if not recovered and opts.get("cookiefile") and "format is not available" in str(e).lower():
                logger.warning(f"[{task_id}] format unavailable with cookie — retrying without cookies")
                opts.pop("cookiefile", None)
                if not format_selector:
                    opts["format"] = "bv*+ba/best"
                with YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                recovered = True

            if not recovered:
                raise e
    except CancelledError:
        logger.info(f"[{task_id}] yt-dlp download cancelled")
        raise
    except Exception as e:
        logger.warning(f"[{task_id}] yt-dlp download failed — {e}")
        err_s = str(e)
        low = err_s.lower()
        if "sign in to confirm" in low or "cookies are no longer valid" in low or "not a bot" in low:
            _rts = list(_detect_js_runtimes().keys())
            rt_note = "" if _rts else " Also: no JS runtime (deno/node) detected on server — restart or install deno."
            err_s = (
                "YouTube rejected the session (bot check / expired or rotated cookies). "
                "Export fresh cookies from an Incognito window, close that window immediately, "
                "and upload with /cookie — or configure YT_PROXY / YT_POT_SERVER in .env." + rt_note
            )
        raise DownloadError(err_s)
    finally:
        _ck_stack.close()

    # PLAYLIST result handling — TWO modes:
    #   streaming (on_entry_done set): entries were already handed off by
    #     the _on_pp hook during extraction; return None (caller has them).
    #   batch (on_entry_done None — e.g. /zl zip jobs): resolve every
    #     entry's real file and return the list. prepare_filename on the
    #     playlist DICT is the ".NA" garbage — never return it.
    if info.get("_type") == "playlist" or info.get("entries"):
        if on_entry_done:
            logger.info(f"[{task_id}] playlist streamed — {len(_streamed_ids)} file(s)")
            return None
        out, seen_ids = [], set()
        for e in (info.get("entries") or []):
            if not e:
                continue
            eid = str(e.get("id") or "")
            if eid and eid in seen_ids:
                continue
            if eid:
                seen_ids.add(eid)
            p = _resolve(ydl.prepare_filename(e)) or _resolve(
                os.path.join(dest_dir, f"{e.get('id')}."))
            if p:
                out.append(p)
        if not out:
            raise DownloadError("playlist had no downloadable entries")
        logger.info(f"[{task_id}] playlist batch done — {len(out)} file(s)")
        return out

    fpath = _resolve(ydl.prepare_filename(info))
    if not fpath:
        raise DownloadError("download reported success but no file was found")
    logger.info(f"[{task_id}] yt-dlp download done — {fpath} ({fmtsz(os.path.getsize(fpath))})")

    # yt-dlp's generic extractor saves direct media links as
    # "generic video #<content-type-junk> [<id>]" — recover the
    # server's real name (Content-Disposition on a tiny ranged GET)
    # and rename. No-op for real sites with real titles.
    try:
        if (str(info.get("extractor_key", "")).lower() == "generic"
                and str(info.get("title", "")).lower().startswith("generic")):
            real = _server_name_via_get(url)
            if real:
                # Hostile servers send '../', slashes or absolute paths
                # here — confine to a bare basename or skip the rename.
                real = os.path.basename(real.replace("\\", "/")).strip()
                if not real or real in (".", ".."):
                    real = None
            if real:
                if not os.path.splitext(real)[1]:
                    real += os.path.splitext(fpath)[1]
                newp = os.path.join(os.path.dirname(fpath), real)
                os.replace(fpath, newp)
                fpath = newp
                info["title"] = os.path.splitext(real)[0]
                logger.info(f"[{task_id}] generic name recovered → {real!r}")
    except Exception as e:
        logger.debug(f"generic rename skipped: {e}")
    return fpath, info

def is_direct_file_link(url):
    lower = url.split("?")[0].lower()
    return lower.endswith(config.DIRECT_FILE_EXT)

# URL path extensions that mean "this is a webpage, not a file" — used ONLY
# when the network probe is inconclusive (slow/dead HEAD+GET) to decide the
# fallback route. Anything else with a trailing extension is treated as a
# file (e.g. fsn1-speed.hetzner.com/10GB.bin: its server never answers the
# probe, which used to misroute it into yt-dlp's generic extractor — whose
# ffmpeg postprocessor then died on the .bin with "Invalid data found").
_PAGE_URL_EXTS = (".html", ".htm", ".xhtml", ".php", ".asp", ".aspx", ".jsp",
                  ".cgi", ".cfm", ".py", ".shtml", ".rhtml")

def looks_like_file_url(url):
    """Extension heuristic for inconclusive probes: the URL PATH ends with
    an extension that isn't a webpage type → treat as a direct file."""
    path = url.split("?")[0].split("#")[0]
    m = re.search(r"\.([A-Za-z0-9]{1,6})$", path)
    if not m:
        return False
    return f".{m.group(1).lower()}" not in _PAGE_URL_EXTS

def probe_direct(url, timeout=15):
    """(filename, is_direct) probe for links with no usable extension.
    Returns (server_filename, True/False) or (None, None) when
    inconclusive. The filename comes from Content-Disposition or, as a
    fallback, the real query-string name many file hosts embed (the
    ?n=name.mp4 pattern — smhdl/telegram-CDN style redirects). The old
    8s HEAD-only probe timed out on slow redirect hops and misrouted
    real files into yt-dlp's generic extractor, which saved them as
    "generic video #mp4&cs=2 [mp4&cs=2]" garbage."""
    fname = None
    final_url = url
    try:
        r = None
        try:
            r = requests.head(url, allow_redirects=True, timeout=timeout)
            if r.status_code >= 400:
                r = None
        except requests.RequestException:
            # Many file/CDN servers (speed-test endpoints included) just
            # never answer HEAD — the ranged GET below is the real probe.
            r = None
        if r is None:
            # Some servers don't answer HEAD properly — try a tiny ranged GET.
            r = requests.get(url, headers={"Range": "bytes=0-0"},
                             stream=True, timeout=timeout, allow_redirects=True)
            # close the 1-byte body immediately — stream=True keeps the
            # socket open otherwise
            r.close()
        ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
        final_url = r.url or url
        cd = r.headers.get("content-disposition", "")
        m = re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)", cd)
        if m:
            fname = m.group(1).strip()
        if not fname:
            # last resort: a real name embedded in the FINAL url's query
            # (?n=name.mp4), which survives the redirect chain
            qm = re.search(r"[?&](?:n|filename|name)=([\w.\-]+\.[A-Za-z0-9]{2,5})(?:&|$)",
                           final_url)
            if qm:
                fname = qm.group(1)
        if not ctype:
            return (fname, None)
        if ctype not in _PAGE_CONTENT_TYPES:
            # derive name from the content-type if still unknown
            if not fname:
                ext = mimetypes.guess_extension(ctype) or ""
                if ext:
                    fname = f"file{ext}"
            return (fname, True)
        return (fname, False)
    except requests.RequestException:
        return (None, None)


def _server_name_via_get(url):
    """Content-Disposition filename via a tiny ranged GET (the HEAD probe
    times out on slow redirect hops; the ranged GET answers)."""
    try:
        with requests.get(url, headers={"Range": "bytes=0-0"},
                           stream=True, timeout=15, allow_redirects=True) as r:
            m = re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)",
                          r.headers.get("content-disposition", ""))
            if m:
                return m.group(1).strip()
    except Exception:
        pass
    return None


def download_direct(url, chat_id, msg_id, task_id, client, dest_dir, label=None,
                    progress_prefix_fn=None, probed_name=None, user_agent=None):
    """Direct file link — downloaded via aria2c (16 connections) when available,
    with automatic requests fallback and FlareSolverr retry on 403/Cloudflare."""
    from . import net_helpers as _nh
    cookie_path = state.resolve_cookie_path(chat_id, url=url)
    try:
        return _download_direct_inner(
            url, chat_id, msg_id, task_id, client,
            dest_dir, label, progress_prefix_fn,
            cookie_path, probed_name=probed_name, user_agent=user_agent,
        )
    except CancelledError:
        raise
    except Exception as e:
        low = str(e).lower()
        if _nh.flaresolverr_enabled() and any(k in low for k in ("403", "code 22", "blocked", "cloudflare", "challenge")):
            cf_ck, cf_ua = _nh.solve_challenge(url, existing_cookie_file=cookie_path)
            if cf_ck:
                try:
                    logger.info(f"[{task_id}] direct download retrying with FlareSolverr cookies")
                    return _download_direct_inner(
                        url, chat_id, msg_id, task_id, client,
                        dest_dir, label, progress_prefix_fn,
                        cf_ck, probed_name=probed_name, user_agent=cf_ua or user_agent,
                    )
                finally:
                    try:
                        os.remove(cf_ck)
                    except OSError:
                        pass
        raise


def _download_direct_inner(url, chat_id, msg_id, task_id, client, dest_dir, label=None,
                           progress_prefix_fn=None, cookie_path=None, probed_name=None, user_agent=None):
    os.makedirs(dest_dir, exist_ok=True)
    if probed_name is not None:
        fname, _is_direct = probed_name, True
    else:
        fname, _is_direct = probe_direct(url)
    if fname:
        # Confine to bare basename so hostile Content-Disposition headers can't escape dest_dir
        fname = os.path.basename(fname.replace("\\", "/")).strip() or None

    # ── Path A: Pure-Python streaming fallback when aria2c is missing ────────
    if not shutil.which("aria2c"):
        logger.info(f"[{task_id}] aria2c not found — using Python requests stream for {url}")
        # Merged cookie jar for login-walled direct links. No hardcoded
        # User-Agent (stale Chrome/125 over Python TLS is a fingerprint
        # mismatch against modern browser cookies — requests' own is used).
        _jar = None
        if cookie_path:
            try:
                import http.cookiejar as _cj
                _jar = _cj.MozillaCookieJar(cookie_path)
                _jar.load(ignore_discard=True, ignore_expires=True)
            except Exception as e:
                logger.warning(f"[{task_id}] direct-download cookie load failed: {e}")
                _jar = None
        from . import net_helpers as _nh
        _req_hdrs = {"User-Agent": user_agent} if user_agent else None
        _px = _nh.proxy_for(url)
        _proxies = {"http": _px, "https": _px} if _px else None
        with requests.get(url, stream=True, timeout=60, allow_redirects=True,
                          cookies=_jar, headers=_req_hdrs, proxies=_proxies) as r:
            r.raise_for_status()
            if not fname:
                cd = r.headers.get("content-disposition", "")
                m = re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)", cd)
                if m:
                    fname = os.path.basename(m.group(1).strip().replace("\\", "/"))
            if not fname:
                path_part = (r.url or url).split("?")[0].rstrip("/").rsplit("/", 1)[-1]
                fname = path_part if "." in path_part else f"{task_id}.bin"

            fpath = os.path.join(dest_dir, fname)
            total_b = int(r.headers.get("content-length") or 0)
            done_b = 0
            last_edit = 0.0
            samples = []

            with open(fpath, "wb") as fh:
                for chunk in r.iter_content(chunk_size=1024 * 1024):  # 1MB chunks (low RAM)
                    if state.is_cancelled(task_id):
                        raise CancelledError("cancelled by user")
                    if not chunk:
                        continue
                    fh.write(chunk)
                    done_b += len(chunk)
                    now = time.time()
                    if now - last_edit < 1.5 and (not total_b or done_b < total_b):
                        continue
                    last_edit = now
                    samples.append((done_b, now))
                    if len(samples) > 6:
                        samples.pop(0)
                    prefix = progress_prefix_fn() if progress_prefix_fn else ""
                    text = ui.transfer_card(
                        "⬇️", "Downloading", fname, done_b, total_b,
                        speed=smooth_speed(samples),
                        extra_line=esc(label) if label else None,
                        prefix=prefix or None,
                    )
                    throttled_edit(client, chat_id, msg_id, text, markup=cancel_kb(task_id))

        if not os.path.exists(fpath) or os.path.getsize(fpath) == 0:
            raise DownloadError("Download reported success but file is empty")
        logger.info(f"[{task_id}] direct download (requests) done — {fpath} ({fmtsz(os.path.getsize(fpath))})")
        return fpath

    # ── Path B: Fast multi-connection aria2c download ────────────────────────
    if fname:
        logger.info(f"[{task_id}] direct download (aria2c) — server name: {fname!r}")
    else:
        logger.info(f"[{task_id}] direct download starting (aria2c) — {url}")
    _before = set(os.listdir(dest_dir))   # to tell THIS download's file from older ones
    args = [
        "aria2c", "-x", "16", "-s", "16", "-k", "1M",
        "--summary-interval=1", "--content-disposition=true",
        "--file-allocation=none", "--auto-file-renaming=false",
        "-d", dest_dir, url,
    ]
    if cookie_path:
        args += ["--load-cookies", cookie_path]
    if user_agent:
        args += ["--user-agent", user_agent]
    if fname:
        args += ["-o", fname]
    from . import net_helpers as _nh
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             universal_newlines=True, bufsize=1, start_new_session=True,
                             env=_nh.subprocess_proxy_env(url))
    state.attach_proc(task_id, proc)

    last_edit = 0.0
    try:
        for line in iter(proc.stdout.readline, ""):
            if state.is_cancelled(task_id):
                break
            now = time.time()
            if now - last_edit < 1.5:
                continue
            m = ARIA2_PROGRESS_RE.search(line)
            if not m:
                continue
            last_edit = now
            done, total, pct, spd = m.groups()
            try:
                done_b, total_b = _parse_aria2_size(done), _parse_aria2_size(total)
            except ValueError:
                continue
            prefix = progress_prefix_fn() if progress_prefix_fn else ""
            text = ui.transfer_card(
                "⬇️", "Downloading", fname, done_b, total_b,
                speed=f"{spd}/s" if spd else None,
                extra_line=esc(label) if label else None,
                prefix=prefix or None,
            )
            throttled_edit(client, chat_id, msg_id, text, markup=cancel_kb(task_id))
    except (AttributeError, ValueError):
        pass

    proc.wait()
    if state.is_cancelled(task_id):
        logger.info(f"[{task_id}] direct download cancelled")
        raise CancelledError("cancelled by user")
    if proc.returncode != 0:
        raise DownloadError(f"aria2c exited with code {proc.returncode} — the link may be dead or blocked")

    # Pick THIS download's file. dest_dir is shared across the links of a
    # batch, and os.listdir() order is arbitrary — `files[0]` could be an
    # earlier link's file (wrong content uploaded for link #2).
    files = [f for f in os.listdir(dest_dir) if not f.endswith(".aria2")]
    if fname and fname in files:
        pick = fname
    else:
        fresh = [f for f in files if f not in _before] or files
        pick = max(fresh, key=lambda f: os.path.getmtime(os.path.join(dest_dir, f)),
                   default=None)
    if not pick:
        raise DownloadError("Download reported success but no file was found")
    fpath = os.path.join(dest_dir, pick)
    logger.info(f"[{task_id}] direct download done — {fpath} ({fmtsz(os.path.getsize(fpath))})")
    return fpath

def _ffprobe_meta(fpath):
    """Returns {duration, width, height} via ffprobe, or {} if unavailable/
    not a media file. Cheap (reads only headers)."""
    import subprocess as sp
    try:
        out = sp.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height,duration:format=duration",
             "-of", "json", fpath],
            capture_output=True, text=True, timeout=20,
        ).stdout
        import json as _j
        d = _j.loads(out or "{}")
        st = ((d.get("streams") or [{}])[0])
        meta = {
            "duration": float(st.get("duration") or d.get("format", {}).get("duration") or 0) or None,
            "width": st.get("width"),
            "height": st.get("height"),
        }
        return {k: v for k, v in meta.items() if v}
    except Exception:
        return {}


def fix_media_metadata(fpath):
    """WZML-X-style metadata pass before upload. yt-dlp's ffmpeg merge can
    produce files whose container-level duration/dimensions are missing or
    wrong (Telegram then displays the video as "0 seconds"). Remuxing with
    `-c copy` rewrites the header from the actual elementary streams without
    recoding — near-instant, lossless, and fixes the tag problem at the
    source. Falls back silently to the original file if ffmpeg is missing
    or the file isn't remuxable."""
    ext = os.path.splitext(fpath)[1].lower().lstrip(".")
    if ext not in ("mp4", "mkv", "webm", "mov", "m4v", "ts", "mpg"):
        return fpath
    if not shutil_which("ffmpeg"):
        return fpath
    # Fast-path: if ffprobe ALREADY sees duration + width + height and it's
    # not a raw .ts stream, skip rewriting gigabytes on disk!
    if ext != "ts":
        meta = _ffprobe_meta(fpath)
        if meta.get("duration") and meta.get("width") and meta.get("height"):
            return fpath
    # Temp output keeps the ORIGINAL extension — ffmpeg picks its muxer from
    # it (mp4/matroska/mpegts…), then we atomically swap the remuxed file in.
    tmp = f"{fpath}.remux.{ext}"
    # Do NOT use +faststart on files >300MB on a 512MB box — shifting the
    # moov atom to the front of a 1.5GB MP4 spikes ffmpeg + page-cache memory.
    fsize = os.path.getsize(fpath) if os.path.exists(fpath) else 0
    faststart = ["-movflags", "+faststart"] if fsize < 300 * 1024 * 1024 else []
    args = (["ffmpeg", "-y", "-loglevel", "error", "-threads", "1", "-i", fpath,
             "-map", "0", "-c", "copy"] + faststart + [tmp])
    try:
        import subprocess as sp
        r = sp.run(args, capture_output=True, text=True, timeout=300)
        if r.returncode != 0 or not os.path.exists(tmp) or os.path.getsize(tmp) == 0:
            _rm(tmp)
            return fpath
        # Keep the ORIGINAL extension (the container type doesn't change in
        # a stream-copy remux; only headers are rewritten).
        os.replace(tmp, fpath)
    except Exception as e:
        logger.warning(f"metadata remux failed for {fpath}: {e}")
        _rm(tmp)
    return fpath


def _rm(p):
    try:
        if p and os.path.exists(p):
            os.remove(p)
    except OSError:
        pass


def probe_video_meta(fpath):
    """Duration/dimensions for Telegram upload attributes — read straight
    off the final file so they're always right, never guessed."""
    m = _ffprobe_meta(fpath)
    return {
        "duration": int(m["duration"]) if m.get("duration") else 0,
        "width": int(m["width"]) if m.get("width") else 0,
        "height": int(m["height"]) if m.get("height") else 0,
    }


def shutil_which(name):
    import shutil
    return shutil.which(name)
