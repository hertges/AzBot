import math, time, threading, os, re, zipfile, uuid, hashlib, html as _html

from pyrogram.errors import FloodWait, MessageNotModified, QueryIdInvalid
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from . import log

logger = log.get(__name__)

def esc(s):
    """HTML-escape dynamic content (& < >) before embedding it in any
    message/caption. The bot runs with parse_mode=HTML globally (the WZML
    approach): unlike markdown, HTML entities have deterministic bounds —
    arbitrary filenames/URLs/log lines can never corrupt the entity table
    (the source of Telegram's ENTITY_BOUNDS_INVALID crashes). Only & <>
    need escaping; markdown metacharacters are literal in HTML mode."""
    return _html.escape(str(s), quote=False)


def safe_filename(name, fallback="file"):
    """Confines an untrusted filename (Drive metadata, Content-Disposition,
    URL segment) to a bare basename so path traversal ('../', '/') cannot
    escape a per-job directory."""
    if not name:
        return fallback
    base = os.path.basename(str(name).replace("\\", "/")).strip()
    return fallback if base in ("", ".", "..") else base


# ── Command payload parsing (WZML-X-style raw/batch support) ────────────
# Supported in every download command (/m /l /yt /torrent /ig …):
#   • multiple links separated by whitespace → one job per link (batch)
#   • "link | newname"  → saved/uploaded as newname (extension untouched)
#   • "#folder" anywhere → Drive uploads go into that folder (created on
#     demand inside the account's root); also names a zip when zipping.
def parse_payload(raw):
    """Returns (links, rename, folder).
    links: list of URLs/magnets in input order. rename/folder may be None."""
    if not raw:
        return [], None, None
    raw = raw.strip()
    folder = None
    # URL #fragments (…/video#t=10s) are client-side junk, not Drive
    # folders: mask URLs first, then accept only a STANDALONE #folder
    # token from the remaining text.
    _masked = re.sub(r"(?:magnet:\?xt=urn:btih:[A-Za-z0-9]\S*|https?://\S+)", " ", raw)
    fm = re.search(r"#([^\s|]+)", _masked)
    if fm:
        folder = fm.group(1).strip()
        raw = raw.replace("#" + fm.group(1), " ", 1)

    rename = None
    parts = [p.strip() for p in raw.split("|", 1)]
    if len(parts) == 2 and parts[1] and not parts[1].startswith("http"):
        raw, rename = parts[0], parts[1]

    links = []
    for u in re.findall(r"(?:magnet:\?xt=urn:btih:[A-Za-z0-9]\S*|https?://\S+)", raw):
        if u.startswith("http"):
            u = u.split("#", 1)[0]  # client-side fragment, not part of the file
        links.append(trim_url_tail(u))
    return links, rename, folder


def trim_url_tail(u):
    """Strips trailing punctuation that belongs to the SENTENCE, not the URL —
    but keeps a closing ')' that balances a '(' inside the URL, so links like
    https://en.wikipedia.org/wiki/Foo_(bar) survive intact."""
    while u and u[-1] in ").,]>\"'":
        if u[-1] == ")" and u.count("(") >= u.count(")"):
            break
        u = u[:-1]
    return u

SPLIT_SIZE_RE = re.compile(r"(?<![\w.\-])-s\s*(\d+(?:\.\d+)?)([mg])?(?![\w])", re.I)

def split_size_arg(text):
    """Extract an inline `-s <size>` flag (500m / 1g / 1900 / -s500m) from
    command text. Returns (clean_text, split_bytes_or_None), clamped to
    10MB–2000MB like the per-chat split-size preference."""
    if not text:
        return text, None
    m = SPLIT_SIZE_RE.search(text)
    if not m:
        return text, None
    try:
        val = float(m.group(1))
    except ValueError:
        return text, None
    unit = (m.group(2) or "m").lower()
    mb = val * 1024 if unit == "g" else val
    mb = max(10, min(2000, int(round(mb))))
    clean = (text[:m.start()] + " " + text[m.end():]).strip()
    return clean, mb * 1024 * 1024


