import os
import threading

from . import config, state, log

logger = log.get(__name__)

CancelledError = state.CancelledError

# ── Multi-account support ────────────────────────────────────────────────
# Accounts are defined in env (see config._parse_drive_accounts). Each chat
# picks one via /settings; every API call here takes the account name so
# concurrent chats can use different accounts safely.
_srv_cache = {}
_srv_lock = threading.Lock()
_tok_cache = {}   # account_name -> (access_token, expires_at_ts)
_tok_lock = threading.Lock()

def escape_q(val):
    """Escape backslashes and single quotes for Google Drive API search queries."""
    return str(val).replace("\\", "\\\\").replace("'", "\\'")

def enabled():
    from . import rclone_driver
    return bool(config.DRIVE_ACCOUNTS) or rclone_driver.available()

# ONE process-wide lock around every googleapiclient call: the shared
# service object's httplib2 transport is NOT thread-safe — concurrent
# requests from IG-archive workers + datastore mirrors corrupted the heap
# ("free(): corrupted unsorted chunks") and killed the container twice on
# Sevalla. Serializing all Drive API traffic trades a little throughput
# for not dying mid-job.
_api_lock = threading.RLock()


def get_access_token(account=None, force_refresh=False):
    """Returns a fresh OAuth2 Bearer access token for `account` (cached
    in memory until 120s before expiry). Used by high-speed Drive
    downloads (aria2c / requests streaming) instead of slow httplib2."""
    import time as _t
    name = account or state.DEFAULT_ACCOUNT or next(iter(config.DRIVE_ACCOUNTS), None)
    if not name or name not in config.DRIVE_ACCOUNTS:
        return None
    now = _t.time()
    if not force_refresh:
        with _tok_lock:
            cached = _tok_cache.get(name)
            if cached and cached[1] - 120 > now:
                return cached[0]
    import requests as _rq
    a = config.DRIVE_ACCOUNTS[name]
    r = _rq.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": a["client_id"],
            "client_secret": a["client_secret"],
            "refresh_token": a["refresh_token"],
            "grant_type": "refresh_token",
        },
        timeout=(15, 25),
    )
    r.raise_for_status()
    d = r.json()
    tok = d.get("access_token")
    if not tok:
        raise RuntimeError(f"OAuth refresh returned no access_token for {name}")
    exp = now + int(d.get("expires_in") or 3600)
    with _tok_lock:
        _tok_cache[name] = (tok, exp)
    return tok


def copy_file(file_id, rename=None, folder=None, chat_id=None, account=None,
              orig_name=None, parent_id=None):
    """Server-side Drive-to-Drive copy (0 bytes local bandwidth/disk,
    finishes in <1s). Returns {"id", "link", "name", "size", "public"} or None."""
    acct = account or state.get_drive_account(chat_id)
    srv = get_service(acct)
    if not srv:
        return None
    meta = {}
    if rename:
        base = orig_name or ""
        ext = os.path.splitext(base)[1]
        rn = rename.strip()
        if ext and not rn.lower().endswith(ext.lower()):
            rn += ext
        meta["name"] = rn
    if parent_id:
        meta["parents"] = [parent_id]
    elif folder:
        pid = ensure_folder(folder, chat_id=chat_id, account=acct)
        if pid:
            meta["parents"] = [pid]
    elif config.DRIVE_FOLDER_ID:
        meta["parents"] = [config.DRIVE_FOLDER_ID]
    with _api_lock:
        resp = srv.files().copy(
            fileId=file_id,
            body=meta,
            supportsAllDrives=True,
            fields="id, name, size, webViewLink, permissions(id,type)",
        ).execute()
    link = resp.get("webViewLink") or f"https://drive.google.com/file/d/{resp['id']}/view"
    logger.info(f"Drive[{acct}] server-side copy done — {file_id} -> {link}")
    return {
        "id": resp["id"],
        "name": resp.get("name") or meta.get("name") or orig_name or "file",
        "size": int(resp.get("size") or 0),
        "link": link,
        "public": is_public(resp),
    }


def _find_or_create_child_folder(srv, name, parent_id):
    """Find or create a single child folder inside parent_id (thread-safe)."""
    with _api_lock:
        safe = escape_q(name)
        q = (f"name = '{safe}' and mimeType = 'application/vnd.google-apps.folder' "
             f"and '{parent_id}' in parents and trashed = false")
        res = srv.files().list(
            q=q, fields="files(id, webViewLink)", pageSize=1,
            supportsAllDrives=True, includeItemsFromAllDrives=True,
        ).execute()
        files = res.get("files", [])
        if files:
            fid = files[0]["id"]
            link = files[0].get("webViewLink") or f"https://drive.google.com/drive/folders/{fid}"
            return fid, link
        meta = {"name": name, "mimeType": "application/vnd.google-apps.folder",
                "parents": [parent_id]}
        resp = srv.files().create(
            body=meta, fields="id, webViewLink", supportsAllDrives=True,
        ).execute()
        fid = resp["id"]
        link = resp.get("webViewLink") or f"https://drive.google.com/drive/folders/{fid}"
        return fid, link


