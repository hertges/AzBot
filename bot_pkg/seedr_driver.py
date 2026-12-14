"""Multi-account Seedr cloud torrent driver (HTTPS-only, works on blocked-P2P hosts).

Tokens are stored in data/seedr_tokens.json (0o600) and mirrored to Drive
(AzBotData/seedr_tokens.json) so a one-time /seedrlogin survives restarts.
Optional env SEEDR_TOKENS=base64_1,base64_2 is also loaded as read-only accounts.
"""
import json
import os
import re
import threading
import time

from . import config, state, datastore, log

logger = log.get(__name__)

TOKENS_FILE = os.path.join(config.DATA_DIR, "seedr_tokens.json")
_lock = threading.Lock()


def _import_seedrcc():
    try:
        from seedrcc import Seedr, Token
        return Seedr, Token
    except ImportError as e:
        raise RuntimeError("seedrcc is not installed — add seedrcc to requirements.txt") from e


def _load_file():
    try:
        with open(TOKENS_FILE, encoding="utf-8") as fh:
            d = json.load(fh)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_file(data):
    tmp = TOKENS_FILE + ".tmp"
    os.makedirs(os.path.dirname(tmp), exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    try:
        with open(TOKENS_FILE, "rb") as fh, open(tmp, "rb") as tfh:
            unchanged = fh.read() == tfh.read()
    except OSError:
        unchanged = False
    os.replace(tmp, TOKENS_FILE)
    try:
        os.chmod(TOKENS_FILE, 0o600)
    except OSError:
        pass
    if unchanged:
        return                      # identical content — no Drive upload
    try:
        threading.Thread(
            target=datastore.push_datafile,
            args=(TOKENS_FILE, "seedr_tokens.json"),
            daemon=True,
        ).start()
    except Exception:
        pass


def all_accounts():
    """Returns {name: token_str} combining Drive-backed file + SEEDR_TOKENS env."""
    out = {}
    raw_env = os.environ.get("SEEDR_TOKENS", "").strip()
    if raw_env:
        for i, tok in enumerate(
            [t.strip() for t in raw_env.replace("\n", ",").split(",") if t.strip()], 1
        ):
            out[f"env{i}"] = tok
    with _lock:
        for k, v in _load_file().items():
            if isinstance(v, str) and v.strip():
                out[k] = v.strip()
    return out


def enabled():
    return bool(all_accounts())


def list_account_names():
    return sorted(all_accounts().keys())


def is_saved_account(name):
    with _lock:
        return name in _load_file()


def save_account(name, token_obj):
    # Never persist (and never mirror to Drive) a token that can't log in:
    # a refresh/login that ended with an empty access_token used to overwrite
    # a good saved account with junk and push that junk to AzBotData/.
    if not getattr(token_obj, "access_token", None) and not isinstance(token_obj, str):
        raise RuntimeError("Seedr gave an empty access_token — nothing was saved.")
    safe = re.sub(r"[^a-z0-9_-]", "", (name or "").lower()) or f"acc{int(time.time()) % 10000}"
    b64 = token_obj.to_base64() if hasattr(token_obj, "to_base64") else str(token_obj)
    with _lock:
        d = _load_file()
        d[safe] = b64
        _save_file(d)
    logger.info(f"seedr: saved account '{safe}'")
    return safe


def remove_account(name):
    with _lock:
        d = _load_file()
        if name not in d:
            return False
        del d[name]
        _save_file(d)
    logger.info(f"seedr: removed account '{name}'")
    return True


def _client_for(name):
    Seedr, Token = _import_seedrcc()
    accts = all_accounts()
    tok_str = accts.get(name)
    if not tok_str:
        raise RuntimeError(f"Unknown Seedr account: {name}")
    tok = Token.from_base64(tok_str) if not tok_str.lstrip().startswith("{") else Token.from_json(tok_str)

    def _on_refresh(new_tok):
        if is_saved_account(name) and getattr(new_tok, "access_token", None):
            try:
                save_account(name, new_tok)
            except Exception as e:
                logger.warning(f"seedr: not saving refreshed token for '{name}': {e}")

    c = Seedr(token=tok, on_token_refresh=_on_refresh)
    # If the token lacks an access_token or it became invalid/empty, refresh now
    if not tok.access_token:
        try:
            c.refresh_token()
        except Exception as e:
            logger.warning(f"seedr: initial token refresh for '{name}' failed: {e}")
    return c


# ── Device-code login (one-time per account) ──────────────────────────────
def _code_field(codes, key, default=None):
    v = getattr(codes, key, None)
    if v is None and isinstance(codes, dict):
        v = codes.get(key)
    return v or default


def start_device_login():
    Seedr, _ = _import_seedrcc()
    codes = Seedr.get_device_code()
    return {
        "device_code": _code_field(codes, "device_code"),
        "user_code": _code_field(codes, "user_code"),
        "verification_url": _code_field(codes, "verification_url", "https://www.seedr.cc/devices"),
    }


class SeedrPending(RuntimeError):
    """The device code hasn't been approved on seedr.cc yet (keep waiting)."""


def finish_device_login(device_code, name, wait=0):
    """Exchanges an approved device code for a token and saves the account.

    ONE direct request to Seedr's authorize endpoint (seedrcc's own
    from_device_code() + refresh_token() fired it twice per tap, and a code
    can be consumed by the first call), with every answer interpreted:
    pending → SeedrPending (optionally polled for `wait` seconds), real
    errors → their text, success → verified + saved.
    """
    import requests
    Seedr, Token = _import_seedrcc()
    deadline = time.time() + max(0, wait)
    data, last = {}, ""
    while True:
        r = requests.get("https://www.seedr.cc/api/device/authorize",
                         params={"device_code": device_code, "client_id": "seedr_xbmc"},
                         timeout=20)
        try:
            data = r.json() if r.content else {}
        except ValueError:
            data = {}
        if isinstance(data, dict) and data.get("access_token"):
            break
        err = ""
        if isinstance(data, dict):
            err = str(data.get("error") or data.get("error_description") or "")
        last = err or f"HTTP {r.status_code}, no access_token in reply"
        raw = str(data)[:160] if data else f"HTTP {r.status_code} (empty body)"
        logger.info(f"seedr authorize reply: {raw}")
        low = last.lower()
        pending = (not err) or "pending" in low or "slow_down" in low
        if not pending:
            raise RuntimeError(f"Seedr refused the code: {last}. Run /seedrlogin again for a fresh code.")
        if time.time() >= deadline:
            detail = "returned an empty token" if (isinstance(data, dict) and data.get("access_token") == "") else raw
            raise SeedrPending(
                "Seedr hasn't approved this code yet (" + detail + ") — open seedr.cc/devices "
                "(logged in to the account you want), enter the code exactly as shown, then tap "
                "the button again. If Seedr's device endpoint stays stuck, use "
                "/seedrlogin email password name instead.")
        time.sleep(3)
    tok = Token(access_token=data["access_token"],
                refresh_token=data.get("refresh_token"), device_code=device_code)
    with Seedr(token=tok) as client:
        client.list_contents()           # verify the token really works
        return save_account(name, client.token)


def password_login(username, password, name):
    Seedr, _ = _import_seedrcc()
    with Seedr.from_password(username, password) as client:
        if not getattr(client.token, "access_token", None):
            raise RuntimeError("Seedr login succeeded but returned an empty access_token.")
        client.list_contents()
        return save_account(name, client.token)


def token_login(token_str, name):
    Seedr, Token = _import_seedrcc()
    raw = (token_str or "").strip()
    if raw.startswith("{"):
        tok = Token.from_json(raw)
    else:
        try:
            tok = Token.from_base64(raw)
        except Exception:
            tok = Token(access_token=raw)
    with Seedr(token=tok) as client:
        client.list_contents()
        return save_account(name, client.token)


# ── Account inspection & file management ──────────────────────────────────
def _as_dict(obj):
    if isinstance(obj, dict):
        return obj
    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    if hasattr(obj, "__dict__"):
        return dict(obj.__dict__)
    return {}


def list_contents(name, folder_id=None):
    """Returns {space_used, space_max, folders, files, transfers} for one account."""
    with _client_for(name) as c:
        res = _as_dict(c.list_contents(folder_id) if folder_id else c.list_contents())
    return {
        "space_used": int(res.get("space_used") or 0),
        "space_max": int(res.get("space_max") or 0),
        "folders": [_as_dict(x) for x in (res.get("folders") or [])],
        "files": [_as_dict(x) for x in (res.get("files") or [])],
        "transfers": [_as_dict(x) for x in (res.get("transfers") or res.get("torrents") or [])],
    }


def fetch_file_url(name, file_id):
    with _client_for(name) as c:
        res = _as_dict(c.fetch_file(str(file_id)))
    return res.get("url"), res.get("name") or f"file_{file_id}"


def fetch_folder_archive_url(name, folder_id):
    with _client_for(name) as c:
        res = _as_dict(c.create_archive(str(folder_id)))
    return res.get("archive_url") or res.get("url")


def delete_item(name, kind, item_id):
    with _client_for(name) as c:
        item_id = str(item_id)
        if kind == "file":
            c.delete_file(item_id)
        elif kind == "folder":
            c.delete_folder(item_id)
        elif kind == "torrent":
            c.delete_torrent(item_id)
        else:
            raise ValueError(f"Unknown Seedr item kind: {kind}")
    return True


def pick_best_account():
    """Pick the Seedr account with the most free space."""
    best_name, best_free = None, -1
    for name in list_account_names():
        try:
            info = list_contents(name)
            free = max(0, info["space_max"] - info["space_used"])
            if free > best_free:
                best_name, best_free = name, free
        except Exception as e:
            logger.warning(f"seedr: skipping account '{name}': {e}")
    return best_name, best_free


# ── Cloud torrent runner (HTTPS port 443) ─────────────────────────────────
def download_via_seedr(client, chat_id, msg_id, url, task_id, task_dir,
                       progress_edit_fn, cancel_kb_fn):
    """Submit magnet/.torrent URL to Seedr, poll until complete, download files
    via HTTPS into task_dir, and delete the temporary Seedr folder afterwards."""
    from . import engine
    from .utils import bar, fmtsz, esc

    acct, free_b = pick_best_account()
    if not acct:
        raise RuntimeError("No working Seedr accounts available — run /seedrlogin first.")

    with _client_for(acct) as c:
        before = list_contents(acct)
        before_folders = {str(f.get("id")) for f in before["folders"]}
        before_files = {str(f.get("folder_file_id") or f.get("id")) for f in before["files"]}

        progress_edit_fn(
            f"🌱 <b>Seedr [{esc(acct)}]</b> — submitting torrent…\n"
            f"💾 Free: <code>{fmtsz(free_b)}</code>",
            force=True,
        )
        _u = url.strip()
        add_res = _as_dict(c.add_torrent(magnet_link=_u) if _u.startswith("magnet:") else c.add_torrent(torrent_file=_u))
        if add_res.get("error"):
            raise RuntimeError(f"Seedr rejected torrent: {add_res.get('error')}")
        tid = str(add_res.get("user_torrent_id") or add_res.get("id") or "")

        created_folder_id = None
        created_file_ids = []
        try:
            # 1) Poll Seedr cloud transfer until finished
            deadline = time.time() + 1800
            while time.time() < deadline:
                if state.is_cancelled(task_id):
                    if tid:
                        try:
                            c.delete_torrent(tid)
                        except Exception:
                            pass
                    raise state.CancelledError("cancelled by user")
                cur = list_contents(acct)
                active = [t for t in cur["transfers"] if not tid or str(t.get("id")) == tid]
                if active:
                    t = active[0]
                    pct = float(t.get("progress") or 0)
                    tname = t.get("name") or "torrent"
                    tsize = int(t.get("size") or 0)
                    progress_edit_fn(
                        f"🌱 <b>Seedr [{esc(acct)}]</b> — cloud fetching…\n"
                        f"📄 <code>{esc(str(tname)[:80])}</code>\n"
                        f"{bar(pct, 100)}\n"
                        f"📦 <code>{fmtsz(tsize)}</code>" if tsize else
                        f"🌱 <b>Seedr [{esc(acct)}]</b> — cloud fetching…\n{bar(pct, 100)}",
                    )
                    time.sleep(4)
                    continue

                # Transfer finished — locate new folder or root files
                new_folders = [f for f in cur["folders"] if str(f.get("id")) not in before_folders]
                new_files = [f for f in cur["files"] if str(f.get("folder_file_id") or f.get("id")) not in before_files]
                if new_folders or new_files:
                    if new_folders:
                        created_folder_id = str(new_folders[0].get("id"))
                    created_file_ids = [str(f.get("folder_file_id") or f.get("id")) for f in new_files]
                    break
                time.sleep(3)
            else:
                raise RuntimeError("Seedr cloud transfer timed out (30m)")

            # 2) Recursively collect all direct file IDs to download via HTTPS
            to_download = []
            if created_folder_id:
                stack = [created_folder_id]
                while stack:
                    fid = stack.pop()
                    sub = list_contents(acct, folder_id=fid)
                    for sf in sub["folders"]:
                        stack.append(str(sf.get("id")))
                    for f in sub["files"]:
                        to_download.append(str(f.get("folder_file_id") or f.get("id")))
            to_download.extend(created_file_ids)
            if not to_download:
                raise RuntimeError("Seedr finished but produced no downloadable files")

            # 3) Download each file over standard HTTPS (port 443)
            for idx, file_id in enumerate(to_download, 1):
                if state.is_cancelled(task_id):
                    raise state.CancelledError("cancelled by user")
                dl_url, fname = fetch_file_url(acct, file_id)
                if not dl_url:
                    continue
                engine.download_direct(
                    dl_url, chat_id, msg_id, task_id, client, task_dir,
                    label=f"🌱 Seedr [{acct}] ({idx}/{len(to_download)}) — {fname}",
                )
        finally:
            # Clean up Seedr cloud space immediately so the 2 GB quota stays free
            if created_folder_id:
                try:
                    c.delete_folder(created_folder_id)
                except Exception as e:
                    logger.warning(f"seedr: cleanup folder {created_folder_id} failed: {e}")
            for fid in created_file_ids:
                try:
                    c.delete_file(fid)
                except Exception:
                    pass
