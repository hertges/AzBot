"""Shared networking helpers: live runtime proxy/solver config, built-in
DDoS-Guard JS challenge solver, FlareSolverr/Byparr Cloudflare/CAPTCHA solver,
Chrome TLS bridge detection, Gofile API v2 fallback, and unified global source
fetcher.

Used globally by gallery-dl, yt-dlp, direct downloads, /unzip, /zip, /m, /l,
and /proxy so every command shares the exact same proxy, cookie, and anti-WAF
pipeline.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urljoin, urlparse

import requests

from . import config, state, drive, log, ui
from .utils import esc, safe_filename, throttled_edit, cancel_kb

logger = log.get(__name__)

# ── Live runtime network config (persisted in data/net_config.json + Drive) ─
NET_CONFIG_FILE = os.path.join(config.DATA_DIR, "net_config.json")
_net_cfg_lock = threading.Lock()
_net_cfg_cache = {"mtime": None, "data": {}}

VALID_NET_KEYS = (
    "proxy_global", "proxy_gdl", "proxy_yt", "proxy_ig",
    "flaresolverr_url", "gdl_user_agent",
)


def get_net_config():
    """Return runtime overrides from data/net_config.json (mtime-cached)."""
    with _net_cfg_lock:
        try:
            st = os.stat(NET_CONFIG_FILE)
            if _net_cfg_cache["mtime"] == st.st_mtime:
                return dict(_net_cfg_cache["data"])
            with open(NET_CONFIG_FILE, encoding="utf-8") as fh:
                d = json.load(fh)
                d = d if isinstance(d, dict) else {}
            _net_cfg_cache.update(mtime=st.st_mtime, data=d)
            return dict(d)
        except Exception:
            return {}


def set_net_opt(key, value):
    """Save a live network override (proxy/solver/UA) and mirror to Drive."""
    if key not in VALID_NET_KEYS:
        raise ValueError(f"Unknown net config key: {key}")
    val = (value or "").strip()
    with _net_cfg_lock:
        try:
            with open(NET_CONFIG_FILE, encoding="utf-8") as fh:
                d = json.load(fh)
                if not isinstance(d, dict):
                    d = {}
        except Exception:
            d = {}
        if val:
            d[key] = val
        else:
            d.pop(key, None)
        os.makedirs(os.path.dirname(NET_CONFIG_FILE), exist_ok=True)
        tmp = NET_CONFIG_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(d, fh, indent=2)
        os.replace(tmp, NET_CONFIG_FILE)
        try:
            os.chmod(NET_CONFIG_FILE, 0o600)
        except OSError:
            pass
        try:
            _net_cfg_cache.update(mtime=os.stat(NET_CONFIG_FILE).st_mtime, data=dict(d))
        except OSError:
            _net_cfg_cache["mtime"] = None
    try:
        from . import datastore
        threading.Thread(
            target=datastore.push_datafile,
            args=(NET_CONFIG_FILE, "net_config.json"),
            daemon=True,
        ).start()
    except Exception:
        pass
    return d


def clear_all_net_opts():
    with _net_cfg_lock:
        _net_cfg_cache.update(mtime=None, data={})
        try:
            if os.path.exists(NET_CONFIG_FILE):
                os.remove(NET_CONFIG_FILE)
        except OSError:
            pass
    try:
        from . import datastore
        threading.Thread(
            target=datastore.delete_remote_datafile,
            args=("net_config.json",),
            daemon=True,
        ).start()
    except Exception:
        pass


def mask_proxy_creds(url):
    """Hide proxy user:pass in Telegram cards: http://user:pass@host -> http://***@host."""
    if not url:
        return ""
    return re.sub(r"://([^/@:]+):([^/@]+)@", r"://\1:***@", str(url))


