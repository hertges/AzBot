import os, time, shutil, subprocess, threading

from pyrogram import filters
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from . import config, state, build_info, ui
from .core import app, START_TIME
from .utils import fmt_time, fmtsz, guarded, safe_edit, safe_answer, esc
from .handlers_core import Authorized, AdminOnly
from .handlers_shell import register_shell_handlers


def _dl_stack_line():
    """Downloader + TLS-impersonation stack for /stats."""
    parts = []
    try:
        import yt_dlp.version
        parts.append(f"yt-dlp {yt_dlp.version.__version__}")
    except Exception:
        parts.append("yt-dlp ?")
    try:
        import gallery_dl.version
        parts.append(f"gallery-dl {gallery_dl.version.__version__}")
    except Exception:
        parts.append("gallery-dl ?")
    try:
        import curl_cffi  # noqa: F401
        parts.append("curl_cffi ✅")
    except Exception:
        parts.append("curl_cffi ❌")
    return " • ".join(parts)


def _rss_mb():
    try:
        with open("/proc/self/status") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
    except OSError:
        pass
    return 0


def _ram_limit_mb():
    """Container cgroup RAM limit in MB, or host MemTotal fallback."""
    try:
        with open("/sys/fs/cgroup/memory.max", encoding="ascii") as f:
            val = f.read().strip()
        if val != "max":
            lim = int(val)
            if lim < (1 << 40):
                return lim // (1024 * 1024)
    except Exception:
        pass
    try:
        with open("/sys/fs/cgroup/memory/memory.limit_in_bytes", encoding="ascii") as f:
            lim = int(f.read().strip())
        if lim < (1 << 40):
            return lim // (1024 * 1024)
    except Exception:
        pass
    try:
        with open("/proc/meminfo", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) // 1024
    except Exception:
        pass
    return 512


def _crypto_ok():
    from . import crypto_guard
    return crypto_guard.enabled()


def _render_stats(chat_id, user_id=None):
    usage = shutil.disk_usage(config.DOWNLOAD_DIR)
    free_b, total_b = usage.free, usage.total
    used_b = max(0, total_b - free_b)

    rss = int(_rss_mb())
    ram_lim = max(rss, int(_ram_limit_mb()))
    ram_free = state.ram_free_mb()
    uptime = fmt_time(int(time.time() - START_TIME))

    with state.jobs_lock:
        jobs = dict(state.ACTIVE_JOBS)
    queued = state.task_queue.qsize()

    ck_prof = state.get_prefs(chat_id).get("active_cookie", "global")
    ck_path = state.resolve_cookie_path(chat_id)
    ck_val = (
        f"<code>{esc(ck_prof)}</code> (<code>{esc(os.path.basename(ck_path))}</code>)"
        if ck_path else f"<code>{esc(ck_prof)}</code> (<i>off</i>)"
    )

    ckind, ctarget = state.get_cloud_target(chat_id)
    cloud_val = (
        f"🌐 <code>rclone:{esc(ctarget)}</code>" if ckind == "rclone"
        else (f"☁️ <code>{esc(ctarget)}</code> ({len(config.DRIVE_ACCOUNTS)} acct)"
              if ctarget else "<i>not configured</i>")
    )

    rows = [
        ("💾 <b>Disk</b>", f"{ui.meter(used_b, total_b, 8)} • <code>{fmtsz(free_b)}</code> free"),
        ("🧠 <b>RAM</b>", f"{ui.meter(rss, ram_lim, 8)} • <code>{rss} MB</code> bot / <code>{ram_free} MB</code> free"),
        ("⏱ <b>Uptime</b>", f"<code>{uptime}</code>"),
        ("⚡ <b>Crypto</b>", "🟢 <b>TgCrypto (native)</b>" if _crypto_ok() else "🟡 <i>pure-Python fallback</i>"),
        ("⚙️ <b>Tasks</b>", f"<code>{len(jobs)}</code> active • <code>{queued}</code> queued • <code>{config.QUEUE_WORKERS}</code> workers"),
        ("☁️ <b>Cloud</b>", cloud_val),
        ("🍪 <b>Cookie</b>", ck_val),
        ("🧰 <b>Stack</b>", f"<code>{esc(_dl_stack_line())}</code>"),
        ("🏷 <b>Build</b>", f"<code>{esc(build_info.build_line())}</code>"),
    ]

    text = ui.card("📊 System &amp; Task Dashboard", rows, quote_rows=True)

    kb_rows = []
    if jobs:
        job_lines = []
        now = time.time()
        for tid, j in list(jobs.items())[:8]:
            el = fmt_time(int(now - j.get("start", now)))
            kind = j.get("kind", "?")
            job_lines.append(f"• 🔴 <code>{esc(tid)}</code> — <b>{esc(kind)}</b> (<code>{el}</code>)")
            kb_rows.append([InlineKeyboardButton(f"🛑 Stop {tid} ({kind})", callback_data=f"cancel:{tid}")])
        text += "\n\n<b>Active Jobs</b>\n" + "\n".join(job_lines)
    else:
        text += "\n\n<i>✨ Idle — no active jobs running.</i>"

    action_row = [
        InlineKeyboardButton("🔄 Refresh", callback_data="stats:refresh"),
        InlineKeyboardButton("🧹 Clean Disk", callback_data="stats:clean"),
    ]
    is_admin = bool(config.ADMIN_ID) and bool(user_id) and str(user_id) == config.ADMIN_ID
    if jobs and is_admin:
        action_row.append(InlineKeyboardButton("💥 Stop All", callback_data="stats:stopall"))
    kb_rows.append(action_row)
    kb_rows.append([
        InlineKeyboardButton("⚙️ Settings", callback_data="settingsback"),
        ui.close_btn(),
    ])
    return text, InlineKeyboardMarkup(kb_rows)


