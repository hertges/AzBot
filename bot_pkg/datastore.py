"""Drive-backed persistence for bot data — settings.json and Instagram
index ledgers live inside ONE Drive folder (default "AzBotData"):

    AzBotData/
      settings.json
      indexes/<user>.<type>.txt      (flat — no chat subfolder)

The local copies under data/ are the working set (fast, offline-safe);
every change is mirrored up to Drive, and missing local pieces are pulled
down on demand. All transfers are tiny text files — negligible RAM.

Everything is stored on the FIRST configured Drive account (bot-level
storage, not the per-chat upload choice). If Drive isn't configured or is
unreachable, local operation continues untouched.
"""
import os, threading

from . import config, log
# v15 bug: this import was missing entirely while five call sites used
# `drive.api_locked()` / `drive.get_service(...)` — every datastore push/
# pull raised NameError. Safe here: datastore is only imported lazily at
# runtime (or during handler registration), never during state/config boot.
from . import drive

logger = log.get(__name__)

DATA_FOLDER_NAME = os.environ.get("DATA_DRIVE_FOLDER", "AzBotData").strip() or "AzBotData"

_folder_ids = {}          # rel-path -> folder id cache (process lifetime)
_lock = threading.Lock()


def _account():
    return next(iter(config.DRIVE_ACCOUNTS), None)


def _folder_by_name(srv, name, parent_id):
    safe = drive.escape_q(name)   # module-level drive import (see top) — no local re-import here
    with drive.api_locked():
        q = (f"name = '{safe}' and mimeType = 'application/vnd.google-apps.folder' "
             f"and '{parent_id}' in parents and trashed = false")
        res = srv.files().list(q=q, fields="files(id)", pageSize=1).execute()
        files = res.get("files", [])
        if files:
            return files[0]["id"]
        meta = {"name": name, "mimeType": "application/vnd.google-apps.folder",
                "parents": [parent_id]}
        return srv.files().create(body=meta, fields="id").execute()["id"]


def _ensure_path(rel_dir):
    """resolves-or-creates 'indexes/42'-style nested folders. Returns folder
    id or None. Cached so repeat pushes don't hit the API."""
    root = config.DRIVE_FOLDER_ID or "root"
    key = f"{root}|{rel_dir}"
    with _lock:
        if key in _folder_ids:
            return _folder_ids[key]
    try:
        srv = drive.get_service(_account())
        if not srv:
            return None
        cur = root
        for part in [DATA_FOLDER_NAME] + [p for p in rel_dir.split("/") if p]:
            cur = _folder_by_name(srv, part, cur)
        with _lock:
            _folder_ids[key] = cur
        return cur
    except Exception as e:
        logger.warning(f"datastore: ensure_path('{rel_dir}') failed: {e}")
        return None


_upload_lock = threading.Lock()

def _upload(local_path, rel_path):
    """PUT local file at rel_path ('settings.json', 'indexes/42/u.t.txt').
    Serialized: concurrent resumable uploads from the LiveDispatcher pool
    plus datastore mirrors were hitting googleapiclient's httplib2 stack
    simultaneously — that native path is where the heap corruption
    (free(): corrupted unsorted chunks) was observed."""
    with _upload_lock:
        return _upload_inner(local_path, rel_path)


def _upload_inner(local_path, rel_path):
    with drive.api_locked():
        try:
            srv = drive.get_service(_account())
            if not srv:
                return False
            from googleapiclient.http import MediaFileUpload
            d = os.path.dirname(rel_path)
            pid = _ensure_path(d) if d else _ensure_path("")
            if not pid:
                return False
            # overwrite if a file with this name already exists in that folder
            safe = drive.escape_q(os.path.basename(rel_path))
            q = (f"name = '{safe}' and '{pid}' in parents and trashed = false")
            res = srv.files().list(q=q, fields="files(id)", pageSize=1).execute()
            existing = res.get("files", [])
            media = MediaFileUpload(local_path, resumable=False)
            if existing:
                srv.files().update(fileId=existing[0]["id"], media_body=media).execute()
            else:
                srv.files().create(body={"name": os.path.basename(rel_path), "parents": [pid]},
                                   media_body=media, fields="id").execute()
            logger.info(f"datastore: pushed {rel_path}")
            return True
        except Exception as e:
            logger.warning(f"datastore: push {rel_path} failed: {e}")
            return False


def _download_by_id(file_id, local_path, label=None):
    """GET a file directly by Drive file_id into local_path (skips the
    extra files().list lookup). Atomic via .part + os.replace."""
    try:
        with drive.api_locked():
            srv = drive.get_service(_account())
            if not srv:
                return False
            from googleapiclient.http import MediaIoBaseDownload
            request = srv.files().get_media(fileId=file_id)
            os.makedirs(os.path.dirname(local_path) or ".", exist_ok=True)
            tmp = local_path + ".part"
            with open(tmp, "wb") as fh:
                downloader = MediaIoBaseDownload(fh, request)
                done = False
                while not done:
                    _, done = downloader.next_chunk(num_retries=2)
            os.replace(tmp, local_path)
            return True
    except Exception as e:
        logger.warning(f"datastore: pull {label or file_id} failed: {e}")
        return False


