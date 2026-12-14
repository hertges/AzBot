"""upload.am — let THEIR servers fetch the URL, so big files never touch this disk.

`/ua <url>` asks upload.am to fetch the file into your account over its own
connection. Nothing is downloaded here, which is the whole point on a box with
a small disk: a 4 GB file costs the bot zero bytes of local storage.

The fetch is async on their side and there is no progress endpoint, so the
handler snapshots the root file list, queues the fetch, then polls until a file
that wasn't there before shows up.

Env:
  UA_TOKENS=ua_live_a,ua_live_b       # comma/newline separated, tried in order
  UA_TOKEN=ua_live_a                  # singular form, still accepted
  UA_FOLDER_UUID=                     # optional destination folder, default account root
  UA_POLL_MIN=20                      # minutes to wait for the file to appear
  UA_COOLDOWN_H=6                     # hours a full/429-hit token is skipped

Multi-token rotation (keyring.py): when one account can't fetch, the bot uses the
next token. upload.am counts quotas and rate limits per token, so rotation DOES
help for quota/rate-limit errors (unlike pixeldrain's per-IP rate limit).

Errors and what the bot does:
  invalid_token, expired_token, account_disabled   dead credential → dropped, try next
  email_not_verified                               account can't upload → next token
  quota_exceeded, file_too_large, plan_limit_...   plan quota used up → next token
  429 rate_limited                                 per-TOKEN limit → cool down, next token
  unsafe_url                                       refused URL → immediate stop, no rotation
  network, timeout                                 transient → do not rotate, report error
"""
import os
import shutil
import threading
import time
from urllib.parse import urlparse

import requests
from pyrogram import filters
from pyrogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton

from . import config, state, log, drive
from .core import app
from .keyring import Keyring
from .utils import esc, fmtsz, guarded, new_task_id, safe_edit, throttled_edit, cancel_kb, trim_url_tail

logger = log.get(__name__)

BASE = "https://upload.am/api/v1"
POLL_EVERY = 10

KEYS = Keyring(
    "uploadam", "UA_TOKENS",
    extra_env=("UA_TOKEN",),
    dead={"invalid_token", "expired_token", "account_disabled"},
    rotate={"quota_exceeded", "file_too_large", "plan_limit_reached",
            "plan_feature_locked", "email_not_verified", "rate_limited"},
    cooldown_s=max(1, int(os.environ.get("UA_COOLDOWN_H", "6") or 6)) * 3600,
)


class UaError(Exception):
    def __init__(self, code, msg):
        self.code = code
        super().__init__(msg or code)


def _headers(tok):
    return {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}


def _call(method, path, tok, **kw):
    """One call with one token. Raises UaError carrying the server's code."""
    try:
        r = requests.request(method, BASE + path, headers=_headers(tok),
                             timeout=(20, 90), **kw)
    except Exception as e:
        raise UaError("network", str(e))
    if r.status_code == 429:
        raise UaError("rate_limited", f"rate limit — retry in {r.headers.get('Retry-After', '60')}s")
    try:
        body = r.json()
    except Exception:
        body = {}
    if r.status_code >= 400:
        raise UaError(body.get("error") or f"http_{r.status_code}",
                      body.get("message") or body.get("error") or r.text[:200])
    return body


def _call_rotating(method, path, **kw):
    """Try each token in turn. Returns (body, token) so the caller knows the owner.

    Which token matters: /files is scoped per account, so the poll must list the
    same account the fetch was queued on, or it watches the wrong list forever.
    """
    order = KEYS.order()
    if not order:
        raise UaError("no_tokens", "no UA_TOKENS configured")
    last = None
    for tok in order:
        try:
            body = _call(method, path, tok, **kw)
            KEYS.mark_good(tok)
            return body, tok
        except UaError as e:
            last = e
            kind = KEYS.classify(e.code)
            if kind == "dead":
                KEYS.mark_dead(tok, e.code)
                continue
            if kind == "rotate":
                KEYS.mark_full(tok, e.code)
                continue
            # unsafe_url / network / other 4xx: another account cannot fix it
            raise
    raise UaError("all_tokens_exhausted", f"every token failed (last: {last.code if last else '?'})")


