"""Unified Telegram HTML UI/UX kit for AzBot.

Provides clean, consistent, zero-dependency HTML formatting helpers for cards,
key-value trees, progress meters, transfer status panels, media-type counters,
and shared close/nav controls — keeping every menu and job card scannable on
mobile & desktop.
"""
import os
from pyrogram.types import InlineKeyboardButton

from .utils import esc, fmtsz, fmt_time, pbar

_PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".heic", ".heif", ".avif", ".tiff", ".tif", ".svg"}
_VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".webm", ".m4v", ".ts", ".avi", ".flv", ".wmv", ".mpg", ".mpeg", ".3gp"}
_AUDIO_EXTS = {".mp3", ".flac", ".m4a", ".wav", ".ogg", ".opus", ".aac", ".wma", ".alac"}


def media_bucket(path_or_name):
    """Classify a file path/name into 'photo' | 'video' | 'audio' | 'other'."""
    ext = os.path.splitext(str(path_or_name or ""))[1].lower()
    if ext in _VIDEO_EXTS:
        return "video"
    if ext in _PHOTO_EXTS:
        return "photo"
    if ext in _AUDIO_EXTS:
        return "audio"
    return "other"


def empty_media_counts():
    return {"photo": 0, "video": 0, "audio": 0, "other": 0}


def merge_media_counts(*dicts):
    out = empty_media_counts()
    for d in dicts:
        if not d:
            continue
        for k in out:
            out[k] += int(d.get(k) or 0)
    return out


def count_files_by_type(paths):
    """Summarize a list of file paths into {photo, video, audio, other, total, bytes}."""
    counts = empty_media_counts()
    total_b = 0
    for p in paths:
        counts[media_bucket(p)] += 1
        try:
            total_b += os.path.getsize(p)
        except OSError:
            pass
    counts["total"] = sum(counts[k] for k in ("photo", "video", "audio", "other"))
    counts["bytes"] = total_b
    return counts


def format_media_counts(counts):
    """Render {'photo': 12, 'video': 4, ...} -> '🖼 12 photo • 🎬 4 video'."""
    if not counts:
        return ""
    bits = []
    for key, icon, label in (
        ("photo", "🖼", "photo"),
        ("video", "🎬", "video"),
        ("audio", "🎵", "audio"),
        ("other", "📎", "other"),
    ):
        n = int(counts.get(key) or 0)
        if n > 0:
            bits.append(f"{icon} <code>{n}</code> {label}")
    return " • ".join(bits)


def meter(used, total, width=10):
    """Visual bar + percentage: '▓▓▓▓▓░░░░░ 50%'."""
    pct = (used / total * 100.0) if total and total > 0 else 0.0
    pct = max(0.0, min(100.0, pct))
    return f"{pbar(pct, width)} <b>{pct:.0f}%</b>"


def kv_tree(items):
    """Render [(icon_label, html_value), ...] as a clean tree block:
      ├ <b>Disk:</b> <code>1.2 GB / 5.0 GB</code>
      └ <b>RAM:</b> <code>120 MB</code>
    Skips entries whose value is None or empty string."""
    clean = [(k, v) for k, v in items if v is not None and v != ""]
    if not clean:
        return ""
    lines = []
    last_idx = len(clean) - 1
    for i, (k, v) in enumerate(clean):
        branch = "└" if i == last_idx else "├"
        lines.append(f"{branch} {k}: {v}")
    return "\n".join(lines)


def card(title, rows, *, subtitle=None, footer=None, quote_rows=False):
    """Structured Telegram HTML card with optional subtitle, tree rows, and footer."""
    parts = [f"<b>{title}</b>"]
    if subtitle:
        parts.append(subtitle)
    body = kv_tree(rows) if isinstance(rows, list) else (rows or "")
    if body:
        parts.append(f"<blockquote>{body}</blockquote>" if quote_rows else body)
    if footer:
        parts.append(footer)
    return "\n".join(parts)