def _list_folder_items(folder_id):
    """Returns {name: (file_id, mimeType)} for all non-trashed children."""
    out = {}
    try:
        with drive.api_locked():
            srv = drive.get_service(_account())
            if not srv or not folder_id:
                return out
            q = f"'{folder_id}' in parents and trashed = false"
            token = None
            while True:
                res = srv.files().list(
                    q=q,
                    fields="nextPageToken, files(id, name, mimeType)",
                    pageSize=500,
                    pageToken=token,
                ).execute()
                for f in res.get("files", []):
                    out[f["name"]] = (f["id"], f.get("mimeType", ""))
                token = res.get("nextPageToken")
                if not token:
                    break
    except Exception as e:
        logger.warning(f"datastore: list_folder_items({folder_id}) failed: {e}")
    return out


def _download(remote_name, folder_id, local_path):
    """GET a file by name from folder_id into local_path. Returns True if
    found+written. Serialized like every other datastore access (the
    shared-service heap invariant) and ATOMIC: a concurrent reader must
    never parse a half-written settings/users file."""
    try:
        with drive.api_locked():
            srv = drive.get_service(_account())
            if not srv:
                return False
            safe = drive.escape_q(remote_name)
            q = f"name = '{safe}' and '{folder_id}' in parents and trashed = false"
            res = srv.files().list(q=q, fields="files(id)", pageSize=1).execute()
            files = res.get("files", [])
            if not files:
                return False
            fid = files[0]["id"]
        return _download_by_id(fid, local_path, label=remote_name)
    except Exception as e:
        logger.warning(f"datastore: pull {remote_name} failed: {e}")
        return False


# ── public API ────────────────────────────────────────────────────────────

def push_index(chat_id, username, archive_type):
    """Mirror the local index ledger up to Drive (fire-and-forget friendly;
    cheap enough to call inline too). chat_id is unused (flat index space)
    but kept in the signature for compatibility."""
    p = None
    try:
        from . import state as _state
        p = _state.index_path(chat_id, username, archive_type)
    except Exception:
        return False
    if not p or not os.path.exists(p):
        return False
    rel = f"indexes/{os.path.basename(p)}"
    return push_datafile(p, rel)


def pull_index(chat_id, username, archive_type, local_path):
    """Ensure local_path exists, downloading the Drive copy if missing.
    Returns True if a remote copy was pulled."""
    if os.path.exists(local_path):
        return False
    folder = _ensure_path("indexes")
    if not folder:
        return False
    ok = _download(os.path.basename(local_path), folder, local_path)
    if ok:
        logger.info(f"datastore: pulled index {username}.{archive_type}")
    return ok


def delete_remote_index(chat_id, basename):
    """Best-effort removal of indexes/<basename> from Drive."""
    try:
        with drive.api_locked():
            srv = drive.get_service(_account())
            folder = _ensure_path("indexes")
            if not srv or not folder:
                return False
            safe = drive.escape_q(basename)
            q = f"name = '{safe}' and '{folder}' in parents and trashed = false"
            res = srv.files().list(q=q, fields="files(id)", pageSize=10).execute()
            n = 0
            for f in res.get("files", []):
                try:
                    srv.files().delete(fileId=f["id"]).execute()
                    n += 1
                except Exception:
                    pass
            return n > 0
    except Exception as e:
        logger.warning(f"datastore: delete_remote_index failed: {e}")
        return False


_settings_timer = None
_settings_timer_lock = threading.Lock()


def push_settings():
    """Upload settings.json into AzBotData/. Called (async) after every save."""
    return _upload(config.SETTINGS_FILE, "settings.json")


def push_settings_debounced(delay=2.0):
    """Coalesce rapid settings changes (e.g. multiple /settings taps) into
    a single Drive upload instead of N back-to-back uploads."""
    global _settings_timer
    with _settings_timer_lock:
        if _settings_timer is not None:
            _settings_timer.cancel()
        _settings_timer = threading.Timer(delay, push_settings)
        _settings_timer.daemon = True
        _settings_timer.start()


def pull_settings_if_missing():
    """Boot-time restore: only when there's no local settings.json yet."""
    if os.path.exists(config.SETTINGS_FILE):
        return False
    folder = _ensure_path("")
    if not folder:
        return False
    ok = _download("settings.json", folder, config.SETTINGS_FILE)
    if ok:
        logger.info("datastore: restored settings.json from Drive")
    return ok


# ── generic small-file persistence (cookies / users / oauth overrides) ──

def push_datafile(local_path, rel_path):
    """Push any small support file (cookies/<n>.txt, users.json,
    overrides.json) into AzBotData/. Best-effort."""
    if not local_path or not os.path.exists(local_path):
        return False
    return _upload(local_path, rel_path)