def remote_fetch(url, folder_uuid=None):
    payload = {"url": url}
    if folder_uuid:
        payload["folder_uuid"] = folder_uuid
    return _call_rotating("POST", "/remote-upload", json=payload)


def _root_files(tok=None):
    """File list; with tok, only that account's (the poll needs the same one)."""
    if tok:
        return list(_call("GET", "/files?per_page=100", tok).get("data") or [])
    body, _ = _call_rotating("GET", "/files?per_page=100")
    return list(body.get("data") or [])


def _all_root_files():
    """Root files from EVERY configured token, tagged with account index
    (1-based, env order) and key fingerprint for targeted deletes."""
    out = []
    for idx, tok in enumerate(KEYS.keys(), 1):
        try:
            files = _root_files(tok)
        except UaError as e:
            logger.warning(f"upload.am list skipped key #{idx}: {e.code}")
            continue
        for f in files:
            f["_acct"] = idx
            f["_fp"] = KEYS.fp(tok)
            out.append(f)
    out.sort(key=lambda f: f.get("created_at") or "", reverse=True)
    return out


def _delete_ua_file(uuid, fp=None):
    """Delete one upload.am file. With fp, only that account is tried
    (uuids are per-account); without, every token gets a chance."""
    for tok in KEYS.keys():
        if fp and KEYS.fp(tok) != fp:
            continue
        try:
            _call("DELETE", f"/files/{uuid}", tok)
            return True
        except UaError:
            continue
    return False


def _pick_new(before, files):
    """Newest file that was not in the snapshot, or None.

    upload.am has no "this file came from my remote fetch" field, so the
    snapshot difference is the only signal available.
    """
    fresh = [f for f in files if f.get("uuid") and f.get("uuid") not in before]
    if not fresh:
        return None
    fresh.sort(key=lambda f: f.get("created_at") or "", reverse=True)
    return fresh[0]


def _describe(f):
    return (f.get("name") or "file",
            f.get("size_bytes") or 0,
            f.get("download_page_url") or f"https://upload.am/d/{f.get('uuid')}")


def _poll(client, chat_id, msg_id, before, name_hint, task_id, tok, bridge=None):
    """bridge — (drive_file_id, drive_name) when this fetch is running off a
    temporary Drive copy. Cleaned up on EVERY exit path: deleted when
    upload.am has the file, made private again when it doesn't, so a failure
    never leaves a world-readable orphan behind."""
    deadline = time.time() + max(1, int(os.environ.get("UA_POLL_MIN", "20") or 20)) * 60
    last = 0.0

    def _cleanup(done):
        if not bridge:
            return ""
        fid, dname = bridge
        acct = state.get_drive_account(chat_id)
        if done:
            try:
                ok = drive.delete_file(fid, account=acct) is not False
            except Exception as e:
                # A cleanup failure must not crash the poller before the
                # result is posted — report it instead.
                logger.warning(f"upload.am bridge: couldn't delete {fid}: {e}")
                ok = False
            logger.info(f"upload.am bridge: drive copy {fid} removed={ok}")
            return ("\n🧹 Temporary Drive copy removed."
                    if ok else
                    f"\n⚠️ Couldn't delete the Drive copy <code>{esc(dname)}</code> — "
                    f"it's still in your Drive, private.")
        try:
            drive.make_public_file(fid, public=False, account=acct)
            return (f"\n🔒 Drive copy <code>{esc(dname)}</code> kept, but private again.")
        except Exception as e:
            logger.warning(f"upload.am bridge: couldn't re-private {fid}: {e}")
            return (f"\n⚠️ Drive copy <code>{esc(dname)}</code> is STILL PUBLIC — "
                    f"make it private from <code>/drive</code>.")

    try:
        while time.time() < deadline:
            time.sleep(POLL_EVERY)
            if state.is_cancelled(task_id):
                return throttled_edit(client, chat_id, msg_id,
                                      "🛑 Stopped checking." + _cleanup(False), force=True)
            try:
                found = _pick_new(before, _root_files(tok))
            except UaError as e:
                logger.warning(f"upload.am poll: {e.code} — {e}")
                if KEYS.classify(e.code) == "dead":
                    KEYS.mark_dead(tok, e.code)
                    return throttled_edit(client, chat_id, msg_id,
                                          f"❌ upload.am rejected the token used for this fetch "
                                          f"({esc(e.code)}) — the file may still arrive; "
                                          f"check <code>/ualist</code>." + _cleanup(False), force=True)
                continue
            if found:
                # A bridged Drive fetch lands as "download"/"uc" — upload.am
                # names remote files from the URL path and ignores Drive's
                # filename. Restore the source name on upload.am itself.
                if bridge and found.get("uuid") and (found.get("name") in ("download", "uc", "", None)):
                    try:
                        _call("PATCH", f"/files/{found['uuid']}", tok, json={"name": bridge[1]})
                        found["name"] = bridge[1]
                    except Exception as e:
                        logger.warning(f"upload.am rename skipped: {e}")
                name, size, link = _describe(found)
                state.drop_job(task_id)
                return throttled_edit(client, chat_id, msg_id,
                                      f"✅ <b>Fetched by upload.am</b>\n"
                                      f"📄 <code>{esc(name)}</code> — {fmtsz(size)}\n"
                                      f"🔗 {link}" + _cleanup(True), force=True)
            now = time.time()
            if now - last > 60:
                last = now
                throttled_edit(client, chat_id, msg_id,
                               f"⏳ upload.am is still fetching <code>{esc(name_hint[:60])}</code>…\n"
                               f"<i>{int((deadline - now) // 60)} min before I stop checking.</i>")
        state.drop_job(task_id)
        throttled_edit(client, chat_id, msg_id,
                       f"⌛ Stopped waiting for <code>{esc(name_hint[:60])}</code>.\n"
                       "The fetch may still finish — check <code>/ualist</code> in a few minutes, "
                       "or the failure email if it died." + _cleanup(False), force=True)
    except Exception as e:
        # The poller runs in a bare thread: an uncaught error here used to
        # die silently and leave "still fetching…" on screen forever.
        logger.exception(f"upload.am poll crashed for {task_id}: {e}")
        try:
            safe_edit(client, chat_id, msg_id,
                      f"❌ upload.am poll failed ({esc(str(e)[:140])}).\n"
                      f"The file may still arrive — check <code>/ualist</code>."
                      + _cleanup(False))
        except Exception:
            logger.exception(f"upload.am poll crash-report also failed for {task_id}")
    finally:
        state.drop_job(task_id)


