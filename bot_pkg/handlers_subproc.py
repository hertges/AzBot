import os, re, time, shutil, subprocess, threading

from pyrogram import filters
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from . import config, state, drive, uploader, log, ui
from .core import app
from .utils import bar, throttled_edit, new_task_id, zip_dir, fmtsz, fmt_time, autoclean_if_enabled, guarded, safe_edit, safe_answer, esc, split_dash_args, file_anchor, done_kb as mk_kb
from .dispatcher import LiveDispatcher
from .handlers_core import Authorized, AdminOnly, cancel_kb

logger = log.get(__name__)

# Percentage is OPTIONAL: while aria2c fetches magnet metadata it prints
# "[#abc 0B/0B CN:8 DL:0B]" with no "(NN%)" — requiring it made the whole
# metadata phase invisible. CN/SD/UL are peers/seeds/upload-speed when
# aria2c prints them (torrent downloads); absent for plain HTTP.
ARIA2_PROGRESS_RE = re.compile(
    r"\[#\w+\s+([\d.]+\w+)/([\d.]+\w+)(?:\((\d+)%\))?"
    r"(?:\s+CN:(\d+))?(?:\s+SD:(\d+))?.*?DL:([\d.]+\w+)(?:\s+UL:([\d.]+\w+))?"
)
ETA_RE = re.compile(r"ETA:(\S+)")
FILE_RE = re.compile(r"^\s*FILE:\s*(.+)$")

_TRACKER_CACHE = {"ts": 0.0, "val": ""}


def _bt_trackers():
    """Fresh public tracker list (ngosang/trackerslist), cached 6h.
    Many magnets carry no/weak trackers — without these, DHT-only
    discovery is slow and zero-peer torrents look dead."""
    now = time.time()
    if _TRACKER_CACHE["val"] and now - _TRACKER_CACHE["ts"] < 6 * 3600:
        return _TRACKER_CACHE["val"]
    try:
        import requests as _rq
        r = _rq.get(
            "https://raw.githubusercontent.com/ngosang/trackerslist/master/trackers_best.txt",
            timeout=10,
        )
        if r.ok:
            lst = [ln.strip() for ln in r.text.splitlines() if ln.strip()]
            if lst:
                _TRACKER_CACHE.update(ts=now, val=",".join(lst))
    except Exception as e:
        logger.debug(f"tracker fetch skipped: {e}")
    return _TRACKER_CACHE["val"]


_YTDLP_PREFER_HOSTS = (
    "youtube.com", "youtu.be", "music.youtube.com",
    "vimeo.com", "dailymotion.com", "twitch.tv", "clips.twitch.tv",
    "soundcloud.com", "bilibili.com", "nicovideo.jp",
    "streamable.com", "rumble.com", "odysee.com", "tiktok.com",
    "facebook.com", "fb.watch",
)

def is_gallery_dl_url(url):
    """True when gallery-dl has a dedicated (non-generic) extractor for `url`
    and the host isn't better served by yt-dlp (YouTube/TikTok/Twitch/etc.)."""
    if not url or not url.startswith(("http://", "https://")):
        return False
    try:
        from urllib.parse import urlparse
        host = (urlparse(url).hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        if any(host == h or host.endswith("." + h) for h in _YTDLP_PREFER_HOSTS):
            return False
        if host in ("drive.google.com", "drive.usercontent.google.com", "docs.google.com"):
            return False
    except Exception:
        return False
    try:
        from gallery_dl import extractor as _gdl_ext
        ext = _gdl_ext.find(url)
        if ext is None:
            return False
        cat = (getattr(ext, "category", "") or "").lower()
        return bool(cat) and cat not in ("generic", "directlink", "recursive", "oauth", "noop")
    except Exception:
        return False


def _gdl_env_for(url, use_curl_cffi=False):
    try:
        from . import net_helpers
        return net_helpers.subprocess_proxy_env(url, tool="gallery", use_curl_cffi=use_curl_cffi)
    except Exception:
        return None


# File-host extractors where --download-archive should NOT skip re-runs
# (users routinely run /gallery then /galleryu or /gm on the same Gofile/Bunkr link).
_FILEHOST_SKIP_LEDGER = (
    "gofile.io", "bunkr.", "bunkrr.", "cyberdrop.", "saint2.", "saint.",
    "pixeldrain.com", "mega.nz", "mediafire.com", "anonfiles.", "catbox.moe",
)


def _delete_gdl_config():
    from . import datastore
    removed_local = False
    for p in (config.GDL_CONFIG_FILE, config.ROOT_GDL_CONFIG):
        if p and os.path.exists(p):
            try:
                os.remove(p)
                removed_local = True
            except OSError:
                pass
    removed_drive = False
    try:
        removed_drive = bool(datastore.delete_remote_datafile("gallery-dl.conf"))
    except Exception:
        pass
    return removed_local, removed_drive


def _gdlconf_view():
    cfg = state.resolve_gdl_config()
    status = f"<code>{esc(os.path.relpath(cfg, config._BASE_DIR))}</code>" if cfg else "<i>none</i>"
    text = ui.card(
        "🖼 gallery-dl Configuration",
        [
            ("📄 <b>Active file</b>", status),
            ("⚙️ <b>Env overrides</b>", f"<code>{len(config.GALLERY_DL_OPTIONS)}</code> key(s)"),
        ],
        footer="\nReply to a JSON <code>gallery-dl.conf</code> with <code>/gdlconf</code> to install, or use <code>/gdlconf del</code> to remove.",
        quote_rows=True,
    )
    rows = []
    if cfg:
        rows.append([
            InlineKeyboardButton("📄 View JSON", callback_data="gdlconf:view"),
            InlineKeyboardButton("🗑 Remove Config", callback_data="gdlconf:del"),
        ])
    rows.append([ui.close_btn()])
    return text, InlineKeyboardMarkup(rows)


@app.on_message(filters.command("gdlconf") & AdminOnly)
@guarded
def cmd_gdlconf(client, message):
    """Upload, inspect, or delete gallery-dl.conf (anasty17 MLTB style)."""
    from . import datastore
    parts = (message.text or message.caption or "").split(maxsplit=1)
    arg = parts[1].strip().lower() if len(parts) > 1 else ""
    if arg in ("del", "rm", "delete", "clear", "remove"):
        loc, drv = _delete_gdl_config()
        return message.reply_text(
            f"🗑 <b>gallery-dl.conf removed</b> (local={loc}, Drive={drv})."
            if (loc or drv) else "ℹ️ No <code>gallery-dl.conf</code> is currently installed."
        )
    doc_msg = message if message.document else (
        message.reply_to_message if (message.reply_to_message and message.reply_to_message.document) else None
    )
    if doc_msg:
        import json as _j
        tmp = config.GDL_CONFIG_FILE + ".tmp"
        client.download_media(doc_msg, file_name=tmp)
        try:
            with open(tmp, encoding="utf-8-sig") as fh:
                parsed = _j.load(fh)
            if not isinstance(parsed, dict):
                raise ValueError("gallery-dl.conf must be a JSON object")
            os.replace(tmp, config.GDL_CONFIG_FILE)
            try:
                os.chmod(config.GDL_CONFIG_FILE, 0o600)
            except OSError:
                pass
            try:
                datastore.push_datafile(config.GDL_CONFIG_FILE, "gallery-dl.conf")
            except Exception:
                pass
            return message.reply_text(
                f"✅ <b>gallery-dl.conf saved &amp; mirrored to Drive!</b>\n"
                f"Sections: <code>{esc(', '.join(sorted(parsed.keys())))}</code>"
            )
        except Exception as e:
            try:
                os.remove(tmp)
            except OSError:
                pass
            return message.reply_text(f"❌ Invalid JSON in gallery-dl.conf: <code>{esc(str(e)[:200])}</code>")
    text, kb = _gdlconf_view()
    message.reply_text(text, reply_markup=kb)


@app.on_callback_query(filters.regex(r"^gdlconf:(view|del|back)$"))
@guarded
def cb_gdlconf(client, cq):
    if config.ADMIN_ID and (not cq.from_user or str(cq.from_user.id) != config.ADMIN_ID):
        return safe_answer(cq, "🔒 Admin only.", show_alert=True)
    action = cq.data.split(":", 1)[1]
    if action == "del":
        loc, drv = _delete_gdl_config()
        safe_answer(cq, "🗑 Removed" if (loc or drv) else "Already empty")
        text, kb = _gdlconf_view()
        return safe_edit(app, cq.message.chat.id, cq.message.id, text, reply_markup=kb)
    if action == "view":
        safe_answer(cq)
        cfg = state.resolve_gdl_config()
        if not cfg:
            text, kb = _gdlconf_view()
            return safe_edit(app, cq.message.chat.id, cq.message.id, text, reply_markup=kb)
        try:
            raw = open(cfg, encoding="utf-8", errors="replace").read()[:3200]
        except OSError as e:
            raw = f"Error reading file: {e}"
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("⬅️ Back", callback_data="gdlconf:back"),
            InlineKeyboardButton("🗑 Remove", callback_data="gdlconf:del"),
        ]])
        return safe_edit(app, cq.message.chat.id, cq.message.id,
                         f"📄 <b>gallery-dl.conf</b>\n<pre>{esc(raw)}</pre>", reply_markup=kb)
    safe_answer(cq)
    text, kb = _gdlconf_view()
    safe_edit(app, cq.message.chat.id, cq.message.id, text, reply_markup=kb)


