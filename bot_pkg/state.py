import os, json, re, threading, shutil, time, queue, uuid, contextlib, tempfile

from . import config, log

logger = log.get(__name__)

class CancelledError(Exception):
    """Raised anywhere in a job's pipeline — download, subprocess, upload —
    once the user has hit Stop / run /cancel. Central definition so every
    stage can raise/catch the same type."""
    pass

def _load_json(path, default):
    try:
        if os.path.exists(path):
            with open(path) as f:
                return json.load(f)
    except Exception:
        pass
    return default

def _save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)

_settings = _load_json(config.SETTINGS_FILE, {})
_allowed_users = set(_load_json(config.USERS_FILE, [config.ADMIN_ID] if config.ADMIN_ID else []))
_lock = threading.Lock()
_nav_lock = threading.Lock()

def reload_from_disk():
    """Reload persisted settings/users in-place without invalidating module-level
    locks, ACTIVE_JOBS, or task_queue references."""
    global DEFAULT_ACCOUNT
    new_settings = _load_json(config.SETTINGS_FILE, {})
    new_users = set(_load_json(config.USERS_FILE, [config.ADMIN_ID] if config.ADMIN_ID else []))
    with _lock:
        _settings.clear()
        if isinstance(new_settings, dict):
            _settings.update(new_settings)
        _allowed_users.clear()
        _allowed_users.update(new_users)
    if not DEFAULT_ACCOUNT or DEFAULT_ACCOUNT not in config.DRIVE_ACCOUNTS:
        DEFAULT_ACCOUNT = next(iter(config.DRIVE_ACCOUNTS), None)

def save_settings():
    with _lock:
        _save_json(config.SETTINGS_FILE, _settings)
    # Mirror to Drive (AzBotData/settings.json) — debounced so rapid
    # /settings taps coalesce into a single upload.
    try:
        from . import datastore
        datastore.push_settings_debounced()
    except Exception:
        pass

def save_users():
    with _lock:
        _save_json(config.USERS_FILE, list(_allowed_users))
    # Mirror access control to Drive (AzBotData/users.json).
    try:
        from . import datastore
        import threading as _th
        _th.Thread(target=datastore.push_datafile,
                   args=(config.USERS_FILE, "users.json"), daemon=True).start()
    except Exception:
        pass

def is_authorized(user_id):
    if not config.ADMIN_ID:
        return True
    uid = str(user_id)
    return uid == config.ADMIN_ID or uid in _allowed_users

def allow_user(user_id):
    _allowed_users.add(str(user_id)); save_users()
    logger.info(f"user {user_id} authorized")

def ban_user(user_id):
    _allowed_users.discard(str(user_id)); save_users()
    logger.info(f"user {user_id} banned")

def get_prefs(chat_id):
    key = str(chat_id)
    with _lock:
        p = _settings.setdefault(key, {})
        p.setdefault("active_cookie", "global")
        return p

def set_pref(chat_id, k, v):
    p = get_prefs(chat_id)
    p[k] = v
    save_settings()

def get_autoclean(chat_id):
    return bool(get_prefs(chat_id).get("autoclean", False))

def set_autoclean(chat_id, value):
    set_pref(chat_id, "autoclean", bool(value))

def get_as_document(chat_id):
    return bool(get_prefs(chat_id).get("as_document", False))

def set_as_document(chat_id, value):
    set_pref(chat_id, "as_document", bool(value))

def get_media_group(chat_id):
    """WZML-X MEDIA_GROUP parity: photo albums (≤10 per send) on/off.
    Default ON — one group send replaces ten individual sends."""
    return bool(get_prefs(chat_id).get("media_group", True))

def set_media_group(chat_id, value):
    set_pref(chat_id, "media_group", bool(value))

# ── Telegram split size (multi-part uploads) ──────────────────────────────
def get_split_size_mb(chat_id):
    try:
        val = int(get_prefs(chat_id).get("split_size_mb") or 2000)
    except (TypeError, ValueError):
        val = 2000
    return max(10, min(2000, val))

def set_split_size_mb(chat_id, mb):
    set_pref(chat_id, "split_size_mb", max(10, min(2000, int(mb))))

# ── Torrent engine (aria2c local vs Seedr cloud HTTPS) ────────────────────
def get_torrent_mode(chat_id):
    mode = (get_prefs(chat_id).get("torrent_mode") or "auto").lower()
    return mode if mode in ("auto", "aria2", "seedr") else "auto"

def set_torrent_mode(chat_id, mode):
    if mode not in ("auto", "aria2", "seedr"):
        mode = "auto"
    set_pref(chat_id, "torrent_mode", mode)

# ── Drive account selection (multi-account) ─────────────────────────────
# Accounts themselves come from env (config.DRIVE_ACCOUNTS). Per chat we
# store which one to use; default is the first configured account.
DEFAULT_ACCOUNT = next(iter(config.DRIVE_ACCOUNTS), None)

def get_drive_account(chat_id):
    name = get_prefs(chat_id).get("drive_account")
    if name in config.DRIVE_ACCOUNTS:
        return name
    # Stored/default account is gone (env changed, override removed):
    # fall back to any LIVE account instead of a dead name that every
    # caller maps to None (opaque upload/browser failures).
    name = next(iter(config.DRIVE_ACCOUNTS), None)
    if name:
        set_pref(chat_id, "drive_account", name)
    return name