# ── Global Action Flags (supported across ALL commands) ───────────────────
#   -z / --zip                pack downloaded output into one .zip archive
#   -e / --unzip / --extract  extract downloaded archive(s) before delivery
#   -p <pass> / --password    archive password (supports quotes: -p "my pass")
#   -s <size>                 per-job Telegram split size (e.g. -s 500m, -s 1.5g)
#   -f <sel> / --format <sel> raw yt-dlp format selector
_PASS_ARG_RE = re.compile(r"(?:^|\s)(?:-p|--password)(?:\s+|=)(\"[^\"]+\"|'[^']+'|\S+)", re.I)
_ZIP_FLAG_RE = re.compile(r"(?:^|\s)(?:-z|--zip)(?=\s|$)", re.I)
_UNZIP_FLAG_RE = re.compile(r"(?:^|\s)(?:-e|--unzip|--extract)(?=\s|$)", re.I)
_YTDLP_FMT_ANY_RE = re.compile(r"(?:^|\s)(?:-f|--format)(?:\s+|=)(\"[^\"]+\"|'[^']+'|\S+)", re.I)


def extract_global_flags(raw):
    """Parse global action flags from any command payload BEFORE parse_payload().
    Masks URLs first so query params or fragments inside links are never touched.
    Returns (clean_text, flags_dict) where flags_dict has:
      zip: bool, unzip: bool, password: str|None, split_bytes: int|None,
      format_selector: str|None, extra_args: list[str]
    """
    text, extra_args = split_dash_args(raw or "")
    flags = {
        "zip": False,
        "unzip": False,
        "password": None,
        "split_bytes": None,
        "format_selector": None,
        "extra_args": extra_args,
    }
    if not text:
        return "", flags

    # Mask URLs/magnets with same-length placeholders so regexes only touch CLI flags
    url_spans = []
    def _mask(m):
        idx = len(url_spans)
        url_spans.append(m.group(0))
        return f"__AZURL_{idx}__"

    masked = re.sub(r"(?:magnet:\?xt=urn:btih:[A-Za-z0-9]\S*|https?://\S+)", _mask, text)

    # 1. -f / --format
    fm = _YTDLP_FMT_ANY_RE.search(masked)
    if fm:
        sel = fm.group(1).strip('"').strip("'").strip()
        if sel and len(sel) <= 256:
            flags["format_selector"] = sel
            masked = (masked[:fm.start()] + " " + masked[fm.end():]).strip()

    # 2. -p / --password
    pm = _PASS_ARG_RE.search(masked)
    if pm:
        pw = pm.group(1).strip('"').strip("'")
        flags["password"] = pw
        masked = (masked[:pm.start()] + " " + masked[pm.end():]).strip()

    # 3. -s <size>
    masked, sb = split_size_arg(masked)
    flags["split_bytes"] = sb

    # 4. -z / --zip
    if _ZIP_FLAG_RE.search(masked):
        flags["zip"] = True
        masked = _ZIP_FLAG_RE.sub(" ", masked).strip()

    # 5. -e / --unzip / --extract
    if _UNZIP_FLAG_RE.search(masked):
        flags["unzip"] = True
        masked = _UNZIP_FLAG_RE.sub(" ", masked).strip()

    # Restore URLs
    def _unmask(m):
        return url_spans[int(m.group(1))]
    clean = re.sub(r"__AZURL_(\d+)__", _unmask, masked)
    clean = re.sub(r"\s{2,}", " ", clean).strip()
    return clean, flags


def cancel_kb(task_id):
    return InlineKeyboardMarkup([[InlineKeyboardButton("🛑 Stop", callback_data=f"cancel:{task_id}")]])


def share_btn(info, public=False):
    """🌐/🔒 toggle button for a finished Drive upload. Label carries the
    CURRENT state and the tap switches to the other one, so no API call is
    needed at render time. Rclone remotes have no Drive permissions API →
    no button. Kept as a flat helper because pyrogram 2.0.106 exposes no
    public reply_markup setter (App.edit_message_reply_markup does not
    exist), so every completion card assembles its markup when it renders.
    """
    if not info or info.get("api") == "rclone":
        return []
    icon, action = ("🔒 Make private", "off") if public else ("🌐 Make public", "on")
    return [InlineKeyboardButton(icon, callback_data=f"qpub:{action}:{info['id']}")]


def done_kb(info, rows=(), public=False):
    """Completion-card markup: the caller's action rows + the 🌐/🔒 toggle.
    When the caller doesn't pass public explicitly, an upload result's own
    "public" flag (drive.upload_file_full) drives the toggle label — so
    every completion card shows the correct state without per-site wiring."""
    if not public and isinstance(info, dict):
        public = bool(info.get("public", False))
    btn = share_btn(info, public)
    return InlineKeyboardMarkup([list(r) for r in rows] + ([btn] if btn else []))


