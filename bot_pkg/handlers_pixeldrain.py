"""Public-link uploads: pixeldrain (multi-key rotation) + keyless x0.at fallback.

`/px` as a reply to a file → uploads it and returns a shareable pixeldrain link
plus a direct download URL. AzBot's own destinations are Telegram and Drive;
neither can hand an outside script a fetchable URL, which is the point here.
`/pxlist` lists files across every key (🗑 buttons); `/px del <id>` deletes one.

Env:
  PIXELDRAIN_API_KEYS=key1,key2,key3   # comma/newline separated, tried in order
  PIXELDRAIN_API_KEY=key1              # singular form, still accepted
  PIXELDRAIN_COOLDOWN_H=6              # hours a full account is skipped
  PIXELDRAIN_FALLBACK=1                # 0 disables the keyless x0.at fallback

Rotation lives in keyring.py. pixeldrain answers with machine-readable `value`
codes, which is what lets the bot tell "this ACCOUNT is out of space" (rotate)
from "this IP is rate limited" (rotating is useless — say so rather than retry
every key for nothing).

Errors you can hit, and what happens:
  user_out_of_space / too_many_files       account is full → next key
  email_address_not_verified               account can't upload yet → next key
  authentication_required / account_banned key revoked or banned → dropped for good
  ip_banned                                this server's IP is banned → hard error
  file_too_large                           over 10 GB, or over the plan cap → hard error
  ip_rate_limit_reached (429)              per-IP limit → hard error, rotation won't help
  writing / internal (5xx)                 pixeldrain-side problem → hard error
  every key unusable                       → x0.at fallback (1 GiB, keyless)
"""
import os
import shutil
import threading
import time
from urllib.parse import quote

import requests
from pyrogram import filters
from pyrogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton

from . import config, state, log
from .core import app
from .keyring import Keyring
from .utils import bar, esc, fmtsz, guarded, new_task_id, safe_edit, throttled_edit, cancel_kb

logger = log.get(__name__)

BASE = "https://pixeldrain.com/api"

# pixeldrain documents stable `value` codes for every failure, so rotation can be
# decided on the code instead of guessing from the HTTP status.
KEYS = Keyring(
    "pixeldrain", "PIXELDRAIN_API_KEYS",
    extra_env=("PIXELDRAIN_API_KEY",),
    rotate={"user_out_of_space", "too_many_files", "email_address_not_verified"},
    dead={"authentication_required", "account_banned", "ip_banned"},
    cooldown_s=max(1, int(os.environ.get("PIXELDRAIN_COOLDOWN_H", "6") or 6)) * 3600,
)


class UploadError(Exception):
    pass


def _fallback_on():
    return (os.environ.get("PIXELDRAIN_FALLBACK", "1") or "1").strip() not in ("0", "false", "no")


# Duplicate-upload guard: (chat_id, source message id) -> task_id, so the
# same file can't be /px-uploaded twice at once (two status messages, two
# pixeldrain copies). Released in cmd_px's finally.
_px_active = {}
_px_lock = threading.Lock()


class _ProgressFile:
    """File wrapper that reports progress AND exposes __len__ so requests sets
    a real Content-Length. Passing a bare generator instead (with a manual
    Content-Length header) makes requests ALSO switch to
    Transfer-Encoding: chunked — both headers at once is undecodable, and
    pixeldrain answers `error_reading_input`."""

    def __init__(self, fh, size, cb):
        self.fh, self.size, self.cb, self.sent = fh, size, cb, 0

    def read(self, n=-1):
        chunk = self.fh.read(n)
        self.sent += len(chunk)
        if self.cb and chunk:
            self.cb(self.sent, self.size)
        return chunk

    def __len__(self):
        return self.size

    def close(self):
        self.fh.close()