def set_drive_account(chat_id, name):
    if name not in config.DRIVE_ACCOUNTS:
        return False
    set_pref(chat_id, "drive_account", name)
    invalidate_listing(chat_id)
    reset_drive_nav(chat_id)
    return True   # callers (settings → Drive → account button) test the result


# ── Multi-cloud target (Google Drive API vs rclone remote) ────────────────
def get_cloud_target(chat_id):
    """Returns ('rclone', remote_name) if the chat picked an rclone remote,
    else ('gdrive', account_name)."""
    from . import rclone_driver
    target = get_prefs(chat_id).get("cloud_target", "")
    if target.startswith("rclone:"):
        rem = target.split(":", 1)[1]
        if rem in rclone_driver.list_remotes():
            return ("rclone", rem)
    return ("gdrive", get_drive_account(chat_id))


def set_cloud_target(chat_id, target):
    set_pref(chat_id, "cloud_target", target)


# ── Per-chat auto-rename template (/setname) ─────────────────────────────
def get_name_template(chat_id):
    p = get_prefs(chat_id)
    return {
        "prefix": p.get("name_prefix", ""),
        "suffix": p.get("name_suffix", ""),
        "strip": p.get("name_strip", []),   # list of substrings to strip
    }


def apply_name_template(chat_id, filepath):
    """Applies the chat's prefix, suffix, and strip rules to a file on disk
    (preserving its extension) and returns the new path."""
    tpl = get_name_template(chat_id)
    if not (tpl["prefix"] or tpl["suffix"] or tpl["strip"]):
        return filepath
    d, base = os.path.dirname(filepath), os.path.basename(filepath)
    stem, ext = os.path.splitext(base)
    for word in tpl["strip"]:
        if word:
            stem = stem.replace(word, "")
    stem = re.sub(r"\s{2,}", " ", stem).strip(" -_.") or "file"
    new_stem = f"{tpl['prefix']}{stem}{tpl['suffix']}".strip()
    new_path = os.path.join(d, new_stem[:180] + ext)
    # Never clobber a sibling: two different files can collapse to the same
    # name once words are stripped ("a (1).mp4" / "a.mp4"); os.replace()
    # would silently overwrite one of them.
    if new_path != filepath and os.path.exists(new_path):
        n = 2
        while os.path.exists(os.path.join(d, f"{new_stem[:170]} ({n}){ext}")):
            n += 1
        new_path = os.path.join(d, f"{new_stem[:170]} ({n}){ext}")
    if new_path != filepath:
        try:
            os.replace(filepath, new_path)
            return new_path
        except OSError:
            pass
    return filepath

# ── Instagram index ledger (flat, per user / type) ──────────────────────
# One file per (username, type) under data/indexes/ — gallery-dl's
# --download-archive format (one id per line). Shared across chats on
# purpose: one archive of @user serves everyone. /igindex manages them.
def index_path(chat_id, username, archive_type):
    os.makedirs(config.INDEX_DIR, exist_ok=True)
    safe_u = re.sub(r"[^A-Za-z0-9._-]", "_", username)
    return os.path.join(config.INDEX_DIR, f"{safe_u}.{archive_type}.txt")

def ig_index_exists(chat_id, username, archive_type):
    p = index_path(chat_id, username, archive_type)
    if os.path.exists(p):
        return True
    # Not local — try restoring from the Drive datastore (AzBotData/indexes/…)
    try:
        from . import datastore
        if datastore.pull_index(chat_id, username, archive_type, p):
            return True
    except Exception:
        pass
    return False

def list_ig_indexes():
    """[(username, type), ...] — local ledgers, PLUS any that exist only in
    the Drive datastore (synced down on demand). The local-only listing was
    the /igindex bug: after a redeploy, ledgers that no archive run had
    pulled yet were invisible even though they existed in AzBotData/indexes."""
    out = set()
    if os.path.isdir(config.INDEX_DIR):
        for f in sorted(os.listdir(config.INDEX_DIR)):
            m = re.match(r"^(.+)\.(posts|reels|stories|highlights|tagged)\.txt$", f)
            if m:
                out.add((m.group(1), m.group(2)))
    # pull remote-only ledgers down (pull_index is a no-op when local exists)
    try:
        from . import datastore
        for name in datastore.list_remote_files("indexes"):
            m = re.match(r"^(.+)\.(posts|reels|stories|highlights|tagged)\.txt$", name)
            if not m:
                continue
            u, t = m.group(1), m.group(2)
            if (u, t) not in out:
                datastore.pull_index(None, u, t, index_path(None, u, t))
                out.add((u, t))
    except Exception:
        pass
    return sorted(out)