def _invalidate_pending_edit(chat_id, msg_id):
    if not msg_id:
        return
    key = (chat_id, msg_id)
    with _lock:
        _gen[key] = _gen.get(key, 0) + 1
        _pending.pop(key, None)
        t = _timers.pop(key, None)
        if t:
            t.cancel()


def safe_edit(client_or_query, *args, **kwargs):
    """Like edit_message_text, but treats MESSAGE_NOT_MODIFIED as success,
    accepts (and drops) throttled_edit's `force=` kwarg, and cancels any
    queued throttled_edit timer for the same message so a stale progress
    frame can never overwrite a terminal card."""
    kwargs.pop("force", None)
    try:
        if len(args) >= 2 and isinstance(args[0], int) and isinstance(args[1], int):
            _invalidate_pending_edit(args[0], args[1])
        elif hasattr(client_or_query, "message") and client_or_query.message:
            _invalidate_pending_edit(client_or_query.message.chat.id, client_or_query.message.id)
        elif hasattr(client_or_query, "chat") and hasattr(client_or_query, "id"):
            _invalidate_pending_edit(client_or_query.chat.id, client_or_query.id)
    except Exception:
        pass
    try:
        if hasattr(client_or_query, "edit_message_text"):
            return client_or_query.edit_message_text(*args, **kwargs)
        return client_or_query.edit_text(*args, **kwargs)
    except MessageNotModified:
        return None

def safe_delete(client, chat_id, *msg_ids):
    """Best-effort message deletion for the auto-clean setting — missing
    permissions, already-deleted messages, etc. should never break a job."""
    ids = [m for m in dict.fromkeys(msg_ids) if m]  # dedupe, drop None/0
    if not ids:
        return
    try:
        client.delete_messages(chat_id, ids)
    except Exception as e:
        logger.debug(f"auto-clean delete failed for {ids} in {chat_id}: {e}")

def autoclean_if_enabled(client, chat_id, msg_id, reply_to, dest):
    """Called only from a job's success path. Deletes the user's triggering
    message, and the bot's own status message too — unless dest is
    drive-only, in which case that status message is the only visible
    record of the result (it holds the Drive link) and is kept."""
    from . import state
    if not state.get_autoclean(chat_id):
        return
    if dest == "drive":
        safe_delete(client, chat_id, reply_to)
    else:
        safe_delete(client, chat_id, msg_id, reply_to)

_seen_updates = {}
_seen_lock = threading.Lock()
_DEDUP_TTL = 8  # seconds

# Dedicated pool for handler bodies (see guarded). Explicit pool instead of
# asyncio.to_thread's default: capacity must not depend on CPU count, and
# run_in_executor(pool, ...) works on whichever loop pyrogram actually runs.
# Reuse config.HANDLER_WORKERS rather than re-reading the env var here too —
# this used to read os.environ.get("HANDLER_WORKERS", "16") independently,
# which (a) duplicated config.py's own copy of the same setting and could
# drift out of sync with it, and (b) had the same blank-env-var crash bug
# fixed in config.py (int("") raises when the var is set but empty).
from concurrent.futures import ThreadPoolExecutor as _TPE
from . import config as _config
AZ_HANDLER_POOL = _TPE(max_workers=_config.HANDLER_WORKERS,
                       thread_name_prefix="azhandler")

def _dedup_key(update):
    """Unique-enough key for an incoming Message or CallbackQuery, used to
    detect the same update being handed to us twice."""
    try:
        if hasattr(update, "data"):  # CallbackQuery
            return ("cb", update.id)
        return ("msg", update.chat.id, update.id)  # Message
    except Exception:
        return None

def _mark_if_new(key):
    """Returns True the first time `key` is seen within the TTL window,
    False on a repeat. Also does a cheap opportunistic cleanup so this
    dict doesn't grow forever."""
    now = time.time()
    with _seen_lock:
        if len(_seen_updates) > 2000:
            for k, t in list(_seen_updates.items()):
                if now - t > _DEDUP_TTL:
                    del _seen_updates[k]
        last = _seen_updates.get(key)
        if last is not None and now - last < _DEDUP_TTL:
            return False
        _seen_updates[key] = now
        return True