def _put(path, key, progress):
    """PUT the raw file body. Returns parsed JSON on success, raises on failure."""
    name = os.path.basename(path)
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        body = _ProgressFile(fh, size, progress)
        try:
            r = requests.put(f"{BASE}/file/{quote(name, safe='')}", data=body,
                             auth=("", key), timeout=(30, 300))
        except (requests.RequestException, OSError) as e:
            raise UploadError(f"pixeldrain upload failed: {e}")
    try:
        data = r.json()
    except Exception:
        data = {}
    # pixeldrain's PUT answers 201 {"id": ...} with NO "success" field —
    # requiring success turned every successful upload into `http_201`.
    if r.status_code in (200, 201) and (data.get("id") or data.get("success")):
        return data
    raise _Err(r.status_code, data)


class _Err(UploadError):
    def __init__(self, status, data):
        self.status = status
        self.value = data.get("value") or f"http_{status}"
        self.message = data.get("message") or self.value
        super().__init__(self.message)


def _x0(path):
    size = os.path.getsize(path)
    if size > 1024 * 1024 * 1024:
        raise UploadError("file is over x0.at's 1 GiB limit and no pixeldrain key accepted it")
    with open(path, "rb") as f:
        r = requests.post("https://x0.at", files={"file": (os.path.basename(path), f)},
                          timeout=(30, 600))
    url = (r.text or "").strip()
    if r.status_code != 200 or not url.startswith("http"):
        raise UploadError(f"x0.at refused it (HTTP {r.status_code}): {url[:120]}")
    return {"host": "x0.at", "url": url, "direct": url,
            "note": "fallback host — no pixeldrain key could take it; x0.at keeps small files longest"}


def upload(path, progress=None):
    """Upload to the first pixeldrain key that accepts it, else the fallback host.

    Returns {"host", "url", "direct", "note"}.
    """
    if os.path.getsize(path) > 10 * 1024 ** 3:
        raise UploadError("file is over pixeldrain's 10 GB single-file cap")

    order = KEYS.order()
    if not order:
        if _fallback_on():
            return _x0(path)
        raise UploadError("no PIXELDRAIN_API_KEYS configured, and the fallback is off")

    last = None
    for key in order:
        try:
            data = _put(path, key, progress)
        except _Err as e:
            last = e
            kind = KEYS.classify(e.value)
            if kind == "dead":
                KEYS.mark_dead(key, e.value)
                continue
            if kind == "rotate":
                KEYS.mark_full(key, e.value)
                continue
            # file_too_large / ip_rate_limit_reached / writing / internal: another
            # key cannot help, and the fallback cannot rescue an IP ban either.
            raise UploadError(f"pixeldrain: {e.value} — {e.message}")
        except Exception as e:
            raise UploadError(f"pixeldrain upload failed: {e}")

        fid = data.get("id")
        KEYS.mark_good(key)
        logger.info(f"pixeldrain: uploaded {os.path.basename(path)} as {fid} "
                    f"with key {KEYS.fp(key)}")
        return {"host": "pixeldrain", "url": f"https://pixeldrain.com/u/{fid}",
                "direct": f"{BASE}/file/{fid}?download", "note": ""}

    if _fallback_on():
        return _x0(path)
    why = f" ({last.value})" if last else ""
    raise UploadError(f"every pixeldrain key is unusable{why}")


def _list_all_px_files():
    """Files from EVERY configured key, tagged with account index
    (1-based, env order) and key fingerprint for targeted deletes."""
    out = []
    for idx, key in enumerate(KEYS.keys(), 1):
        try:
            r = requests.get(f"{BASE}/user/files", auth=("", key), timeout=(15, 30))
            if r.status_code != 200:
                logger.warning(f"pixeldrain list key #{idx} failed: HTTP {r.status_code}")
                continue
            for f in (r.json().get("files") or []):
                f["_acct"] = idx
                f["_fp"] = KEYS.fp(key)
                out.append(f)
        except Exception as e:
            logger.warning(f"pixeldrain list skipped key #{idx}: {e}")
    out.sort(key=lambda f: f.get("date_upload") or "", reverse=True)
    return out