def copy_folder_recursive(src_folder_id, src_folder_name=None, folder=None,
                          rename=None, chat_id=None, account=None,
                          src_account=None, task_id=None, progress_cb=None,
                          fallback_dir=None):
    """Recursively mirror a Google Drive folder preserving its EXACT subfolder
    hierarchy in the destination Drive.

    Uses server-side files().copy per file (0 bytes local transfer, <1s/file),
    and seamlessly falls back to download_file_content + upload_file_full into
    the exact destination subfolder if Google refuses server-side copy for an
    individual file (e.g. restricted cross-account share or Google-native export).

    Returns {"id", "name", "link", "copied", "folders", "bytes", "errors"}."""
    dest_acct = account or state.get_drive_account(chat_id)
    read_acct = src_account or dest_acct
    srv = get_service(dest_acct)
    if not srv:
        raise RuntimeError("Destination Google Drive account is not configured")

    root_parent = _root_id(chat_id)
    if folder:
        pid = ensure_folder(folder, chat_id=chat_id, account=dest_acct)
        if pid:
            root_parent = pid

    top_name = (rename or src_folder_name or "folder").strip() or "folder"
    dest_root_id, dest_root_link = _find_or_create_child_folder(srv, top_name, root_parent)

    stats = {
        "id": dest_root_id,
        "name": top_name,
        "link": dest_root_link,
        "copied": 0,
        "folders": 1,
        "bytes": 0,
        "errors": [],
    }
    FOLDER_MIME = "application/vnd.google-apps.folder"
    SHORTCUT_MIME = "application/vnd.google-apps.shortcut"

    def _walk(src_fid, dst_fid, rel_prefix="", depth=0):
        if depth > 16:
            return
        if task_id and state.is_cancelled(task_id):
            raise CancelledError("folder mirror cancelled by user")
        children = list_folder_any(src_fid, account=read_acct)
        for item in children:
            if task_id and state.is_cancelled(task_id):
                raise CancelledError("folder mirror cancelled by user")
            itype = item.get("mimeType") or ""
            iname = (item.get("name") or item.get("id") or "item").strip()
            iid = item["id"]
            if itype == SHORTCUT_MIME:
                continue
            if itype == FOLDER_MIME:
                sub_dst_id, _ = _find_or_create_child_folder(srv, iname, dst_fid)
                stats["folders"] += 1
                sub_rel = f"{rel_prefix}/{iname}" if rel_prefix else iname
                _walk(iid, sub_dst_id, sub_rel, depth + 1)
            else:
                fsize = int(item.get("size") or 0)
                try:
                    cinfo = copy_file(
                        iid, parent_id=dst_fid, chat_id=chat_id,
                        account=dest_acct, orig_name=iname,
                    )
                    stats["copied"] += 1
                    stats["bytes"] += int((cinfo or {}).get("size") or fsize)
                    if progress_cb:
                        progress_cb(stats["copied"], stats["bytes"], iname)
                except CancelledError:
                    raise
                except Exception as ce:
                    # Fallback: download locally and upload into exact dst_fid
                    if fallback_dir:
                        logger.info(
                            f"[{task_id}] server-side copy failed for {iname} ({ce}) "
                            f"— falling back to download+upload"
                        )
                        from .utils import safe_filename
                        os.makedirs(fallback_dir, exist_ok=True)
                        tmp_fp = os.path.join(fallback_dir, safe_filename(iname, iid))
                        try:
                            actual_fp = download_file_content(
                                iid, tmp_fp, task_id=task_id,
                                mime_type=itype, account=read_acct,
                            )
                            uinfo = upload_file_full(
                                actual_fp, task_id=task_id, chat_id=chat_id,
                                account=dest_acct, parent_id=dst_fid,
                            )
                            if uinfo:
                                stats["copied"] += 1
                                stats["bytes"] += os.path.getsize(actual_fp)
                                if progress_cb:
                                    progress_cb(stats["copied"], stats["bytes"], os.path.basename(actual_fp))
                            else:
                                stats["errors"].append(f"{iname}: upload returned nothing")
                        except CancelledError:
                            raise
                        except Exception as fe:
                            stats["errors"].append(f"{iname}: {fe}")
                        finally:
                            for _p in (tmp_fp, locals().get("actual_fp")):
                                try:
                                    if _p and os.path.exists(_p):
                                        os.remove(_p)
                                except OSError:
                                    pass
                    else:
                        stats["errors"].append(f"{iname}: {ce}")

    _walk(src_folder_id, dest_root_id)
    logger.info(
        f"Drive[{dest_acct}] folder mirror done — {src_folder_id} -> {dest_root_link} "
        f"({stats['copied']} files, {stats['folders']} folders, {len(stats['errors'])} errors)"
    )
    return stats