# ── Proxy, User-Agent & curl_cffi resolution ──────────────────────────────
def proxy_for(url="", tool="generic"):
    """Resolve optional proxy URL (live /proxy config overrides .env):
    IG_PROXY (Instagram) > YT_PROXY (YouTube) > GDL_PROXY (gallery-dl) > PROXY_URL (global)."""
    nc = get_net_config()
    ig_p = nc.get("proxy_ig") or config.IG_PROXY
    yt_p = nc.get("proxy_yt") or config.YT_PROXY
    gdl_p = nc.get("proxy_gdl") or config.GDL_PROXY
    glob_p = nc.get("proxy_global") or config.PROXY_URL

    low = (url or "").lower()
    if "instagram.com" in low and ig_p:
        return ig_p
    if any(h in low for h in ("youtube.com", "youtu.be", "googlevideo.com")) and yt_p:
        return yt_p
    if tool == "gallery" and gdl_p:
        return gdl_p
    if tool == "yt" and yt_p:
        return yt_p
    return glob_p or None


def gdl_user_agent():
    nc = get_net_config()
    return (nc.get("gdl_user_agent") or config.GDL_USER_AGENT or "").strip() or None


def flaresolverr_url():
    nc = get_net_config()
    return (nc.get("flaresolverr_url") or config.FLARESOLVERR_URL or "").strip()


def flaresolverr_enabled():
    return bool(flaresolverr_url())


def curl_cffi_available():
    try:
        return curl_cffi_available._ok
    except AttributeError:
        try:
            import curl_cffi  # noqa: F401
            curl_cffi_available._ok = True
        except Exception:
            curl_cffi_available._ok = False
        return curl_cffi_available._ok


def subprocess_proxy_env(url="", tool="generic", use_curl_cffi=False):
    """Build a child process env dict with HTTP_PROXY/HTTPS_PROXY when configured
    (keeps proxy credentials out of /proc/<pid>/cmdline)."""
    px = proxy_for(url, tool=tool)
    if not px and not use_curl_cffi:
        return None
    env = dict(os.environ)
    if px:
        env["HTTPS_PROXY"] = px
        env["HTTP_PROXY"] = px
        env["ALL_PROXY"] = px
    if use_curl_cffi:
        env["AZBOT_GDL_CURL_CFFI"] = "1"
    return env


def gdl_cmd_prefix(use_curl_cffi=False):
    """Return command prefix for launching gallery-dl:
    uses `python -m bot_pkg.gdl_runner` when Chrome TLS impersonation is requested
    and `curl_cffi` is installed, else stock `gallery-dl` binary."""
    if use_curl_cffi and curl_cffi_available():
        return [sys.executable, "-m", "bot_pkg.gdl_runner"]
    if shutil.which("gallery-dl"):
        return ["gallery-dl"]
    return [sys.executable, "-m", "gallery_dl"]


# ── Cookie Merging & Solved WAF Clearance Cache ───────────────────────────
_WAF_CACHE = {}   # host -> {"cookies": [...], "ua": str|None, "ts": float}
_WAF_CACHE_LOCK = threading.Lock()
_WAF_CACHE_TTL = 1200  # 20 minutes


def _host_key(url):
    try:
        h = (urlparse(url).hostname or "").lower()
        return h[4:] if h.startswith("www.") else h
    except Exception:
        return ""


def _parse_netscape_rows(cookie_file):
    """Read existing Netscape cookie file into [(domain_key, name, raw_line), ...]."""
    rows = []
    if not cookie_file or not os.path.isfile(cookie_file):
        return rows
    try:
        with open(cookie_file, "r", encoding="utf-8-sig", errors="replace") as fh:
            for raw in fh:
                s = raw.strip()
                if not s:
                    continue
                http_only = s.startswith("#HttpOnly_")
                if s.startswith("#") and not http_only:
                    continue
                body = s[len("#HttpOnly_"):] if http_only else s
                parts = body.split("\t")
                if len(parts) < 7:
                    continue
                dom = parts[0].strip().lower().lstrip(".")
                name = parts[5].strip()
                rows.append((dom, name, s))
    except OSError:
        pass
    return rows