def _start_fetch(client, message, url, name_hint, status, bridge=None):
    """Snapshot the accounts, queue the fetch, hand off to the poller."""
    try:
        # Snapshot EVERY account before queuing: rotation may land on any of them,
        # and a snapshot taken afterwards would already contain the new file.
        snaps = {}
        for t in KEYS.order():
            try:
                snaps[t] = {f.get("uuid") for f in _root_files(t) if f.get("uuid")}
            except UaError as e:
                logger.warning(f"upload.am: snapshot skipped for {KEYS.fp(t)}: {e.code}")
        _, tok = remote_fetch(url, (os.environ.get("UA_FOLDER_UUID") or "").strip() or None)
        before = snaps.get(tok, set())
    except UaError as e:
        hint = {
            "no_tokens": "no UA_TOKENS configured",
            "invalid_token": "token rejected — check UA_TOKENS",
            "expired_token": "token expired — generate a new one on upload.am",
            "account_disabled": "that upload.am account is disabled",
            "email_not_verified": "confirm your upload.am email first",
            "unsafe_url": "that URL points at a private/internal address — refused",
            "rate_limited": "too many requests — wait a minute",
            "all_tokens_exhausted": "every upload.am account is full or rejected the file",
            "network": f"couldn't reach upload.am ({e})",
        }.get(e.code, str(e))
        if bridge:
            try:
                drive.delete_file(bridge[0],
                                  account=state.get_drive_account(message.chat.id))
                hint += "\n🧹 Temporary Drive copy deleted."
            except Exception as ex:
                logger.warning(f"upload.am bridge: cleanup failed for {bridge[0]}: {ex}")
                hint += f"\n⚠️ The Drive copy <code>{esc(bridge[1])}</code> is still PUBLIC — remove it from /drive."
        return safe_edit(client, message.chat.id, status.id, f"❌ {esc(hint)}")

    task_id = f"ua{status.id}"
    state.register_job(task_id, message.chat.id, status.id, "uploadam", None)
    safe_edit(client, message.chat.id, status.id,
              f"📥 upload.am is fetching <code>{esc(name_hint[:60])}</code>…\n"
              "<i>No local disk used. I'll post the link when it lands.</i>"
              + ("\n<i>A temporary public Drive copy is being used for the fetch.</i>"
                 if bridge else ""))
    threading.Thread(target=_poll,
                     args=(client, message.chat.id, status.id, before, name_hint,
                           task_id, tok, bridge),
                     daemon=True, name="ua-poll").start()


