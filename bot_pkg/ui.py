"""Unified Telegram HTML UI/UX kit for AzBot.

Provides clean, consistent, zero-dependency HTML formatting helpers for cards,
key-value trees, progress meters, transfer status panels, live progress callbacks,
directory-growth monitors (for gallery-dl / wget), and shared close/nav controls.
"""
import os
import threading
import time

from pyrogram.types import InlineKeyboardButton

from .utils import esc, fmtsz, fmt_time, pbar, smooth_speed, throttled_edit, cancel_kb


def meter(used, total, width=10):
    """Visual bar + percentage: '▓▓▓▓▓░░░░░ 50%'."""
    pct = (used / total * 100.0) if total and total > 0 else 0.0
    pct = max(0.0, min(100.0, pct))
    return f"{pbar(pct, width)} <b>{pct:.0f}%</b>"


def pulse_bar(tick=0, width=12, seg=3):
    """Animated indeterminate progress bar for unknown-total transfers
    (e.g. gallery-dl, chunked streams without Content-Length)."""
    span = max(1, width - seg)
    cycle = span * 2
    pos = tick % cycle
    if pos > span:
        pos = cycle - pos
    return "░" * pos + "▓" * seg + "░" * (width - seg - pos)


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
                  speed=None, eta=None, extra_line=None, prefix=None,
                  tick=0, pct_override=None, size_text=None):
    """Unified live progress card for downloads, uploads, zipping & extracting."""
    head = f"{prefix}\n" if prefix else ""
    rows = []
    if filename:
        rows.append(("📄 <b>File</b>", f"<code>{esc(str(filename)[:70])}</code>"))

    if pct_override is not None:
        pct = max(0.0, min(100.0, float(pct_override)))
        rows.append(("📊 <b>Progress</b>", f"{pbar(pct, 12)} <b>{pct:.1f}%</b>"))
    elif total and total > 0:
        pct = max(0.0, min(100.0, done / total * 100.0))
        rows.append(("📊 <b>Progress</b>", f"{pbar(pct, 12)} <b>{pct:.1f}%</b>"))
    else:
        rows.append(("📊 <b>Progress</b>", f"{pulse_bar(tick, 12)} <i>active</i>"))

    if size_text is not None:
        rows.append(("📦 <b>Size</b>", size_text))
    elif total and total > 0:
        rows.append(("📦 <b>Size</b>", f"<code>{fmtsz(done)}</code> / <code>{fmtsz(total)}</code>"))
    elif done and done > 0:
        rows.append(("📦 <b>Size</b>", f"<code>{fmtsz(done)}</code>"))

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


def make_progress_cb(client, chat_id, msg_id, task_id, stage_icon, stage_title,
                     filename="", total_hint=0, *, prefix_fn=None,
                     extra_line=None, min_interval=1.8):
    """Reusable live progress callback: cb(done, total=0, cur_name=None, extra=None).
    Automatically tracks speed, ETA, progress bar, and cancel checks."""
    samples = []
    state_box = {"last": 0.0, "tick": 0, "t0": time.time()}

    def cb(done, total=0, cur_name=None, extra=None):
        if task_id:
            from . import state
            if state.is_cancelled(task_id):
                raise state.CancelledError("cancelled by user")
        if not (client and chat_id and msg_id):
            return
        now = time.time()
        tot = int(total or total_hint or 0)
        dn = int(done or 0)
        is_complete = bool(tot and dn >= tot)
        if not is_complete and state_box["last"] > 0 and (now - state_box["last"] < min_interval):
            return
        state_box["last"] = now
        state_box["tick"] += 1
        samples.append((dn, now))
        if len(samples) > 6:
            samples.pop(0)

        spd = smooth_speed(samples)
        eta_str = None
        if tot > dn > 0 and len(samples) >= 2:
            dt = samples[-1][1] - samples[0][1]
            db = samples[-1][0] - samples[0][0]
            if dt > 0 and db > 0:
                eta_str = fmt_time(int((tot - dn) / (db / dt)))
        elif now - state_box["t0"] >= 2:
            eta_str = f"elapsed {fmt_time(int(now - state_box['t0']))}"

        pref = prefix_fn() if callable(prefix_fn) else (prefix_fn or None)
        fname = cur_name if cur_name is not None else filename
        ex = extra if extra is not None else extra_line
        text = transfer_card(
            stage_icon, stage_title, fname, dn, tot,
            speed=spd if spd != "…" else None,
            eta=eta_str,
            extra_line=ex,
            prefix=pref,
            tick=state_box["tick"],
        )
        throttled_edit(
            client, chat_id, msg_id, text,
            markup=cancel_kb(task_id) if task_id else None,
            force=is_complete,
        )

    return cb