def merge_netscape_cookies(existing_cookie_file, new_cookies):
    """Merge `new_cookies` (list of dicts {domain, name, value, path, secure,
    expiry/expires, httpOnly}) on top of `existing_cookie_file`, REPLACING any
    older cookie with the same (domain, name) so fresh WAF clearance cookies
    always win. Returns path to a 0o600 temp file (caller must delete)."""
    merged = {}   # (dom_norm, name) -> netscape_line
    order = []

    for dom, name, line in _parse_netscape_rows(existing_cookie_file):
        k = (dom, name)
        if k not in merged:
            order.append(k)
        merged[k] = line

    for c in (new_cookies or []):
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
        line = f"{prefix}{dom}\t{inc_sub}\t{path}\t{sec}\t{exp}\t{name}\t{val}"
        k = (dom.lower().lstrip("."), name)
        if k not in merged:
            order.append(k)
        merged[k] = line

    lines = ["# Netscape HTTP Cookie File"] + [merged[k] for k in order]
    tf = tempfile.NamedTemporaryFile(
        mode="w", prefix="azwaf_", suffix=".txt",
        encoding="utf-8", newline="\n", delete=False,
    )
    try:
        tf.write("\n".join(lines) + "\n")
        tf.close()
        try:
            os.chmod(tf.name, 0o600)
        except OSError:
            pass
        return tf.name
    except Exception:
        try:
            os.remove(tf.name)
        except OSError:
            pass
        return None


def get_cached_waf_cookies(url, existing_cookie_file=None):
    """If this host has recently solved WAF cookies in cache, return
    (temp_cookie_path, ua) merged with existing_cookie_file; else (None, None)."""
    hk = _host_key(url)
    if not hk:
        return None, None
    with _WAF_CACHE_LOCK:
        entry = _WAF_CACHE.get(hk)
        if not entry or (time.time() - entry["ts"] > _WAF_CACHE_TTL):
            _WAF_CACHE.pop(hk, None)
            return None, None
        cookies = list(entry["cookies"])
        ua = entry.get("ua")
    ck_path = merge_netscape_cookies(existing_cookie_file, cookies)
    return ck_path, ua


def _store_waf_cache(url, cookies, ua=None):
    hk = _host_key(url)
    if not hk or not cookies:
        return
    with _WAF_CACHE_LOCK:
        _WAF_CACHE[hk] = {"cookies": list(cookies), "ua": ua, "ts": time.time()}