def get_service(account=None):
    """Returns a Drive service bound to THIS thread. Each worker thread gets
    its own service instance (httplib2 objects must never be shared across
    threads); creation and refresh are serialized by _api_lock."""
    name = account or state.DEFAULT_ACCOUNT or next(iter(config.DRIVE_ACCOUNTS), None)
    if not name or name not in config.DRIVE_ACCOUNTS:
        return None
    key = (name, threading.get_ident())
    with _srv_lock:
        cached = _srv_cache.get(key)
        if cached is not None:
            return cached
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.http import build_http
    from google_auth_httplib2 import AuthorizedHttp
    with _api_lock:
        a = config.DRIVE_ACCOUNTS[name]
        creds = Credentials(
            token=None, refresh_token=a["refresh_token"],
            token_uri="https://oauth2.googleapis.com/token",
            client_id=a["client_id"], client_secret=a["client_secret"],
            scopes=["https://www.googleapis.com/auth/drive"],
        )
        # CRITICAL: build via googleapiclient's own build_http(), NOT a bare
        # httplib2.Http(timeout=300). build_http() removes 308 from
        # httplib2's redirect codes — Drive's resumable protocol answers
        # every chunk with 308 "Resume Incomplete" (no Location header),
        # and with 308 left in the redirect set httplib2 raises
        # "Redirected but the response is missing a Location: header" on
        # EVERY chunk (the systematic upload failure). A 300s socket
        # timeout ceiling is then layered on top to kill true dead hangs.
        http = AuthorizedHttp(creds, build_http())
        http.timeout = 60
        srv = build("drive", "v3", http=http, static_discovery=False,
                    cache_discovery=False)
    with _srv_lock:
        _srv_cache[key] = srv
    return srv


def api_locked():
    """Context manager: serialize any multi-call Drive API sequence."""
    class _Ctx:
        def __enter__(self):
            _api_lock.acquire()
            return self

        def __exit__(self, *exc):
            _api_lock.release()
            return False
    return _Ctx()

def _with_retry(fn, attempts=3):
    """Retries a READ-ONLY Drive API closure on transport failures (broken
    pipe / connection reset / timeout / redirect glitch on a stale
    keep-alive socket — the '[Errno 32] Broken pipe' the /drive browser
    hit). Each attempt calls fn() which re-fetches the service; a failed
    attempt clears the whole service cache so the next attempt builds
    FRESH connections. Never used for uploads (those are resumable and
    retry internally)."""
    import time as _t
    import httplib2 as _h2
    last = None
    for i in range(attempts):
        try:
            return fn()
        except (BrokenPipeError, ConnectionError, TimeoutError, OSError,
                _h2.HttpLib2Error) as e:
            last = e
            logger.warning(f"Drive transport error (attempt {i + 1}/{attempts}): {e}")
            with _srv_lock:
                _srv_cache.clear()
            _t.sleep(1 + i)
    raise last


def _root_id(chat_id):
    """Uploads go to the chat's chosen account root (or DRIVE_FOLDER_ID if set)."""
    return config.DRIVE_FOLDER_ID or "root"

def _resolve_folder(srv, name, parent_id, create=True):
    """Finds (or creates) folder `name` inside parent_id. `name` may contain
    slashes ("Instagram/user/posts") — each level is resolved/created in
    order. Returns final folder id."""
    with _api_lock:
        node = parent_id
        for level in name.split("/"):
            level = level.strip()
            if not level:
                continue
            safe = level.replace("\\", "\\\\").replace("'", "\\'")
            q = (f"name = '{safe}' and mimeType = 'application/vnd.google-apps.folder' "
                 f"and '{node}' in parents and trashed = false")
            res = srv.files().list(q=q, fields="files(id)", pageSize=1).execute()
            files = res.get("files", [])
            if files:
                node = files[0]["id"]
                continue
            if not create:
                return None
            meta = {"name": level, "mimeType": "application/vnd.google-apps.folder",
                    "parents": [node]}
            node = srv.files().create(body=meta, fields="id").execute()["id"]
        return node

def ensure_folder(name, chat_id=None, account=None):
    """Returns the id of Drive folder `name` for this chat's account,
    creating it inside the root if it doesn't exist. None on failure."""
    srv = get_service(account or state.get_drive_account(chat_id))
    if not srv:
        return None
    try:
        return _resolve_folder(srv, name, _root_id(chat_id), create=True)
    except Exception as e:
        logger.warning(f"ensure_folder('{name}') failed: {e}")
        return None