# ── /proxy — Live Proxy, FlareSolverr & User-Agent Manager (AdminOnly) ────
def _render_proxy_card():
    from . import net_helpers as _nh
    nc = _nh.get_net_config()

    def _val(key, env_val):
        live = nc.get(key)
        if live:
            return f"🟢 <code>{esc(_nh.mask_proxy_creds(live))}</code> <i>(live)</i>"
        if env_val:
            return f"🔵 <code>{esc(_nh.mask_proxy_creds(env_val))}</code> <i>(.env)</i>"
        return "<i>direct (none)</i>"

    furl = _nh.flaresolverr_url()
    f_lbl = f"🟢 <code>{esc(furl)}</code>" if furl else "<i>not set</i>"
    ua = _nh.gdl_user_agent()
    ua_lbl = f"<code>{esc(ua[:65])}</code>" if ua else "<i>auto (Chrome)</i>"
    cffi_lbl = "🟢 installed (Chrome TLS)" if _nh.curl_cffi_available() else "🔴 missing"

    rows = [
        ("🌐 <b>Global proxy</b>", _val("proxy_global", config.PROXY_URL)),
        ("🖼️ <b>gallery-dl proxy</b>", _val("proxy_gdl", config.GDL_PROXY)),
        ("📺 <b>YouTube proxy</b>", _val("proxy_yt", config.YT_PROXY)),
        ("📷 <b>Instagram proxy</b>", _val("proxy_ig", config.IG_PROXY)),
        ("🛡️ <b>FlareSolverr</b>", f_lbl),
        ("🕵️ <b>User-Agent</b>", ua_lbl),
        ("⚡ <b>curl_cffi</b>", cffi_lbl),
    ]
    footer = (
        "\n<b>Commands:</b>\n"
        "• <code>/proxy set gdl http://user:pass@host:port</code> (or <code>global</code>/<code>yt</code>/<code>ig</code>)\n"
        "• <code>/proxy solver http://127.0.0.1:8191/v1</code> (or <code>off</code>)\n"
        "• <code>/proxy ua Mozilla/5.0 ...</code> (or <code>off</code>)\n"
        "• <code>/proxy off gdl</code> (or <code>all</code>)\n"
        "• <code>/proxy test https://simpcity.cr/...</code>"
    )
    return ui.card("🌐 Network, Proxy &amp; Anti-WAF", rows, footer=footer, quote_rows=True)