def _delete_px_file(fid, fp=None):
    """Delete one pixeldrain file. With fp, only that account is tried
    (file ids are per-account); without, every key gets a chance."""
    for key in KEYS.keys():
        if fp and KEYS.fp(key) != fp:
            continue
        try:
            r = requests.delete(f"{BASE}/file/{fid}", auth=("", key), timeout=(15, 30))
            if r.status_code in (200, 204):
                return True
        except Exception:
            continue
    return False


# ── /px handler ────────────────────────────────────────────────────────────
# Runs in the handler thread pool (utils.guarded), so a long upload can't
# freeze the network loop. No queue job, no cancel button: one file, one reply.

def _auth(_, __, m: Message):
    return bool(m.from_user) and state.is_authorized(m.from_user.id)


Authorized = filters.create(_auth)


@app.on_message(filters.command("px") & Authorized)
@guarded
def cmd_px(client, message):
    parts = (message.text or message.caption or "").split()
    if len(parts) >= 2 and parts[1].lower() in ("test", "ping", "keepalive"):
        keys = KEYS.keys()
        if not keys:
            return message.reply_text("⚠️ No <code>PIXELDRAIN_API_KEYS</code> configured.")
        wait = message.reply_text(f"🧪 Testing {len(keys)} Pixeldrain key(s)…")
        results = test_all_keys()
        lines = [f"🧪 <b>Pixeldrain Key Keep-Alive Report</b> ({len(results)} key(s))", ""]
        for idx, fp, ok, detail in results:
            lines.append(f"• <b>#{idx}</b> (<code>{esc(fp)}</code>): {'✅' if ok else '❌'} {esc(detail)}")
        return safe_edit(client, message.chat.id, wait.id, "\n".join(lines))
    if len(parts) >= 3 and parts[1].lower() in ("del", "rm", "delete"):
        fid = parts[2].strip().rstrip("/")
        if "/" in fid:  # a pasted pixeldrain URL works too
            fid = fid.rsplit("/", 1)[-1]
        ok = _delete_px_file(fid)
        return message.reply_text(f"🗑 Deleted <code>{esc(fid)}</code>." if ok else f"❌ Couldn't delete <code>{esc(fid)}</code>.")
    reply = message.reply_to_message
    if not (reply and (reply.media or reply.document)) and message.media:
        reply = message          # `/px` as the CAPTION of the file itself
    if not reply or not (reply.media or reply.document):
        return message.reply_text(
            "🔗 Reply to a file with <code>/px</code> and I'll upload it to "
            "pixeldrain and return a public link.\n"
            "<code>/pxlist</code> — files across all accounts • "
            "<code>/px del &lt;id&gt;</code> deletes one.")
    if not KEYS.configured() and not _fallback_on():
        return message.reply_text(
            "⚠️ Nothing configured: set <code>PIXELDRAIN_API_KEYS</code> in .env "
            "or re-enable the fallback host.")

    task_id = new_task_id()
    _dup_key = (message.chat.id, reply.id)
    with _px_lock:
        if _dup_key in _px_active:
            return message.reply_text("⏳ That file is already being uploaded — wait for it to finish.")
        _px_active[_dup_key] = task_id
    work = os.path.join(config.DOWNLOAD_DIR, task_id)
    os.makedirs(work, exist_ok=True)
    status = message.reply_text("⬇️ Fetching the file from Telegram…", reply_markup=cancel_kb(task_id))
    state.register_job(task_id, message.chat.id, status.id, "pixeldrain", work)
    try:
        def _dl_prog(_cur, _tot):
            if state.is_cancelled(task_id):
                raise state.CancelledError("cancelled by user")
        path = client.download_media(reply, file_name=os.path.join(work, ""), progress=_dl_prog)
        if state.is_cancelled(task_id):
            # pyrogram swallows a progress-callback exception and hands back
            # the PARTIAL file — never upload that.
            raise state.CancelledError("cancelled by user")
        if not path:
            return safe_edit(client, message.chat.id, status.id, "❌ Couldn't download that file.")
        name, size = os.path.basename(path), os.path.getsize(path)
        last = [0.0]

        def prog(done, total):
            if state.is_cancelled(task_id):
                raise state.CancelledError("cancelled by user")
            now = time.time()
            if now - last[0] < 1.5 and done < total:
                return
            last[0] = now
            throttled_edit(client, message.chat.id, status.id,
                           f"⬆️ Uploading <code>{esc(name)}</code> ({fmtsz(size)})\n{bar(done, total)}")

        res = upload(path, prog)
        lines = [f"✅ <b>Uploaded to {res['host']}</b> — {fmtsz(size)}",
                 f"🔗 {res['url']}"]
        if res.get("direct") and res["direct"] != res["url"]:
            lines.append(f"⬇️ Direct: {res['direct']}")
        if res.get("note"):
            lines.append(f"ℹ️ {esc(res['note'])}")
        # throttled_edit (not safe_edit): it cancels any pending progress
        # timer for this message first — with safe_edit the delayed 100%
        # bar timer fired 1-3s later and overwrote this link.
        throttled_edit(client, message.chat.id, status.id, "\n".join(lines), force=True)
    except state.CancelledError:
        throttled_edit(client, message.chat.id, status.id, "🛑 Cancelled.", force=True)
    except UploadError as e:
        _msg = "🛑 Cancelled." if state.is_cancelled(task_id) else f"❌ {esc(e)}"
        throttled_edit(client, message.chat.id, status.id, _msg, force=True)
    finally:
        state.drop_job(task_id)
        with _px_lock:
            _px_active.pop(_dup_key, None)
        shutil.rmtree(work, ignore_errors=True)


