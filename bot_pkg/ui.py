"""Unified Telegram HTML UI/UX kit for AzBot.

Provides clean, consistent, zero-dependency HTML formatting helpers for cards,
key-value trees, progress meters, transfer status panels, and shared close/nav
controls — keeping every menu and job card scannable on mobile & desktop.
"""
from pyrogram.types import InlineKeyboardButton

from .utils import esc, fmtsz, fmt_time, pbar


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
    """Unified live progress card for downloads & uploads."""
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


def close_btn(label="✖ Close"):
    return InlineKeyboardButton(label, callback_data="uiclose")