@app.on_message(filters.command("proxy") & AdminOnly)
@guarded
def cmd_proxy(client, message):
    from . import net_helpers as _nh
    parts = (message.text or message.caption or "").split(maxsplit=2)
    sub_cmd = parts[1].lower() if len(parts) > 1 else ""
    rest = parts[2].strip() if len(parts) > 2 else ""

    if not sub_cmd or sub_cmd in ("status", "show", "list"):
        return message.reply_text(_render_proxy_card(), disable_web_page_preview=True)

    scope_map = {
        "global": "proxy_global", "all": "proxy_global",
        "gdl": "proxy_gdl", "gallery": "proxy_gdl",
        "yt": "proxy_yt", "youtube": "proxy_yt",
        "ig": "proxy_ig", "instagram": "proxy_ig",
    }

    if sub_cmd == "set":
        sp = rest.split(maxsplit=1)
        if len(sp) < 2 or sp[0].lower() not in scope_map:
            return message.reply_text(
                "⚠️ Usage: <code>/proxy set &lt;global|gdl|yt|ig&gt; &lt;http://...|socks5://...&gt;</code>"
            )
        # Delete command message so proxy credentials don't linger in chat history
        try:
            message.delete()
        except Exception:
            pass
        key = scope_map[sp[0].lower()]
        val = sp[1].strip()
        _nh.set_net_opt(key, val)
        return client.send_message(
            message.chat.id,
            f"✅ Saved <b>{esc(sp[0].lower())}</b> proxy: "
            f"<code>{esc(_nh.mask_proxy_creds(val))}</code>\n"
            f"☁️ Mirrored to Drive (takes effect immediately, no restart needed).",
            disable_web_page_preview=True,
        )

    if sub_cmd in ("off", "del", "clear", "rm"):
        target = rest.lower() or "all"
        if target == "all":
            _nh.clear_all_net_opts()
            return message.reply_text("🧹 Cleared all live <code>/proxy</code> overrides (falls back to <code>.env</code>).")
        if target in ("solver", "flaresolverr"):
            _nh.set_net_opt("flaresolverr_url", "")
            return message.reply_text("🧹 Cleared live FlareSolverr URL.")
        if target in ("ua", "useragent", "user-agent"):
            _nh.set_net_opt("gdl_user_agent", "")
            return message.reply_text("🧹 Cleared custom User-Agent.")
        if target in scope_map:
            _nh.set_net_opt(scope_map[target], "")
            return message.reply_text(f"🧹 Cleared live <b>{esc(target)}</b> proxy.")
        return message.reply_text("⚠️ Specify <code>global</code>, <code>gdl</code>, <code>yt</code>, <code>ig</code>, <code>solver</code>, <code>ua</code>, or <code>all</code>.")

    if sub_cmd in ("solver", "flaresolverr"):
        if not rest or rest.lower() in ("off", "none", "clear"):
            _nh.set_net_opt("flaresolverr_url", "")
            return message.reply_text("🧹 Cleared live FlareSolverr URL.")
        _nh.set_net_opt("flaresolverr_url", rest)
        return message.reply_text(
            f"✅ FlareSolverr set to <code>{esc(rest)}</code> (saved &amp; mirrored to Drive)."
        )

    if sub_cmd in ("ua", "useragent", "user-agent"):
        if not rest or rest.lower() in ("off", "none", "clear"):
            _nh.set_net_opt("gdl_user_agent", "")
            return message.reply_text("🧹 Cleared custom User-Agent.")
        _nh.set_net_opt("gdl_user_agent", rest)
        return message.reply_text(f"✅ gallery-dl User-Agent saved:\n<code>{esc(rest[:120])}</code>")

    if sub_cmd == "test":
        url = rest.split()[0] if rest else ""
        if not url.startswith(("http://", "https://")):
            return message.reply_text("⚠️ Usage: <code>/proxy test https://simpcity.cr/...</code>")
        wait = message.reply_text(f"🧪 Probing <code>{esc(url[:70])}</code>…")
        res = _nh.probe_url_waf(url, chat_id=message.chat.id)
        if res.get("error"):
            return safe_edit(
                client, message.chat.id, wait.id,
                f"❌ Probe error for <code>{esc(url[:70])}</code>:\n<code>{esc(res['error'])}</code>",
            )
        st = res["status"]
        srv = res["server"] or "unknown"
        solved = res["solved_by"]
        if st and st < 400:
            verdict = f"✅ Reachable (HTTP <code>{st}</code>)"
        elif solved:
            verdict = f"✅ Initial HTTP <code>{st}</code> (<code>{esc(srv)}</code>) — <b>bypassed via {esc(solved)}!</b>"
        else:
            verdict = (
                f"❌ Blocked: HTTP <code>{st}</code> (<code>{esc(srv)}</code>)\n"
                f"<i>Built-in DDoS-Guard solver did not clear this IP. "
                f"Set an unblocked residential proxy via <code>/proxy set gdl &lt;proxy&gt;</code> "
                f"or a FlareSolverr/Byparr instance via <code>/proxy solver &lt;url&gt;</code>.</i>"
            )
        rows = [
            ("🌐 <b>Proxy</b>", f"<code>{esc(res['proxy'])}</code>"),
            ("🍪 <b>Cookie</b>", f"<code>{esc(res['cookie'])}</code>"),
            ("⚡ <b>curl_cffi</b>", "🟢 ON" if res["curl_cffi"] else "🔴 OFF"),
            ("🛡️ <b>FlareSolverr</b>", "🟢 ON" if res["flaresolverr"] else "⚪ OFF"),
            ("📡 <b>Result</b>", verdict),
        ]
        return safe_edit(
            client, message.chat.id, wait.id,
            ui.card("🧪 WAF / Proxy Probe", rows, quote_rows=True),
            disable_web_page_preview=True,
        )

    message.reply_text(_render_proxy_card(), disable_web_page_preview=True)


def _gdl_conf_has_key(cfg_path, dotted_key):
    """True when user's gallery-dl.conf explicitly sets dotted_key (e.g. 'extractor.browser')."""
    if not cfg_path or not os.path.isfile(cfg_path):
        return False
    try:
        import json as _j
        with open(cfg_path, encoding="utf-8-sig") as fh:
            node = _j.load(fh)
        for part in dotted_key.split("."):
            if not isinstance(node, dict) or part not in node:
                return False
            node = node[part]
        return True
    except Exception:
        return False


def _build_args(cmd, url, task_dir, cookie_file, extra_args=None,
                use_curl_cffi=False, user_agent=None):
    if cmd == "torrent":
        # WZML-X-style BT tuning: DHT (persisted across runs so the routing
        # table is warm), PEX/LPD discovery, unlimited peers, and
        # --bt-request-peer-speed-limit raised from aria2's 50K default
        # (past 50KB/s aria2 otherwise stops asking peers for more pieces).
        # --max-connection-per-server is HTTP-only and useless here.
        try:
            os.makedirs(config.DATA_DIR, exist_ok=True)
        except OSError:
            pass
        args = ["aria2c", "--seed-time=0", "--file-allocation=none",
                "--allow-overwrite=true", "--follow-torrent=true",
                "--enable-dht=true",
                f"--dht-file-path={os.path.join(config.DATA_DIR, 'dht.dat')}",
                "--enable-peer-exchange=true", "--bt-enable-lpd=true",
                "--bt-max-peers=0", "--bt-request-peer-speed-limit=50M",
                "--bt-tracker-connect-timeout=15", "--bt-tracker-timeout=15",
                "--bt-stop-timeout=300",
                "--summary-interval=2",
                "-d", task_dir]
        _trk = _bt_trackers()
        if _trk:
            args.append(f"--bt-tracker={_trk}")
        if cookie_file:
            # Login-walled .torrent URLs (tracker/http seeds) need the jar;
            # aria2c matches cookies per-domain itself.
            args += ["--load-cookies", cookie_file]
        if extra_args:
            args += list(extra_args)
        args.append(url)
        return args
    if cmd == "gallery":
        import json as _j
        from .handlers_instagram import GDL_TUNING_ARGS
        from . import net_helpers as _nh

        eff_ua = user_agent or _nh.gdl_user_agent()
        args = _nh.gdl_cmd_prefix(use_curl_cffi=use_curl_cffi) + ["--dest", task_dir]
        gdl_cfg = state.resolve_gdl_config()
        if gdl_cfg:
            args += ["--config", gdl_cfg]

        # Apply GDL_TUNING_ARGS without clobbering keys the user explicitly
        # configured in /gdlconf (gallery-dl.conf) or when an explicit UA is set.
        i = 0
        while i < len(GDL_TUNING_ARGS):
            tok = GDL_TUNING_ARGS[i]
            if tok == "-o" and i + 1 < len(GDL_TUNING_ARGS):
                kv = GDL_TUNING_ARGS[i + 1]
                k_name = kv.split("=", 1)[0].strip()
                skip = False
                if gdl_cfg and _gdl_conf_has_key(gdl_cfg, k_name):
                    skip = True
                if eff_ua and k_name in ("extractor.browser", "extractor.instagram.browser"):
                    skip = True
                if not skip:
                    args += ["-o", kv]
                i += 2
            else:
                args.append(tok)
                i += 1

        # Apply MLTB-style GALLERY_DL_OPTIONS env overrides
        for k, v in (config.GALLERY_DL_OPTIONS or {}).items():
            val_s = _j.dumps(v) if isinstance(v, (bool, int, float, list, dict)) else str(v)
            args += ["-o", f"{k}={val_s}"]
        if eff_ua:
            args += [
                "-o", f"extractor.user-agent={eff_ua}",
                "-o", f"extractor.headers.User-Agent={eff_ua}",
            ]
        if cookie_file:
            args += ["--cookies", cookie_file, "-o", "extractor.cookies-update=false"]
        if extra_args:
            args += list(extra_args)
        args.append(url)
        return args
    if cmd == "clone":
        args = ["wget", "--mirror", "--convert-links", "--adjust-extension",
                "--page-requisites", "--no-parent", "-e", "robots=off",
                "-P", task_dir]
        if cookie_file:
            args += ["--load-cookies", cookie_file]
        if extra_args:
            args += list(extra_args)
        args.append(url)
        return args
    return []