def _find_file(srv, name):
    with _api_lock:
        safe_name = escape_q(name)
        q = f"name = '{safe_name}' and trashed = false"
        res = srv.files().list(q=q, fields="files(id, name)", pageSize=1).execute()
        files = res.get("files", [])
        return files[0]["id"] if files else None

def download_named_file(name, dest_path):
    """Downloads a Drive file by name to dest_path.
    Returns True if found and downloaded, False if it doesn't exist yet."""
    with _api_lock:
        srv = get_service()
        if not srv:
            return False
        from googleapiclient.http import MediaIoBaseDownload
        fid = _find_file(srv, name)
        if not fid:
            return False
        request = srv.files().get_media(fileId=fid)
        with open(dest_path, "wb") as fh:
            downloader = MediaIoBaseDownload(fh, request)
            done = False
            while not done:
                _, done = downloader.next_chunk()
        return True

def upload_named_file(name, local_path):
    """Uploads/overwrites a Drive file by name."""
    with _api_lock:
        srv = get_service()
        if not srv:
            return None
        from googleapiclient.http import MediaFileUpload
        fid = _find_file(srv, name)
        media = MediaFileUpload(local_path, resumable=False)
        if fid:
            srv.files().update(fileId=fid, media_body=media).execute()
            return fid
        meta = {"name": name}
        resp = srv.files().create(body=meta, media_body=media, fields="id").execute()
        return resp["id"]

def list_files(query_extra=None, page_size=20, account=None):
    """Lists files at the configured root level."""
    with _api_lock:
        srv = get_service(account)
        if not srv:
            return None
        q_parts = ["trashed = false"]
        if config.DRIVE_FOLDER_ID:
            q_parts.append(f"'{config.DRIVE_FOLDER_ID}' in parents")
        if query_extra:
            q_parts.append(query_extra)
        q = " and ".join(q_parts)
        res = srv.files().list(
            q=q, fields="files(id, name, mimeType, size, webViewLink)",
            pageSize=page_size, orderBy="modifiedTime desc",
        ).execute()
        return res.get("files", [])

def search_files(name_contains, page_size=20, account=None):
    safe = escape_q(name_contains)
    return list_files(query_extra=f"name contains '{safe}'", page_size=page_size, account=account)

# Drive uploads: process-wide semaphore (see config.DRIVE_UPLOAD_CONCURRENCY).
# googleapiclient's httplib2 transport is not reliably thread-safe under
# concurrent resumable uploads (observed heap corruption "free(): corrupted
# unsorted chunks" on Sevalla when an IG archive and a settings mirror
# uploaded simultaneously). Default 1 = strictly serial; the download side
# keeps running regardless, so a not-yet-uploaded backlog accumulates on
# disk until each file's turn (deleted the moment ITS upload completes).
_INHERIT_UNSUPPORTED = False
_UPLOAD_SEMA = threading.Semaphore(max(1, config.DRIVE_UPLOAD_CONCURRENCY))


def upload_file(fpath, progress_cb=None, task_id=None, rename=None, folder=None,
                chat_id=None, account=None, make_public=False, parent_id=None):
    """Uploads fpath; returns webViewLink or None (see upload_file_full)."""
    info = upload_file_full(fpath, progress_cb=progress_cb, task_id=task_id,
                            rename=rename, folder=folder, chat_id=chat_id,
                            account=account, make_public=make_public, parent_id=parent_id)
    return info["link"] if info else None


def upload_file_full(fpath, progress_cb=None, task_id=None, rename=None,
                     folder=None, chat_id=None, account=None, make_public=False, parent_id=None):
    """Serialized wrapper: DRIVE_UPLOAD_CONCURRENCY uploads at a time, with
    automatic retries on transport-level failures (httplib2's
    'Redirected but the response is missing a Location: header' glitch,
    broken pipes, resets). The impl resumes resumable sessions in-place;
    this outer loop rebuilds the session from scratch as a last resort."""
    # Route to rclone multi-cloud when the chat selected an rclone remote
    # (and no explicit Drive account was given).
    if chat_id is not None and not account:
        from . import state, rclone_driver
        kind, target_name = state.get_cloud_target(chat_id)
        if kind == "rclone":
            return rclone_driver.upload_file_full(
                fpath, target_name, progress_cb=progress_cb,
                task_id=task_id, rename=rename, folder=folder,
            )
    import time as _t
    import httplib2 as _h2
    last = None
    for attempt in range(3):
        try:
            with _UPLOAD_SEMA:
                return _upload_file_full_impl(fpath, progress_cb=progress_cb, task_id=task_id,
                                              rename=rename, folder=folder, chat_id=chat_id,
                                              account=account, make_public=make_public, parent_id=parent_id)
        except (BrokenPipeError, ConnectionError, TimeoutError, OSError,
                _h2.HttpLib2Error) as e:
            last = e
            logger.warning(f"Drive upload transport error (attempt {attempt + 1}/3): {e}")
            with _srv_lock:
                _srv_cache.clear()   # force a fresh transport next attempt
            _t.sleep(2)
        except Exception:
            raise
    raise last