@app.on_message(filters.command(["stats", "status"]) & Authorized)
@guarded
def cmd_stats(client, message):
    uid = message.from_user.id if message.from_user else None
    text, kb = _render_stats(message.chat.id, user_id=uid)
    message.reply_text(text, reply_markup=kb)


@app.on_callback_query(filters.regex(r"^stats:(refresh|clean|stopall)$"))
@guarded
def cb_stats_action(client, cq):
    action = cq.data.split(":", 1)[1]
    uid = cq.from_user.id if cq.from_user else None
    if action == "clean":
        before = state.disk_free_mb()
        state.purge_stale(max_age_s=0)
        freed = max(0, state.disk_free_mb() - before)
        safe_answer(cq, f"🧹 Freed {freed} MB", show_alert=False)
    elif action == "stopall":
        if config.ADMIN_ID and (not uid or str(uid) != config.ADMIN_ID):
            return safe_answer(cq, "🔒 Admin only.", show_alert=True)
        with state.jobs_lock:
            ids = list(state.ACTIVE_JOBS.keys())
        count = sum(1 for tid in ids if state.cancel_task(tid))
        safe_answer(cq, f"💥 Signalled {count} job(s) to stop.")
    else:
        safe_answer(cq, "Refreshed ✓")
    text, kb = _render_stats(cq.message.chat.id, user_id=uid)
    safe_edit(app, cq.message.chat.id, cq.message.id, text, reply_markup=kb)


@app.on_message(filters.command("clean") & Authorized)
@guarded
def cmd_clean(client, message):
    before = state.disk_free_mb()
    state.purge_stale(max_age_s=0)
    freed = max(0, state.disk_free_mb() - before)
    message.reply_text(
        f"🧹 <b>Disk Cleanup Complete</b>\n"
        f"├ Freed: <code>{freed} MB</code>\n"
        f"└ Available: <code>{state.disk_free_mb()} MB</code>"
    )


@app.on_message(filters.command("cancel") & Authorized)
@guarded
def cmd_cancel(client, message):
    parts = (message.text or message.caption or "").split(maxsplit=1)
    with state.jobs_lock:
        jobs = dict(state.ACTIVE_JOBS)
    if len(parts) < 2:
        if not jobs:
            return message.reply_text("ℹ️ No active jobs running.")
        now = time.time()
        lines = ["🛑 <b>Select a job to cancel</b> (or run <code>/cancel &lt;id&gt;</code>):", ""]
        rows = []
        for tid, j in list(jobs.items())[:10]:
            el = fmt_time(int(now - j.get("start", now)))
            kind = j.get("kind", "?")
            lines.append(f"• <code>{esc(tid)}</code> — <b>{esc(kind)}</b> (<code>{el}</code>)")
            rows.append([InlineKeyboardButton(f"🛑 Stop {tid} ({kind})", callback_data=f"cancel:{tid}")])
        rows.append([ui.close_btn()])
        return message.reply_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(rows))
    tid = parts[1].strip()
    ok = state.cancel_task(tid)
    message.reply_text(f"🛑 Cancelling <code>{esc(tid)}</code>…" if ok else f"⚠️ No active job <code>{esc(tid)}</code>.")


@app.on_message(filters.command(["cancelall", "ca"]) & AdminOnly)
@guarded
def cmd_cancel_all(client, message):
    with state.jobs_lock:
        ids = list(state.ACTIVE_JOBS.keys())
    count = sum(1 for tid in ids if state.cancel_task(tid))
    message.reply_text(f"💥 <code>{count}</code> job(s) signalled to stop.")


# Legacy one-shot /sh kept as an alias — the real terminal is the persistent
# PTY session in handlers_shell.py (arrow keys, history, live output).
SHELL_TIMEOUT_S = config.SHELL_TIMEOUT_S

def _legacy_sh(client, message):
    parts = (message.text or message.caption or "").split(maxsplit=1)
    if len(parts) < 2:
        return message.reply_text(
            "⚠️ <code>/sh &lt;command&gt;</code> runs a one-off command.\n"
            "Send <code>/sh</code> alone to open the <b>live terminal session</b> instead "
            "(persistent shell, arrow keys, history).")
    shell_cmd = parts[1]
    msg = message.reply_text(f"⚙️ Running…\n<code>{esc(shell_cmd[:100])}</code>")

    def _run():
        import os, signal
        proc = None
        try:
            proc = subprocess.Popen(shell_cmd, shell=True, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, start_new_session=True)
            out_raw, _ = proc.communicate(timeout=SHELL_TIMEOUT_S)
            out = (out_raw or "").strip() or "(no output)"
            if len(out) > 3800:
                out = out[-3800:]
            safe_edit(client, message.chat.id, msg.id, f"<pre>{esc(out)}</pre>")
        except subprocess.TimeoutExpired:
            if proc is not None:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    proc.kill()
            safe_edit(client, message.chat.id, msg.id, "❌ Timed out.")
        except Exception as e:
            safe_edit(client, message.chat.id, msg.id, f"❌ <code>{esc(e)}</code>")

    threading.Thread(target=_run, daemon=True).start()


register_shell_handlers(app, AdminOnly, guarded, on_one_shot=_legacy_sh)