def _bridge_via_drive(client, message, reply):
    """upload.am fetches URLs only, so a file that lives in Telegram needs one.
    Drive supplies it: upload privately → publish the direct-download URL →
    queue the fetch → delete the copy when upload.am has it (or make it private
    again if the fetch never lands). The copy is public for the fetch only."""
    if not drive.get_service(state.get_drive_account(message.chat.id)):
        return message.reply_text(
            "🚫 upload.am can only fetch a URL, and Drive isn't configured, so "
            "there's no way to give it this file.\n\n"
            "Set up Drive (<code>/drivelogin</code>), or use <code>/px</code> "
            "for a pixeldrain link instead.")

    task_id = new_task_id()
    work = os.path.join(config.DOWNLOAD_DIR, task_id)
    os.makedirs(work, exist_ok=True)
    status = message.reply_text("⬇️ Fetching the file from Telegram…", reply_markup=cancel_kb(task_id))
    # Registered so /stats + the 🛑 button see the staging phase too
    # (download + Drive upload), not just the upload.am poll afterwards.
    state.register_job(task_id, message.chat.id, status.id, "uploadam-stage", work)
    try:
        def _dl_prog(_cur, _tot):
            if state.is_cancelled(task_id):
                raise state.CancelledError("cancelled by user")
        path = client.download_media(reply, file_name=os.path.join(work, ""), progress=_dl_prog)
        if state.is_cancelled(task_id):
            raise state.CancelledError("cancelled by user")   # path would be a partial file
        if not path:
            return safe_edit(client, message.chat.id, status.id, "❌ Couldn't download that file.")
        name = os.path.basename(path)
        size = os.path.getsize(path)

        safe_edit(client, message.chat.id, status.id,
                  f"⬆️ Uploading <code>{esc(name)}</code> ({fmtsz(size)}) to Drive "
                  f"as a temporary copy…")
        try:
            info = drive.upload_file_full(path, task_id=task_id, chat_id=message.chat.id,
                                          make_public=False)
        except state.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"upload.am bridge: Drive staging failed: {e}")
            return safe_edit(client, message.chat.id, status.id,
                             f"❌ Drive staging failed: <code>{esc(str(e)[:220])}</code>\n"
                             f"Nothing was sent to upload.am.")
        if not info:
            return safe_edit(client, message.chat.id, status.id,
                             "❌ Drive upload failed — nothing was sent to upload.am.")
        if info.get("api") == "rclone":
            return safe_edit(client, message.chat.id, status.id,
                             "❌ This chat's cloud target is an rclone remote, which can't "
                             "issue a public link. Switch to Drive in /settings.")
        fid = info["id"]
        acct = state.get_drive_account(message.chat.id)

        if drive.make_public_file(fid, public=True, account=acct) is not True:
            drive.delete_file(fid, account=acct)
            return safe_edit(client, message.chat.id, status.id,
                             "❌ Couldn't make the Drive copy public, so upload.am can't "
                             "reach it. Copy deleted.")

        # Direct-download URL, not the /view page: upload.am must receive the
        # bytes, and the view page is HTML. The drive.google.com/uc form
        # serves a virus-scan warning PAGE for larger files; the
        # usercontent host with confirm=t serves the bytes directly.
        url = f"https://drive.usercontent.google.com/download?id={fid}&export=download&confirm=t"
        safe_edit(client, message.chat.id, status.id,
                  f"📤 Asking upload.am to fetch <code>{esc(name[:60])}</code> from the "
                  f"temporary Drive copy…")
        return _start_fetch(client, message, url, name, status, bridge=(fid, name))
    except state.CancelledError:
        safe_edit(client, message.chat.id, status.id, "🛑 Cancelled.")
    finally:
        state.drop_job(task_id)
        shutil.rmtree(work, ignore_errors=True)