# Uploads land PRIVATE: no permissions row is created, so the file is readable
# only by the Drive account itself until someone taps 🌐 Make public on the
# result card. A link-only file shouldn't be world-readable just because it
# exists.
def _upload_file_full_impl(fpath, progress_cb=None, task_id=None, rename=None,
                           folder=None, chat_id=None, account=None, make_public=False, parent_id=None):
    """Uploads fpath to the chat's chosen Drive account.

    rename  — final file NAME; extension is preserved from fpath unless the
              caller already included one ("extension won't be touched" rule:
              we only REPLACE the basename).
    folder  — "#folder" tag target: created inside the root on demand, file
              goes there instead of the root.
    Returns {"id", "link"} or None."""
    from googleapiclient.http import MediaFileUpload
    acct = account or state.get_drive_account(chat_id)
    srv = get_service(acct)
    if not srv:
        return None
    logger.info(f"Drive[{acct}] upload starting — {fpath}")

    base = os.path.basename(fpath)
    ext = os.path.splitext(base)[1]
    if rename:
        # Extension is NEVER replaced by the requested name: if |name lacks
        # the file's real extension we append it; if the user already typed
        # the same extension we don't double it. A dotted name like "my.v2"
        # still keeps the true ".mp4".
        rename = rename.strip()
        if ext and not rename.lower().endswith(ext.lower()):
            rename = rename + ext
        name = rename
    else:
        # Exact source filename — no stripping/mangling.
        name = base

    meta = {"name": name}
    if parent_id:
        meta["parents"] = [parent_id]
    elif folder:
        pid = ensure_folder(folder, chat_id=chat_id, account=acct)
        if pid:
            meta["parents"] = [pid]
    elif config.DRIVE_FOLDER_ID:
        meta["parents"] = [config.DRIVE_FOLDER_ID]
    # NOTE: do NOT send "inheritedPermissionsDisabled" in the create body.
    # Google only accepts it from an ORGANIZER of a shared drive; on a normal
    # My Drive / shared-folder account the resumable-session request is
    # rejected with 403 "insufficientFilePermissions" — which broke EVERY
    # upload (/m, /ua, /zm …). Privacy is applied best-effort AFTER the
    # upload instead (see below), and can never fail the upload itself.

    media = MediaFileUpload(fpath, chunksize=4 * 1024 * 1024, resumable=True)
    req = srv.files().create(body=meta, media_body=media,
                             fields="id, webViewLink, permissions(id,type)")
    response = None
    import time as _t
    import httplib2 as _h2
    transport_fails = 0
    while response is None:
        if task_id and state.is_cancelled(task_id):
            logger.info(f"[{task_id}] Drive upload cancelled by user")
            raise CancelledError("drive upload cancelled by user")
        # next_chunk holds the socket for up to a 16MB chunk — hold the API
        # lock across the whole resumable loop so no other thread touches
        # this service's transport mid-request.
        with _api_lock:
            try:
                status, response = req.next_chunk(num_retries=3)
            except (_h2.HttpLib2Error, ConnectionError, TimeoutError, OSError) as e:
                # Transient glitch on a chunk POST (e.g. httplib2's
                # "Redirected but the response is missing a Location: header"
                # when Google answers a 308 oddly, or a stale socket). The
                # resumable protocol resumes from the last ACKNOWLEDGED byte
                # — nothing is re-uploaded. Cap at 6; beyond that the outer
                # upload_file_full retry rebuilds the session from scratch.
                transport_fails += 1
                if transport_fails > 6:
                    raise
                logger.warning(f"Drive upload transport glitch #{transport_fails} ({e}) "
                               f"— resuming resumable session")
                _t.sleep(2 * transport_fails)
                continue
        if status and progress_cb:
            progress_cb(int(status.resumable_progress), int(status.total_size or 0))
    _pub_ok = False
    if make_public:
        try:
            with _api_lock:
                srv.permissions().create(fileId=response["id"],
                                         body={"role": "reader", "type": "anyone"}).execute()
            _pub_ok = True
        except Exception as e:
            logger.warning(f"Drive permission set failed for {response.get('id')}: {e}")
    _now_public = _pub_ok or is_public(response)
    global _INHERIT_UNSUPPORTED
    if not make_public and _now_public and not _INHERIT_UNSUPPORTED:
        # The parent folder is shared "anyone" and the file inherited it —
        # try to cut inheritance (works where the account may; silently
        # skipped otherwise, and the card then honestly shows 🔒 Make private).
        try:
            with _api_lock:
                srv.files().update(fileId=response["id"],
                                   body={"inheritedPermissionsDisabled": True},
                                   supportsAllDrives=True).execute()
            _now_public = False
        except Exception as e:
            # Normal on My Drive / editor-only shared folders. Remember it so the
            # remaining files of a batch don't each burn a failing API call.
            _INHERIT_UNSUPPORTED = True
            logger.info("Drive: this account can't cut inherited sharing (parent folder is "
                        "shared) — files keep the folder's access; use 🔒 Make private per file")
    link = response.get("webViewLink") or f"https://drive.google.com/file/d/{response['id']}/view"
    logger.info(f"Drive[{acct}] upload done — {fpath} -> {link}")
    return {"id": response["id"], "link": link, "public": _now_public}

