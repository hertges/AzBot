"""Shared networking helpers: Cloudflare/CAPTCHA challenge solver, Gofile API
fallback, proxy/UA resolution, and unified global source fetcher.

Used globally by gallery-dl, yt-dlp, direct downloads, /unzip, /zip, /m, /l so
every command can fetch from Google Drive (files & folders), Gofile, Bunkr,
Cyberdrop, Pixeldrain, gallery-dl extractors, direct HTTP, and yt-dlp.
"""
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import time
from urllib.parse import urlparse

import requests

from . import config, state, drive, log, ui
from .utils import esc, safe_filename, throttled_edit, cancel_kb

logger = log.get(__name__)

# ── Proxy & User-Agent resolution ─────────────────────────────────────────
def proxy_for(url="", tool="generic"):
    """Resolve optional proxy URL by site/tool specificity:
    IG_PROXY (Instagram) > YT_PROXY (YouTube) > GDL_PROXY (gallery-dl) > PROXY_URL (global)."""
    low = (url or "").lower()
    if "instagram.com" in low and config.IG_PROXY:
        return config.IG_PROXY
    if any(h in low for h in ("youtube.com", "youtu.be", "googlevideo.com")) and config.YT_PROXY:
        return config.YT_PROXY
    if tool == "gallery" and config.GDL_PROXY:
        return config.GDL_PROXY
    if tool == "yt" and config.YT_PROXY:
        return config.YT_PROXY
    return config.PROXY_URL or None


def subprocess_proxy_env(url="", tool="generic"):
    """Build a child process env dict with HTTP_PROXY/HTTPS_PROXY when configured
    (keeps proxy credentials out of /proc/<pid>/cmdline). Returns None if direct."""
    px = proxy_for(url, tool=tool)
    if not px:
        return None
    env = dict(os.environ)
    env["HTTPS_PROXY"] = px
    env["HTTP_PROXY"] = px
    env["ALL_PROXY"] = px
    return env


# ── Cloudflare / Turnstile / DDoS-Guard solver (FlareSolverr / Byparr) ────
def flaresolverr_enabled():
    return bool(config.FLARESOLVERR_URL)