def _parse_aria2_error(lines):
    """First meaningful error line from aria2/gallery-dl/wget output.
    Cloudflare/challenge markers win over everything (they explain the
    failure; a bare HTTP code doesn't), then gallery-dl's HttpError /
    ChallengeError lines, then aria2 status=NNN, then generic errors."""
    joined = "\n".join(lines).lower()
    if "cloudflare" in joined or "challenge" in joined:
        for line in lines:
            low = line.lower()
            if "cloudflare" in low or "challenge" in low:
                return line.strip()[:180]
    for line in lines:
        if any(k in line for k in ("AuthRequired", "AuthenticationError", "HttpError", "ChallengeError", "NotFoundError")):
            return line.strip()[:180]
        m = re.search(r"status=(\d{3})", line)
        if m:
            return f"HTTP {m.group(1)}"
        if "[ERROR]" in line or "[error]" in line or "Exception:" in line:
            return line.strip()[:180]
    return None


@app.on_message(filters.command([
    "gallery", "g", "galleryl", "gm", "gallerym",
    "galleryz", "galleryzm",
    "galleryu", "gu", "galleryul", "galleryum", "gum",
    "clone", "clonem",
]) & Authorized)
@guarded
def cmd_subprocess(client, message):
    """gallery-dl & wget front-ends with global action flags:
        /gallery /g /galleryl      — files to this chat
        /gm /gallerym              — mirror files to Drive (#folder preserves subdirs)
        /galleryz / /galleryzm     — pack into one zip → chat / Drive
        /galleryu /gu /galleryul   — download & unpack archives → chat
        /galleryum /gum            — download & unpack archives → Drive
        /clone / /clonem           — wget mirror → chat / Drive
    Global flags supported on ALL of the above:
        -z/--zip  -e/--unzip  -p <password>  -s <size>  | rename  #folder  -- [raw flags]"""
    from .utils import parse_payload, extract_global_flags
    cmd = message.command[0]
    _cmd_text = (message.text or message.caption or "").split(maxsplit=1)
    raw = _cmd_text[1] if len(_cmd_text) > 1 else ""
    if not raw.strip() and message.reply_to_message:
        raw = message.reply_to_message.text or message.reply_to_message.caption or ""
    raw, flags = extract_global_flags(raw)
    extra_args = flags["extra_args"]
    if extra_args and (not message.from_user or str(message.from_user.id) != config.ADMIN_ID):
        return message.reply_text("🔒 Passing raw CLI flags after <code>--</code> is restricted to the bot admin.")
    links, rename, folder = parse_payload(raw)
    if not links:
        return message.reply_text(
            f"⚠️ Usage: <code>/{esc(cmd)} &lt;url&gt;</code> [links…] [-z|-e] [-p pass] [| name] [#folder]"
            f" [<code>-- raw flags</code>]")

    unzip_output = bool(flags["unzip"])
    zip_output = bool(flags["zip"])
    if cmd in ("gallery", "g", "galleryl"):
        tool, dest = "gallery", "telegram"
    elif cmd in ("gm", "gallerym"):
        tool, dest = "gallery", "drive"
        if not drive.enabled():
            return message.reply_text("☁️ Drive isn't configured — use <code>/gallery</code> instead.")
    elif cmd == "galleryz":
        tool, dest, zip_output = "gallery", "telegram", True
    elif cmd == "galleryzm":
        tool, dest, zip_output = "gallery", "drive", True
        if not drive.enabled():
            return message.reply_text("☁️ Drive isn't configured — use <code>/galleryz</code> instead.")
    elif cmd in ("galleryu", "gu", "galleryul"):
        tool, dest, unzip_output = "gallery", "telegram", True
    elif cmd in ("galleryum", "gum"):
        tool, dest, unzip_output = "gallery", "drive", True
        if not drive.enabled():
            return message.reply_text("☁️ Drive isn't configured — use <code>/galleryu</code> instead.")
    elif cmd == "clonem":
        tool, dest = "clone", "drive"
        if not drive.enabled():
            return message.reply_text("☁️ Drive isn't configured — use <code>/clone</code> instead.")
    else:  # clone
        tool, dest = "clone", "telegram"

    for url in links:
        queue_subprocess_job(
            client, message, tool, url, dest=dest,
            zip_output=zip_output, unzip_output=unzip_output,
            extra_args=extra_args, folder=folder, rename=rename,
            password=flags["password"], split_bytes=flags["split_bytes"],
        )


def queue_subprocess_job(client, message, cmd, url, dest="telegram", zip_output=False,
                         extra_args=None, folder=None, anchor=None, input_file=None,
                         unzip_output=False, rename=None, password=None, split_bytes=None):
    # input_file — a local .torrent downloaded from a replied Telegram file;
    # aria2c reads it directly and the job deletes it when done.
    def _drop_input():
        if input_file:
            try:
                os.remove(input_file)
            except OSError:
                pass
    if dest == "drive" and not drive.enabled():
        _drop_input()
        return message.reply_text("❌ Drive isn't configured on this bot.")
    if not state.ensure_free(config.MIN_FREE_MB):
        _drop_input()
        return message.reply_text("❌ Disk full, try again later.")
    task_id = new_task_id()
    task_dir = os.path.join(config.DOWNLOAD_DIR, task_id)
    mode_icon = "📂📦" if (unzip_output and zip_output) else ("📂" if unzip_output else ("📦" if zip_output else ""))
    tag = f"{mode_icon}→{config.DEST_LABEL[dest]}"
    status = message.reply_text(
        f"⚡ Queued <code>/{esc(cmd)}</code> {tag} — <code>{esc(task_id)}</code>",
        reply_markup=cancel_kb(task_id),
        disable_web_page_preview=True,
    )
    state.register_job(task_id, message.chat.id, status.id, cmd, task_dir)
    state.register_url(url, task_id)
    state.task_queue.put((run_subprocess_job,
                           (client, message.chat.id, status.id, cmd, url, task_id, message.id,
                            dest, zip_output, extra_args, folder,
                            anchor if anchor is not None else file_anchor(message),
                            input_file, unzip_output, rename, password, split_bytes)))
    return task_id   # callers (e.g. the leech-job IG handoff) show which job took over