def delete_file(file_id, account=None):
    with _api_lock:
        srv = get_service(account)
        if not srv:
            return False
        srv.files().delete(fileId=file_id).execute()
        logger.info(f"Drive file deleted: {file_id}")
        return True

def rename_file(file_id, new_name, account=None):
    with _api_lock:
        srv = get_service(account)
        if not srv:
            return False
        srv.files().update(fileId=file_id, body={"name": new_name}).execute()
        logger.info(f"Drive file {file_id} renamed to '{new_name}'")
        return True

def is_public(info):
    """True when a get_file() result is shared 'anyone with the link'."""
    return any(p.get("type") == "anyone" for p in (info or {}).get("permissions") or [])


def make_public_file(file_id, public=True, account=None):
    """Toggle link sharing on a Drive file/folder — the 🌐/🔒 button.

    public=True  → create the anyone/reader permission (idempotent; Drive
                   answers 200 with the existing one if already shared).
    public=False → drop every anyone/domain permission, so only the owner,
                   explicitly shared people, and the bot's account can open it.
    Returns the resulting state (True public / False private) or None on failure.
    """
    with _api_lock:
        srv = get_service(account)
        if not srv:
            return None
        try:
            if public:
                srv.permissions().create(fileId=file_id,
                                         body={"role": "reader", "type": "anyone"}).execute()
                logger.info(f"Drive file {file_id} is now public")
                return True
            # Stop FUTURE inheritance first, then drop direct anyone/domain
            # grants. A permission whose details are ALL inherited=True
            # comes from the parent — deleting it directly isn't possible
            # (and now inheritance is disabled, it no longer applies).
            try:
                srv.files().update(
                    fileId=file_id,
                    body={"inheritedPermissionsDisabled": True},
                    supportsAllDrives=True,
                ).execute()
            except Exception:
                pass
            perms = srv.permissions().list(
                fileId=file_id, fields="permissions(id,type,permissionDetails)").execute().get("permissions", [])
            for p in perms:
                if p.get("type") not in ("anyone", "domain"):
                    continue
                _details = p.get("permissionDetails") or []
                if _details and all(d.get("inherited") for d in _details):
                    continue
                srv.permissions().delete(fileId=file_id, permissionId=p["id"]).execute()
            logger.info(f"Drive file {file_id} is now private")
            return False
        except Exception as e:
            logger.warning(f"Drive sharing toggle failed for {file_id}: {e}")
            return None


def get_file(file_id, account=None):
    with _api_lock:
        srv = get_service(account)
        if not srv:
            return None
        try:
            return srv.files().get(
                fileId=file_id,
                fields="id, name, size, webViewLink, mimeType, permissions(id,type)",
            ).execute()
        except Exception as e:
            logger.warning(f"Drive get_file failed for {file_id}: {e}")
            return None

def list_folder_full(folder_id, max_total=10000, account=None):
    """Fetches every item directly inside folder_id (files AND subfolders),
    paginating internally. The UI slices this client-side rather than
    chaining Drive's own pageToken, since that only supports stepping
    forward — client-side slicing lets the browser jump to any page
    directly and supports real folder navigation with a back button."""
    def once():
        with _api_lock:
            srv = get_service(account)
            if not srv:
                return []
            q = f"'{folder_id}' in parents and trashed = false"
            files, page_token = [], None
            while True:
                res = srv.files().list(
                    q=q, fields="nextPageToken, files(id, name, mimeType, size, webViewLink)",
                    pageSize=200, orderBy="folder,name_natural", pageToken=page_token,
                ).execute()
                files.extend(res.get("files", []))
                page_token = res.get("nextPageToken")
                if not page_token or len(files) >= max_total:
                    break
            return files[:max_total]
    return _with_retry(once)