def pull_datafile(rel_path, local_path):
    """Download AzBotData/<rel_path> into local_path if missing locally.
    Returns True if pulled."""
    if os.path.exists(local_path):
        return False
    d = os.path.dirname(rel_path)
    folder = _ensure_path(d) if d else _ensure_path("")
    if not folder:
        return False
    ok = _download(os.path.basename(rel_path), folder, local_path)
    if ok:
        logger.info(f"datastore: restored {rel_path}")
    return ok


def list_remote_files(rel_dir):
    """[filename, ...] inside AzBotData/<rel_dir>/ ([] on any failure)."""
    with drive.api_locked():
        try:
            srv = drive.get_service(_account())
            folder = _ensure_path(rel_dir)
            if not srv or not folder:
                return []
            q = f"'{folder}' in parents and trashed = false"
            res = srv.files().list(q=q, fields="files(name)", pageSize=200).execute()
            return [f["name"] for f in res.get("files", [])]
        except Exception as e:
            logger.warning(f"datastore: list_remote_files({rel_dir}) failed: {e}")
            return []


def delete_remote_datafile(rel_path):
    """Best-effort removal of one file from the datastore."""
    with drive.api_locked():
        try:
            srv = drive.get_service(_account())
            d = os.path.dirname(rel_path)
            folder = _ensure_path(d) if d else _ensure_path("")
            if not srv or not folder:
                return False
            safe = drive.escape_q(os.path.basename(rel_path))
            q = f"name = '{safe}' and '{folder}' in parents and trashed = false"
            res = srv.files().list(q=q, fields="files(id)", pageSize=5).execute()
            n = 0
            for f in res.get("files", []):
                try:
                    srv.files().delete(fileId=f["id"]).execute()
                    n += 1
                except Exception:
                    pass
            return n > 0
        except Exception as e:
            logger.warning(f"datastore: delete {rel_path} failed: {e}")
            return False


def restore_all_local():
    """Boot-time: pull down every missing local piece from AzBotData/ —
    settings.json, users.json, overrides.json, seedr_tokens.json, rclone.conf,
    cookies/*.txt, indexes/*.txt. Batch lists folders once for maximum speed."""
    pulled = []
    root_folder = _ensure_path("")
    if not root_folder:
        return pulled

    root_items = _list_folder_items(root_folder)
    # 1. Root-level data files
    data_files = [
        ("settings.json", config.SETTINGS_FILE, "settings"),
        ("users.json", config.USERS_FILE, "users"),
        ("overrides.json", OVERRIDES_PATH(), "overrides"),
        ("seedr_tokens.json", os.path.join(config.DATA_DIR, "seedr_tokens.json"), "seedr_tokens"),
        ("rclone.conf", os.path.join(config.DATA_DIR, "rclone.conf"), "rclone_conf"),
        ("gallery-dl.conf", config.GDL_CONFIG_FILE, "gallery_dl_conf"),
        ("ig_dm.json", os.path.join(config.DATA_DIR, "ig_dm.json"), "ig_dm"),
        ("ig_token.json", os.path.join(config.DATA_DIR, "ig_token.json"), "ig_token"),
        ("proxies.json", os.path.join(config.DATA_DIR, "proxies.json"), "proxies"),
    ]
    for rname, lpath, tag in data_files:
        if not os.path.exists(lpath) and rname in root_items:
            fid, _ = root_items[rname]
            if _download_by_id(fid, lpath, label=rname):
                pulled.append(tag)

    # 2. Cookies folder (reuse folder ID from root_items if present)
    cookies_folder = root_items.get("cookies", (None, ""))[0]
    if cookies_folder:
        os.makedirs(config.COOKIES_DIR, exist_ok=True)
        cookie_items = _list_folder_items(cookies_folder)
        for cname, (cfid, _) in cookie_items.items():
            lpath = os.path.join(config.COOKIES_DIR, cname)
            if not os.path.exists(lpath):
                if _download_by_id(cfid, lpath, label=f"cookies/{cname}"):
                    pulled.append(f"cookie:{cname}")

    # 3. Indexes folder — sync missing ledgers in a background thread so bot
    # startup isn't blocked when there are many index files; individual
    # runs also pull on-demand via state.ig_index_exists / list_ig_indexes.
    indexes_folder = root_items.get("indexes", (None, ""))[0]
    if indexes_folder:
        def _bg_restore_indexes(fid=indexes_folder):
            os.makedirs(config.INDEX_DIR, exist_ok=True)
            index_items = _list_folder_items(fid)
            n = 0
            for iname, (ifid, _) in index_items.items():
                if not iname.endswith(".txt"):
                    continue
                lpath = os.path.join(config.INDEX_DIR, iname)
                if not os.path.exists(lpath):
                    if _download_by_id(ifid, lpath, label=f"indexes/{iname}"):
                        n += 1
            if n:
                logger.info(f"datastore: background-restored {n} index file(s)")
        threading.Thread(target=_bg_restore_indexes, daemon=True).start()

    if pulled:
        logger.info(f"datastore: restored from Drive: {', '.join(pulled)}")
    return pulled


def OVERRIDES_PATH():
    return os.path.join(config.DATA_DIR, "overrides.json")