def guarded(fn):
    """Wraps a Pyrogram message/callback handler three ways:

    1. OFF-LOOP EXECUTION (v17): Pyrogram runs handlers on the network
       asyncio loop. A sync handler that blocks there — Drive API calls
       waiting on the global API lock during a big upload, ffprobe,
       cookie-file IO — freezes the ENTIRE bot: commands stop answering,
       the 🛑 Stop button goes dead, and pending EditMessages pile up into
       "Request timed out" retry storms. The handler body now runs in a
       thread-pool worker via asyncio.to_thread, so the loop stays free
       no matter what a handler is waiting on. (Pyrogram client calls
       made from those worker threads are marshalled back onto the loop
       by pyrogram's own sync bridge — same as our job worker threads.)
    2. Any exception the handler doesn't catch itself gets reported into
       the chat instead of silently vanishing into the logs.
    3. Defends against the same update being processed twice — e.g. two
       bot instances polling the same token after a redeploy that didn't
       cleanly stop the old process."""
    import functools, asyncio

    @functools.wraps(fn)
    async def wrapper(client, update, *a, **kw):
        key = _dedup_key(update)
        if key and not _mark_if_new(key):
            logger.warning(f"duplicate update suppressed in {fn.__name__}: {key}")
            return
        loop = asyncio.get_running_loop()
        try:
            # run_in_executor() takes positional args only — functools.partial
            # keeps any keyword args a handler is ever invoked with from
            # raising TypeError before the handler even starts.
            await loop.run_in_executor(
                AZ_HANDLER_POOL, functools.partial(fn, client, update, *a, **kw))
        except Exception as e:
            logger.exception(f"handler {fn.__name__} raised")
            try:
                chat_id = update.message.chat.id if hasattr(update, "message") and update.message else update.chat.id
            except Exception:
                chat_id = None
            try:
                # Anchor the error report to whatever triggered this handler
                # (the command message, or the message a callback button is
                # attached to) — WZML-X-style: this Pyrogram fork has no
                # message_thread_id param, so a plain send_message with no
                # reply anchor lands in the group's General topic instead of
                # the topic the error actually happened in.
                anchor_msg_id = update.message.id if hasattr(update, "message") and update.message else update.id
            except Exception:
                anchor_msg_id = None
            if chat_id is not None:
                err_html = (f"❌ <b>Something went wrong</b> (<code>{esc(fn.__name__)}</code>):\n"
                            f"<code>{esc(str(e)[:300])}</code>")
                try:
                    await client.send_message(chat_id, err_html, reply_to_message_id=anchor_msg_id)
                except Exception:
                    try:
                        await client.send_message(chat_id, err_html)
                    except Exception:
                        logger.warning(f"couldn't even report error for {fn.__name__} to chat {chat_id}")
            if hasattr(update, "answer"):  # CallbackQuery — clear the loading spinner
                try:
                    await update.answer("❌ Error — see chat for details", show_alert=True)
                except Exception:
                    pass
    return wrapper

def fmtsz(b):
    if not b or b <= 0:
        return "0 B"
    n = ("B", "KB", "MB", "GB", "TB")
    i = 0
    val = float(b)
    # Integer-safe unit walk (math.log() drifts: log(1024**2, 1024) can be
    # 1.9999… and 1048575 B rounded up to the nonsense "1024.0 KB").
    while i < 4 and round(val, 2) >= 1024:
        val /= 1024
        i += 1
    return f"{round(val, 2)} {n[i]}"

def fmt_time(s):
    s = int(max(0, s)); m, s = divmod(s, 60); h, m = divmod(m, 60)
    if h: return f"{h}h {m}m {s}s"
    if m: return f"{m}m {s}s"
    return f"{s}s"


# ── Progress bar renderer (used by every download/upload step) ──────────
def pbar(pct, width=12):
    """▓▓▓░░░ style bar. Concise but readable at a glance."""
    pct = max(0, min(100, pct))
    filled = int(width * pct / 100)
    return "▓" * filled + "░" * (width - filled)


def stage_banner(active_stage="dl"):
    """Renders a visual 3-step pipeline header:
    active_stage: 'dl' | 'proc' | 'up'"""
    steps = [
        ("dl", "⬇️ Download"),
        ("proc", "⚙️ Process"),
        ("up", "☁️ Upload"),
    ]
    out = []
    for key, label in steps:
        if key == active_stage:
            out.append(f"<b>[{label}]</b>")
        else:
            out.append(f"<i>{label}</i>")
    return " ➔ ".join(out)