def create_folder(name, parent_id, account=None):
    with _api_lock:
        srv = get_service(account)
        if not srv:
            return None
        meta = {"name": name, "mimeType": "application/vnd.google-apps.folder", "parents": [parent_id]}
        resp = srv.files().create(body=meta, fields="id").execute()
        return resp.get("id")

def _candidate_accounts(preferred=None):
    names = []
    for n in (preferred, state.DEFAULT_ACCOUNT, *config.DRIVE_ACCOUNTS.keys()):
        if n and n in config.DRIVE_ACCOUNTS and n not in names:
            names.append(n)
    return names

def get_file_any(file_id, account=None):
    """Like get_file, but works for shared/public links and tries the
    chat's preferred Drive account first, falling back across other
    configured Drive accounts. Attaches '_account' to the returned dict."""
    accts = _candidate_accounts(account)
    if not accts:
        return None
    for acct in accts:
        srv = get_service(acct)
        if not srv:
            continue
        try:
            with _api_lock:
                info = srv.files().get(
                    fileId=file_id, fields="id, name, size, webViewLink, mimeType",
                    supportsAllDrives=True,
                ).execute()
            if isinstance(info, dict):
                info["_account"] = acct
            return info
        except Exception as e:
            logger.warning(f"Drive get_file_any[{acct}] failed for {file_id}: {e}")
    return None

def list_folder_any(folder_id, max_total=20000, account=None):
    """Like list_folder_full, but for a shared folder that isn't ours."""
    def once():
        with _api_lock:
            srv = get_service(account)
            if not srv:
                return []
            q = f"'{folder_id}' in parents and trashed = false"
            files, page_token = [], None
            while True:
                res = srv.files().list(
                    q=q, fields="nextPageToken, files(id, name, mimeType, size, webViewLink)",
                    pageSize=200, orderBy="folder,name_natural", pageToken=page_token,
                    supportsAllDrives=True, includeItemsFromAllDrives=True,
                ).execute()
                files.extend(res.get("files", []))
                page_token = res.get("nextPageToken")
                if not page_token or len(files) >= max_total:
                    break
            return files[:max_total]
    return _with_retry(once)