def delete_ig_index(username=None, archive_type=None):
    """Deletes matching ledgers (local + Drive mirror). All args None → wipe
    every index. Returns count deleted."""
    removed = []
    if os.path.isdir(config.INDEX_DIR):
        for f in os.listdir(config.INDEX_DIR):
            m = re.match(r"^(.+)\.(posts|reels|stories|highlights|tagged)\.txt$", f)
            if not m:
                continue
            u, t = m.group(1), m.group(2)
            if username and re.sub(r"[^A-Za-z0-9._-]", "_", username) != u:
                continue
            if archive_type and t != archive_type:
                continue
            try:
                os.remove(os.path.join(config.INDEX_DIR, f))
                removed.append(f)
            except OSError:
                pass
    # Mirror the deletion into the Drive datastore too.
    try:
        from . import datastore
        for f in removed:
            datastore.delete_remote_index(None, f)
    except Exception:
        pass
    for f in removed:
        logger.info(f"ig index deleted: {f}")
    return len(removed)

def cookie_path(name="global"):
    safe = re.sub(r"[^\w\-]", "_", name)
    return os.path.join(config.COOKIES_DIR, f"{safe}.txt")

def mirror_cookie(name):
    """Push one cookie file to the Drive datastore (best-effort, async)."""
    p = cookie_path(name)
    if not os.path.exists(p):
        return
    try:
        from . import datastore
        import threading as _th
        _th.Thread(target=datastore.push_datafile,
                   args=(p, f"cookies/{os.path.basename(p)}"), daemon=True).start()
    except Exception:
        pass

def unmirror_cookie(name):
    """Remove a cookie file from the Drive datastore (best-effort, async)."""
    try:
        from . import datastore
        safe = re.sub(r"[^\w\-]", "_", name)
        import threading as _th
        _th.Thread(target=datastore.delete_remote_datafile,
                   args=(f"cookies/{safe}.txt",), daemon=True).start()
    except Exception:
        pass

def restore_cookies():
    """Boot-time: pull every cookie from AzBotData/cookies/ that's missing
    locally. Returns count restored."""
    n = 0
    try:
        from . import datastore
        for fname in datastore.list_remote_files("cookies"):
            local = os.path.join(config.COOKIES_DIR, fname)
            if not os.path.exists(local) and datastore.pull_datafile(f"cookies/{fname}", local):
                n += 1
    except Exception as e:
        logger.warning(f"cookie restore skipped: {e}")
    return n

# ── Duplicate-task guard (WZML-X parity: same link ≠ second download) ────
ACTIVE_URLS = {}          # normalized url -> task_id
_urls_lock = threading.Lock()

def register_url(url, task_id):
    key = url.strip()
    with _urls_lock:
        ACTIVE_URLS[key] = task_id

def find_active_url(url):
    with _urls_lock:
        tid = ACTIVE_URLS.get(url.strip())
    return tid

def drop_url_by_task(task_id):
    with _urls_lock:
        for k, v in list(ACTIVE_URLS.items()):
            if v == task_id:
                del ACTIVE_URLS[k]

def list_cookie_profiles():
    if not os.path.isdir(config.COOKIES_DIR):
        return []
    return sorted(os.path.splitext(f)[0] for f in os.listdir(config.COOKIES_DIR) if f.endswith(".txt"))

def _cookie_file_matches_host(path, host):
    """True when Netscape cookie file `path` holds at least one entry for `host`."""
    if not host:
        return False
    host = host.lower().lstrip(".")
    if host.startswith("www."):
        host = host[4:]
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                if line.startswith("#HttpOnly_"):
                    line = line[len("#HttpOnly_"):]
                elif line.startswith("#"):
                    continue
                dom = line.split("\t", 1)[0].strip().lower().lstrip(".")
                if dom and (host == dom or host.endswith("." + dom) or dom.endswith("." + host)):
                    return True
    except OSError:
        pass
    return False

def resolve_cookie_path(chat_id=None, user_id=None, url=None):
    """MLTB-style deterministic + domain-aware Netscape cookies.txt resolver.
    Priority:
      0. If active profile is "off"/"none" -> None
      1. When `url` is supplied: first existing cookie file whose entries
         actually match `url`'s domain (checking active -> user_id ->
         global -> root ./cookies.txt -> all other profiles in data/cookies/),
         so separate YouTube / Instagram / SimpCity cookie files work
         automatically without manual switching.
      2. Fallback MLTB order: active -> <user_id>.txt -> global.txt ->
         repo-root ./cookies.txt -> first profile in data/cookies/.
    Returns an existing non-empty file path or None."""
    active = "global"
    if chat_id is not None:
        active = (get_prefs(chat_id).get("active_cookie") or "global").strip()
    if active.lower() in ("none", "off", "disabled"):
        return None

    primary = []
    if active:
        primary.append(cookie_path(active))
    if user_id is not None:
        primary.append(cookie_path(str(user_id)))
    primary.append(cookie_path("global"))
    if getattr(config, "ROOT_COOKIES_FILE", None):
        primary.append(config.ROOT_COOKIES_FILE)

    all_candidates = list(primary) + [cookie_path(prof) for prof in list_cookie_profiles()]
    existing = []
    seen = set()
    for p in all_candidates:
        if not p or p in seen:
            continue
        seen.add(p)
        try:
            if os.path.isfile(p) and os.path.getsize(p) > 0:
                existing.append(p)
        except OSError:
            continue
    if not existing:
        return None

    if url:
        try:
            from urllib.parse import urlparse
            host = (urlparse(url).hostname or "").lower()
        except Exception:
            host = ""
        if host:
            # Domain aliases so cookies exported from sister domains match automatically
            match_hosts = [host]
            _bare = host[4:] if host.startswith("www.") else host
            _alias_groups = (
                ("youtube.com", "youtu.be", "music.youtube.com"),
                ("simpcity.cr", "simpcity.su"),
                ("x.com", "twitter.com"),
                ("bunkr.cr", "bunkr.sk", "bunkr.si", "bunkr.ac", "bunkr.ph", "bunkrr.su", "bunkrr.ru"),
            )
            for grp in _alias_groups:
                if _bare in grp or any(_bare.endswith("." + g) for g in grp):
                    match_hosts.extend(grp)
            for p in existing:
                if any(_cookie_file_matches_host(p, h) for h in match_hosts):
                    return p

    # Fallback to MLTB priority order
    for p in primary:
        if p in existing:
            return p
    return existing[0] if active == "global" else None

