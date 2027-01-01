"""Runtime proxy & FlareSolverr manager (persisted in data/proxies.json + Drive).

Commands (admin-only):
  /proxy                         — show active proxies & FlareSolverr status
  /proxy set <scope> <url>       — scope: all | gdl | ig | ytdl
  /proxy clear [scope]           — remove proxy for scope (or all)
  /proxy solver <url|off>        — set or disable FlareSolverr endpoint
  /proxy test <url>              — test direct vs configured proxy on <url>

Credentials are stored in data/proxies.json (0o600), mirrored to AzBotData/proxies.json,
masked in chat output, and passed to child processes via environment variables (never argv).
"""
import json
import os
import re
import threading
import time
from urllib.parse import urlparse

from pyrogram import filters
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from . import config, state, datastore, log, ui
from .core import app
from .handlers_core import AdminOnly
from .utils import esc, guarded, safe_edit, safe_answer

logger = log.get(__name__)

PROXIES_FILE = os.path.join(config.DATA_DIR, "proxies.json")
SCOPES = ("all", "gdl", "ig", "ytdl")
_lock = threading.Lock()


def _load():
    try:
        with open(PROXIES_FILE, encoding="utf-8") as fh:
            d = json.load(fh)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save(data):
    tmp = PROXIES_FILE + ".tmp"
    os.makedirs(os.path.dirname(tmp), exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.replace(tmp, PROXIES_FILE)
    try:
        os.chmod(PROXIES_FILE, 0o600)
    except OSError:
        pass
    try:
        datastore.push_datafile(PROXIES_FILE, "proxies.json")
    except Exception as e:
        logger.warning(f"proxy_mgr: Drive mirror failed: {e}")


def mask_proxy(url):
    """Hide username:password in a proxy URL before displaying in chat or logs."""
    if not url:
        return "none"
    return re.sub(r"://([^:@/\s]+):([^@/\s]+)@", r"://\1:***@", str(url))


def get_proxy(scope="all"):
    """Resolve effective proxy URL for `scope` ('ig' | 'gdl' | 'ytdl' | 'all').
    Priority: saved scope -> saved 'all' -> env IG_PROXY (for 'ig')."""
    with _lock:
        d = _load()
    proxies = d.get("proxies") or {}
    val = (proxies.get(scope) or "").strip()
    if val:
        return val
    if scope != "all":
        val = (proxies.get("all") or "").strip()
        if val:
            return val
    if scope == "ig":
        return os.environ.get("IG_PROXY", "").strip() or None
    return None


def get_solver_url():
    with _lock:
        d = _load()
    return (d.get("solver") or os.environ.get("FLARESOLVERR_URL", "")).strip() or None


def set_proxy(scope, url):
    if scope not in SCOPES:
        raise ValueError(f"Scope must be one of: {', '.join(SCOPES)}")
    u = (url or "").strip()
    if not re.match(r"^(?:https?|socks5h?|socks4a?)://\S+$", u, re.I):
        raise ValueError("Proxy must start with http://, https://, socks5://, or socks5h://")
    with _lock:
        d = _load()
        d.setdefault("proxies", {})[scope] = u
        _save(d)
    logger.info(f"proxy_mgr: set {scope} -> {mask_proxy(u)}")


def clear_proxy(scope="all"):
    with _lock:
        d = _load()
        proxies = d.get("proxies") or {}
        if scope == "all":
            proxies.clear()
        else:
            proxies.pop(scope, None)
        d["proxies"] = proxies
        _save(d)
    logger.info(f"proxy_mgr: cleared {scope}")


def set_solver(url):
    u = (url or "").strip()
    with _lock:
        d = _load()
        if not u or u.lower() in ("off", "none", "clear", "del"):
            d.pop("solver", None)
        else:
            if not u.startswith(("http://", "https://")):
                raise ValueError("FlareSolverr URL must start with http:// or https://")
            d["solver"] = u.rstrip("/")
        _save(d)


def subprocess_env(scope="gdl"):
    """Return child-process env dict with HTTPS_PROXY/HTTP_PROXY set (never in argv),
    or None if no proxy is configured for `scope`."""
    p = get_proxy(scope)
    if not p:
        return None
    env = dict(os.environ)
    env["HTTPS_PROXY"] = p
    env["HTTP_PROXY"] = p
    env["ALL_PROXY"] = p
    return env


def solve_via_flaresolverr(url, proxy=None, timeout_ms=45000):
    """Best-effort FlareSolverr v1 cookie solve. Returns (cookies_list, user_agent) or (None, None)."""
    solver = get_solver_url()
    if not solver:
        return None, None
    import requests as _rq
    endpoint = solver if solver.endswith("/v1") else f"{solver}/v1"
    payload = {"cmd": "request.get", "url": url, "maxTimeout": timeout_ms}
    if proxy:
        payload["proxy"] = {"url": proxy}
    try:
        r = _rq.post(endpoint, json=payload, timeout=(15, 60))
        data = r.json()
        if data.get("status") == "ok":
            sol = data.get("solution") or {}
            return sol.get("cookies") or [], sol.get("userAgent") or ""
    except Exception as e:
        logger.warning(f"proxy_mgr: FlareSolverr solve failed for {url}: {e}")
    return None, None


def solve_to_cookie_file(url, base_cookie_file=None, scope="gdl"):
    """Solve WAF via FlareSolverr and write merged Netscape cookie temp file.
    Returns (temp_cookie_path_or_None, user_agent_str). Caller must remove path."""
    scookies, solver_ua = solve_via_flaresolverr(url, proxy=get_proxy(scope))
    if not scookies:
        return None, solver_ua or ""
    import tempfile as _tf
    ck_lines = ["# Netscape HTTP Cookie File"]
    if base_cookie_file and os.path.isfile(base_cookie_file):
        try:
            with open(base_cookie_file, encoding="utf-8", errors="replace") as _cf:
                ck_lines += [ln.rstrip() for ln in _cf if ln.strip() and not ln.startswith("# Netscape")]
        except OSError:
            pass
    for sc in scookies:
        dom = str(sc.get("domain") or "")
        if not dom or not sc.get("name"):
            continue
        inc = "TRUE" if dom.startswith(".") else "FALSE"
        sec = "TRUE" if sc.get("secure") else "FALSE"
        try:
            exp = int(float(sc.get("expiry") or 0))
        except (TypeError, ValueError):
            exp = 0
        ck_lines.append(f"{dom}\t{inc}\t{sc.get('path', '/')}\t{sec}\t{exp}\t{sc['name']}\t{sc.get('value', '')}")
    tf = _tf.NamedTemporaryFile(mode="w", prefix="azfs_", suffix=".txt", delete=False, encoding="utf-8")
    tf.write("\n".join(ck_lines) + "\n")
    tf.close()
    try:
        os.chmod(tf.name, 0o600)
    except OSError:
        pass
    return tf.name, solver_ua or ""


def _probe_url(url, proxy=None):
    """Probe `url` using curl_cffi (Chrome impersonation) or requests fallback."""
    t0 = time.time()
    try:
        from curl_cffi import requests as _crq
        kw = {"impersonate": "chrome", "timeout": 20, "allow_redirects": True}
        if proxy:
            kw["proxies"] = {"http": proxy, "https": proxy}
        r = _crq.get(url, **kw)
        ms = int((time.time() - t0) * 1000)
        srv = r.headers.get("server") or "?"
        return r.status_code, srv, ms, None
    except ImportError:
        import requests as _rq
        kw = {"timeout": 20, "allow_redirects": True}
        if proxy:
            kw["proxies"] = {"http": proxy, "https": proxy}
        r = _rq.get(url, **kw)
        ms = int((time.time() - t0) * 1000)
        srv = r.headers.get("server") or "?"
        return r.status_code, srv, ms, None
    except Exception as e:
        ms = int((time.time() - t0) * 1000)
        return 0, "err", ms, str(e)[:120]


def _render_proxy_card():
    with _lock:
        d = _load()
    proxies = d.get("proxies") or {}
    env_ig = os.environ.get("IG_PROXY", "").strip()
    solver = get_solver_url()
    rows = [
        ("🌐 <b>Global (all)</b>", f"<code>{esc(mask_proxy(proxies.get('all')))}</code>"),
        ("🖼 <b>gallery-dl (gdl)</b>", f"<code>{esc(mask_proxy(proxies.get('gdl')))}</code>"),
        ("📷 <b>Instagram (ig)</b>", f"<code>{esc(mask_proxy(proxies.get('ig') or env_ig))}</code>" + (" <i>(.env)</i>" if not proxies.get("ig") and env_ig else "")),
        ("🎬 <b>yt-dlp (ytdl)</b>", f"<code>{esc(mask_proxy(proxies.get('ytdl')))}</code>"),
        ("🛡 <b>FlareSolverr</b>", f"<code>{esc(solver)}</code>" if solver else "<i>off</i>"),
    ]
    footer = (
        "\n<b>Commands</b>\n"
        "├ <code>/proxy set &lt;all|gdl|ig|ytdl&gt; &lt;proxy_url&gt;</code>\n"
        "├ <code>/proxy clear [scope]</code>\n"
        "├ <code>/proxy solver &lt;http://host:8191|off&gt;</code>\n"
        "└ <code>/proxy test &lt;url&gt;</code>"
    )
    text = ui.card("🛡 Proxy &amp; WAF Bypass Settings", rows, footer=footer, quote_rows=True)
    kb_rows = []
    if proxies or solver:
        kb_rows.append([InlineKeyboardButton("🧹 Clear All Proxies", callback_data="pxy:clearall")])
    kb_rows.append([ui.close_btn()])
    return text, InlineKeyboardMarkup(kb_rows)


@app.on_message(filters.command("proxy") & AdminOnly)
@guarded
def cmd_proxy(client, message):
    parts = (message.text or message.caption or "").split()
    if len(parts) < 2:
        text, kb = _render_proxy_card()
        return message.reply_text(text, reply_markup=kb)

    sub = parts[1].lower()
    if sub == "set" and len(parts) >= 4:
        scope, purl = parts[2].lower(), parts[3].strip()
        try:
            message.delete()
        except Exception:
            pass
        try:
            set_proxy(scope, purl)
            return client.send_message(
                message.chat.id,
                f"✅ Saved <b>{esc(scope)}</b> proxy: <code>{esc(mask_proxy(purl))}</code>\n"
                "<i>Your message was deleted to protect credentials; mirrored to Drive.</i>",
            )
        except Exception as e:
            return client.send_message(message.chat.id, f"❌ <code>{esc(e)}</code>")

    if sub in ("clear", "del", "rm", "off"):
        scope = parts[2].lower() if len(parts) >= 3 else "all"
        clear_proxy(scope)
        return message.reply_text(f"🗑 Cleared proxy for <code>{esc(scope)}</code>.")

    if sub == "solver" and len(parts) >= 3:
        try:
            set_solver(parts[2])
            cur = get_solver_url()
            return message.reply_text(
                f"✅ FlareSolverr set to <code>{esc(cur)}</code>." if cur else "🗑 FlareSolverr disabled."
            )
        except Exception as e:
            return message.reply_text(f"❌ <code>{esc(e)}</code>")

    if sub == "test" and len(parts) >= 3:
        url = parts[2].strip()
        if not url.startswith(("http://", "https://")):
            return message.reply_text("⚠️ Pass a full http(s) URL to test.")
        notice = message.reply_text(f"🔎 Testing connectivity to <code>{esc(url[:80])}</code>…")
        host = (urlparse(url).hostname or "").lower()
        scope = "ig" if "instagram.com" in host else "gdl"
        p = get_proxy(scope)
        c1, s1, ms1, e1 = _probe_url(url, proxy=None)
        rows = [
            ("🌐 <b>Direct IP</b>", f"HTTP <code>{c1}</code> ({esc(s1)}) • <code>{ms1}ms</code>" + (f" — <code>{esc(e1)}</code>" if e1 else "")),
        ]
        if p:
            c2, s2, ms2, e2 = _probe_url(url, proxy=p)
            rows.append((
                f"🛡 <b>Proxy ({scope})</b>",
                f"HTTP <code>{c2}</code> ({esc(s2)}) • <code>{ms2}ms</code>" + (f" — <code>{esc(e2)}</code>" if e2 else ""),
            ))
        else:
            rows.append(("🛡 <b>Proxy</b>", "<i>none configured</i>"))
        txt = ui.card("🧪 Proxy &amp; WAF Test", rows, subtitle=f"<code>{esc(url[:90])}</code>", quote_rows=True)
        return safe_edit(client, message.chat.id, notice.id, txt)

    text, kb = _render_proxy_card()
    message.reply_text(text, reply_markup=kb)


@app.on_callback_query(filters.regex(r"^pxy:clearall$"))
@guarded
def cb_proxy_clearall(client, cq):
    if config.ADMIN_ID and (not cq.from_user or str(cq.from_user.id) != config.ADMIN_ID):
        return safe_answer(cq, "🔒 Admin only.", show_alert=True)
    clear_proxy("all")
    set_solver("off")
    safe_answer(cq, "🧹 Cleared all proxies")
    text, kb = _render_proxy_card()
    safe_edit(app, cq.message.chat.id, cq.message.id, text, reply_markup=kb)