def progress_line(label, done, total, elapsed=None):
    """One-line HTML status:
    ⬇️ Downloading ▓▓▓░░░ 42% • 210 MB / 500 MB • 00:12 left
    """
    pct = (done / total * 100) if total else 0
    parts = [f"{esc(label)} {pbar(pct)} <b>{pct:.0f}%</b>"]
    if total:
        parts.append(f"{fmtsz(done)} / {fmtsz(total)}")
    else:
        parts.append(fmtsz(done))
    if elapsed is not None and done > 0 and total > done:
        speed = done / max(elapsed, 0.001)
        eta = (total - done) / speed
        parts.append(f"{fmt_time(eta)} left")
    elif elapsed is not None:
        parts.append(f"⚡ {fmtsz(done / max(elapsed, 0.001))}/s")
    return " • ".join(parts)

def bar(done, total, L=14):
    if total <= 0:
        return "[" + "░" * L + "] 0.0%"
    pct = min(100.0, 100 * done / total)
    f = int(L * pct / 100)
    blocks = "█" * f + "░" * (L - f)
    return f"[{blocks}] {pct:.1f}%"

# (the old bar(done,total) helper was removed — callers use pbar/progress_line directly)

def smooth_speed(samples):
    if len(samples) < 2:
        return "…"
    dt = samples[-1][1] - samples[0][1]
    if dt <= 0:
        return "…"
    return fmtsz(max(0, (samples[-1][0] - samples[0][0]) / dt)) + "/s"

# ── Raw yt-dlp format selector passthrough ────────────────────────────────
# Power users can append " -f <selector>" (yt-dlp's own -f/--format syntax,
# e.g. "/l https://site/v -f 'bv*[height<=720]+ba'") to any leech/mirror
# command. The selector is passed verbatim to yt-dlp's format option —
# no shell, no interpolation. Not supported for IG/magnet/Drive-native
# routes (those libraries have no format concept); -f only affects the
# yt-dlp path and skips the quality picker when present.

YTDLP_FMT_ARG_RE = re.compile(r"\s+(?:-f|--format)\s+(\"[^\"]+\"|'[^']+'|\S+)\s*$")

def split_ytdlp_format(text):
    """Strips a trailing ' -f <yt-dlp selector>' / '--format <sel>' from a
    command payload. Returns (clean_text, selector_or_None)."""
    m = YTDLP_FMT_ARG_RE.search(text or "")
    if not m:
        return text, None
    sel = m.group(1).strip('"').strip("'").strip()
    if len(sel) > 256:
        return text, None
    return text[:m.start()].rstrip(), sel or None


# ── Forum-topic root resolution (thread anchoring without reply headers) ──
# This pyrogram fork has no message_thread_id parameter, and a NEW message
# without an anchor lands in a forum group's General topic. But every
# message already inside a topic carries the topic's root id in its reply
# header, which this fork exposes on the parsed Message as:
#   reply_to_top_message_id  — set on REPLIES inside a topic = topic root
#   reply_to_message_id      — for a DIRECT topic post this IS the topic
#                              root (Telegram anchors every topic message
#                              to its root message id)
# Anchoring sends to that root places them in the topic as plain posts —
# clients show NO reply header for replies to the topic root. PV messages
# carry no header at all → returns 0 → caller sends unanchored, which is a
# completely plain message. (v1 of this helper read message.raw, which
# pyrogram's parsed Message doesn't have — so it silently returned 0 and
# the archive landed in General. That's the bug this rewrite fixes.)

def topic_root_id(message):
    """0 when this message is not inside a forum topic (PV, normal group,
    or a message with no reply context); otherwise the topic's root
    message id, safe to pass as reply_to_message_id so sends land in the
    topic WITHOUT a visible reply header."""
    try:
        from pyrogram.enums import ChatType
        chat = getattr(message, "chat", None)
        if chat is not None and getattr(chat, "type", None) == ChatType.PRIVATE:
            return 0
        top = getattr(message, "reply_to_top_message_id", None)
        if top:
            return int(top)
        rid = getattr(message, "reply_to_message_id", None)
        if rid:
            return int(rid)
    except Exception:
        pass
    return 0


def file_anchor(message):
    """The reply anchor for FILE sends: the forum topic's root (a reply to
    the root renders as a PLAIN post inside the topic — no reply header),
    or None everywhere else (PV, normal groups) so files are sent as plain
    messages instead of replies to the command. Status bubbles keep
    replying to the command; autoclean keeps using the raw command id."""
    return topic_root_id(message) or None

# Telegram allows ~1 edit/sec per chat; we coalesce rapid progress updates
# so download/upload progress hooks (which fire many times a second) don't
# get us flood-limited.