def _new_chrome_session(url, existing_cookie_file=None, tool="gallery"):
    """Create a curl_cffi Chrome session (or requests fallback) preloaded with
    matching cookies and proxy."""
    px = proxy_for(url, tool=tool)
    if curl_cffi_available():
        from curl_cffi import requests as cffi_req
        sess = cffi_req.Session(impersonate="chrome")
    else:
        sess = requests.Session()
        sess.headers["User-Agent"] = gdl_user_agent() or (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
    if px:
        sess.proxies = {"http": px, "https": px}

    ua_custom = gdl_user_agent()
    if ua_custom:
        sess.headers["User-Agent"] = ua_custom

    # Preload matching cookies from existing Netscape file (e.g. login cookies)
    hk = _host_key(url)
    for dom, name, raw_line in _parse_netscape_rows(existing_cookie_file):
        if hk and not (hk == dom or hk.endswith("." + dom) or dom.endswith("." + hk)):
            continue
        body = raw_line[len("#HttpOnly_"):] if raw_line.startswith("#HttpOnly_") else raw_line
        parts = body.split("\t")
        if len(parts) >= 7:
            try:
                sess.cookies.set(parts[5], parts[6], domain=parts[0], path=parts[2] or "/")
            except Exception:
                pass
    return sess


def _extract_session_cookies(sess, default_domain):
    """Extract all cookies from a curl_cffi or requests session as Netscape dicts."""
    out = []
    jar = getattr(sess, "cookies", None)
    if jar is None:
        return out
    try:
        # Both requests.CookieJar and curl_cffi.Cookies support .jar or iteration
        iter_jar = getattr(jar, "jar", jar)
        for c in iter_jar:
            if hasattr(c, "name") and hasattr(c, "value"):
                dom = getattr(c, "domain", None) or default_domain
                out.append({
                    "domain": dom if str(dom).startswith(".") else f".{str(dom).lstrip('.')}",
                    "name": c.name,
                    "value": c.value,
                    "path": getattr(c, "path", "/") or "/",
                    "secure": bool(getattr(c, "secure", False)),
                    "expiry": int(getattr(c, "expires", 0) or 0),
                    "httpOnly": False,
                })
    except Exception:
        pass
    if not out:
        try:
            for k, v in dict(jar).items():
                out.append({
                    "domain": f".{default_domain.lstrip('.')}",
                    "name": str(k),
                    "value": str(v),
                    "path": "/",
                    "secure": True,
                    "expiry": int(time.time()) + 3600,
                    "httpOnly": False,
                })
        except Exception:
            pass
    return out


# ── Built-in DDoS-Guard JS Challenge Solver ───────────────────────────────
def solve_ddos_guard(url, existing_cookie_file=None):
    """Attempt to solve DDoS-Guard's JS cookie check natively using Chrome TLS
    impersonation (`check.ddos-guard.net/check.js` + `/.well-known/ddos-guard/id/...`).

    Returns (temp_cookie_path, user_agent, verified_ok).
    `verified_ok` is True when the follow-up request to `url` returned HTTP < 400."""
    parsed = urlparse(url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    host = parsed.hostname or ""
    if not host:
        return None, None, False

    sess = _new_chrome_session(url, existing_cookie_file=existing_cookie_file, tool="gallery")
    try:
        # 1. Hit target URL to receive initial __ddg1_ / challenge HTML
        r1 = sess.get(url, timeout=20, allow_redirects=True)
        srv_hdr = (r1.headers.get("server") or "").lower()
        body1 = (r1.text or "")[:8192]
        if r1.status_code < 400 and "ddos-guard" not in body1.lower():
            # Already accessible with Chrome TLS! Capture cookies & UA and return.
            ck_list = _extract_session_cookies(sess, host)
            ua = sess.headers.get("User-Agent")
            _store_waf_cache(url, ck_list, ua)
            ck_path = merge_netscape_cookies(existing_cookie_file, ck_list)
            logger.info(f"ddos-guard: {host} cleared directly via Chrome TLS (HTTP {r1.status_code})")
            return ck_path, ua, True

        # 2. Fetch DDoS-Guard check.js (and any inline /.well-known/ddos-guard/check script)
        js_urls = ["https://check.ddos-guard.net/check.js"]
        for m in re.findall(r"""['"]([^'"]*ddos-guard[^'"]*)['"]""", body1, re.I):
            full_u = urljoin(origin + "/", m)
            if full_u not in js_urls:
                js_urls.append(full_u)

        sub_paths = []
        for ju in js_urls[:4]:
            try:
                rj = sess.get(
                    ju,
                    headers={"Referer": origin + "/", "Accept": "*/*"},
                    timeout=15,
                )
                js_txt = rj.text or ""
                # Match '/.well-known/ddos-guard/id/...' or 'https://.../ddos-guard/...'
                for pm in re.findall(r"""['"]((?:/\.well-known/ddos-guard/[^'"]+)|(?:https?://[^'"]*ddos-guard[^'"]*))['"]""", js_txt):
                    full_p = urljoin(origin + "/", pm)
                    if full_p not in sub_paths and full_p not in js_urls:
                        sub_paths.append(full_p)
            except Exception as je:
                logger.debug(f"ddos-guard script fetch skipped ({ju}): {je}")

        # 3. Trigger every verification beacon (sets __ddg2_, __ddgid_, __ddgmark_)
        for sp in sub_paths[:6]:
            try:
                sess.get(sp, headers={"Referer": origin + "/", "Accept": "image/avif,image/webp,*/*"}, timeout=15)
            except Exception:
                pass

        # 4. Verify clearance against the target URL
        r2 = sess.get(url, headers={"Referer": origin + "/"}, timeout=20, allow_redirects=True)
        ck_list = _extract_session_cookies(sess, host)
        ua = sess.headers.get("User-Agent")
        ok = r2.status_code < 400 and "ddos-guard" not in (r2.text or "")[:2048].lower()
        logger.info(
            f"ddos-guard solver for {host}: HTTP {r1.status_code} ({srv_hdr}) -> HTTP {r2.status_code}, "
            f"cookies={len(ck_list)}, ok={ok}"
        )
        if ok:
            _store_waf_cache(url, ck_list, ua)
            ck_path = merge_netscape_cookies(existing_cookie_file, ck_list)
            return ck_path, ua, True
        return None, ua, False
    except Exception as e:
        logger.warning(f"ddos-guard solver failed for {host}: {e}")
        return None, None, False
    finally:
        try:
            sess.close()
        except Exception:
            pass


# ── Cloudflare / Turnstile / DDoS-Guard solver (FlareSolverr / Byparr) ────
def solve_challenge(url, existing_cookie_file=None, timeout_s=None):
    """Ask a configured FlareSolverr / Byparr instance to solve a Cloudflare /
    Turnstile / DDoS-Guard challenge for `url`.

    Returns (temp_cookie_path, user_agent) on success — caller MUST delete
    temp_cookie_path when done — or (None, None) when unavailable/failed."""
    endpoint = flaresolverr_url()
    if not endpoint:
        return None, None
    max_ms = int((timeout_s or config.FLARESOLVERR_TIMEOUT) * 1000)
    payload = {
        "cmd": "request.get",
        "url": url,
        "maxTimeout": max_ms,
    }
    px = proxy_for(url, tool="gallery")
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

    _store_waf_cache(url, cookies, ua)
    ck_path = merge_netscape_cookies(existing_cookie_file, cookies)
    if ck_path:
        logger.info(f"flaresolverr: solved {len(cookies)} cookie(s) for {url[:80]}")
    return ck_path, ua


def solve_waf_challenge(url, existing_cookie_file=None, prefer_ddg=True):
    """Unified WAF bypass cascade:
      1. In-memory solved-cookie cache (instant)
      2. Native DDoS-Guard / Chrome TLS solver (zero external deps)
      3. FlareSolverr / Byparr headless browser solver (when configured)
    Returns (temp_cookie_path, user_agent, method_name) or (None, None, None)."""
    # 1. Cache
    c_ck, c_ua = get_cached_waf_cookies(url, existing_cookie_file=existing_cookie_file)
    if c_ck:
        return c_ck, c_ua, "cache"

    # 2. Native DDoS-Guard / Chrome TLS solver
    if prefer_ddg:
        d_ck, d_ua, ok = solve_ddos_guard(url, existing_cookie_file=existing_cookie_file)
        if ok and d_ck:
            return d_ck, d_ua, "ddos-guard"

    # 3. FlareSolverr / Byparr
    if flaresolverr_enabled():
        f_ck, f_ua = solve_challenge(url, existing_cookie_file=existing_cookie_file)
        if f_ck:
            return f_ck, f_ua, "flaresolverr"

    return None, None, None


def probe_url_waf(url, chat_id=None):
    """Live diagnostic for `/proxy test <url>`. Returns a dict summarizing
    HTTP status, Server header, active proxy, cookie match, and solver outcome."""
    ck = state.resolve_cookie_path(chat_id, url=url) if chat_id is not None else None
    px = proxy_for(url, tool="gallery")
    info = {
        "url": url,
        "proxy": mask_proxy_creds(px) if px else "direct (none)",
        "cookie": os.path.basename(ck) if ck else "none",
        "curl_cffi": curl_cffi_available(),
        "flaresolverr": bool(flaresolverr_url()),
        "status": None,
        "server": "",
        "solved_by": None,
        "error": None,
    }
    sess = _new_chrome_session(url, existing_cookie_file=ck, tool="gallery")
    try:
        r = sess.get(url, timeout=20, allow_redirects=True)
        info["status"] = r.status_code
        info["server"] = r.headers.get("server") or ""
    except Exception as e:
        info["error"] = str(e)[:180]
        return info
    finally:
        try:
            sess.close()
        except Exception:
            pass

    if info["status"] in (403, 429, 503):
        tmp_ck, _ua, method = solve_waf_challenge(url, existing_cookie_file=ck, prefer_ddg=True)
        if tmp_ck:
            info["solved_by"] = method
            try:
                os.remove(tmp_ck)
            except OSError:
                pass
    return info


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
    public guest API v2 with live progress bar. Returns list of local file paths."""
    m = GOFILE_RE.search(url or "")
    if not m:
        return []
    content_id = m.group(1)
    os.makedirs(dest_dir, exist_ok=True)

    sess = requests.Session()
    sess.headers.update({
        "User-Agent": gdl_user_agent() or (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "*/*",
        "Referer": "https://gofile.io/",
    })
    px = proxy_for(url, tool="gallery")
    if px:
        sess.proxies.update({"http": px, "https": px})

    r_acc = sess.post("https://api.gofile.io/accounts", timeout=20)
    r_acc.raise_for_status()
    acc_json = r_acc.json()
    token = (acc_json.get("data") or {}).get("token")
    if not token:
        raise RuntimeError(f"Gofile guest account failed: {acc_json}")

    sess.headers["Authorization"] = f"Bearer {token}"
    sess.cookies.set("accountToken", token, domain=".gofile.io")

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
      3. Any gallery-dl supported host (SimpCity, Bunkr, Cyberdrop, Pixeldrain, etc.)
         with automatic DDoS-Guard + Chrome TLS + FlareSolverr bypass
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

    # 2. Gofile & gallery-dl supported hosts
    if (is_gofile_url(url) or is_gallery_dl_url(url)) and not engine.is_direct_file_link(url):
        got_files = []
        gdl_log = []
        if shutil.which("gallery-dl") or curl_cffi_available():
            cookie_file = state.resolve_cookie_path(chat_id, url=url)
            extra = []
            if password and is_gofile_url(url):
                extra += ["-o", f"extractor.gofile.password={password}"]

            def _run_gdl(ck_path, extra_opts=None, use_cffi=False, ua=None, title="Downloading via gallery-dl"):
                args = _build_args(
                    "gallery", url, dest_dir, ck_path,
                    extra_args=extra_opts, use_curl_cffi=use_cffi, user_agent=ua,
                )
                proc = subprocess.Popen(
                    args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    universal_newlines=True, bufsize=1, start_new_session=True,
                    env=_gdl_env_for(url, use_curl_cffi=use_cffi),
                )
                state.attach_proc(task_id, proc)
                with ui.DirectoryProgressMonitor(
                    client, chat_id, msg_id, task_id, dest_dir,
                    stage_icon="⬇️", stage_title=title,
                ):
                    for line in iter(proc.stdout.readline, ""):
                        if state.is_cancelled(task_id):
                            break
                        gdl_log.append(line.rstrip())
                    proc.wait()
                if state.is_cancelled(task_id):
                    raise state.CancelledError("cancelled by user")
                return _list_real_files(dest_dir)

            # Pre-attach cached WAF clearance cookies if we already solved this host
            cached_ck, cached_ua = get_cached_waf_cookies(url, existing_cookie_file=cookie_file)
            try:
                got_files = _run_gdl(
                    cached_ck or cookie_file,
                    extra_opts=extra or None,
                    use_cffi=bool(cached_ck),
                    ua=cached_ua,
                )
            finally:
                if cached_ck:
                    try:
                        os.remove(cached_ck)
                    except OSError:
                        pass

            # Automatic WAF / 403 / DDoS-Guard / Cloudflare bypass retry
            if not got_files:
                tail_l = "\n".join(gdl_log[-15:]).lower()
                if any(k in tail_l for k in ("403", "ddos", "cloudflare", "challenge", "turnstile", "captcha")):
                    throttled_edit(
                        client, chat_id, msg_id,
                        "🛡️ 403 / WAF detected — solving challenge &amp; retrying with Chrome TLS…",
                        markup=cancel_kb(task_id), force=True,
                    )
                    waf_ck, waf_ua, method = solve_waf_challenge(url, existing_cookie_file=cookie_file)
                    try:
                        if waf_ck or curl_cffi_available():
                            got_files = _run_gdl(
                                waf_ck or cookie_file,
                                extra_opts=extra or None,
                                use_cffi=True,
                                ua=waf_ua,
                                title=f"Downloading ({method or 'Chrome TLS'})",
                            )
                    finally:
                        if waf_ck:
                            try:
                                os.remove(waf_ck)
                            except OSError:
                                pass

        if got_files:
            return got_files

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