def active_cookie_file(chat_id, user_id=None, url=None):
    return resolve_cookie_path(chat_id=chat_id, user_id=user_id, url=url)

def resolve_gdl_config():
    """Returns data/gallery-dl.conf or repo-root gallery-dl.conf if present."""
    for p in (getattr(config, "GDL_CONFIG_FILE", None), getattr(config, "ROOT_GDL_CONFIG", None)):
        try:
            if p and os.path.isfile(p) and os.path.getsize(p) > 0:
                return p
        except OSError:
            continue
    return None

def bootstrap_cookies():
    """Boot-time MLTB cookie setup: normalize root ./cookies.txt if present,
    and auto-fetch COOKIES_URL / YT_COOKIES_URL into data/cookies/global.txt
    when configured and missing locally."""
    root_ck = getattr(config, "ROOT_COOKIES_FILE", None)
    if root_ck and os.path.isfile(root_ck) and os.path.getsize(root_ck) > 0:
        ok, st = normalize_cookie_file(root_ck)
        if ok:
            logger.info(f"cookies: normalized root cookies.txt ({st['count']} entries)")
    url = getattr(config, "COOKIES_URL", "")
    global_ck = cookie_path("global")
    if url and not os.path.exists(global_ck):
        try:
            import requests as _rq
            r = _rq.get(url, timeout=(15, 30))
            if r.ok and r.text.strip():
                norm, st = normalize_cookie_text(r.text)
                if norm:
                    os.makedirs(config.COOKIES_DIR, exist_ok=True)
                    tmp = global_ck + ".tmp"
                    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
                        fh.write(norm)
                    os.replace(tmp, global_ck)
                    try:
                        os.chmod(global_ck, 0o600)
                    except OSError:
                        pass
                    logger.info(f"cookies: fetched global.txt from COOKIES_URL ({st['count']} entries)")
        except Exception as e:
            logger.warning(f"cookies: COOKIES_URL fetch failed: {e}")