_lock = threading.Lock()
_last_edit = {}
_pending = {}
_timers = {}
_gen = {}           # (chat_id, msg_id) -> monotonic generation counter
_flood_until = {}   # key -> timestamp until which edits must wait out a FloodWait
MIN_GAP = 2.5
GROUP_MIN_GAP = 4.5  # Supergroups/channels (-100...) have stricter 20/min edit limits

def throttled_edit(client, chat_id, msg_id, text, markup=None, force=False):
    if not msg_id:
        return
    key = (chat_id, msg_id)
    min_gap = GROUP_MIN_GAP if int(chat_id or 0) < 0 else MIN_GAP

    def _do(expected_gen):
        with _lock:
            if _gen.get(key, 0) != expected_gen:
                return
            pending = _pending.pop(key, None)
            _timers.pop(key, None)
            if pending is None:
                return
            _text, _markup = pending
            _last_edit[key] = time.time()
        try:
            client.edit_message_text(chat_id, msg_id, _text, reply_markup=_markup)
        except FloodWait as e:
            with _lock:
                if _gen.get(key, 0) != expected_gen:
                    return
                _flood_until[key] = time.time() + e.value + 1
                _pending[key] = (_text, _markup)
                t = threading.Timer(e.value + 1, _do, args=(expected_gen,))
                _timers[key] = t
                t.start()
        except MessageNotModified:
            pass
        except Exception as e:
            logger.warning(f"edit_message_text failed for ({chat_id}, {msg_id}): {type(e).__name__}: {e}")

    with _lock:
        now = time.time()
        if len(_last_edit) > 500:
            _cutoff = now - 3600
            for _k in [k for k, ts in _last_edit.items() if ts < _cutoff and k not in _timers]:
                _last_edit.pop(_k, None)
                _gen.pop(_k, None)
                _flood_until.pop(_k, None)
        gap = now - _last_edit.get(key, 0)
        flood_left = _flood_until.get(key, 0) - now
        gen = _gen.get(key, 0) + 1
        _gen[key] = gen
        _pending[key] = (text, markup)
        existing = _timers.get(key)
        if existing:
            existing.cancel()
        if force:
            delay = 0.05 if gap >= 1.5 else (1.5 - gap)
        else:
            delay = 0.05 if gap >= min_gap else (min_gap - gap + 0.05)
        if flood_left > 0:
            delay = max(delay, flood_left + 0.05)
        t = threading.Timer(delay, _do, args=(gen,))
        _timers[key] = t
        t.start()

def safe_answer(cq, *args, **kwargs):
    """Best-effort cq.answer(): ignores QueryIdInvalid when Telegram's
    ~10s callback window expired during a slow network/API call."""
    try:
        return cq.answer(*args, **kwargs)
    except QueryIdInvalid:
        return None
    except Exception as e:
        if "QUERY_ID_INVALID" in str(e):
            return None
        logger.debug(f"cq.answer failed: {e}")
        return None


def safe_send(client, chat_id, text, **kwargs):
    try:
        return client.send_message(chat_id, text, **kwargs)
    except FloodWait as e:
        time.sleep(e.value + 1)
        return client.send_message(chat_id, text, **kwargs)

def new_task_id():
    return str(uuid.uuid4())[:8]

# Extensions yt-dlp/gallery-dl sometimes fall back to when they can't
# positively identify a container — worth re-checking via magic bytes so
# the file doesn't end up captioned/uploaded as "*.unknown_video".
_JUNK_EXTS = {"unknown_video", "unknown_audio", "unknown_video_or_audio", "unknown", "na", "bin", ""}

_MAGIC_SNIFFERS = (
    (lambda h: h[4:8] == b"ftyp", "mp4"),
    (lambda h: h[:4] == b"\x1a\x45\xdf\xa3", "mkv"),
    (lambda h: h[:3] == b"\xff\xd8\xff", "jpg"),
    (lambda h: h[:8] == b"\x89PNG\r\n\x1a\n", "png"),
    (lambda h: h[:6] in (b"GIF87a", b"GIF89a"), "gif"),
    (lambda h: h[:4] == b"RIFF" and h[8:12] == b"WEBP", "webp"),
    (lambda h: h[:4] == b"%PDF", "pdf"),
    (lambda h: h[:4] == b"PK\x03\x04", "zip"),
    (lambda h: h[:7] == b"Rar!\x1a\x07\x00" or h[:8] == b"Rar!\x1a\x07\x01\x00", "rar"),
    (lambda h: h[:6] == b"7z\xbc\xaf\x27\x1c", "7z"),
    (lambda h: h[:6] == b"\xfd7zXZ\x00", "xz"),
    (lambda h: h[:3] == b"BZh", "bz2"),
    (lambda h: h[:4] == b"\x28\xb5\x2f\xfd", "zst"),
    (lambda h: h[:3] == b"ID3" or (len(h) > 1 and h[0] == 0xFF and h[1] & 0xE0 == 0xE0), "mp3"),
    (lambda h: h[:2] == b"\x1f\x8b", "gz"),
    # MPEG-TS: 0x47 sync byte, repeating every 188 bytes — common for raw
    # HLS-style CDN streams that have no ISO/EBML header at all.
    (lambda h: len(h) >= 189 and h[0] == 0x47 and h[188] == 0x47, "ts"),
)

