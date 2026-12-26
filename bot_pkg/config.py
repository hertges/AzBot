import re
from dotenv import load_dotenv
load_dotenv()

import os

# ── Telegram / Pyrogram credentials ─────────────────────────────────────
# API_ID / API_HASH come from https://my.telegram.org (needed by Pyrogram
# even when running as a bot — this is what lets us talk MTProto directly
# instead of the 50MB-limited HTTP Bot API).
API_ID   = int(os.environ.get("API_ID", "0") or 0)
API_HASH = os.environ.get("API_HASH", "").strip()
BOT_TOKEN = os.environ.get("BOT_TOKEN", os.environ.get("TELEGRAM_TOKEN", "")).strip()

ADMIN_ID  = os.environ.get("ADMIN_ID", "").strip()

# ── Google Drive (optional secondary destination) ──────────────────────
DRIVE_FOLDER_ID   = os.environ.get("DRIVE_FOLDER_ID", "").strip()

def _parse_drive_accounts():
    """Multi-account Drive support. Two env styles are accepted:

    1. Single account (backwards compatible):
         GCP_CLIENT_ID=... GCP_CLIENT_SECRET=... GCP_REFRESH_TOKEN=...
       → one account named "main".

    2. Multiple accounts, numbered:
         GDrive_1_CLIENT_ID / GDrive_1_CLIENT_SECRET / GDrive_1_REFRESH_TOKEN
         GDrive_2_CLIENT_ID / ...
       (any suffix works: GDrive_work_..., GDrive_2_...). Names come from the
       suffix — "work", "2" — so /settings can show them by name.
    """
    accounts = {}
    single = (os.environ.get("GCP_CLIENT_ID", "").strip(),
              os.environ.get("GCP_CLIENT_SECRET", "").strip(),
              os.environ.get("GCP_REFRESH_TOKEN", "").strip())
    if all(single):
        accounts["main"] = {"client_id": single[0], "client_secret": single[1],
                            "refresh_token": single[2]}
    for key, val in os.environ.items():
        m = re.match(r"^GDrive_(.+?)_(CLIENT_ID|CLIENT_SECRET|REFRESH_TOKEN)$", key,
                     re.IGNORECASE)
        if not m:
            continue
        name, field = m.group(1).strip().lower(), m.group(2).upper()
        accounts.setdefault(name, {"client_id": "", "client_secret": "", "refresh_token": ""})
        accounts[name][{"CLIENT_ID": "client_id", "CLIENT_SECRET": "client_secret",
                        "REFRESH_TOKEN": "refresh_token"}[field]] = val.strip()
    return {n: a for n, a in accounts.items() if all(a.values())}

DRIVE_ACCOUNTS = _parse_drive_accounts()

if not (API_ID and API_HASH and BOT_TOKEN):
    print("CRITICAL: API_ID / API_HASH / BOT_TOKEN missing! See .env.example")
    exit(1)

_BASE_DIR    = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOWNLOAD_DIR = os.path.join(_BASE_DIR, "downloads")
DATA_DIR     = os.path.join(_BASE_DIR, "data")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)
os.makedirs(DATA_DIR, exist_ok=True)

SETTINGS_FILE    = os.path.join(DATA_DIR, "settings.json")
USERS_FILE       = os.path.join(DATA_DIR, "users.json")
COOKIES_DIR      = os.path.join(DATA_DIR, "cookies")
ROOT_COOKIES_FILE = os.path.join(_BASE_DIR, "cookies.txt")
GDL_CONFIG_FILE   = os.path.join(DATA_DIR, "gallery-dl.conf")
ROOT_GDL_CONFIG   = os.path.join(_BASE_DIR, "gallery-dl.conf")
COOKIES_URL      = os.environ.get("COOKIES_URL", os.environ.get("YT_COOKIES_URL", "")).strip()
os.makedirs(COOKIES_DIR, exist_ok=True)
# Per-user, per-type Instagram index ledgers (data/indexes/<user>.<type>.txt)
INDEX_DIR     = os.path.join(DATA_DIR, "indexes")
os.makedirs(INDEX_DIR, exist_ok=True)

MIN_FREE_MB = 300