def run_subprocess_job(client, chat_id, msg_id, cmd, url, task_id, reply_to,
                       dest="telegram", zip_output=False, extra_args=None, folder=None,
                       file_anchor=None, input_file=None, unzip_output=False,
                       rename=None, password=None, split_bytes=None, cleanup=True):
    task_dir = os.path.join(config.DOWNLOAD_DIR, task_id)
    os.makedirs(task_dir, exist_ok=True)
    # Per-job temp cookie file via ExitStack (same lifetime as this job):
    # system-temp 0o600 file, never the master profile (tools write their
    # jar back) and never inside task_dir (dispatcher would upload it).
    # Cookies apply to ALL THREE tools incl. torrent (--load-cookies).
    # MLTB-style domain-aware direct cookie path (read-only for gallery-dl/aria2c/wget)
    cookie_file = state.resolve_cookie_path(chat_id, url=url)
    # per-URL download-archive ledger (IG-index mechanism, generic): mounted
    # by _build_args for gallery jobs; mirrored to Drive after the run so it
    # survives redeploys — re-running the same URL fetches only NEW items.
    import hashlib as _hl
    archive_db = os.path.join(config.INDEX_DIR,
                              f"g_{_hl.md5(url.encode()).hexdigest()}.txt")
    # gallery-dl records an item in its archive the moment it FETCHES it. With
    # the real ledger mounted, a cancelled / stalled / upload-failed run left
    # every fetched item marked "done" forever — re-running the URL then
    # downloaded nothing and there was no way to reset it. Mount a per-job
    # COPY instead; it replaces the real ledger only when the job succeeds.
    job_archive = f"{archive_db}.{task_id}.tmp"
    had_ledger = os.path.exists(archive_db)

    def _commit_archive():
        try:
            if os.path.exists(job_archive):
                os.replace(job_archive, archive_db)
        except OSError as _e:
            logger.warning(f"[{task_id}] couldn't commit gallery ledger: {_e}")
    # Zipped output waits for the whole job then uploads one file, so it
    # doesn't make sense to also live-stream individual files as they land.
    # Torrent: NO live watching — BitTorrent writes pieces out-of-order
    # into final filenames, so a >2s peer pause made the watcher upload
    # a half-downloaded file and DELETE it under aria2c. Torrent files
    # are submitted explicitly after the process exits (below).
    disp = None if (zip_output or unzip_output) else LiveDispatcher(
        client, chat_id, msg_id, task_dir, dest, reply_to=file_anchor,
        task_id=task_id, folder=folder, watch=(cmd != "torrent"),
        split_bytes=split_bytes)
    full_log = []
    try:
        seedr_ran = False
        if cmd == "torrent" and not unzip_output:
            from . import seedr_driver
            _tmode = state.get_torrent_mode(chat_id)
            _use_seedr = (_tmode == "seedr") or (_tmode == "auto" and seedr_driver.enabled())
            if _use_seedr:
                if not seedr_driver.enabled():
                    return throttled_edit(
                        client, chat_id, msg_id,
                        "❌ Torrent mode is set to <b>Seedr</b>, but no Seedr account is logged in. "
                        "Run <code>/seedrlogin</code> or switch to <b>aria2</b> in <code>/settings</code>.",
                        force=True,
                    )
                try:
                    seedr_driver.download_via_seedr(
                        client, chat_id, msg_id, input_file or url, task_id, task_dir,
                        progress_edit_fn=lambda txt, force=False: throttled_edit(
                            client, chat_id, msg_id, txt, markup=cancel_kb(task_id), force=force
                        ),
                        cancel_kb_fn=cancel_kb,
                    )
                except state.CancelledError:
                    return throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)
                seedr_ran = True
        if not seedr_ran:
            _cached_waf_ck, _cached_waf_ua = (None, None)
            _init_use_cffi = False
            if cmd == "gallery":
                from . import net_helpers as _nh_pre
                _cached_waf_ck, _cached_waf_ua = _nh_pre.get_cached_waf_cookies(url, existing_cookie_file=cookie_file)
                if _cached_waf_ck:
                    _init_use_cffi = True
            args = _build_args(
                cmd, input_file or url, task_dir,
                _cached_waf_ck or cookie_file, extra_args,
                use_curl_cffi=_init_use_cffi, user_agent=_cached_waf_ua,
            )
            # Only attach --download-archive for gallery when it's NOT a single
            # Instagram post/reel (else re-leeching the same post/reel downloads
            # 0 items via the archive ledger and errors "❌ Nothing downloaded"),
            # and the user didn't already pass --download-archive in extra_args.
            from .handlers_instagram import POST_RE as _IG_POST_RE
            _low_url = (url or "").lower()
            _is_filehost = any(h in _low_url for h in _FILEHOST_SKIP_LEDGER)
            if cmd == "gallery" and password and "gofile.io" in _low_url:
                args = args[:-1] + ["-o", f"extractor.gofile.password={password}", args[-1]]
            use_ledger = (
                cmd == "gallery"
                and not zip_output
                and not unzip_output
                and not _is_filehost
                and not _IG_POST_RE.search(url)
                and "--download-archive" not in (extra_args or [])
            )
            if use_ledger:
                if had_ledger:
                    try:
                        shutil.copyfile(archive_db, job_archive)
                    except OSError as _e:
                        logger.warning(f"[{task_id}] couldn't stage ledger copy: {_e}")
                args += ["--download-archive", job_archive]
            if not shutil.which(args[0]):
                return throttled_edit(client, chat_id, msg_id,
                                       f"❌ <code>{esc(args[0])}</code> isn't installed on this host.", force=True)

            logger.info(f"[{task_id}] /{cmd} starting — {url} (dest={dest}, zip={zip_output})")
            throttled_edit(client, chat_id, msg_id, f"⬇️ <code>/{esc(cmd)}</code>…\n<code>{esc(url[:60])}</code>",
                           markup=cancel_kb(task_id), force=True)
            proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     universal_newlines=True, bufsize=1, start_new_session=True,
                                     env=_gdl_env_for(url, use_curl_cffi=_init_use_cffi) if cmd == "gallery" else None)
            state.attach_proc(task_id, proc)

            last_activity = [time.time()]
            stalled = threading.Event()

            def _watchdog():
                while proc.poll() is None:
                    if state.is_cancelled(task_id):
                        return
                    if time.time() - last_activity[0] > config.STALL_TIMEOUT_S:
                        stalled.set()
                        logger.warning(f"[{task_id}] /{cmd} stalled — no output for {config.STALL_TIMEOUT_S}s, stopping")
                        try:
                            proc.terminate()
                            proc.wait(timeout=5)
                        except Exception:
                            try:
                                proc.kill()
                            except Exception:
                                pass
                        return
                    time.sleep(5)

            threading.Thread(target=_watchdog, daemon=True).start()

            last_edit = 0.0
            last_walk = [0.0]
            t_start = time.time()
            torrent_name = ""
            dir_mon = None
            if cmd in ("gallery", "clone"):
                dir_mon = ui.DirectoryProgressMonitor(
                    client, chat_id, msg_id, task_id, task_dir,
                    stage_icon="🖼️" if cmd == "gallery" else "🌐",
                    stage_title="gallery-dl Downloading" if cmd == "gallery" else "Mirroring Website",
                    disp=disp,
                    last_activity=last_activity,
                ).start()
            try:
                for line in iter(proc.stdout.readline, ""):
                    last_activity[0] = time.time()
                    if state.is_cancelled(task_id):
                        break
                    full_log.append(line.rstrip())
                    now = time.time()
                    if cmd == "torrent":
                        # FILE: lines sit OUTSIDE the summary blocks — capture
                        # them regardless of the edit throttle so the status
                        # card can show the torrent/file name.
                        fm = FILE_RE.match(line)
                        if fm:
                            torrent_name = os.path.basename(fm.group(1).strip())
                            continue
                    if now - last_edit < 3:
                        continue
                    m = ARIA2_PROGRESS_RE.search(line) if cmd == "torrent" else None
                    if cmd == "torrent" and not m:
                        # aria2c's summary block starts with header lines
                        # ("*** Download Progress Summary ***", blanks) BEFORE
                        # the "[#… DL:…]" line. Burning the 3s cooldown on the
                        # header skipped the progress line every single block —
                        # last_edit may only be set once a line actually matched.
                        continue
                    last_edit = now
                    if cmd == "torrent":
                        done, total, pct, cn, sd, dl_spd, ul_spd = m.groups()
                        eta_m = ETA_RE.search(line)
                        eta = eta_m.group(1) if eta_m else "—"
                        elapsed = fmt_time(int(now - t_start))
                        is_meta = total == "0B" and pct is None
                        stage = ("🧲 <b>Fetching magnet metadata…</b>" if is_meta
                                 else "⬇️ <b>Torrent Downloading</b>")
                        name_line = f"📄 <code>{esc(torrent_name[:80])}</code>\n" if torrent_name else ""
                        pct_val = float(pct) if pct is not None else 0.0
                        throttled_edit(
                            client, chat_id, msg_id,
                            f"{stage}\n{name_line}"
                            f"{bar(pct_val, 100)}\n"
                            f"📦 <code>{esc(done)} / {esc(total)}</code>\n"
                            f"⬇️ <code>{esc(dl_spd)}/s</code> • ⬆️ <code>{esc(ul_spd or '0B')}/s</code>\n"
                            f"🌱 Seeds: <code>{sd or '0'}</code> • 👥 Peers: <code>{cn or '0'}</code>\n"
                            f"⏳ ETA: <code>{esc(eta)}</code> • ⏱ <code>{esc(elapsed)}</code>",
                            markup=cancel_kb(task_id),
                        )
                    elif cmd == "gallery":
                        # Live progress bar & byte-growth tracking are driven by dir_mon;
                        # keep disk backpressure active here when Drive upload lags downloads.
                        if time.time() - last_walk[0] < 3:
                            continue
                        last_walk[0] = time.time()
                        waited = 0
                        while (state.disk_free_mb() < config.MIN_FREE_MB
                               and not state.is_cancelled(task_id)):
                            waited += 5
                            last_activity[0] = time.time()
                            if waited % 30 == 5:
                                throttled_edit(client, chat_id, msg_id,
                                               f"⏸️ Disk almost full ({state.disk_free_mb()} MB free) — "
                                               f"waiting for uploads to drain the backlog…",
                                               markup=cancel_kb(task_id), force=True)
                            time.sleep(5)
            except (AttributeError, ValueError):
                pass  # stdout closed by /cancel teardown — expected
            finally:
                if dir_mon is not None:
                    dir_mon.stop()

            proc.wait()
            if _cached_waf_ck:
                try:
                    os.remove(_cached_waf_ck)
                except OSError:
                    pass
            logger.info(f"[{task_id}] /{cmd} process exited with code {proc.returncode}")
            if proc.returncode != 0 and full_log:
                _err_preview = " | ".join(ln for ln in full_log[-8:] if ln.strip())[:400]
                if _err_preview:
                    logger.warning(f"[{task_id}] /{cmd} error output: {_err_preview}")

            if stalled.is_set():
                if disp:
                    disp.stop()
                mins = config.STALL_TIMEOUT_S // 60
                return throttled_edit(
                    client, chat_id, msg_id,
                    f"⏱️ Stopped — no progress for {mins} minutes. The site/tracker may be "
                    f"unresponsive, blocking automated access, or (for torrents) has no peers.",
                    force=True,
                )

            if state.is_cancelled(task_id):
                if disp:
                    disp.stop()
                return throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)

        # ── Single IG post/reel fallback: gallery-dl → yt-dlp ─────────────
        # gallery-dl rides Python's TLS stack; when Cloudflare/IG 403s it
        # (fingerprint/IP reputation) a single post/reel often still comes
        # through yt-dlp (+curl-cffi impersonation) via its IG extractor.
        # Runs BEFORE finalize/the zip branch: `disp` (watcher) is still
        # live for the non-zip path and picks the new file up, and the zip
        # path just sees files on disk. Photo-only posts will fail here
        # (yt-dlp has no video formats) — logged and falls through to the
        # original gallery-dl error below.
        if cmd == "gallery" and not state.is_cancelled(task_id):
            try:
                from .handlers_instagram import POST_RE as _POST_RE
                _tail = "\n".join(full_log[-15:]).lower()
                _has_real = any(
                    os.path.getsize(os.path.join(r, f)) > 0
                    and not f.endswith((".part", ".aria2"))
                    for r, _, fs in os.walk(task_dir) for f in fs)
                if (not _has_real and _POST_RE.search(url)
                        and ("cloudflare" in _tail or "challenge" in _tail or "403" in _tail)):
                    logger.warning(f"[{task_id}] gallery-dl blocked (403/Cloudflare) on single IG post — trying yt-dlp fallback")
                    throttled_edit(client, chat_id, msg_id,
                                   "🛡️ gallery-dl was blocked (403/Cloudflare) — retrying via yt-dlp…",
                                   markup=cancel_kb(task_id), force=True)
                    try:
                        from . import engine as _engine
                        _engine.download(url, chat_id, msg_id, task_id, client, task_dir,
                                         impersonate="chrome")
                        full_log.append("[fallback] yt-dlp download attempted after gallery-dl 403/Cloudflare block")
                    except Exception as _fe:
                        logger.warning(f"[{task_id}] yt-dlp IG fallback failed: {_fe}")
                        full_log.append(f"[fallback] yt-dlp also failed: {_fe}")
            except Exception as _e:
                logger.warning(f"[{task_id}] IG fallback check failed: {_e}")

        # ── Automatic 403 / DDoS-Guard / Cloudflare bypass cascade ────────
        # 1. Built-in DDoS-Guard JS solver (check.ddos-guard.net/check.js)
        # 2. FlareSolverr / Byparr (when configured via .env or /proxy solver)
        # 3. Retry gallery-dl via bot_pkg.gdl_runner (Chrome TLS impersonation)
        if cmd == "gallery" and not state.is_cancelled(task_id):
            from . import net_helpers as _nh
            _has_real_gdl = any(
                os.path.getsize(os.path.join(r, f)) > 0
                and not f.endswith((".part", ".aria2"))
                for r, _, fs in os.walk(task_dir) for f in fs
            )
            _tail_cf = "\n".join(full_log[-15:]).lower()
            if (not _has_real_gdl
                    and any(k in _tail_cf for k in ("cloudflare", "challenge", "403", "ddos", "turnstile", "captcha"))):
                throttled_edit(
                    client, chat_id, msg_id,
                    "🛡️ 403 / WAF detected — solving challenge &amp; retrying with Chrome TLS…",
                    markup=cancel_kb(task_id), force=True,
                )
                waf_ck, waf_ua, waf_method = _nh.solve_waf_challenge(url, existing_cookie_file=cookie_file)
                should_retry_cffi = bool(waf_ck) or (_nh.curl_cffi_available() and not _init_use_cffi)
                if should_retry_cffi and not state.is_cancelled(task_id):
                    try:
                        tag_m = waf_method or "Chrome TLS"
                        throttled_edit(
                            client, chat_id, msg_id,
                            f"🛡️ Retrying gallery-dl via <b>{esc(tag_m)}</b>…",
                            markup=cancel_kb(task_id), force=True,
                        )
                        cf_args = _build_args(
                            "gallery", url, task_dir, waf_ck or cookie_file,
                            extra_args=extra_args, use_curl_cffi=True, user_agent=waf_ua,
                        )
                        p2 = subprocess.Popen(
                            cf_args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            universal_newlines=True, bufsize=1, start_new_session=True,
                            env=_gdl_env_for(url, use_curl_cffi=True),
                        )
                        state.attach_proc(task_id, p2)
                        with ui.DirectoryProgressMonitor(
                            client, chat_id, msg_id, task_id, task_dir,
                            stage_icon="🖼️", stage_title=f"gallery-dl ({tag_m})",
                            disp=disp,
                        ):
                            for ln in iter(p2.stdout.readline, ""):
                                if state.is_cancelled(task_id):
                                    break
                                full_log.append(ln.rstrip())
                            p2.wait()
                    finally:
                        if waf_ck:
                            try:
                                os.remove(waf_ck)
                            except OSError:
                                pass

            # ── Gofile API v2 fallback when gallery-dl yields 0 files ──
            _has_real_gdl = any(
                os.path.getsize(os.path.join(r, f)) > 0
                and not f.endswith((".part", ".aria2"))
                for r, _, fs in os.walk(task_dir) for f in fs
            )
            if not _has_real_gdl and _nh.is_gofile_url(url) and not state.is_cancelled(task_id):
                try:
                    logger.info(f"[{task_id}] gallery-dl returned empty on Gofile — retrying via Gofile API v2")
                    throttled_edit(
                        client, chat_id, msg_id,
                        "⬇️ Resolving Gofile directly via API…",
                        markup=cancel_kb(task_id), force=True,
                    )
                    _nh.download_gofile(
                        url, task_dir, chat_id=chat_id, msg_id=msg_id,
                        task_id=task_id, client=client, password=password,
                    )
                except state.CancelledError:
                    return throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)
                except Exception as _gfe:
                    logger.warning(f"[{task_id}] Gofile API fallback failed: {_gfe}")
                    full_log.append(f"[gofile-api] {_gfe}")

        # ── Global Unzip stage (-e / --unzip / /galleryu / /galleryum) ────
        if unzip_output and not state.is_cancelled(task_id):
            from . import archives as _arch
            has_dl = any(
                os.path.getsize(os.path.join(r, f)) > 0
                and not f.endswith((".part", ".aria2", ".torrent"))
                for r, _, fs in os.walk(task_dir) for f in fs
            )
            if not has_dl:
                log_tail = "\n".join(full_log[-15:])
                err = _parse_aria2_error(full_log)
                return throttled_edit(
                    client, chat_id, msg_id,
                    "❌ Nothing downloaded.\n" + (f"<code>{esc(err)}</code>\n" if err else "")
                    + f"<pre>{esc(log_tail[-1200:])}</pre>",
                    force=True,
                )
            extract_root = os.path.join(config.DOWNLOAD_DIR, f"{task_id}_unpacked")
            os.makedirs(extract_root, exist_ok=True)
            if not zip_output:
                # Stream extracted files straight to Telegram/Drive & delete each
                # right after upload with low-disk backpressure (~1x disk needed!)
                disp = LiveDispatcher(
                    client, chat_id, msg_id, extract_root, dest, reply_to=file_anchor,
                    task_id=task_id, folder=folder, watch=False, preserve_tree=True,
                    split_bytes=split_bytes, title=folder or "Unpacked",
                )
                try:
                    def _urep(txt, force=False):
                        try:
                            disp.set_stage_line(txt, force=force)
                        except Exception:
                            pass

                    n_arch, arch_errs = _arch.unpack_dir_archives(
                        task_dir, extract_root, password=password,
                        report=_urep, cancelled=lambda: state.is_cancelled(task_id),
                        on_file_ready=disp.submit,
                        has_inflight_fn=lambda: disp.pending_count() > 0,
                    )
                    if state.is_cancelled(task_id):
                        disp.stop()
                        shutil.rmtree(extract_root, ignore_errors=True)
                        return throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)
                    disp.set_stage_line(None)
                    sent, errors = disp.finalize(timeout=3600)
                    shutil.rmtree(extract_root, ignore_errors=True)
                    if state.is_cancelled(task_id):
                        return throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)
                    from .handlers_zip import _render_unzip_summary
                    _render_unzip_summary(
                        client, chat_id, msg_id, reply_to, dest, folder,
                        disp, sent, errors, extract_errs=arch_errs,
                    )
                    if cmd == "gallery":
                        _commit_archive()
                    return
                except state.CancelledError:
                    disp.stop()
                    shutil.rmtree(extract_root, ignore_errors=True)
                    return throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)
                except BaseException:
                    disp.stop()
                    shutil.rmtree(extract_root, ignore_errors=True)
                    raise
            else:
                try:
                    def _urep(txt, force=False):
                        try:
                            throttled_edit(client, chat_id, msg_id, txt, markup=cancel_kb(task_id), force=force)
                        except Exception:
                            pass

                    n_arch, arch_errs = _arch.unpack_dir_archives(
                        task_dir, extract_root, password=password,
                        report=_urep, cancelled=lambda: state.is_cancelled(task_id),
                    )
                    if state.is_cancelled(task_id):
                        return throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)
                    if arch_errs and not any(os.walk(extract_root)):
                        return throttled_edit(
                            client, chat_id, msg_id,
                            f"❌ Extraction failed:\n<code>{esc(arch_errs[0][:300])}</code>",
                            force=True,
                        )
                    shutil.rmtree(task_dir, ignore_errors=True)
                    shutil.move(extract_root, task_dir)
                except state.CancelledError:
                    shutil.rmtree(extract_root, ignore_errors=True)
                    return throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)
                except Exception:
                    shutil.rmtree(extract_root, ignore_errors=True)
                    raise

        if zip_output:
            has_files = any(os.path.getsize(os.path.join(r, f)) > 0
                             for r, _, fs in os.walk(task_dir) for f in fs)
            if not has_files:
                log_tail = "\n".join(full_log[-15:])
                err = _parse_aria2_error(full_log)
                return throttled_edit(
                    client, chat_id, msg_id,
                    "❌ Nothing downloaded.\n" + (f"<code>{esc(err)}</code>\n" if err else "") +
                    f"<pre>{esc(log_tail[-1500:])}</pre>",
                    force=True,
                )
            throttled_edit(client, chat_id, msg_id, "📦 Zipping…", force=True)
            if rename:
                _zname = rename.strip()
                if not _zname.lower().endswith(".zip"):
                    _zname += ".zip"
                from .utils import safe_filename as _sfn
                _zname = _sfn(_zname, f"{task_id}.zip")
            else:
                _zname = f"{folder or task_id}.zip"
            zpath = os.path.join(config.DOWNLOAD_DIR, f"{task_id}_{_zname}")
            try:
                _zcb = ui.make_progress_cb(
                    client, chat_id, msg_id, task_id,
                    "📦", "Zipping Archive", filename=_zname,
                )
                zip_dir(task_dir, zpath, progress_cb=_zcb,
                        cancelled=lambda: state.is_cancelled(task_id))
                zip_size = os.path.getsize(zpath)
                throttled_edit(client, chat_id, msg_id, f"☁️ Uploading… (<code>{fmtsz(zip_size)}</code>)", markup=cancel_kb(task_id), force=True)
                done_kb = None
                link = None
                if dest == "telegram":
                    uploader.upload_to_telegram(client, chat_id, zpath, msg_id,
                                                reply_to=file_anchor, task_id=task_id,
                                                split_bytes=split_bytes)
                elif dest == "drive" and drive.enabled():
                    _ucb = ui.make_progress_cb(
                        client, chat_id, msg_id, task_id,
                        "☁️", "Uploading to Drive", filename=rename or _zname,
                        total_hint=zip_size,
                    )
                    info = drive.upload_file_full(zpath, progress_cb=_ucb, task_id=task_id,
                                                  rename=rename or _zname,
                                                  folder=folder, chat_id=chat_id)
                    if info:
                        link = info["link"]
                        done_kb = mk_kb(info, [[
                            InlineKeyboardButton("✏️ Rename", callback_data=f"qren:{info['id']}"),
                            InlineKeyboardButton("🗑 Delete", callback_data=f"qdel:{info['id']}"),
                        ]])
                else:
                    # Defensive: dest=="drive" should already be blocked upstream
                    # (cmd_mirror_leech checks drive.enabled() before queueing)
                    # but if that guard is ever bypassed, don't silently delete
                    # the finished archive and report "success" with nothing
                    # actually uploaded anywhere.
                    return throttled_edit(
                        client, chat_id, msg_id,
                        "❌ Drive isn't configured on this bot — can't deliver the archive.",
                        force=True,
                    )
                summary = (f"✅ <b>{esc(os.path.basename(zpath))}</b>\n"
                           f"📦 <code>{fmtsz(zip_size)}</code> → {config.DEST_LABEL[dest]}")
                if link:
                    summary += f"\n{link}"
                throttled_edit(client, chat_id, msg_id, summary, markup=done_kb, force=True)
                autoclean_if_enabled(client, chat_id, msg_id, reply_to, dest)
                if cmd == "gallery":
                    _commit_archive()
                return
            finally:
                # zpath lives OUTSIDE task_dir (so zip_dir can't zip itself);
                # without this finally, any upload error leaked the archive
                # in downloads/ forever (purge_stale only scans dirs).
                try:
                    os.remove(zpath)
                except OSError:
                    pass

        throttled_edit(client, chat_id, msg_id, "☁️ Uploading results…", markup=cancel_kb(task_id), force=True)
        if cmd == "torrent":
            # watch=False job: nothing submitted itself while aria2c ran.
            # The process has exited — every file left is complete. Submit
            # them all now (finalize() only waits + flushes submissions;
            # its force-scan runs only when a watcher thread exists).
            for _r, _, _fs in os.walk(task_dir):
                for _fn in _fs:
                    if _fn.lower().endswith((".aria2", ".torrent")):
                        continue
                    _fp = os.path.join(_r, _fn)
                    try:
                        if os.path.getsize(_fp) > 0:
                            disp.submit(_fp)
                    except OSError:
                        pass
        sent, errors = disp.finalize(timeout=1800)

        if state.is_cancelled(task_id):
            return throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)

        if sent == 0 and errors:
            # Files WERE downloaded — every upload failed. "Nothing downloaded"
            # (with an empty log) sent people hunting in the wrong place.
            return throttled_edit(
                client, chat_id, msg_id,
                f"❌ Downloaded, but delivery failed ({len(errors)} file(s)):\n"
                f"<code>{esc(errors[0][:300])}</code>",
                force=True,
            )
        if sent == 0:
            err = _parse_aria2_error(full_log)
            log_tail = "\n".join(full_log[-15:])
            if cmd == "gallery" and had_ledger and not err:
                return throttled_edit(
                    client, chat_id, msg_id,
                    "ℹ️ Nothing new — every item at this link was already fetched on an "
                    "earlier run.\nTo fetch everything again add "
                    "<code>-- --download-archive /tmp/fresh.db</code> to the command.",
                    force=True,
                )
            hint = ""
            low_tail = log_tail.lower()
            if "403" in low_tail or "cloudflare" in low_tail or "ddos" in low_tail or "challenge" in low_tail:
                hint = (
                    "\n💡 <b>403 / WAF block:</b> This server's datacenter IP is blocked by DDoS-Guard/Cloudflare. "
                    "This server's datacenter IP is blocked even after DDoS-Guard + Chrome TLS bypass. Set a residential proxy with <code>/proxy set gdl &lt;proxy&gt;</code> or FlareSolverr with <code>/proxy solver &lt;url&gt;</code> (run <code>/proxy test &lt;url&gt;</code> to verify)."
                )
            elif "authrequired" in low_tail or "authenticationerror" in low_tail or "logged-in" in low_tail:
                hint = "\n💡 Site requires login cookies — export a Netscape <code>cookies.txt</code> while logged in and upload via <code>/cookie &lt;site&gt;</code>."
            return throttled_edit(
                client, chat_id, msg_id,
                "❌ Nothing downloaded.\n" + (f"<code>{esc(err)}</code>\n" if err else "") +
                f"<pre>{esc(log_tail[-1200:])}</pre>{hint}",
                force=True,
            )

        summary = f"✅ {sent} file(s) → {config.DEST_LABEL[dest]}"
        if folder and dest == "drive":
            summary += f" 📁<code>{esc(folder)}</code>"
        if errors:
            summary += f"\n⚠️ {len(errors)} failed."
        if dest == "drive" and getattr(disp, "drive_links", None):
            summary += "\n" + "\n".join(disp.drive_links[:8])
            if len(disp.drive_links) > 8:
                summary += f"\n… +{len(disp.drive_links) - 8} more"
        throttled_edit(client, chat_id, msg_id, summary, force=True)
        autoclean_if_enabled(client, chat_id, msg_id, reply_to, dest)
        if cmd == "gallery":
            _commit_archive()
        if cmd == "gallery" and os.path.exists(archive_db):
            try:
                from . import datastore
                datastore.push_datafile(archive_db, f"indexes/{os.path.basename(archive_db)}")
            except Exception as e:
                logger.warning(f"gallery index Drive-mirror failed: {e}")

    except Exception as e:
        logger.exception(f"[{task_id}] /{cmd} job failed")
        throttled_edit(client, chat_id, msg_id, f"❌ <code>{esc(str(e)[:300])}</code>", force=True)
    finally:
        if input_file:
            try:
                os.remove(input_file)
            except OSError:
                pass
        pass
        try:
            if os.path.exists(job_archive):
                os.remove(job_archive)     # staged ledger of a failed/cancelled run
        except OSError:
            pass
        if disp is not None:
            # stop() is a no-op when finalize() already stopped it — but on
            # an error exit (no finalize) the watcher thread would otherwise
            # spin forever over a deleted task_dir.
            disp.stop()
        if cleanup:
            state.drop_job(task_id)
            state.drop_url_by_task(task_id)
            shutil.rmtree(task_dir, ignore_errors=True)