def sniff_ext(fpath):
    """Best-effort container detection from magic bytes. Returns an
    extension (no dot) or None if nothing matched."""
    try:
        with open(fpath, "rb") as f:
            head = f.read(256)
    except OSError:
        return None
    for check, ext in _MAGIC_SNIFFERS:
        if check(head):
            return ext
    return None

# ffprobe's format_name -> a sane file extension. Its output can list
# several comma-separated aliases for one demuxer (e.g. the ISO-BMFF
# family); first plausible one wins.
_FFPROBE_EXT_MAP = {
    "mov": "mp4", "mp4": "mp4", "m4a": "m4a", "3gp": "mp4", "3g2": "mp4", "mj2": "mp4",
    "matroska": "mkv", "webm": "webm",
    "mpegts": "ts", "mpeg": "mpg",
    "avi": "avi", "flv": "flv", "asf": "wmv", "ogg": "ogg", "wav": "wav",
    "flac": "flac", "mp3": "mp3", "aac": "aac",
}

def sniff_ext_ffprobe(fpath):
    """Deeper fallback for when magic-byte sniffing comes up empty —
    covers raw MPEG-TS and anything else without a recognizable header at
    the start of the file, since ffprobe actually demuxes rather than
    pattern-matching a handful of bytes. Needs ffprobe on PATH (it ships
    alongside ffmpeg, which this project already requires)."""
    import subprocess
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=format_name",
             "-of", "default=noprint_wrappers=1:nokey=1", fpath],
            capture_output=True, text=True, timeout=20,
        ).stdout.strip().lower()
    except Exception:
        return None
    for name in out.split(","):
        if name in _FFPROBE_EXT_MAP:
            return _FFPROBE_EXT_MAP[name]
    return None

def fix_unknown_ext(fpath):
    """If fpath's extension looks like a placeholder yt-dlp/gallery-dl
    couldn't resolve, work out the real container and rename to match.
    Tries cheap magic-byte sniffing first, then falls back to ffprobe
    (which correctly identifies raw MPEG-TS and other containers that
    don't have a distinctive header at byte 0). Returns the (possibly
    renamed) path."""
    ext = os.path.splitext(fpath)[1].lstrip(".").lower()
    if ext not in _JUNK_EXTS:
        return fpath
    real_ext = sniff_ext(fpath) or sniff_ext_ffprobe(fpath)
    if not real_ext:
        return fpath
    new_path = os.path.splitext(fpath)[0] + "." + real_ext
    try:
        os.rename(fpath, new_path)
        return new_path
    except OSError:
        return fpath

def split_dash_args(text):
    """WZML-style raw passthrough: everything after a standalone '--' token
    is parsed with shlex so quoted arguments stay intact:
        /gallery <url> -- --range "1-5" -o 'extractor.headers={"Referer":"https://x.com"}'
    → ('<url>', ['--range', '1-5', '-o', 'extractor.sleep=2'])
    Using a bare '--' separator (standard CLI convention) keeps raw flags
    unambiguous against rename (#folder) and | name grammar."""
    import shlex
    if not text:
        return "", []
    m = re.search(r"(?:^|\s)--(?:\s+|$)", text)
    if not m:
        return text, []
    head = text[:m.start()].rstrip()
    tail = text[m.end():].strip()
    try:
        extra = shlex.split(tail) if tail else []
    except ValueError:
        extra = tail.split()
    return head, extra