# ── Instagram DM downloads (/directdownload) ────────────────────────────
# DMs can only be read through Meta's official Instagram Messaging API, which
# needs an Instagram PROFESSIONAL account, a Facebook Page linked to it, a
# Meta app with the instagram_business_manage_messages permission (App Review
# for anyone outside your app's testers), and a public HTTPS webhook. There is
# no password path, by design — the bot never asks for one.
# Which Meta API setup the token belongs to. They are NOT interchangeable:
#   graph.instagram.com  — Instagram Login, token is an Instagram User token,
#                          no Facebook Page needed (simpler; start here)
#   graph.facebook.com   — Facebook Login, token is a Page token, and the
#                          Instagram account must be linked to a Facebook Page
IG_API_HOST     = os.environ.get("IG_API_HOST", "https://graph.instagram.com").rstrip("/")
IG_API_VERSION  = os.environ.get("IG_API_VERSION", "v23.0").strip() or "v23.0"
IG_APP_SECRET   = os.environ.get("IG_APP_SECRET", "").strip()
IG_PAGE_TOKEN   = os.environ.get("IG_PAGE_TOKEN", "").strip()
IG_ACCOUNT_ID   = os.environ.get("IG_ACCOUNT_ID", "").strip()
IG_VERIFY_TOKEN = os.environ.get("IG_VERIFY_TOKEN", "").strip()
# Port for the tiny stdlib webhook listener. 0 = feature off (no listener at
# all, so an unconfigured deploy opens no extra socket).
IG_WEBHOOK_PORT = int(os.environ.get("IG_WEBHOOK_PORT", "0") or 0)
# Where Meta POSTs. Also the path you register in the App Dashboard.
IG_WEBHOOK_PATH = os.environ.get("IG_WEBHOOK_PATH", "/ig/webhook") or "/ig/webhook"

# Telegram's hard per-file cap for bot uploads over MTProto (what Pyrogram
# uses). This is the real ceiling regardless of client library — there is
# no "native" way past it without switching to a user account.
# Telegram's cap is 2000 MiB (2,097,152,000 B). The old 2*10^9 was only
# 1907 MiB — that is why "2000 MB" parts silently came out as ~1900.
TG_MAX_FILE_BYTES = 2000 * 1024 * 1024

# Concurrent per-job upload workers (LiveDispatcher). Default 1 on sub-512MB
# containers; raise via env (UPLOAD_WORKERS) if you have headroom.
UPLOAD_WORKERS = int(os.environ.get("UPLOAD_WORKERS", "1") or 1)

# Concurrent DRIVE uploads, process-wide. Default 1 — per-thread service
# objects removed the shared-transport corruption, but 2 concurrent Drive
# uploads still double chunk-buffer RAM on a tight box.
DRIVE_UPLOAD_CONCURRENCY = int(os.environ.get("DRIVE_UPLOAD_CONCURRENCY", "1") or 1)
# Concurrent job workers (each = one download+upload pipeline). 1 keeps the
# bot responsive while halving worst-case concurrent subprocess/buffer load
# vs the old hardcoded 4 — raise via env if you serve many chats at once.
QUEUE_WORKERS = int(os.environ.get("QUEUE_WORKERS", "2") or 2)
# asyncio.to_thread pool for message/callback handlers (see utils.guarded).
# Must comfortably exceed the number of simultaneously-slow things a handler
# can legally do (yt-dlp probes, Drive listings, ffprobe) so taps and
# commands never queue behind them. Default 6 on sub-512MB boxes.
# BUG (crash on deploy): a blank env var (e.g. HANDLER_WORKERS= copied
# verbatim from .env.example) makes os.environ.get(name, default) return ""
# — the EMPTY STRING, not the default — since .get()'s default only applies
# when the key is absent, not when it's present-but-blank. int("") then
# raises ValueError and kills the bot before it can even start. Same fix as
# API_ID above: `or <default>` catches "" too, since empty string is falsy.
HANDLER_WORKERS = int(os.environ.get("HANDLER_WORKERS", "6") or 6)

# ── Link classification ─────────────────────────────────────────────────
# Anything on this list, pasted with no command, gets auto-leeched.
# yt-dlp itself supports ~1800 sites; these are just the hosts we treat as
# "obviously a media link" for auto-detection so we don't try to leech
# every bare URL someone pastes in chat.
YTDLP_AUTO_HOSTS = (
    "youtube.com", "youtu.be", "music.youtube.com",
    "instagram.com",
    "tiktok.com",
    "twitter.com", "x.com",
    "facebook.com", "fb.watch",
    "reddit.com", "redd.it",
    "vimeo.com", "dailymotion.com", "twitch.tv", "clips.twitch.tv",
    "soundcloud.com", "bilibili.com", "nicovideo.jp",
    "streamable.com", "rumble.com", "odysee.com",
    "pinterest.com", "pin.it",
    "threads.net",
    "snapchat.com",
)