def transfer_card(stage_icon, stage_title, filename, done, total, *,
                  speed=None, eta=None, extra_line=None, prefix=None):
    """Unified live progress card for single-file downloads & uploads."""
    pct = (done / total * 100.0) if total and total > 0 else 0.0
    pct = max(0.0, min(100.0, pct))
    head = f"{prefix}\n" if prefix else ""
    size_str = f"<code>{fmtsz(done)}</code> / <code>{fmtsz(total)}</code>" if total else f"<code>{fmtsz(done)}</code>"
    rows = []
    if filename:
        rows.append(("📄 <b>File</b>", f"<code>{esc(str(filename)[:70])}</code>"))
    rows.append(("📊 <b>Progress</b>", f"{pbar(pct, 12)} <b>{pct:.1f}%</b>"))
    rows.append(("📦 <b>Size</b>", size_str))
    if speed or eta:
        spd_bits = []
        if speed:
            spd_bits.append(f"⚡ <code>{esc(speed)}</code>")
        if eta:
            spd_bits.append(f"⏳ <code>{esc(eta)}</code>")
        rows.append(("🚀 <b>Speed</b>", " • ".join(spd_bits)))
    if extra_line:
        rows.append(("ℹ️ <b>Info</b>", extra_line))
    return f"{head}{stage_icon} <b>{stage_title}</b>\n{kv_tree(rows)}"


def batch_card(icon, title, *, stage=None, downloaded=0, uploaded=0, queued=0,
               skipped=0, failed=0, total_expected=None, bytes_done=0, total_bytes=0,
               media_counts=None, current_file=None, elapsed_s=None,
               dest_label=None, extra_rows=None, footer=None):
    """Rich multi-file live progress & summary card for /gallery, /ig, /unzip,
    Drive folders, torrents, and playlists."""
    rows = []
    if stage:
        rows.append(("⚙️ <b>Stage</b>", stage))
    if total_expected:
        done_n = uploaded if uploaded else downloaded
        rows.append(("📊 <b>Progress</b>", f"{meter(done_n, total_expected, 10)} (<code>{done_n}/{total_expected}</code>)"))
    cnt_bits = []
    if downloaded:
        cnt_bits.append(f"📥 <code>{downloaded}</code> dl")
    if uploaded:
        cnt_bits.append(f"☁️ <code>{uploaded}</code> sent")
    if queued > 0:
        cnt_bits.append(f"⏳ <code>{queued}</code> queued")
    if skipped > 0:
        cnt_bits.append(f"⏭️ <code>{skipped}</code> skipped")
    if failed > 0:
        cnt_bits.append(f"⚠️ <code>{failed}</code> failed")
    if cnt_bits:
        rows.append(("📈 <b>Items</b>", " • ".join(cnt_bits)))
    m_line = format_media_counts(media_counts)
    if m_line:
        rows.append(("🗂 <b>Media</b>", m_line))
    if bytes_done or total_bytes:
        sz_s = (
            f"<code>{fmtsz(bytes_done)}</code> / <code>{fmtsz(total_bytes)}</code>"
            if total_bytes else f"<code>{fmtsz(bytes_done)}</code>"
        )
        if elapsed_s and elapsed_s >= 2 and bytes_done > 0:
            sz_s += f" • ⚡ <code>{fmtsz(bytes_done / elapsed_s)}/s</code>"
        rows.append(("📦 <b>Volume</b>", sz_s))
    if current_file:
        rows.append(("📄 <b>Current</b>", f"<code>{esc(str(current_file)[:68])}</code>"))
    if dest_label:
        rows.append(("🎯 <b>Target</b>", dest_label))
    if elapsed_s is not None:
        rows.append(("⏱ <b>Elapsed</b>", f"<code>{fmt_time(int(elapsed_s))}</code>"))
    if extra_rows:
        rows.extend(extra_rows)
    return card(f"{icon} {title}", rows, footer=footer, quote_rows=True)


def close_btn(label="✖ Close"):
    return InlineKeyboardButton(label, callback_data="uiclose")