def zip_files(file_list, out, base_dir=None, progress_cb=None, cancelled=None):
    """Stream-zip `file_list` into `out` in 4MB chunks, reporting live byte
    progress via progress_cb(done_bytes, total_bytes, current_name) and
    honoring cancellation between chunks."""
    entries = []
    total_bytes = 0
    out_real = os.path.realpath(out)
    for fp in file_list:
        if not fp or not os.path.isfile(fp):
            continue
        if os.path.realpath(fp) == out_real:
            continue
        try:
            sz = os.path.getsize(fp)
        except OSError:
            continue
        arcname = os.path.relpath(fp, base_dir) if base_dir else os.path.basename(fp)
        entries.append((fp, arcname, sz))
        total_bytes += sz

    done_bytes = 0
    if progress_cb and entries:
        progress_cb(0, total_bytes, entries[0][1])

    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
        for fp, arcname, _sz in entries:
            if cancelled and cancelled():
                from . import state as _st
                raise _st.CancelledError("zipping cancelled by user")
            zinfo = zipfile.ZipInfo.from_file(fp, arcname)
            zinfo.compress_type = zipfile.ZIP_DEFLATED
            with open(fp, "rb") as src_fh, zf.open(zinfo, "w", force_zip64=True) as dst_fh:
                while True:
                    if cancelled and cancelled():
                        from . import state as _st
                        raise _st.CancelledError("zipping cancelled by user")
                    chunk = src_fh.read(4 * 1024 * 1024)
                    if not chunk:
                        break
                    dst_fh.write(chunk)
                    done_bytes += len(chunk)
                    if progress_cb:
                        progress_cb(done_bytes, total_bytes, os.path.basename(arcname))
    if progress_cb and total_bytes > 0:
        progress_cb(total_bytes, total_bytes, os.path.basename(out))
    return out


def zip_dir(src, out, progress_cb=None, cancelled=None):
    all_files = []
    for root, _, files in os.walk(src):
        for f in sorted(files):
            fp = os.path.join(root, f)
            if fp != out:
                all_files.append(fp)
    return zip_files(all_files, out, base_dir=src, progress_cb=progress_cb, cancelled=cancelled)

# Streaming granularity for iter_split_parts: pieces are read/written in
# 8MB slices so RAM stays flat no matter how big the part (the old
# implementation read an ENTIRE ≤2GB part into memory in one read() — a
# guaranteed OOM kill on low-RAM hosts for any >2GB file).
_SPLIT_IO_CHUNK = 8 * 1024 * 1024

def iter_split_parts(fpath, chunk_bytes):
    """Lazily yields byte-split part paths, keeping only ONE part on disk
    at a time (the caller uploads then deletes each before asking for the
    next). Streams off the source in 8MB pieces: constant RAM, constant
    extra disk — the old pre-materialized `split_file` spiked both with
    file size (2GB per part in RAM, every part on disk at once)."""
    n = 0
    with open(fpath, "rb") as src:
        while True:
            n += 1
            pp = f"{fpath}.part{n:03d}"
            wrote = 0
            with open(pp, "wb") as dst:
                while wrote < chunk_bytes:
                    piece = src.read(min(_SPLIT_IO_CHUNK, chunk_bytes - wrote))
                    if not piece:
                        break
                    dst.write(piece)
                    wrote += len(piece)
            if wrote == 0:   # exact-multiple edge: no empty trailing part
                try:
                    os.remove(pp)
                except OSError:
                    pass
                return
            yield pp


def file_md5(fpath, chunk=4 * 1024 * 1024):
    """MD5 of a file, streamed (4MB chunks — flat RAM on any size)."""
    h = hashlib.md5()
    with open(fpath, "rb") as fh:
        for piece in iter(lambda: fh.read(chunk), b""):
            h.update(piece)
    return h.hexdigest()


def zip_tail_ok(fpath, tail=131072):
    """True if the file ends with a zip End-Of-Central-Directory record
    (classic or zip64). A split source without it is already truncated —
    every part produced from it will reassemble into an unopenable zip."""
    try:
        size = os.path.getsize(fpath)
        with open(fpath, "rb") as fh:
            fh.seek(max(0, size - tail))
            buf = fh.read(tail)
            # PK\x05\x06 = classic EOCD; PK\x06\x06 = zip64 EOCD record;
            # PK\x06\x07 = zip64 EOCD locator (big >4GB archives carry the
            # zip64 structures; checking only the classic signature
            # false-rejects healthy large zips as "truncated").
            return (b"PK\x05\x06" in buf
                    or b"PK\x06\x06" in buf
                    or b"PK\x06\x07" in buf)
    except OSError:
        return False