def normalize_cookie_text(raw_text):
    """Normalize Netscape or JSON cookies into strict Mozilla/Netscape format.
    Returns (netscape_text_or_None, stats_dict)."""
    text = (raw_text or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").strip()
    rows = []
    now = int(time.time())
    expired = 0
    domains = set()

    if text.startswith("[") or text.startswith("{"):
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                data = data.get("cookies") or []
            if isinstance(data, list):
                for c in data:
                    if not isinstance(c, dict) or not c.get("domain") or not c.get("name"):
                        continue
                    dom = str(c["domain"]).strip()
                    inc_sub = "TRUE" if dom.startswith(".") else "FALSE"
                    path = str(c.get("path") or "/")
                    sec = "TRUE" if c.get("secure") else "FALSE"
                    try:
                        exp = int(float(c.get("expirationDate", c.get("expiry", 0)) or 0))
                    except (TypeError, ValueError):
                        exp = 0
                    prefix = "#HttpOnly_" if c.get("httpOnly") else ""
                    if exp and exp < now:
                        expired += 1
                    domains.add(dom.lstrip("."))
                    rows.append(
                        f"{prefix}{dom}\t{inc_sub}\t{path}\t{sec}\t{exp}\t"
                        f"{str(c['name']).strip()}\t{str(c.get('value') or '')}"
                    )
        except Exception:
            pass

    if not rows:
        for raw in text.splitlines():
            line = raw.strip()
            if not line:
                continue
            http_only = line.startswith("#HttpOnly_")
            if line.startswith("#") and not http_only:
                continue
            body = line[len("#HttpOnly_"):] if http_only else line
            parts = body.split("\t")
            if len(parts) < 7:
                continue
            dom, inc_sub, path, sec, exp_s, name = parts[:6]
            val = "\t".join(parts[6:])
            dom = dom.strip()
            inc_sub = "TRUE" if inc_sub.strip().upper() == "TRUE" else "FALSE"
            sec = "TRUE" if sec.strip().upper() == "TRUE" else "FALSE"
            try:
                exp = int(float(exp_s.strip() or 0))
            except ValueError:
                exp = 0
            if exp and exp < now:
                expired += 1
            domains.add(dom.lstrip("."))
            prefix = "#HttpOnly_" if http_only else ""
            rows.append(f"{prefix}{dom}\t{inc_sub}\t{path}\t{sec}\t{exp}\t{name}\t{val}")

    stats = {"count": len(rows), "expired": expired, "domains": sorted(domains)}
    if not rows:
        return None, stats
    return "# Netscape HTTP Cookie File\n" + "\n".join(rows) + "\n", stats


def normalize_cookie_file(path):
    """Normalize a cookie file on disk in place. Returns (ok, stats)."""
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
            raw = fh.read()
    except OSError:
        return False, {"count": 0, "expired": 0, "domains": []}
    norm, stats = normalize_cookie_text(raw)
    if not norm:
        return False, stats
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(norm)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return True, stats


def has_cookies(chat_id, user_id=None):
    return bool(resolve_cookie_path(chat_id=chat_id, user_id=user_id))

def cookie_health(path, host=None):
    """Inspect a Netscape cookie file for total/expired entries (optionally filtered
    to `host`). Returns {"total": int, "expired": int, "valid": int}."""
    res = {"total": 0, "expired": 0, "valid": 0}
    if not path or not os.path.isfile(path):
        return res
    h = (host or "").lower().lstrip(".")
    if h.startswith("www."):
        h = h[4:]
    now = int(time.time())
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                if line.startswith("#HttpOnly_"):
                    line = line[len("#HttpOnly_"):]
                elif line.startswith("#"):
                    continue
                parts = line.split("\t")
                if len(parts) < 7:
                    continue
                dom = parts[0].strip().lower().lstrip(".")
                if h and not (h == dom or h.endswith("." + dom) or dom.endswith("." + h)):
                    continue
                res["total"] += 1
                try:
                    exp = int(float(parts[4].strip() or 0))
                except ValueError:
                    exp = 0
                if exp and exp < now:
                    res["expired"] += 1
                else:
                    res["valid"] += 1
    except OSError:
        pass
    return res


@contextlib.contextmanager
def temp_cookie_file(chat_id, use_cookies=True, user_id=None, url=None):
    """Yield a per-job copy of the resolved Netscape cookie file (0o600,
    in system temp dir) for tools like yt-dlp that write back to their
    cookiefile on close. For read-only CLI tools (gallery-dl with
    cookies-update=false, aria2c, wget), pass resolve_cookie_path() directly."""
    src = resolve_cookie_path(chat_id=chat_id, user_id=user_id, url=url) if use_cookies else None
    if not src:
        yield None
        return
    try:
        with open(src, "r", encoding="utf-8-sig", errors="replace") as fh:
            text = fh.read()
    except OSError:
        yield None
        return
    if not text.strip():
        yield None
        return
    tf = tempfile.NamedTemporaryFile(
        mode="w", prefix="azck_", suffix=".txt",
        encoding="utf-8", newline="\n", delete=False,
    )
    try:
        tf.write(text)
        tf.close()
        try:
            os.chmod(tf.name, 0o600)
        except OSError:
            pass
        yield tf.name
    finally:
        try:
            os.remove(tf.name)
        except OSError:
            pass

def rename_cookie_profile(chat_id, old_name, new_name):
    old_path, new_path = cookie_path(old_name), cookie_path(new_name)
    if not os.path.exists(old_path):
        return False, "That profile doesn't exist anymore."
    if os.path.exists(new_path):
        return False, "A profile with that name already exists."
    os.rename(old_path, new_path)
    # Datastore sync: without this the OLD name stays in AzBotData and
    # restore_cookies() resurrects it after a restart, next to the new one.
    mirror_cookie(new_name)
    unmirror_cookie(old_name)
    # Only updates *this* chat's pointer — other chats using the same
    # profile name will just see it as missing until they switch again.
    if get_prefs(chat_id).get("active_cookie") == old_name:
        set_pref(chat_id, "active_cookie", new_name)
    logger.info(f"cookie profile '{old_name}' renamed to '{new_name}'")
    return True, None

def delete_cookie_profile(chat_id, name):
    path = cookie_path(name)
    if not os.path.exists(path):
        return False
    os.remove(path)
    unmirror_cookie(name)   # remove from Drive datastore too
    if get_prefs(chat_id).get("active_cookie") == name:
        set_pref(chat_id, "active_cookie", "global")
    logger.info(f"cookie profile '{name}' deleted")
    return True

# ── Short-lived "waiting for a text reply" state ────────────────────────
# Used for flows like "reply with the new name" after tapping Rename,
# where the next plain-text message should be consumed as input instead
# of going through the normal auto-leech link detection.
_awaiting_input = {}
_awaiting_lock = threading.Lock()
AWAITING_INPUT_TTL = 120

def set_awaiting_input(chat_id, kind, target):
    now = time.time()
    with _awaiting_lock:
        if len(_awaiting_input) > 200:
            for k in [k for k, v in _awaiting_input.items() if now - v[2] > AWAITING_INPUT_TTL]:
                _awaiting_input.pop(k, None)
        _awaiting_input[chat_id] = (kind, target, now)

def pop_awaiting_input(chat_id):
    with _awaiting_lock:
        entry = _awaiting_input.pop(chat_id, None)
    if not entry:
        return None
    kind, target, ts = entry
    if time.time() - ts > AWAITING_INPUT_TTL:
        return None
    return kind, target

# ── /unzipmulti collection session (explicit multi-file unzip) ───────────
# chat_id -> {"dest": "telegram"/"drive", "folder": ...,
#             "sources": [("msg", Message) | ("url", str)], "bytes": int,
#             "status_id": int, "ts": float}
# The user sends/forwards part files as normal messages OR pastes part
# links; each is collected (handlers_zip.handle_multi_collect via the
# media handler + auto_leech's text hook). "✅ Done" starts extraction,
# "✖ Cancel" aborts. TTL'd so abandoned sessions clean themselves up.
_unzip_multi = {}
_unzip_multi_lock = threading.Lock()
UNZIP_MULTI_TTL = 1800

def set_unzip_multi(chat_id, dest, folder, status_id, password=None):
    with _unzip_multi_lock:
        _unzip_multi[chat_id] = {"dest": dest, "folder": folder,
                                  "password": password,
                                  "sources": [], "bytes": 0,
                                  "status_id": status_id, "ts": time.time()}

def get_unzip_multi(chat_id):
    with _unzip_multi_lock:
        s = _unzip_multi.get(chat_id)
        if s and time.time() - s["ts"] > UNZIP_MULTI_TTL:
            _unzip_multi.pop(chat_id, None)
            return None
        return s

def add_unzip_multi_part(chat_id, msg):
    with _unzip_multi_lock:
        s = _unzip_multi.get(chat_id)
        if not s:
            return 0
        s["sources"].append(("msg", msg))
        d = getattr(msg, "document", None)
        if d:
            s["bytes"] += int(getattr(d, "file_size", 0) or 0)
        s["ts"] = time.time()
        return len(s["sources"])

def add_unzip_multi_url(chat_id, url):
    with _unzip_multi_lock:
        s = _unzip_multi.get(chat_id)
        if not s:
            return 0
        s["sources"].append(("url", url))
        s["ts"] = time.time()
        return len(s["sources"])

def pop_unzip_multi(chat_id):
    with _unzip_multi_lock:
        return _unzip_multi.pop(chat_id, None)

# ── Zip-multi collection session (/zipmulti /zipmultim) ───────────────────
# chat_id -> {"dest", "rename", "folder", "sources": [(kind, obj)...],
#             "bytes": int, "status_id": int, "ts": float}
# The user sends/forwards files, photos, videos or links one by one; each
# is collected (handlers_zip.handle_zip_multi_collect via the media
# handler + auto_leech's text hook), then a 🗜/☁️ button zips everything.
_zip_multi = {}
_zip_multi_lock = threading.Lock()
ZIP_MULTI_TTL = 1800

def set_zip_multi(chat_id, dest, rename, folder, status_id):
    with _zip_multi_lock:
        _zip_multi[chat_id] = {
            "dest": dest, "rename": rename, "folder": folder,
            "sources": [], "bytes": 0, "split_bytes": None,
            "status_id": status_id, "ts": time.time(),
        }

def get_zip_multi(chat_id):
    with _zip_multi_lock:
        s = _zip_multi.get(chat_id)
        if s and time.time() - s["ts"] > ZIP_MULTI_TTL:
            _zip_multi.pop(chat_id, None)
            return None
        return s

def add_zip_multi_item(chat_id, kind, obj, size_b=0):
    with _zip_multi_lock:
        s = _zip_multi.get(chat_id)
        if not s:
            return 0, 0
        s["sources"].append((kind, obj))
        s["bytes"] += int(size_b or 0)
        s["ts"] = time.time()
        return len(s["sources"]), s["bytes"]

def pop_zip_multi(chat_id):
    with _zip_multi_lock:
        return _zip_multi.pop(chat_id, None)

# ── Drive browser: per-chat folder navigation + short-lived listing cache ──
# Full folder contents are fetched once and paginated client-side (see
# drive.list_folder_full) — this cache is just so paging back and forth
# within the same folder doesn't re-fetch from the API every tap.
drive_nav = {}            # chat_id -> [(folder_id, display_name), ...], root first
_drive_listing_cache = {}  # chat_id -> {"folder_id":.., "files":[...], "ts":..}
DRIVE_LISTING_TTL = 120

def _drive_root():
    return config.DRIVE_FOLDER_ID or "root"

def get_drive_nav(chat_id):
    with _nav_lock:
        if chat_id not in drive_nav:
            drive_nav[chat_id] = [(_drive_root(), "🏠 Root")]
        return list(drive_nav[chat_id])

def push_drive_nav(chat_id, folder_id, name):
    with _nav_lock:
        drive_nav.setdefault(chat_id, [(_drive_root(), "🏠 Root")]).append((folder_id, name))

def pop_drive_nav(chat_id):
    with _nav_lock:
        nav = drive_nav.setdefault(chat_id, [(_drive_root(), "🏠 Root")])
        if len(nav) > 1:
            nav.pop()
        return nav[-1]

def reset_drive_nav(chat_id):
    with _nav_lock:
        drive_nav[chat_id] = [(_drive_root(), "🏠 Root")]

def get_cached_listing(chat_id, folder_id):
    with _nav_lock:
        c = _drive_listing_cache.get(chat_id)
        if c and c["folder_id"] == folder_id and time.time() - c["ts"] < DRIVE_LISTING_TTL:
            return c["files"]
        return None

def set_cached_listing(chat_id, folder_id, files):
    with _nav_lock:
        _drive_listing_cache[chat_id] = {"folder_id": folder_id, "files": files, "ts": time.time()}

def invalidate_listing(chat_id):
    with _nav_lock:
        _drive_listing_cache.pop(chat_id, None)

# ── Pending yt-dlp quality picker sessions ──────────────────────────────
# Keyed by a short token (callback_data has a 64-byte limit, too small for
# a full URL) rather than chat_id, since a chat could in principle have
# more than one picker message open at once.
_quality_sessions = {}
QUALITY_SESSION_TTL = 600

def new_quality_session(url, dest, zip_output, reply_to, file_anchor=None):
    now = time.time()
    if len(_quality_sessions) > 100:
        for k in [k for k, v in _quality_sessions.items() if now - v["ts"] > QUALITY_SESSION_TTL]:
            _quality_sessions.pop(k, None)
    token = uuid.uuid4().hex[:10]
    _quality_sessions[token] = {
        "url": url, "dest": dest, "zip_output": zip_output,
        "reply_to": reply_to, "file_anchor": file_anchor, "ts": now,
    }
    return token

def get_quality_session(token):
    s = _quality_sessions.get(token)
    if not s or time.time() - s["ts"] > QUALITY_SESSION_TTL:
        _quality_sessions.pop(token, None)
        return None
    return s

def pop_quality_session(token):
    return _quality_sessions.pop(token, None)

class QualityExtra:
    """Global flags & auth metadata attached to a picker session."""
    _extra = {}

    @classmethod
    def save(cls, token, rename=None, folder=None, unzip=False, password=None,
             split_bytes=None, use_cookies=True):
        cls._extra[token] = {
            "rename": rename, "folder": folder, "unzip": bool(unzip),
            "password": password, "split_bytes": split_bytes,
            "use_cookies": bool(use_cookies),
        }

    @classmethod
    def peek(cls, token):
        return cls._extra.get(token, {
            "rename": None, "folder": None, "unzip": False,
            "password": None, "split_bytes": None, "use_cookies": True,
        })

    @classmethod
    def take(cls, token):
        return cls._extra.pop(token, {
            "rename": None, "folder": None, "unzip": False,
            "password": None, "split_bytes": None, "use_cookies": True,
        })

# Retry tokens for failed quality probes ("🔄 Retry" button)
_retry_tokens = {}

def new_retry_token(url, dest, zip_output, rename, folder):
    token = uuid.uuid4().hex[:10]
    _retry_tokens[token] = {
        "url": url, "dest": dest, "zip_output": zip_output,
        "rename": rename, "folder": folder, "ts": time.time(),
    }
    return token

def pop_retry_token(token):
    t = _retry_tokens.pop(token, None)
    if t and time.time() - t["ts"] > 900:
        return None
    return t

# ── WZML-X-style format menu storage ─────────────────────────────────────
# The real format table must outlive the probe (buttons reference it by
# index). Kept per token with a TTL sweeper on access.
_picker_formats = {}
_picker_pending = {}
PICKER_TTL = 900

def save_picker_formats(token, title, options):
    _picker_formats[token] = {"title": title, "options": options, "ts": time.time()}

class PickerFormats:
    @classmethod
    def save(cls, token, title, options):
        save_picker_formats(token, title, options)

    @classmethod
    def load(cls, token):
        e = _picker_formats.get(token)
        if not e or time.time() - e["ts"] > PICKER_TTL:
            _picker_formats.pop(token, None)
            return "", []
        # prune stale siblings occasionally
        if len(_picker_formats) > 64:
            now = time.time()
            for k in [k for k, v in _picker_formats.items() if now - v["ts"] > PICKER_TTL]:
                _picker_formats.pop(k, None)
        return e["title"], e["options"]

class PickerPending:
    """Video-only selector waiting for its audio-merge choice."""
    @classmethod
    def save(cls, token, selector):
        _picker_pending[token] = (selector, time.time())

    @classmethod
    def take(cls, token):
        e = _picker_pending.pop(token, None)
        if not e or time.time() - e[1] > PICKER_TTL:
            return None
        return e[0]

# ── Pending /ig multi-select archive-type sessions ──────────────────────
_ig_picker_sessions = {}
IG_PICKER_TTL = 600

def new_ig_picker_session(username, dest, default_selected=("stories",)):
    now = time.time()
    if len(_ig_picker_sessions) > 100:
        for k in [k for k, v in _ig_picker_sessions.items() if now - v["ts"] > IG_PICKER_TTL]:
            _ig_picker_sessions.pop(k, None)
    token = uuid.uuid4().hex[:10]
    _ig_picker_sessions[token] = {
        "username": username, "dest": dest,
        "selected": set(default_selected), "ts": now,
    }
    return token

def get_ig_picker_session(token):
    s = _ig_picker_sessions.get(token)
    if not s or time.time() - s["ts"] > IG_PICKER_TTL:
        _ig_picker_sessions.pop(token, None)
        return None
    return s

def toggle_ig_picker_type(token, archive_type):
    s = get_ig_picker_session(token)
    if not s:
        return None
    if archive_type in s["selected"]:
        s["selected"].discard(archive_type)
    else:
        s["selected"].add(archive_type)
    return s

def pop_ig_picker_session(token):
    return _ig_picker_sessions.pop(token, None)

# ── Disk / job bookkeeping ──────────────────────────────────────────────
ACTIVE_JOBS = {}          # task_id -> {cancelled, dir, ...}
jobs_lock   = threading.Lock()
task_queue  = queue.Queue()

def disk_free_mb():
    return shutil.disk_usage(config.DOWNLOAD_DIR).free // (1024 * 1024)

def ram_free_mb():
    """Available RAM in MB — respects Docker/container cgroup v2 & v1 limits
    first! (/proc/meminfo shows the host node's 64 GB RAM, which blinded
    every RAM guard inside a 512 MB container)."""
    # 1. Cgroup v2 (modern Docker / Kubernetes / Pterodactyl)
    try:
        with open("/sys/fs/cgroup/memory.max", encoding="ascii") as f:
            val = f.read().strip()
        if val != "max":
            limit = int(val)
            if limit < (1 << 40):  # real container limit (<1 TB)
                with open("/sys/fs/cgroup/memory.current", encoding="ascii") as f2:
                    used = int(f2.read().strip())
                return max(0, (limit - used) // (1024 * 1024))
    except Exception:
        pass
    # 2. Cgroup v1
    try:
        with open("/sys/fs/cgroup/memory/memory.limit_in_bytes", encoding="ascii") as f:
            limit = int(f.read().strip())
        if limit < (1 << 40):
            with open("/sys/fs/cgroup/memory/memory.usage_in_bytes", encoding="ascii") as f2:
                used = int(f2.read().strip())
            return max(0, (limit - used) // (1024 * 1024))
    except Exception:
        pass
    # 3. Fallback to host /proc/meminfo
    try:
        with open("/proc/meminfo", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except Exception:
        pass
    return 256  # safe low default

def ensure_free(mb=config.MIN_FREE_MB):
    if disk_free_mb() >= mb:
        return True
    # NEVER touch dirs owned by running jobs — same rule as purge_stale.
    # Without this, a low-disk moment at one job's start rmtree'd another
    # live job's task_dir out from under it (its downloads vanished mid-run
    # and the upload stage then failed with FileNotFoundError).
    with jobs_lock:
        active_dirs = {j.get("dir") for j in ACTIVE_JOBS.values()}
    # snapshot first: the background purge loop may delete entries while we
    # iterate, and scandir raises FileNotFoundError on exactly that race
    try:
        entries = sorted(os.scandir(config.DOWNLOAD_DIR),
                         key=lambda x: x.stat().st_mtime)
    except OSError:
        return disk_free_mb() >= mb
    for e in entries:
        try:
            if e.path in active_dirs:
                continue
            if e.is_dir():
                shutil.rmtree(e.path, ignore_errors=True)
        except OSError:
            continue
        if disk_free_mb() >= mb:
            return True
    return disk_free_mb() >= mb

def purge_stale(max_age_s=3600):
    """Removes stale download dirs. NEVER touches dirs owned by running
    jobs — v15/v16 would happily delete an active task_dir (with the
    half-downloaded file inside) either via the hourly loop racing a long
    job or via /clean, which passed max_age_s=0 (every dir qualifies)."""
    if not os.path.isdir(config.DOWNLOAD_DIR):
        return
    now = time.time()
    with jobs_lock:
        active_dirs = {j.get("dir") for j in ACTIVE_JOBS.values()}
    for e in os.scandir(config.DOWNLOAD_DIR):
        try:
            if not e.is_dir():
                continue
            if e.path in active_dirs:
                continue
            if now - e.stat().st_mtime > max_age_s:
                shutil.rmtree(e.path, ignore_errors=True)
        except OSError:
            continue

def is_cancelled(task_id):
    with jobs_lock:
        job = ACTIVE_JOBS.get(task_id)
        return bool(job and job.get("cancelled"))

def register_job(task_id, chat_id, msg_id, kind, task_dir):
    with jobs_lock:
        ACTIVE_JOBS[task_id] = {
            "cancelled": False, "dir": task_dir, "chat_id": chat_id,
            "msg_id": msg_id, "kind": kind, "proc": None,
            "start": time.time(),
        }
    logger.info(f"[{task_id}] job registered — kind={kind} chat={chat_id}")

def attach_proc(task_id, proc):
    with jobs_lock:
        if task_id in ACTIVE_JOBS:
            ACTIVE_JOBS[task_id]["proc"] = proc

def cancel_task(task_id):
    with jobs_lock:
        job = ACTIVE_JOBS.get(task_id)
        if not job:
            return False
        job["cancelled"] = True
        proc = job.get("proc")
    logger.info(f"[{task_id}] cancel requested")
    if proc is not None:
        try:
            import signal
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except Exception:
                proc.terminate()
            try:
                proc.wait(timeout=4)
            except Exception:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    proc.kill()
        except Exception as e:
            logger.warning(f"[{task_id}] error terminating process: {e}")
    return True

def drop_job(task_id):
    with jobs_lock:
        job = ACTIVE_JOBS.pop(task_id, None)
    if job:
        logger.info(f"[{task_id}] job finished in {time.time() - job.get('start', time.time()):.1f}s")