DIRECT_FILE_EXT = (
    ".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".ts",
    ".mp3", ".flac", ".m4a", ".wav", ".ogg", ".opus",
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp",
    ".zip", ".rar", ".7z", ".tar", ".tgz", ".tbz2", ".txz", ".tzst",
    ".gz", ".bz2", ".xz", ".zst", ".lz", ".lzma", ".lz4", ".cab", ".wim",
    ".cbz", ".cbr", ".cb7", ".001", ".r00", ".z01",
    ".bin", ".iso", ".pdf", ".apk", ".exe", ".deb", ".rpm", ".epub",
)

URL_RE = re.compile(r"https?://\S+")
MAGNET_RE = re.compile(r"magnet:\?xt=urn:btih:[A-Za-z0-9]+\S*")

DEST_LABEL = {"telegram": "📱 Telegram", "drive": "☁️ Drive"}

IG_HOSTS = ("instagram.com",)

SHELL_TIMEOUT_S = 60

# If a subprocess job (torrent/gallery/clone) produces no output at all for
# this long, treat it as stalled and stop it rather than hang forever —
# e.g. a torrent with zero peers, or a site blocking gallery-dl silently.
# 10 minutes: Instagram rate-limit waits routinely sit silent for several
# minutes and ARE still making progress (v15-v17 killed healthy archives
# at 4 minutes, which looked like "stuck in a certain step").
STALL_TIMEOUT_S = 600

# Optional raw yt-dlp option overrides, as a JSON object, e.g. in .env:
#   YT_DLP_OPTIONS={"writesubtitles": true, "subtitleslangs": ["en"]}
# Same idea as WZML-X's YT_DLP_OPTIONS — lets an admin tweak/extend yt-dlp
# behavior without touching code. Merged on top of the bot's own defaults,
# so it can override anything (format selection included) if needed.
import json as _json
_YT_DLP_OPTIONS_RAW = os.environ.get("YT_DLP_OPTIONS", "").strip()
try:
    YT_DLP_OPTIONS = _json.loads(_YT_DLP_OPTIONS_RAW) if _YT_DLP_OPTIONS_RAW else {}
    if not isinstance(YT_DLP_OPTIONS, dict):
        raise ValueError("YT_DLP_OPTIONS must be a JSON object")
except (ValueError, _json.JSONDecodeError) as e:
    print(f"WARNING: couldn't parse YT_DLP_OPTIONS ({e}) — ignoring it")
    YT_DLP_OPTIONS = {}

# Optional raw gallery-dl option overrides as a JSON object (anasty17 MLTB style),
# e.g.: GALLERY_DL_OPTIONS={"extractor.simpcity.whitelist": ["saint", "cyberdrop", "pixeldrain"]}
_GDL_OPTIONS_RAW = os.environ.get("GALLERY_DL_OPTIONS", "").strip()
try:
    GALLERY_DL_OPTIONS = _json.loads(_GDL_OPTIONS_RAW) if _GDL_OPTIONS_RAW else {}
    if not isinstance(GALLERY_DL_OPTIONS, dict):
        raise ValueError("GALLERY_DL_OPTIONS must be a JSON object")
except (ValueError, _json.JSONDecodeError) as e:
    print(f"WARNING: couldn't parse GALLERY_DL_OPTIONS ({e}) — ignoring it")
    GALLERY_DL_OPTIONS = {}

# ── Logging ──────────────────────────────────────────────────────────────
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
LOG_DIR = os.path.join(DATA_DIR, "logs")
os.makedirs(LOG_DIR, exist_ok=True)
LOG_FILE = os.path.join(LOG_DIR, "bot.log")

# ── Proxies, Anti-Bot & CAPTCHA/Cloudflare Solver ────────────────────────
PROXY_URL = os.environ.get("PROXY_URL", "").strip()
YT_PROXY = os.environ.get("YT_PROXY", "").strip()
IG_PROXY = os.environ.get("IG_PROXY", "").strip()
GDL_PROXY = os.environ.get("GDL_PROXY", "").strip()
GDL_USER_AGENT = os.environ.get("GDL_USER_AGENT", "").strip()
YT_POT_SERVER = os.environ.get("YT_POT_SERVER", "").strip()
YT_CONCURRENT_FRAGMENTS = max(1, min(16, int(os.environ.get("YT_CONCURRENT_FRAGMENTS", "4") or 4)))
FLARESOLVERR_URL = os.environ.get("FLARESOLVERR_URL", "").strip()
FLARESOLVERR_TIMEOUT = max(15, int(os.environ.get("FLARESOLVERR_TIMEOUT", "60") or 60))
