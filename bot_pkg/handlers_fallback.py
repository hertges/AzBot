from pyrogram import filters

from . import log
from .utils import guarded, esc
from .core import app
from .handlers_core import Authorized, AdminOnly

logger = log.get(__name__)

KNOWN_COMMANDS = [
    "start", "help", "id", "whoami", "m", "l", "zm", "zl", "yt", "y", "ytdl", "ytdlleech", "yl", "ym", "ytm", "ytl",
    "ig", "igm", "igl", "igindex", "igindexes", "directdownload", "ddownload",
    "torrent", "seedr", "seedrfiles", "seedrlogin",
    "zip", "zipl", "zipm", "zipmulti", "zipmultim", "unzip", "unzipl", "unzipm", "unzipmulti", "unzipmultim",
    "gallery", "g", "galleryl", "gm", "gallerym", "galleryz", "galleryzm",
    "galleryu", "gu", "galleryul", "galleryum", "gum",
    "clone", "clonem",
    "px", "pxlist", "ua", "ualist",
    "cookie", "settings", "setname", "drive", "drivesearch", "drivelist",
    "driveaccounts", "drivelogin", "addaccount",
    "stats", "status", "clean", "cancel", "cancelall", "ca", "sh", "shell", "shc", "shexit", "shq",
    "igtoken", "tokenup", "tokenpaste", "rclone", "gdlconf", "gdmlinks", "proxy",
    "allow", "ban",
]
ADMIN_COMMANDS = ["allow", "ban", "cancelall", "ca",
                  "shc", "shexit", "shq", "drivelogin", "addaccount",
                  "tokenup", "tokenpaste", "igtoken", "seedrlogin", "gdlconf", "proxy"]

# These only ever run *after* every real command handler above has had its
# shot (Pyrogram tries handlers in registration order within a group and
# stops at the first match) — so reaching one of these means nothing else
# claimed the message. Registered last in core.py for exactly that reason.


@app.on_message(filters.command(ADMIN_COMMANDS) & ~AdminOnly)
@guarded
def deny_admin_only(client, message):
    logger.info(f"chat {message.chat.id} denied admin-only command: {message.text}")
    message.reply_text("🔒 That's an admin-only command.")


@app.on_message(filters.regex(r"^/(?!id\b|whoami\b|help\b|start\b)\w+") & filters.text & ~Authorized)
@guarded
def deny_unauthorized(client, message):
    uid = message.from_user.id if message.from_user else "?"
    logger.info(f"chat {message.chat.id} (user {uid}) denied — not authorized")
    message.reply_text("🚫 You're not authorized to use this bot. Ask the admin to run <code>/allow " + str(uid) + "</code>.")


@app.on_message(filters.regex(r"^/\w+") & filters.text)
@guarded
def unknown_command(client, message):
    text = message.text or ""
    used = text.split()[0][1:].split("@")[0] if text.split() else ""
    message.reply_text(
        f"❓ Unknown command: <code>/{esc(used)}</code> — see /help for the full list."
    )