def _auth(_, __, m: Message):
    return bool(m.from_user) and state.is_authorized(m.from_user.id)


Authorized = filters.create(_auth)


@app.on_message(filters.command("ua") & Authorized)
@guarded
def cmd_ua(client, message):
    if not KEYS.configured():
        return message.reply_text(
            "⚠️ No upload.am token configured. Get one at upload.am → Account → API, "
            "then add <code>UA_TOKENS=ua_live_…</code> to .env "
            "(comma-separated for several accounts).")

    parts = (message.text or message.caption or "").split(maxsplit=1)
    url = parts[1].strip() if len(parts) > 1 else ""
    if url.lower().startswith(("del ", "rm ", "delete ")):
        uid = url.split(maxsplit=1)[1].strip()
        ok = _delete_ua_file(uid)
        return message.reply_text(f"🗑 Deleted <code>{esc(uid)}</code>." if ok else f"❌ Couldn't delete <code>{esc(uid)}</code>.")
    reply = message.reply_to_message
    if not url and not reply and message.media:
        reply = message          # `/ua` typed as the caption of the file itself
    if not url and reply:
        if reply.media or reply.document:
            # upload.am only fetches URLs, so a Telegram file has to be given a
            # URL first. Drive is the bridge: upload privately, publish for the
            # fetch, then delete the copy once upload.am has it (or re-private
            # it on failure). Without this the file could never get there.
            return _bridge_via_drive(client, message, reply)
        found = config.URL_RE.search(reply.text or reply.caption or "")
        url = trim_url_tail(found.group(0)) if found else ""
    if not url.startswith(("http://", "https://")):
        return message.reply_text(
            "🔗 <code>/ua &lt;direct file URL&gt;</code> — upload.am fetches the URL "
            "into your account, so nothing is downloaded to this server.\n"
            "The URL must start the download itself, not open a web page.\n\n"
            "Replying to a video or file also works: I'll stage it through Drive "
            "for upload.am and clean up afterwards.\n"
            "<code>/ua del &lt;id&gt;</code> deletes a file (see <code>/ualist</code>).")

    name_hint = os.path.basename(urlparse(url).path) or url
    status = message.reply_text(f"📤 Asking upload.am to fetch <code>{esc(name_hint[:60])}</code>…")
    return _start_fetch(client, message, url, name_hint, status)


def _ualist_render():
    """(text, markup-or-None) for /ualist and its refresh after a delete:
    newest files across ALL tokens, one 🗑 button per file."""
    files = _all_root_files()[:10]
    if not files:
        return "📂 Nothing in any upload.am account root yet.", None
    lines = ["📂 <b>upload.am — newest in root (all accounts)</b>"]
    rows = []
    for f in files:
        name, size, link = _describe(f)
        lines.append(f"• [#{f.get('_acct', '?')}] <a href=\"{link}\">{esc(name)}</a> — {fmtsz(size)}")
        if f.get("uuid"):
            rows.append([InlineKeyboardButton(
                f"🗑 #{f.get('_acct', '?')} {name[:28]}",
                callback_data=f"uadel:{f.get('_fp', '')}:{f['uuid']}")])
    lines.append("\n<i>Free plan: files are deleted 30 days after the last download.</i>")
    return "\n".join(lines), (InlineKeyboardMarkup(rows) if rows else None)


@app.on_message(filters.command("ualist") & Authorized)
@guarded
def cmd_ualist(client, message):
    if not KEYS.configured():
        return message.reply_text("⚠️ No upload.am token configured (<code>UA_TOKENS</code>).")
    text, kb = _ualist_render()
    message.reply_text(text, reply_markup=kb, disable_web_page_preview=True)


@app.on_callback_query(filters.regex(r"^uadel:"))
@guarded
def cb_ua_delete(client, cq):
    parts = cq.data.split(":", 2)
    if len(parts) < 3:
        return cq.answer("Bad button.", show_alert=True)
    _, fp, uid = parts
    ok = _delete_ua_file(uid, fp or None)
    cq.answer("🗑 Deleted." if ok else "❌ Couldn't delete that file.", show_alert=not ok)
    if ok:
        text, kb = _ualist_render()
        safe_edit(client, cq.message.chat.id, cq.message.id, text, reply_markup=kb)