class DirectoryProgressMonitor:
    """Background live-progress monitor for subprocesses that do not print
    byte-level progress (gallery-dl, wget, etc.).

    Polls `watch_dir` every `interval` seconds (including growing `.part`
    files!), renders an animated `transfer_card` with active file name,
    downloaded bytes, file count, live speed, and elapsed time — and feeds
    `last_activity[0]` whenever bytes grow so large Gofile/Bunkr downloads
    never falsely trigger the stall watchdog."""

    def __init__(self, client, chat_id, msg_id, task_id, watch_dir,
                 stage_icon="🖼️", stage_title="Downloading", *,
                 disp=None, last_activity=None, extra_fn=None, interval=2.5):
        self.client = client
        self.chat_id = chat_id
        self.msg_id = msg_id
        self.task_id = task_id
        self.watch_dir = watch_dir
        self.stage_icon = stage_icon
        self.stage_title = stage_title
        self.disp = disp
        self.last_activity = last_activity
        self.extra_fn = extra_fn
        self.interval = interval
        self._stop = threading.Event()
        self._thread = None
        self._t0 = time.time()
        self._samples = []
        self._tick = 0
        self._prev_total_b = 0

    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, daemon=True, name="az-dirmon")
            self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()
        return False

    def _scan_dir(self):
        n_files = 0
        disk_bytes = 0
        active_part = None  # (mtime, name, size)
        latest_file = None  # (mtime, name, size)
        if not os.path.isdir(self.watch_dir):
            return 0, 0, None, None
        for r, _, fs in os.walk(self.watch_dir):
            for fn in fs:
                fp = os.path.join(r, fn)
                try:
                    st = os.stat(fp)
                except OSError:
                    continue
                sz = st.st_size
                disk_bytes += sz
                if fn.endswith((".part", ".aria2", ".tmp", ".crdownload")):
                    cand = (st.st_mtime, fn[:-5] if fn.endswith(".part") else fn, sz)
                    if active_part is None or cand[0] > active_part[0]:
                        active_part = cand
                else:
                    n_files += 1
                    cand = (st.st_mtime, fn, sz)
                    if latest_file is None or cand[0] > latest_file[0]:
                        latest_file = cand
        return n_files, disk_bytes, active_part, latest_file

    def _run(self):
        from . import state
        while not self._stop.wait(self.interval):
            if self.task_id and state.is_cancelled(self.task_id):
                return
            try:
                n_disk, disk_b, active_part, latest_file = self._scan_dir()
                sent_n = getattr(self.disp, "sent", 0) if self.disp else 0
                sent_b = getattr(self.disp, "bytes_sent", 0) if self.disp else 0
                # Files uploaded by LiveDispatcher are deleted from disk right after send,
                # so total downloaded = bytes on disk + bytes already uploaded & deleted.
                total_b = disk_b + sent_b
                total_files = n_disk + sent_n
                now = time.time()

                if total_b > self._prev_total_b and self.last_activity is not None:
                    self.last_activity[0] = now
                self._prev_total_b = total_b

                self._samples.append((total_b, now))
                if len(self._samples) > 6:
                    self._samples.pop(0)
                spd = smooth_speed(self._samples)
                self._tick += 1

                if active_part:
                    cur_name = active_part[1]
                    cur_sz = active_part[2]
                    size_txt = f"<code>{fmtsz(cur_sz)}</code> (total <code>{fmtsz(total_b)}</code>)"
                else:
                    cur_name = latest_file[1] if latest_file else ""
                    size_txt = f"<code>{fmtsz(total_b)}</code>" if total_b else "<i>connecting…</i>"

                info_bits = [f"📥 <b>{total_files}</b> file(s)"]
                if sent_n:
                    info_bits.append(f"☁️ <b>{sent_n}</b> sent")
                if callable(self.extra_fn):
                    ex = self.extra_fn()
                    if ex:
                        info_bits.append(ex)
                text = transfer_card(
                    self.stage_icon, self.stage_title, cur_name, total_b, 0,
                    speed=spd if spd != "…" else None,
                    eta=f"elapsed {fmt_time(int(now - self._t0))}",
                    extra_line=" • ".join(info_bits),
                    tick=self._tick,
                    size_text=size_txt,
                )
                throttled_edit(
                    self.client, self.chat_id, self.msg_id, text,
                    markup=cancel_kb(self.task_id) if self.task_id else None,
                )
            except Exception:
                pass


def close_btn(label="✖ Close"):
    return InlineKeyboardButton(label, callback_data="uiclose")