def ping_key(key):
    """Upload a tiny keep-alive file with `key` and immediately delete it
    so Pixeldrain registers recent API activity without leaving clutter."""
    fp = KEYS.fp(key)
    payload = f"azbot-keepalive {fp} {int(time.time())}\n".encode()
    try:
        r = requests.put(
            f"{BASE}/file/azbot_keepalive_{fp}.txt",
            data=payload,
            auth=("", key),
            timeout=(15, 30),
        )
    except Exception as e:
        return False, f"network error: {e}"
    try:
        data = r.json()
    except Exception:
        data = {}
    fid = data.get("id")
    if r.status_code in (200, 201) and fid:
        KEYS.mark_good(key)
        try:
            requests.delete(f"{BASE}/file/{fid}", auth=("", key), timeout=(10, 20))
        except Exception:
            pass
        return True, "OK (uploaded & cleaned)"
    code = data.get("value") or f"http_{r.status_code}"
    msg = data.get("message") or code
    kind = KEYS.classify(code)
    if kind == "dead":
        KEYS.mark_dead(key, code)
    elif kind == "rotate":
        KEYS.mark_full(key, code)
    return False, f"{code}: {msg}"


def test_all_keys():
    """Run a keep-alive upload+delete test across every configured key."""
    results = []
    for idx, key in enumerate(KEYS.keys(), 1):
        ok, detail = ping_key(key)
        results.append((idx, KEYS.fp(key), ok, detail))
    return results


_keepalive_started = False