def download_file_content(file_id, dest_path, task_id=None, mime_type=None, progress_cb=None, account=None):
    """Downloads a Drive file's actual bytes to dest_path via the API
    (using our own OAuth credentials — much more reliable than yt-dlp's
    anonymous GoogleDrive extractor, which frequently 400s on ordinary
    shared links). Google-native docs (Sheets/Docs/Slides) get exported
    to a normal file format instead, since they have no raw bytes.

    ATOMIC DELIVERY: bytes land in dest_path + ".part" and are renamed
    into place only when the download is complete. MediaIoBaseDownload
    writes in large (50MB) chunks with multi-second gaps between them —
    without this, a LiveDispatcher watching the folder "2s untouched"
    check would grab the HALF-DOWNLOADED file and upload it: the striped
    uploader then hit FILE_PART_INVALID on short reads at the growing
    EOF, and the delivered partial MP4 had no readable metadata (moov
    not yet written) — hence "100MB video with no thumbnail". The
    ".part" suffix is already in LiveDispatcher's SKIP_SUFFIXES."""
    # NOTE: the global lock is held only for setup and per-chunk
    # below — holding it for the whole multi-GB fetch used to serialize
    # ALL other Drive traffic (browser, uploads) behind one download.
    import shutil as _shutil
    import subprocess as _sp
    import time as _t
    import requests as _rq

    acct_name = account or state.DEFAULT_ACCOUNT or next(iter(config.DRIVE_ACCOUNTS), None)
    if not acct_name or acct_name not in config.DRIVE_ACCOUNTS:
        raise RuntimeError("Drive isn't configured")

    export_map = {
        "application/vnd.google-apps.document": ("application/pdf", ".pdf"),
        "application/vnd.google-apps.spreadsheet": (
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", ".xlsx"),
        "application/vnd.google-apps.presentation": (
            "application/vnd.openxmlformats-officedocument.presentationml.presentation", ".pptx"),
    }
    is_export = mime_type in export_map
    if is_export:
        export_mime, ext = export_map[mime_type]
        if not dest_path.endswith(ext):
            dest_path += ext

    partial = dest_path + ".part"
    os.makedirs(os.path.dirname(dest_path) or ".", exist_ok=True)

    # ── Fast Path A: Multi-connection aria2c for regular Drive files ──
    # MediaIoBaseDownload (httplib2 sequential 4MB range requests) stalls
    # around ~200 KB/s. aria2c with 8 parallel connections & Bearer token
    # fed via stdin (--input-file=- so token never leaks in /proc/cmdline)
    # achieves full line speed with minimal RAM.
    if not is_export and _shutil.which("aria2c"):
        try:
            tok = get_access_token(acct_name)
            dl_url = f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media&supportsAllDrives=true&acknowledgeAbuse=true"
            part_dir = os.path.dirname(partial) or "."
            part_name = os.path.basename(partial)
            inp = f"{dl_url}\n  header=Authorization: Bearer {tok}\n  out={part_name}\n"
            proc = _sp.Popen(
                [
                    "aria2c", "-x", "8", "-s", "8", "-k", "1M",
                    "--summary-interval=1", "--file-allocation=none",
                    "--allow-overwrite=true", "--auto-file-renaming=false",
                    "--connect-timeout=20", "--timeout=45", "--max-tries=4",
                    "-d", part_dir, "--input-file=-",
                ],
                stdin=_sp.PIPE, stdout=_sp.PIPE, stderr=_sp.STDOUT,
                universal_newlines=True, bufsize=1, start_new_session=True,
            )
            if task_id:
                state.attach_proc(task_id, proc)
            try:
                proc.stdin.write(inp)
                proc.stdin.close()
            except OSError:
                pass
            from . import engine as _eng
            _aria_saw_prog = [False]
            _aria_stop = threading.Event()
            if progress_cb:
                # Fallback poller in case aria2c buffers summary output on a non-TTY pipe
                def _poll_part():
                    while not _aria_stop.wait(2.0):
                        if _aria_saw_prog[0]:
                            return
                        if task_id and state.is_cancelled(task_id):
                            return
                        try:
                            if os.path.exists(partial):
                                progress_cb(os.path.getsize(partial), 0)
                        except Exception:
                            pass
                threading.Thread(target=_poll_part, daemon=True, name="az-drv-dlmon").start()
            try:
                for line in iter(proc.stdout.readline, ""):
                    if task_id and state.is_cancelled(task_id):
                        proc.terminate()
                        raise state.CancelledError("cancelled by user")
                    if progress_cb:
                        m = _eng.ARIA2_PROGRESS_RE.search(line)
                        if m:
                            try:
                                done_b = int(_eng._parse_aria2_size(m.group(1)))
                                tot_b = int(_eng._parse_aria2_size(m.group(2)))
                                _aria_saw_prog[0] = True
                                progress_cb(done_b, tot_b)
                            except Exception:
                                pass
            finally:
                _aria_stop.set()
            proc.wait()
            if task_id and state.is_cancelled(task_id):
                raise state.CancelledError("cancelled by user")
            if proc.returncode == 0 and os.path.exists(partial) and os.path.getsize(partial) > 0:
                os.replace(partial, dest_path)
                return dest_path
            logger.warning(f"Drive aria2c exited {proc.returncode} for {file_id} — falling back to requests stream")
        except state.CancelledError:
            try:
                os.remove(partial)
            except OSError:
                pass
            raise
        except Exception as e:
            logger.warning(f"Drive aria2c path failed ({e}) — falling back to requests stream")
        for _rm in (partial, partial + ".aria2"):
            try:
                if os.path.exists(_rm):
                    os.remove(_rm)
            except OSError:
                pass

    # ── Fast Path B: Continuous requests streaming (urllib3 keep-alive) ──
    # Much faster than httplib2 MediaIoBaseDownload and handles both regular
    # media and Google Docs/Sheets/Slides exports smoothly in 1MB chunks.
    try:
        for attempt in range(2):
            tok = get_access_token(acct_name, force_refresh=(attempt > 0))
            if is_export:
                from urllib.parse import quote as _quote
                dl_url = f"https://www.googleapis.com/drive/v3/files/{file_id}/export?mimeType={_quote(export_mime, safe='')}"
            else:
                dl_url = f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media&supportsAllDrives=true&acknowledgeAbuse=true"
            with _rq.get(dl_url, headers={"Authorization": f"Bearer {tok}"}, stream=True, timeout=(20, 60)) as r:
                if r.status_code == 401 and attempt == 0:
                    continue
                r.raise_for_status()
                tot_b = int(r.headers.get("content-length") or 0)
                done_b = 0
                with open(partial, "wb") as fh:
                    for chunk in r.iter_content(chunk_size=1024 * 1024):
                        if task_id and state.is_cancelled(task_id):
                            raise state.CancelledError("cancelled by user")
                        if not chunk:
                            continue
                        fh.write(chunk)
                        done_b += len(chunk)
                        if progress_cb:
                            try:
                                progress_cb(done_b, tot_b)
                            except Exception:
                                pass
                os.replace(partial, dest_path)
                return dest_path
    except BaseException:
        try:
            os.remove(partial)
        except OSError:
            pass
        raise
    return dest_path