def solve_challenge(url, existing_cookie_file=None, timeout_s=None):
    """Ask a configured FlareSolverr / Byparr instance to solve a Cloudflare /
    Turnstile / DDoS-Guard challenge for `url`.

    Returns (temp_cookie_path, user_agent) on success — caller MUST delete
    temp_cookie_path when done — or (None, None) when unavailable/failed."""
    endpoint = config.FLARESOLVERR_URL
    if not endpoint:
        return None, None
    max_ms = int((timeout_s or config.FLARESOLVERR_TIMEOUT) * 1000)
    payload = {
        "cmd": "request.get",
        "url": url,
        "maxTimeout": max_ms,
    }
    px = proxy_for(url)
    if px:
        payload["proxy"] = {"url": px}

    try:
        logger.info(f"flaresolverr: solving challenge for {url[:80]}")
        r = requests.post(
            endpoint,
            json=payload,
            timeout=(15, (max_ms // 1000) + 20),
        )
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        logger.warning(f"flaresolverr request failed for {url[:80]}: {e}")
        return None, None

    if data.get("status") != "ok":
        logger.warning(f"flaresolverr returned status={data.get('status')}: {data.get('message')}")
        return None, None

    sol = data.get("solution") or {}
    ua = (sol.get("userAgent") or "").strip() or None
    cookies = sol.get("cookies") or []
    if not cookies and not ua:
        return None, None

    # Merge existing Netscape cookies (so login sessions stay intact) + solved cookies
    lines = ["# Netscape HTTP Cookie File"]
    if existing_cookie_file and os.path.isfile(existing_cookie_file):
        try:
            with open(existing_cookie_file, "r", encoding="utf-8-sig", errors="replace") as fh:
                for ln in fh:
                    s = ln.strip()
                    if s and (not s.startswith("#") or s.startswith("#HttpOnly_")):
                        lines.append(s)
        except OSError:
            pass

    for c in cookies:
        dom = str(c.get("domain") or "").strip()
        name = str(c.get("name") or "").strip()
        if not dom or not name:
            continue
        inc_sub = "TRUE" if dom.startswith(".") else "FALSE"
        path = str(c.get("path") or "/")
        sec = "TRUE" if c.get("secure") else "FALSE"
        try:
            exp = int(float(c.get("expiry", c.get("expires", 0)) or 0))
        except (TypeError, ValueError):
            exp = 0
        val = str(c.get("value") or "")
        prefix = "#HttpOnly_" if c.get("httpOnly") else ""
        lines.append(f"{prefix}{dom}\t{inc_sub}\t{path}\t{sec}\t{exp}\t{name}\t{val}")

    tf = tempfile.NamedTemporaryFile(
        mode="w", prefix="azcf_", suffix=".txt",
        encoding="utf-8", newline="\n", delete=False,
    )
    try:
        tf.write("\n".join(lines) + "\n")
        tf.close()
        try:
            os.chmod(tf.name, 0o600)
        except OSError:
            pass
        logger.info(f"flaresolverr: solved {len(cookies)} cookie(s) for {url[:80]}")
        return tf.name, ua
    except Exception:
        try:
            os.remove(tf.name)
        except OSError:
            pass
        return None, None


# ── Gofile API v2 direct resolver fallback ────────────────────────────────
GOFILE_RE = re.compile(r"gofile\.io/d/([A-Za-z0-9_-]+)", re.I)

_GOFILE_WT_CACHE = {"ts": 0.0, "wt": "4fd6sg89d7s6"}


def _gofile_wt(session):
    """Fetch current Gofile websiteToken (cached 6h, safe default fallback)."""
    now = time.time()
    if now - _GOFILE_WT_CACHE["ts"] < 6 * 3600 and _GOFILE_WT_CACHE["wt"]:
        return _GOFILE_WT_CACHE["wt"]
    try:
        r = session.get("https://gofile.io/dist/js/config.js", timeout=15)
        if r.ok:
            m = re.search(r'wt\s*[:=]\s*["\']([^"\']+)["\']', r.text)
            if m:
                _GOFILE_WT_CACHE.update(ts=now, wt=m.group(1))
                return m.group(1)
    except Exception:
        pass
    return _GOFILE_WT_CACHE["wt"]


def is_gofile_url(url):
    return bool(url and GOFILE_RE.search(url))


def download_gofile(url, dest_dir, chat_id=None, msg_id=None, task_id=None,
                    client=None, password=None):
    """Resolve and download every file in a gofile.io/d/<id> link via Gofile's
    public guest API v2. Returns list of downloaded local file paths."""
    m = GOFILE_RE.search(url or "")
    if not m:
        return []
    content_id = m.group(1)
    os.makedirs(dest_dir, exist_ok=True)

    sess = requests.Session()
    sess.headers.update({
        "User-Agent": config.GDL_USER_AGENT or (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "*/*",
        "Referer": "https://gofile.io/",
    })
    px = proxy_for(url, tool="gallery")
    if px:
        sess.proxies.update({"http": px, "https": px})

    # 1. Mint guest account token
    r_acc = sess.post("https://api.gofile.io/accounts", timeout=20)
    r_acc.raise_for_status()
    acc_json = r_acc.json()
    token = (acc_json.get("data") or {}).get("token")
    if not token:
        raise RuntimeError(f"Gofile guest account failed: {acc_json}")

    sess.headers["Authorization"] = f"Bearer {token}"
    sess.cookies.set("accountToken", token, domain=".gofile.io")

    # 2. Fetch folder/content tree recursively
    wt = _gofile_wt(sess)
    pw_hash = hashlib.sha256(password.encode("utf-8")).hexdigest() if password else None

    def _collect(cid, rel_dir=""):
        params = {"wt": wt}
        if pw_hash:
            params["password"] = pw_hash
        r = sess.get(f"https://api.gofile.io/contents/{cid}", params=params, timeout=25)
        r.raise_for_status()
        d = r.json()
        if d.get("status") != "ok":
            err = d.get("status") or "error"
            if "password" in str(err).lower():
                raise RuntimeError("Gofile link is password-protected — pass <code>-p yourpassword</code>.")
            raise RuntimeError(f"Gofile API error: {err}")
        node = d.get("data") or {}
        if node.get("passwordStatus") and node.get("passwordStatus") != "passwordOk":
            raise RuntimeError("Gofile link requires password — pass <code>-p yourpassword</code>.")

        items = []
        ntype = node.get("type")
        if ntype == "file" and node.get("link"):
            items.append((node["link"], safe_filename(node.get("name"), f"{cid}.bin"), rel_dir, int(node.get("size") or 0)))
            return items

        folder_name = safe_filename(node.get("name"), "")
        cur_rel = os.path.join(rel_dir, folder_name) if (rel_dir and folder_name) else (rel_dir or "")
        children = node.get("children") or {}
        for child in (children.values() if isinstance(children, dict) else children):
            if not isinstance(child, dict):
                continue
            if child.get("type") == "folder" and child.get("id"):
                sub_rel = os.path.join(cur_rel, safe_filename(child.get("name"), child["id"]))
                items.extend(_collect(child["id"], sub_rel))
            elif child.get("link"):
                items.append((child["link"], safe_filename(child.get("name"), "file.bin"), cur_rel, int(child.get("size") or 0)))
        return items

    entries = _collect(content_id)
    if not entries:
        return []

    downloaded = []
    for idx, (dl_url, fname, rel_dir, size_hint) in enumerate(entries, 1):
        if task_id and state.is_cancelled(task_id):
            raise state.CancelledError("cancelled by user")
        out_sub = os.path.join(dest_dir, rel_dir) if rel_dir else dest_dir
        os.makedirs(out_sub, exist_ok=True)
        out_path = os.path.join(out_sub, fname)
        prog_cb = ui.make_progress_cb(
            client, chat_id, msg_id, task_id,
            "⬇️", f"Downloading from Gofile ({idx}/{len(entries)})",
            filename=fname, total_hint=size_hint,
        )
        part_path = out_path + ".part"
        try:
            with sess.get(dl_url, stream=True, timeout=(20, 120)) as resp:
                resp.raise_for_status()
                tot_b = int(resp.headers.get("content-length") or size_hint or 0)
                done_b = 0
                prog_cb(0, tot_b)
                with open(part_path, "wb") as fh:
                    for chunk in resp.iter_content(chunk_size=1024 * 1024):
                        if task_id and state.is_cancelled(task_id):
                            raise state.CancelledError("cancelled by user")
                        if chunk:
                            fh.write(chunk)
                            done_b += len(chunk)
                            prog_cb(done_b, tot_b)
            os.replace(part_path, out_path)
            downloaded.append(out_path)
        except BaseException:
            try:
                if os.path.exists(part_path):
                    os.remove(part_path)
            except OSError:
                pass
            raise
    logger.info(f"[{task_id}] Gofile API downloaded {len(downloaded)} file(s) from {content_id}")
    return downloaded


# ── Unified Global Source Fetcher ─────────────────────────────────────────
def fetch_source_to_dir(url, dest_dir, chat_id, msg_id, task_id, client,
                        password=None, label=None):
    """Universal downloader used by /unzip, /zipl, /zipm, /unzipmulti, /zipmulti,
    and any multi-source command. Automatically routes:
      1. Google Drive file or folder (via OAuth API + aria2c/requests)
      2. Gofile links (gallery-dl with Gofile API v2 fallback)
      3. Any gallery-dl supported host (Bunkr, Cyberdrop, Pixeldrain, Pixiv, etc.)
      4. Direct HTTP file links (aria2c / requests + cookies + FlareSolverr)
      5. yt-dlp fallback

    Returns a list of local file paths downloaded into `dest_dir`."""
    from . import engine
    from .handlers_core import _gdrive_file_id, _download_gdrive_folder
    from .handlers_subproc import is_gallery_dl_url, _build_args, _gdl_env_for

    os.makedirs(dest_dir, exist_ok=True)

    # 1. Google Drive file OR folder
    fid = _gdrive_file_id(url)
    if fid:
        if not drive.enabled():
            raise RuntimeError("Google Drive isn't configured on this bot.")
        acct = state.get_drive_account(chat_id)
        meta = drive.get_file_any(fid, account=acct)
        if not meta:
            raise RuntimeError(
                "Couldn't read that Drive link — it may be private (not shared with "
                "this bot's Drive account) or deleted."
            )
        src_acct = meta.get("_account") or acct
        if meta.get("mimeType") == "application/vnd.google-apps.folder":
            _download_gdrive_folder(
                client, chat_id, msg_id, task_id, meta, dest_dir,
                disp=None, account=src_acct,
            )
        else:
            fname = safe_filename(meta.get("name"), f"{fid}.bin")
            out_fp = os.path.join(dest_dir, fname)
            expected_sz = int(meta.get("size") or 0)
            prog_cb = ui.make_progress_cb(
                client, chat_id, msg_id, task_id,
                "⬇️", "Downloading from Drive",
                filename=fname, total_hint=expected_sz,
            )
            prog_cb(0, expected_sz)
            drive.download_file_content(
                fid, out_fp, task_id=task_id,
                mime_type=meta.get("mimeType"), progress_cb=prog_cb, account=src_acct,
            )
        return _list_real_files(dest_dir)

    # 2. Gofile & gallery-dl supported hosts (Bunkr, Cyberdrop, Pixeldrain, etc.)
    if (is_gofile_url(url) or is_gallery_dl_url(url)) and not engine.is_direct_file_link(url):
        got_files = []
        gdl_log = []
        if shutil.which("gallery-dl"):
            cookie_file = state.resolve_cookie_path(chat_id, url=url)
            extra = []
            if password and is_gofile_url(url):
                extra += ["-o", f"extractor.gofile.password={password}"]
            args = _build_args("gallery", url, dest_dir, cookie_file, extra_args=extra or None)
            throttled_edit(
                client, chat_id, msg_id,
                f"⬇️ <b>Fetching via gallery-dl…</b>\n<code>{esc(url[:70])}</code>",
                markup=cancel_kb(task_id), force=True,
            )
            proc = subprocess.Popen(
                args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                universal_newlines=True, bufsize=1, start_new_session=True,
                env=_gdl_env_for(url),
            )
            state.attach_proc(task_id, proc)
            with ui.DirectoryProgressMonitor(
                client, chat_id, msg_id, task_id, dest_dir,
                stage_icon="⬇️", stage_title="Downloading via gallery-dl",
            ):
                for line in iter(proc.stdout.readline, ""):
                    if state.is_cancelled(task_id):
                        break
                    gdl_log.append(line.rstrip())
                proc.wait()
            if state.is_cancelled(task_id):
                raise state.CancelledError("cancelled by user")
            got_files = _list_real_files(dest_dir)

            # FlareSolverr automatic retry on Cloudflare / 403 / ChallengeError
            if not got_files and flaresolverr_enabled():
                tail_l = "\n".join(gdl_log[-15:]).lower()
                if any(k in tail_l for k in ("cloudflare", "challenge", "403", "ddos", "turnstile")):
                    cf_ck, cf_ua = solve_challenge(url, existing_cookie_file=cookie_file)
                    if cf_ck:
                        try:
                            throttled_edit(
                                client, chat_id, msg_id,
                                "🛡️ Challenge solved — retrying download…",
                                markup=cancel_kb(task_id), force=True,
                            )
                            extra2 = list(extra)
                            if cf_ua:
                                extra2 += ["-o", f"extractor.headers.User-Agent={cf_ua}"]
                            args2 = _build_args("gallery", url, dest_dir, cf_ck, extra_args=extra2 or None)
                            proc2 = subprocess.Popen(
                                args2, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                universal_newlines=True, bufsize=1, start_new_session=True,
                                env=_gdl_env_for(url),
                            )
                            state.attach_proc(task_id, proc2)
                            with ui.DirectoryProgressMonitor(
                                client, chat_id, msg_id, task_id, dest_dir,
                                stage_icon="⬇️", stage_title="Downloading via gallery-dl (CF solved)",
                            ):
                                for line in iter(proc2.stdout.readline, ""):
                                    if state.is_cancelled(task_id):
                                        break
                                    gdl_log.append(line.rstrip())
                                proc2.wait()
                            if state.is_cancelled(task_id):
                                raise state.CancelledError("cancelled by user")
                            got_files = _list_real_files(dest_dir)
                        finally:
                            try:
                                os.remove(cf_ck)
                            except OSError:
                                pass

        if got_files:
            return got_files

        # Fallback for Gofile if gallery-dl returned nothing
        if is_gofile_url(url):
            logger.info(f"[{task_id}] gallery-dl returned empty for Gofile — using Gofile API v2")
            return download_gofile(
                url, dest_dir, chat_id=chat_id, msg_id=msg_id,
                task_id=task_id, client=client, password=password,
            )

    # 3. Direct HTTP file download vs yt-dlp
    is_dir = engine.is_direct_file_link(url)
    probed_name = None
    if not is_dir:
        probed_name, probed = engine.probe_direct(url)
        is_dir = bool(probed) or (probed is None and engine.looks_like_file_url(url))

    if is_dir:
        fp = engine.download_direct(
            url, chat_id, msg_id, task_id, client, dest_dir,
            label=label, probed_name=probed_name,
        )
        return [fp] if fp and os.path.exists(fp) else _list_real_files(dest_dir)

    res = engine.download(url, chat_id, msg_id, task_id, client, dest_dir)
    if isinstance(res, list):
        return [p for p in res if os.path.exists(p)]
    if isinstance(res, tuple) and res[0] and os.path.exists(res[0]):
        return [res[0]]
    return _list_real_files(dest_dir)


def _list_real_files(root_dir):
    out = []
    for r, _, fs in os.walk(root_dir):
        for fn in sorted(fs):
            if fn.endswith((".part", ".aria2", ".tmp", ".ytdl")):
                continue
            fp = os.path.join(r, fn)
            try:
                if os.path.getsize(fp) > 0:
                    out.append(fp)
            except OSError:
                pass
    return out