def start_keepalive_watchdog():
    """Background watchdog: pings idle Pixeldrain keys every
    PIXELDRAIN_KEEPALIVE_DAYS (default 3) so inactive keys stay active."""
    global _keepalive_started
    if _keepalive_started or not KEYS.configured():
        return False
    try:
        days = int(os.environ.get("PIXELDRAIN_KEEPALIVE_DAYS", "3") or 0)
    except ValueError:
        days = 3
    if days <= 0:
        return False
    _keepalive_started = True
    interval_s = days * 86400

    def _loop():
        time.sleep(120)
        while True:
            try:
                st = KEYS.load()
                now = time.time()
                for idx, key in enumerate(KEYS.keys(), 1):
                    fp = KEYS.fp(key)
                    entry = st.get(fp, {})
                    if entry.get("state") == "dead":
                        continue
                    last = float(entry.get("last_used") or 0)
                    if now - last >= interval_s:
                        ok, detail = ping_key(key)
                        logger.info(f"pixeldrain keep-alive #{idx} ({fp}): ok={ok} ({detail})")
            except Exception:
                logger.exception("pixeldrain keep-alive watchdog error")
            time.sleep(6 * 3600)

    threading.Thread(target=_loop, daemon=True, name="px-keepalive").start()
    logger.info(f"pixeldrain keep-alive watchdog started (interval={days}d)")
    return True


@app.on_callback_query(filters.regex(r"^pxtest:"))
@guarded
def cb_px_keepalive_test(client, cq):
    keys = KEYS.keys()
    if not keys:
        return cq.answer("No PIXELDRAIN_API_KEYS configured.", show_alert=True)
    cq.answer(f"🧪 Testing {len(keys)} key(s)…")
    safe_edit(cq, f"🧪 <b>Testing {len(keys)} Pixeldrain key(s)…</b>\n<i>Uploading &amp; deleting a tiny keep-alive file on each account…</i>")
    results = test_all_keys()
    lines = [f"🧪 <b>Pixeldrain Key Keep-Alive Report</b> ({len(results)} key(s))", ""]
    for idx, fp, ok, detail in results:
        icon = "✅" if ok else "❌"
        lines.append(f"• <b>#{idx}</b> (<code>{esc(fp)}</code>): {icon} {esc(detail)}")
    lines.append("")
    lines.append("<i>Each working key uploaded a tiny test file and deleted it immediately to reset inactivity.</i>")
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("🔄 Test Again", callback_data="pxtest:0"),
        InlineKeyboardButton("⬅️ Back to Files", callback_data="pxpg:0"),
    ]])
    safe_edit(cq, "\n".join(lines), reply_markup=kb)


def _px_header_extra(entries):
    keys = KEYS.keys()
    if not keys:
        return ""
    st = KEYS.load()
    now = time.time()
    counts = {idx: 0 for idx in range(1, len(keys) + 1)}
    for e in entries:
        a = e.get("acct")
        if a in counts:
            counts[a] += 1
    parts = []
    for idx, k in enumerate(keys, 1):
        info = st.get(KEYS.fp(k), {})
        if info.get("state") == "dead":
            badge = "🔴"
        elif info.get("state") == "full" and info.get("until", 0) > now:
            badge = "🟡"
        else:
            badge = "🟢"
        parts.append(f"{badge}#{idx} ({counts[idx]})")
    return "Keys: " + " • ".join(parts)


def _px_adapt(f):
    fid = str(f.get("id") or "")
    views = f.get("views")
    return {"name": f.get("name") or "file", "size": int(f.get("size") or 0),
            "url": f"https://pixeldrain.com/u/{fid}", "created": f.get("date_upload"),
            "acct": f.get("_acct", "?"), "fp": f.get("_fp", ""), "id": fid,
            "extra": f"👁 {views}" if views else ""}


from . import listview as _lv
_lv.register(
    app, guarded, prefix="px", command="pxlist", auth_filter=Authorized,
    title="pixeldrain files", icon="📂",
    configured=KEYS.configured,
    not_configured_msg="⚠️ No pixeldrain key configured (<code>PIXELDRAIN_API_KEYS</code>).",
    fetch=_list_all_px_files, adapt=_px_adapt, delete=_delete_px_file,
    accounts=lambda: len(KEYS.keys()),
    header_extra=_px_header_extra,
    extra_rows=lambda: [[InlineKeyboardButton("🧪 Test / Keep-Alive All Keys", callback_data="pxtest:0")]])
