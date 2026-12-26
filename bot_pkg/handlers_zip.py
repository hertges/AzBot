"""Zip & Unpack commands — unified across Telegram files, Google Drive
(single files & folders), Gofile, Bunkr, gallery-dl hosts, direct HTTP, and yt-dlp.

Commands:
  /zip /zipl /zipm             — pack replied file(s)/album or link(s) → one .zip
  /zipmulti /zipmultim         — interactive collector → one .zip
  /unzip /unzipl /unzipm       — unpack ANY archive (.zip/.rar/.7z/.tar.*/.zst/.iso/…)
                                 from Telegram, Drive file/folder, Gofile, Bunkr,
                                 gallery-dl, or direct link
  /unzipmulti /unzipmultim     — interactive multipart collector → unpack

All commands share the global payload grammar:
    <links> [-p password] [-s 500m] [| rename] [#folder]
"""
import os
import re as _re
import shutil
import time
import zipfile

from pyrogram import filters
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from . import config, state, log, uploader, drive, archives, net_helpers, ui
from .state import (
    CancelledError, set_unzip_multi, get_unzip_multi,
    add_unzip_multi_part, add_unzip_multi_url, pop_unzip_multi,
    set_zip_multi, get_zip_multi, add_zip_multi_item, pop_zip_multi,
)
from .core import app
from .dispatcher import LiveDispatcher
from .utils import (
    trim_url_tail, new_task_id, throttled_edit, fmtsz, guarded, esc,
    autoclean_if_enabled, zip_dir, parse_payload, extract_global_flags,
    progress_line, smooth_speed, file_anchor, file_md5, safe_filename,
    done_kb as mk_kb,
)
from .handlers_core import Authorized, cancel_kb, _gdrive_file_id
from .handlers_drive import FOLDER_MIME

logger = log.get(__name__)

# Backwards-compatible aliases for any external caller
ARCHIVE_EXTS = archives.ARCHIVE_EXTS
_volume_key = archives.volume_key
_vol_sort_key = archives.vol_sort_key
_pick_anchor = archives.pick_anchor
_is_archive = archives.is_archive_name
_extract = archives.extract_archive
_extract_multipart = archives.extract_multipart


def handle_multi_collect(client, message, _target=None):
    """Collects one part for the /unzipmulti session: a media message OR links."""
    chat_id = message.chat.id
    sess = get_unzip_multi(chat_id)
    if not sess:
        return False
    added = False
    last_label = ""
    n = len(sess["sources"])
    if getattr(message, "media", None) or getattr(message, "document", None) or getattr(message, "photo", None) or getattr(message, "video", None):
        doc = getattr(message, "document", None)
        last_label = (getattr(doc, "file_name", None) or "part") if doc else "part"
        n = add_unzip_multi_part(chat_id, message)
        added = True
    else:
        for u in config.URL_RE.findall(message.text or ""):
            u = trim_url_tail(u)
            n = add_unzip_multi_url(chat_id, u)
            last_label = u[:60]
            added = True
    if not added:
        return False
    total_bytes = sess.get("bytes", 0)
    try:
        app.edit_message_text(
            chat_id, sess["status_id"],
            f"📦 <b>Unzip-multi</b> — collecting…\n\n"
            f"📥 <b>{n}</b> part(s) collected • {fmtsz(total_bytes)}\n\n"
            f"<code>{esc(last_label)}</code>",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Done — extract", callback_data="uzmdone"),
                InlineKeyboardButton("✖ Cancel", callback_data="uzmcancel"),
            ]]),
        )
    except Exception:
        pass
    return True


@app.on_message((filters.document | filters.video | filters.photo | filters.audio) & Authorized)
@guarded
def doc_multi_collect(client, message):
    """Media sent during an active /unzipmulti or /zipmulti session is collected here."""
    if get_unzip_multi(message.chat.id):
        return handle_multi_collect(client, message)
    if get_zip_multi(message.chat.id):
        return handle_zip_multi_collect(client, message)


@app.on_callback_query(filters.regex(r"^uzmcancel$"))
@guarded
def cb_unzip_multi_cancel(client, cq):
    chat_id = cq.message.chat.id
    sess = pop_unzip_multi(chat_id)
    state.pop_awaiting_input(chat_id)
    if not sess:
        return cq.answer("No active session.", show_alert=True)
    cq.answer("Cancelled")
    try:
        app.edit_message_text(chat_id, sess["status_id"], "🛑 Session cancelled — nothing extracted.")
    except Exception:
        pass


@app.on_callback_query(filters.regex(r"^uzmdone$"))
@guarded
def cb_unzip_multi_done(client, cq):
    chat_id = cq.message.chat.id
    sess = pop_unzip_multi(chat_id)
    state.pop_awaiting_input(chat_id)
    if not sess:
        return cq.answer("No active session.", show_alert=True)
    sources = sess.get("sources") or []
    if not sources:
        return cq.answer("No parts were sent.", show_alert=True)
    cq.answer("Starting extraction…")
    task_id = new_task_id()
    dest = sess["dest"]
    status = cq.message.reply_text(
        f"📦 Extracting {len(sources)} part(s) → {config.DEST_LABEL[dest]}",
        reply_markup=cancel_kb(task_id),
    )
    task_dir = os.path.join(config.DOWNLOAD_DIR, task_id)
    state.register_job(task_id, chat_id, status.id, "unzip", task_dir)
    state.task_queue.put((
        run_unzip_local_job,
        (client, chat_id, status.id, sources, task_id, cq.message.id,
         dest, sess.get("folder"), file_anchor(cq.message), sess.get("password")),
    ))


def _zm_kb(split_bytes=None):
    _sb_note = f"✂️ Split: {split_bytes // (1024 * 1024)}MB" if split_bytes else "✂️ Split parts:"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🗜 Zip → Telegram", callback_data="zmdone:telegram"),
         InlineKeyboardButton("☁️ Zip → Drive", callback_data="zmdone:drive")],
        [InlineKeyboardButton(_sb_note, callback_data="zmnoop")],
        [InlineKeyboardButton("✂️ 50M", callback_data="zmsplit:50"),
         InlineKeyboardButton("✂️ 250M", callback_data="zmsplit:250"),
         InlineKeyboardButton("✂️ 500M", callback_data="zmsplit:500"),
         InlineKeyboardButton("✂️ 1000M", callback_data="zmsplit:1000"),
         InlineKeyboardButton("✂️ 2000M", callback_data="zmsplit:2000")],
        [InlineKeyboardButton("✖ Cancel", callback_data="zmcancel")],
    ])


def handle_zip_multi_collect(client, message):
    """Collect one item (media message or link text) for /zipmulti."""
    chat_id = message.chat.id
    sess = get_zip_multi(chat_id)
    if not sess:
        return False
    added = False
    last_label = ""
    n, total_b = len(sess["sources"]), sess["bytes"]
    if getattr(message, "media", None):
        media = message.document or message.video or message.audio or message.photo
        if isinstance(media, list):
            media = media[-1] if media else None
        fsize = getattr(media, "file_size", 0) or 0 if media else 0
        last_label = (getattr(media, "file_name", None) or "media") if media else "media"
        n, total_b = add_zip_multi_item(chat_id, "msg", message, fsize)
        added = True
    else:
        for u in config.URL_RE.findall(message.text or ""):
            u = trim_url_tail(u)
            n, total_b = add_zip_multi_item(chat_id, "url", u, 0)
            last_label = u[:60]
            added = True
    if not added:
        return False
    throttled_edit(
        client, chat_id, sess["status_id"],
        f"🗜 <b>Zip-multi</b> — collecting…\n\n"
        f"📥 <b>{n}</b> item(s) collected • {fmtsz(total_b)}\n"
        f"<code>{esc(last_label)}</code>",
        markup=_zm_kb(sess.get("split_bytes")),
    )
    return True


@app.on_callback_query(filters.regex(r"^zmcancel$"))
@guarded
def cb_zip_multi_cancel(client, cq):
    sess = pop_zip_multi(cq.message.chat.id)
    if not sess:
        return cq.answer("No active session.", show_alert=True)
    cq.answer("Cancelled")
    try:
        app.edit_message_text(cq.message.chat.id, sess["status_id"],
                              "🛑 Zip-multi session cancelled.")
    except Exception:
        pass


@app.on_callback_query(filters.regex(r"^zmnoop$"))
@guarded
def cb_zip_multi_noop(client, cq):
    cq.answer("Pick a split size below (or leave default).")


@app.on_callback_query(filters.regex(r"^zmsplit:"))
@guarded
def cb_zip_multi_split(client, cq):
    chat_id = cq.message.chat.id
    sess = get_zip_multi(chat_id)
    if not sess:
        return cq.answer("No active session.", show_alert=True)
    try:
        mb = int(cq.data.split(":", 1)[1])
    except (ValueError, IndexError):
        return cq.answer("Bad size.", show_alert=True)
    with state._zip_multi_lock:
        sess["split_bytes"] = max(10, min(2000, mb)) * 1024 * 1024
        n_items = len(sess["sources"])
        tot_b = sess["bytes"]
        sb = sess["split_bytes"]
    cq.answer(f"✂️ Split parts at {mb} MB")
    throttled_edit(
        client, chat_id, sess["status_id"],
        f"🗜 <b>Zip-multi</b> — collecting…\n\n"
        f"📥 <b>{n_items}</b> item(s) collected • {fmtsz(tot_b)}\n"
        f"✂️ Telegram parts will be <code>{mb} MB</code>",
        markup=_zm_kb(sb), force=True,
    )


@app.on_callback_query(filters.regex(r"^zmdone:(telegram|drive)$"))
@guarded
def cb_zip_multi_done(client, cq):
    dest = cq.data.split(":", 1)[1]
    if dest == "drive" and not drive.enabled():
        return cq.answer("Drive is not configured.", show_alert=True)
    chat_id = cq.message.chat.id
    sess = pop_zip_multi(chat_id)
    if not sess or not sess["sources"]:
        return cq.answer("Send at least one file or link first.", show_alert=True)
    cq.answer("Starting zip job…")
    task_id = new_task_id()
    status = cq.message.reply_text(
        f"📦 Queued multi-zip ({len(sess['sources'])} items) → {config.DEST_LABEL[dest]}",
        reply_markup=cancel_kb(task_id),
    )
    task_dir = os.path.join(config.DOWNLOAD_DIR, task_id)
    state.register_job(task_id, chat_id, status.id, "zip", task_dir)
    state.task_queue.put((
        run_zip_job,
        (client, chat_id, status.id, sess["sources"], task_id, cq.message.id,
         dest, sess.get("rename"), sess.get("folder"), file_anchor(cq.message),
         sess.get("split_bytes")),
    ))


@app.on_message(filters.command(["unzip", "unzipl", "unzipm", "unzipmulti", "unzipmultim"]) & Authorized)
@guarded
def cmd_unzip(client, message):
    """Unpack ANY archive (.zip/.rar/.7z/.tar.*/.zst/.iso/…) from:
      • Telegram file reply or media-group multipart reply
      • Google Drive file link (including .rar/.7z/.zip) OR Drive folder link
      • Gofile, Bunkr, Cyberdrop, Pixeldrain, gallery-dl hosts
      • Direct HTTP archive link or multipart part links
    Supports global flags: -p <password>, -s <size>, #folder."""
    cmd = message.command[0]
    dest = "drive" if cmd in ("unzipm", "unzipmultim") else "telegram"
    if dest == "drive" and not drive.enabled():
        return message.reply_text("☁️ Drive isn't configured — use <code>/unzip</code> to get the files here.")

    _raw_cmd = (message.text or message.caption or "").split(maxsplit=1)
    raw = _raw_cmd[1] if len(_raw_cmd) > 1 else ""
    raw, flags = extract_global_flags(raw)
    password = flags["password"]
    split_bytes = flags["split_bytes"]

    # /unzipmulti / /unzipmultim [#folder] [-p pass] — interactive collector
    if cmd in ("unzipmulti", "unzipmultim"):
        links_init, _, folder = parse_payload(raw)
        if not folder and raw.strip() and not links_init:
            folder = raw.strip().lstrip("#")
        status = message.reply_text(
            "📦 <b>Unzip-multi session started</b>\n\n"
            "Send or forward the archive PARTS (files or links) one by one. "
            "When all parts are in, tap ✅ <b>Done</b> to extract; ✖ <b>Cancel</b> aborts.\n\n"
            + (f"📁 Drive folder: <code>{esc(folder)}</code>" if folder
               else f"→ {config.DEST_LABEL[dest]}")
            + (f"\n🔑 Password set" if password else ""),
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Done — extract", callback_data="uzmdone"),
                InlineKeyboardButton("✖ Cancel", callback_data="uzmcancel"),
            ]]),
        )
        set_unzip_multi(message.chat.id, dest, folder, status.id, password=password)
        for u in links_init:
            add_unzip_multi_url(message.chat.id, u)
        state.set_awaiting_input(message.chat.id, "unzipmulti_collect", None)
        return status

    links, rename, folder = parse_payload(raw)
    reply = message.reply_to_message
    if not reply and message.document:
        reply = message
    if not links and reply and not reply.document and (reply.text or reply.caption):
        r_clean, r_flags = extract_global_flags(reply.text or reply.caption)
        rlinks, rren, rfol = parse_payload(r_clean)
        if rlinks:
            links = rlinks
            rename = rename or rren
            folder = folder or rfol
            password = password or r_flags["password"]
            split_bytes = split_bytes or r_flags["split_bytes"]

    # (d) Single Google Drive link — check folder vs file (using chat's Drive account!)
    if links and len(links) == 1 and _gdrive_file_id(links[0]):
        fid = _gdrive_file_id(links[0])
        acct = state.get_drive_account(message.chat.id)
        meta = drive.get_file_any(fid, account=acct)
        if meta and meta.get("mimeType") == FOLDER_MIME:
            return _queue_unzip_drive(
                client, message, fid, meta.get("name", "folder"),
                dest, folder, password=password, split_bytes=split_bytes,
            )
        # Single Drive file (.rar, .zip, .7z, etc.) flows cleanly into run_unzip_url_job
        # which uses net_helpers.fetch_source_to_dir (Drive OAuth API download).

    # (a) Reply to Telegram document(s)
    part_msgs = []
    if reply and reply.document:
        docs = [reply]
        try:
            if reply.media_group_id:
                grp = client.get_media_group(message.chat.id, reply.id)
                docs = [m for m in grp if m.document]
        except Exception:
            pass
        vol_docs = [d for d in docs if _volume_key(d.document.file_name or "")]
        if vol_docs:
            if len(docs) > 1:
                from collections import Counter
                bases = Counter(_volume_key(d.document.file_name or "")[0].lower() for d in vol_docs)
                anchor_base = bases.most_common(1)[0][0]
                part_msgs = [
                    d for d in vol_docs
                    if _volume_key(d.document.file_name or "")[0].lower() == anchor_base
                ]
            else:
                base = _volume_key(reply.document.file_name or "")[0]
                siblings = []
                try:
                    for m in client.get_chat_history(message.chat.id, limit=50):
                        if m.document and m.document.file_name:
                            k2 = _volume_key(m.document.file_name)
                            if k2 and k2[0].lower() == base.lower():
                                siblings.append(m)
                except Exception as e:
                    logger.warning(f"multipart history scan failed: {e}")
                part_msgs = siblings if len(siblings) >= 2 else [reply]
        else:
            # Accept any document — magic-byte / 7z probe inside run_unzip_local_job verifies!
            return _queue_unzip_local(
                client, message, reply, dest, folder,
                password=password, split_bytes=split_bytes,
            )

    if part_msgs:
        return _queue_unzip_local(
            client, message, part_msgs, dest, folder,
            password=password, split_bytes=split_bytes,
        )

    # (c) Link batch where segments look like multipart volumes
    if len(links) >= 2:
        segs = [u.split("?")[0].rsplit("/", 1)[-1] for u in links]
        if any(_volume_key(s) for s in segs):
            return _queue_unzip_urls(
                client, message, links, dest, folder,
                password=password, split_bytes=split_bytes,
            )

    # (b) One or more archive links (Drive, Gofile, Bunkr, gallery-dl, direct HTTP)
    if links:
        for url in links:
            task_id = new_task_id()
            status = message.reply_text(
                f"🔎 Queued <code>/unzip</code> — <code>{esc(task_id)}</code>",
                reply_markup=cancel_kb(task_id),
            )
            task_dir = os.path.join(config.DOWNLOAD_DIR, task_id)
            state.register_job(task_id, message.chat.id, status.id, "unzip", task_dir)
            state.task_queue.put((
                run_unzip_url_job,
                (client, message.chat.id, status.id, url, task_id, message.id,
                 dest, folder, file_anchor(message), password, split_bytes),
            ))
        return

    return message.reply_text(
        "⚠️ Reply to an archive file (<code>.zip .rar .7z .tar.gz .zst .iso…</code>), "
        "pass a link (Google Drive file/folder, Gofile, Bunkr, gallery-dl, or direct URL), "
        "or use <code>/unzipmulti</code> for multipart archives.\n"
        "Optional flags: <code>-p password</code> • <code>-s 500m</code> • <code>#folder</code>"
    )


def _queue_unzip_local(client, message, part_msgs, dest="telegram", folder=None,
                       password=None, split_bytes=None):
    task_id = new_task_id()
    status = message.reply_text(
        f"🔎 Queued <code>/unzip</code> — <code>{esc(task_id)}</code>",
        reply_markup=cancel_kb(task_id),
    )
    task_dir = os.path.join(config.DOWNLOAD_DIR, task_id)
    state.register_job(task_id, message.chat.id, status.id, "unzip", task_dir)
    state.task_queue.put((
        run_unzip_local_job,
        (client, message.chat.id, status.id, part_msgs, task_id, message.id,
         dest, folder, file_anchor(message), password, split_bytes),
    ))


def _queue_unzip_urls(client, message, urls, dest="telegram", folder=None,
                      password=None, split_bytes=None):
    task_id = new_task_id()
    status = message.reply_text(
        f"🔎 Queued <code>/unzip</code> ({len(urls)} parts) — <code>{esc(task_id)}</code>",
        reply_markup=cancel_kb(task_id),
    )
    task_dir = os.path.join(config.DOWNLOAD_DIR, task_id)
    state.register_job(task_id, message.chat.id, status.id, "unzip", task_dir)
    state.task_queue.put((
        run_unzip_urls_job,
        (client, message.chat.id, status.id, urls, task_id, message.id,
         dest, folder, file_anchor(message), password, split_bytes),
    ))


def _queue_unzip_drive(client, message, folder_id, folder_name, dest, folder,
                       password=None, split_bytes=None):
    task_id = new_task_id()
    status = message.reply_text(
        f"🔎 Queued <code>/unzip</code> (Drive folder <code>{esc(folder_name[:40])}</code>) — "
        f"<code>{esc(task_id)}</code>",
        reply_markup=cancel_kb(task_id),
    )
    task_dir = os.path.join(config.DOWNLOAD_DIR, task_id)
    state.register_job(task_id, message.chat.id, status.id, "unzip", task_dir)
    state.task_queue.put((
        run_unzip_drive_job,
        (client, message.chat.id, status.id, folder_id, task_id, message.id,
         dest, folder, file_anchor(message), password, split_bytes),
    ))


def _deliver_extracted_dir(client, chat_id, msg_id, task_id, out_dir, reply_to,
                           dest="telegram", folder=None, file_anchor=None,
                           split_bytes=None, root_label=None):
    """Upload every file in `out_dir` to Drive (preserving exact subfolder tree)
    or Telegram (via LiveDispatcher so photos/videos get media-group batching)."""
    files = [
        os.path.join(r, f)
        for r, _, fs in os.walk(out_dir)
        for f in sorted(fs)
        if os.path.getsize(os.path.join(r, f)) > 0
    ]
    if not files:
        return throttled_edit(client, chat_id, msg_id, "❌ Archive was empty.", force=True)

    total_bytes = sum(os.path.getsize(fp) for fp in files)
    target_folder = folder
    if dest == "drive" and root_label:
        # Place unpacked files inside a named folder matching the archive stem
        # (unless the archive already contains a single top-level directory).
        top_entries = os.listdir(out_dir)
        if not (len(top_entries) == 1 and os.path.isdir(os.path.join(out_dir, top_entries[0]))):
            target_folder = f"{folder.strip('/')}/{root_label}" if folder else root_label

    disp = LiveDispatcher(
        client, chat_id, msg_id, out_dir, dest,
        reply_to=file_anchor, task_id=task_id,
        folder=target_folder, watch=False,
        preserve_tree=True, split_bytes=split_bytes,
        title=root_label or "Unpacked",
        total_files=len(files), total_bytes=total_bytes,
    )
    throttled_edit(
        client, chat_id, msg_id,
        f"📤 Delivering {len(files)} file(s) ({fmtsz(total_bytes)}) → {config.DEST_LABEL[dest]}…",
        markup=cancel_kb(task_id), force=True,
    )
    for fp in files:
        disp.submit(fp)
    sent, failed = disp.finalize(timeout=3600)

    if state.is_cancelled(task_id):
        return throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)

    if dest == "drive":
        summary = f"✅ Unpacked — {sent}/{len(files)} file(s) → ☁️ Drive"
        if target_folder:
            summary += f" 📁<code>{esc(target_folder)}</code>"
        if failed:
            summary += f"\n⚠️ {len(failed)} failed"
            for fline in failed[:3]:
                summary += f"\n• <code>{esc(fline[:120])}</code>"
        if disp.drive_links:
            summary += "\n" + "\n".join(disp.drive_links[:10])
            if len(disp.drive_links) > 10:
                summary += f"\n… +{len(disp.drive_links) - 10} more"
        kb = None
        if disp.drive_ids:
            last_id = disp.drive_ids[-1]
            kb = mk_kb({"id": last_id}, [[
                InlineKeyboardButton("📥 Send to Telegram", callback_data=f"qsnd:{last_id}"),
                InlineKeyboardButton("🔗 Get link", callback_data=f"qlink:{last_id}"),
            ], [
                InlineKeyboardButton("✏️ Rename", callback_data=f"qren:{last_id}"),
                InlineKeyboardButton("🗑 Delete", callback_data=f"qdel:{last_id}"),
            ]])
        throttled_edit(client, chat_id, msg_id, summary, markup=kb, force=True)
        autoclean_if_enabled(client, chat_id, msg_id, reply_to, "drive")
        return

    summary = f"✅ Unpacked — {sent}/{len(files)} file(s)"
    if failed:
        summary += f"\n⚠️ {len(failed)} failed"
        for fline in failed[:3]:
            summary += f"\n• <code>{esc(fline[:120])}</code>"
    throttled_edit(client, chat_id, msg_id, summary, force=True)
    autoclean_if_enabled(client, chat_id, msg_id, reply_to, "telegram")


def _render_unzip_summary(client, chat_id, msg_id, reply_to, dest, target_folder,
                          disp, sent, failed, extract_errs=()):
    """Finalize Telegram / Drive summary card after streaming extraction+upload."""
    all_errs = list(extract_errs or []) + list(failed or [])
    if sent == 0 and all_errs:
        return throttled_edit(
            client, chat_id, msg_id,
            f"❌ Extraction/delivery failed:\n<code>{esc(str(all_errs[0])[:300])}</code>",
            force=True,
        )
    if sent == 0:
        return throttled_edit(client, chat_id, msg_id, "❌ Archive was empty.", force=True)

    if dest == "drive":
        summary = f"✅ Unpacked — <code>{sent}</code> file(s) → ☁️ Drive"
        if target_folder:
            summary += f" 📁<code>{esc(target_folder)}</code>"
        if all_errs:
            summary += f"\n⚠️ {len(all_errs)} error(s)"
            for fline in all_errs[:3]:
                summary += f"\n• <code>{esc(str(fline)[:140])}</code>"
        if disp.drive_links:
            summary += "\n" + "\n".join(disp.drive_links[:10])
            if len(disp.drive_links) > 10:
                summary += f"\n… +{len(disp.drive_links) - 10} more"
        kb = None
        if disp.drive_ids:
            last_id = disp.drive_ids[-1]
            kb = mk_kb({"id": last_id}, [[
                InlineKeyboardButton("📥 Send to Telegram", callback_data=f"qsnd:{last_id}"),
                InlineKeyboardButton("🔗 Get link", callback_data=f"qlink:{last_id}"),
            ], [
                InlineKeyboardButton("✏️ Rename", callback_data=f"qren:{last_id}"),
                InlineKeyboardButton("🗑 Delete", callback_data=f"qdel:{last_id}"),
            ]])
        throttled_edit(client, chat_id, msg_id, summary, markup=kb, force=True)
        autoclean_if_enabled(client, chat_id, msg_id, reply_to, "drive")
        return

    summary = f"✅ Unpacked — <code>{sent}</code> file(s)"
    if all_errs:
        summary += f"\n⚠️ {len(all_errs)} error(s)"
        for fline in all_errs[:3]:
            summary += f"\n• <code>{esc(str(fline)[:140])}</code>"
    throttled_edit(client, chat_id, msg_id, summary, force=True)
    autoclean_if_enabled(client, chat_id, msg_id, reply_to, "telegram")


def _finish_unzip(client, chat_id, msg_id, task_id, src_path, task_dir, reply_to,
                  dest="telegram", folder=None, force_7z=False, file_anchor=None,
                  password=None, split_bytes=None):
    """Streaming extraction + upload: each extracted file is uploaded and deleted
    immediately while the archive is still unpacking, with automatic low-disk
    backpressure so large archives only need ~1x disk space instead of 2x."""
    out_dir = os.path.join(task_dir, "extracted")
    os.makedirs(out_dir, exist_ok=True)
    base_stem = os.path.splitext(os.path.basename(src_path))[0]
    if base_stem.lower().endswith(".tar"):
        base_stem = os.path.splitext(base_stem)[0]
    root_label = safe_filename(base_stem, "extracted")
    target_folder = (
        f"{folder.strip('/')}/{root_label}" if (dest == "drive" and folder and root_label)
        else (root_label if (dest == "drive" and root_label) else folder)
    )

    disp = LiveDispatcher(
        client, chat_id, msg_id, out_dir, dest,
        reply_to=file_anchor, task_id=task_id,
        folder=target_folder, watch=False,
        preserve_tree=True, split_bytes=split_bytes,
        title=root_label,
    )
    extract_err = None
    try:
        disp.set_stage_line("📦 Extracting &amp; streaming uploads…", force=True)

        def _report(text, force=False):
            try:
                disp.set_stage_line(text, force=force)
            except Exception as e:
                logger.warning(f"status update skipped: {type(e).__name__}: {e}")

        def _cancelled():
            return bool(task_id and state.is_cancelled(task_id))

        try:
            if force_7z:
                archives.extract_multipart(
                    src_path, out_dir, password=password,
                    report=_report, cancelled=_cancelled,
                    on_file_ready=disp.submit,
                    has_inflight_fn=lambda: disp.pending_count() > 0,
                )
            else:
                archives.extract_archive(
                    src_path, out_dir, password=password,
                    report=_report, cancelled=_cancelled,
                    on_file_ready=disp.submit,
                    has_inflight_fn=lambda: disp.pending_count() > 0,
                )
        except state.CancelledError:
            disp.stop()
            raise
        except RuntimeError as re_err:
            # Propagate EOCD / multipart-repair diagnostics untouched when nothing uploaded yet
            if disp.sent == 0 and disp.pending_count() == 0:
                disp.stop()
                raise
            extract_err = str(re_err)
            logger.warning(f"[{task_id}] partial streaming extraction error: {re_err}")

        # Delete source archive right away to free disk before tail uploads finish
        try:
            if os.path.isfile(src_path):
                os.remove(src_path)
        except OSError:
            pass

        disp.set_stage_line(None)
        sent, failed = disp.finalize(timeout=3600)
        if state.is_cancelled(task_id):
            return throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)
        _render_unzip_summary(
            client, chat_id, msg_id, reply_to, dest, target_folder,
            disp, sent, failed, extract_errs=[extract_err] if extract_err else (),
        )
    except state.CancelledError:
        disp.stop()
        raise
    except RuntimeError:
        disp.stop()
        raise
    except Exception as e:
        disp.stop()
        logger.exception("unzip job failed")
        throttled_edit(client, chat_id, msg_id, f"❌ <code>{esc(str(e)[:300])}</code>", force=True)


def run_unzip_local_job(client, chat_id, msg_id, part_msgs, task_id, reply_to,
                        dest="telegram", folder=None, file_anchor=None,
                        password=None, split_bytes=None):
    """Unpack single or multipart archives from Telegram messages and/or URLs."""
    from pyrogram.types import Message as _PyroMsg
    items = []
    if isinstance(part_msgs, _PyroMsg):
        items = [("msg", part_msgs)]
    else:
        for _it in (part_msgs or []):
            if isinstance(_it, tuple) and len(_it) == 2 and _it[0] in ("msg", "url"):
                items.append(_it)
            elif getattr(_it, "document", None):
                items.append(("msg", _it))
    url_items = [u for k, u in items if k == "url"]
    part_msgs = [m for k, m in items if k == "msg" and getattr(m, "document", None)]
    if not part_msgs and not url_items:
        return throttled_edit(client, chat_id, msg_id,
                              "❌ Couldn't fetch the archive from that reply.", force=True)

    part_info = []
    for m in part_msgs:
        nm = m.document.file_name or ""
        pm = _re.match(r"^(.+)\.part(\d+)$", nm, _re.I)
        part_info.append((m, nm, pm))
    skipped = []
    if any(pm for _m, _nm, pm in part_info):
        from collections import Counter
        counts = Counter(pm.group(1).lower() for _m, _nm, pm in part_info if pm)
        anchor_base = counts.most_common(1)[0][0]
        skipped = [nm for _m, nm, pm in part_info if pm is None or pm.group(1).lower() != anchor_base]
        part_msgs = [m for m, nm, pm in part_info if pm and pm.group(1).lower() == anchor_base]

    task_dir = os.path.join(config.DOWNLOAD_DIR, task_id)
    os.makedirs(task_dir, exist_ok=True)
    try:
        url_names = []
        if url_items:
            for _ui, _u in enumerate(url_items, 1):
                if state.is_cancelled(task_id):
                    return throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)
                throttled_edit(
                    client, chat_id, msg_id,
                    f"⬇️ Downloading part link {_ui}/{len(url_items)}…",
                    markup=cancel_kb(task_id), force=True,
                )
                try:
                    got_fps = net_helpers.fetch_source_to_dir(
                        _u, task_dir, chat_id, msg_id, task_id, client, password=password,
                    )
                except state.CancelledError:
                    return throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)
                except Exception as e:
                    return throttled_edit(
                        client, chat_id, msg_id,
                        f"❌ Couldn't download part link <code>{esc(_u[:80])}</code>: {esc(str(e)[:160])}",
                        force=True,
                    )
                for _fp in got_fps:
                    if os.path.exists(_fp):
                        # Flatten fetched part into task_dir root so 7z sees sibling parts together
                        base_fn = os.path.basename(_fp)
                        dst_fp = os.path.join(task_dir, base_fn)
                        if os.path.dirname(_fp) != task_dir and not os.path.exists(dst_fp):
                            shutil.move(_fp, dst_fp)
                        url_names.append(base_fn)
            if not url_names and not part_msgs:
                return throttled_edit(client, chat_id, msg_id,
                                      "❌ None of the part links downloaded.", force=True)

        msg_names = [(m.document.file_name or f"part{i:03d}") for i, m in enumerate(part_msgs, 1)]
        names = msg_names + url_names
        try:
            anchor_name, ordered = _pick_anchor(names)
        except ValueError as e:
            return throttled_edit(client, chat_id, msg_id, f"❌ {esc(str(e))}", force=True)
        if skipped:
            logger.info(f"[{task_id}] ignoring non-set file(s): {skipped}")

        _am0 = _re.match(r"^(.+)\.part(\d+)$", anchor_name, _re.I)
        if _am0 and not _am0.group(1).lower().endswith(ARCHIVE_EXTS):
            return throttled_edit(
                client, chat_id, msg_id,
                f"❌ <code>{esc(anchor_name)}</code> is a raw slice of "
                f"<code>{esc(_am0.group(1))}</code>, which is not an archive. "
                f"Mirror it instead with <code>/m</code>.",
                force=True,
            )

        cap_total = 0
        for m in part_msgs:
            cm = _re.search(r"\.part\d{3}/(\d{3})", getattr(m, "caption", "") or "")
            if cm:
                cap_total = max(cap_total, int(cm.group(1)))
        if cap_total and cap_total > len(ordered):
            am = _re.match(r"^(.+)\.part(\d+)$", anchor_name, _re.I)
            if am:
                base, pad = am.group(1), len(am.group(2))
                have = {
                    int(x.group(1))
                    for x in (_re.match(r"^(.+)\.part(\d+)$", n, _re.I) for n in names)
                    if x and x.group(1).lower() == base.lower()
                }
                missing = ", ".join(f"{base}.part{n:0{pad}d}" for n in range(1, cap_total + 1) if n not in have)
                return throttled_edit(
                    client, chat_id, msg_id,
                    f"❌ Set is incomplete: caption says {cap_total} parts "
                    f"but only {len(ordered)} are here. Missing: {missing}.",
                    force=True,
                )

        name_to_msg = {nm.lower(): m for nm, m in zip(msg_names, part_msgs)}
        total = len(ordered)
        sizes, md5s = {}, {}
        for nm, m in zip(msg_names, part_msgs):
            doc = getattr(m, "document", None)
            if doc:
                sizes[nm.lower()] = int(doc.file_size or 0)
            cm = _re.search(r"MD5 ([0-9a-f]{32})", getattr(m, "caption", "") or "")
            if cm:
                md5s[nm.lower()] = cm.group(1)
        done_bytes = 0
        plan_bytes = sum(sizes.values())
        if plan_bytes:
            _free_b = state.disk_free_mb() * 1024 * 1024
            if _free_b <= plan_bytes + config.MIN_FREE_MB * 1024 * 1024:
                return throttled_edit(
                    client, chat_id, msg_id,
                    f"❌ Not enough free disk: parts need <code>{fmtsz(plan_bytes)}</code>, "
                    f"only <code>{fmtsz(_free_b)}</code> free. Free space with /clean.",
                    force=True,
                )

        def _tg_progress(part_idx, part_nm):
            samples = []
            t0 = [time.time()]

            def cb(cur, tot):
                if state.is_cancelled(task_id):
                    raise CancelledError("cancelled by user")
                now = time.time()
                if now - t0[0] < 1.0 and cur != tot:
                    return
                t0[0] = now
                samples.append((cur, now))
                if len(samples) > 6:
                    samples.pop(0)
                agg_done = done_bytes + min(cur, tot or cur)
                text = (
                    f"⬇️ Part {part_idx}/{total}\n"
                    f"{progress_line('📥', agg_done, plan_bytes or tot)}\n"
                    f"<code>{esc(part_nm)}</code> — {fmtsz(cur)} / {fmtsz(tot)}\n"
                    f"⚡ {smooth_speed(samples)}"
                )
                throttled_edit(client, chat_id, msg_id, text, markup=cancel_kb(task_id))
            return cb

        for i, nm in enumerate(ordered, 1):
            if state.is_cancelled(task_id):
                return throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)
            m = name_to_msg.get(nm.lower())
            part_size = sizes.get(nm.lower(), 0)
            throttled_edit(
                client, chat_id, msg_id,
                f"⬇️ Part {i}/{total}\n{progress_line('📥', done_bytes, plan_bytes)}\n<code>{esc(nm)}</code>",
                markup=cancel_kb(task_id), force=True,
            )
            if m is None:
                _fp0 = os.path.join(task_dir, nm)
                if os.path.exists(_fp0):
                    done_bytes += os.path.getsize(_fp0)
                    continue
                return throttled_edit(client, chat_id, msg_id,
                                      f"❌ Part <code>{esc(nm)}</code> is missing on disk.", force=True)
            fp, got, last_err = None, 0, ""
            want_md5 = md5s.get(nm.lower())
            for attempt in (1, 2):
                try:
                    fp = client.download_media(
                        m, file_name=os.path.join(task_dir, safe_filename(nm, f"part_{i:03d}")),
                        progress=_tg_progress(i, nm),
                    )
                except CancelledError:
                    raise
                except Exception as e:
                    fp = None
                    if type(e).__name__ == "FloodWait" and getattr(e, "value", 0):
                        time.sleep(e.value + 1)
                        last_err = f"FloodWait ({e.value}s)"
                        continue
                    last_err = f"{type(e).__name__}: {e}"
                    continue
                got = os.path.getsize(fp) if fp else 0
                ok_size = fp and (not part_size or got == part_size)
                got_md5 = file_md5(fp) if (fp and want_md5) else None
                ok_md5 = (not want_md5) or got_md5 == want_md5
                if fp and ok_size and ok_md5:
                    break
                fp = None
            if not fp:
                why = (
                    "MD5 mismatch" if want_md5
                    else (last_err or f"{fmtsz(got)} of {fmtsz(part_size)}")
                )
                return throttled_edit(
                    client, chat_id, msg_id,
                    f"❌ Part <code>{esc(nm)}</code> failed ({esc(why)}).",
                    force=True,
                )
            done_bytes += got or part_size

        anchor_path = os.path.join(task_dir, safe_filename(anchor_name, anchor_name))
        if not os.path.exists(anchor_path):
            anchor_path = next(
                (os.path.join(task_dir, n) for n in os.listdir(task_dir)
                 if n.lower() == anchor_name.lower()),
                anchor_path,
            )
        is_multi = len(ordered) > 1 or bool(_volume_key(anchor_name))
        if not is_multi and not archives.is_archive_file(anchor_path):
            return throttled_edit(
                client, chat_id, msg_id,
                f"❌ <code>{esc(os.path.basename(anchor_path))}</code> isn't a supported archive.",
                force=True,
            )
        try:
            _finish_unzip(
                client, chat_id, msg_id, task_id, anchor_path, task_dir, reply_to,
                dest=dest, folder=folder, force_7z=is_multi,
                file_anchor=file_anchor, password=password, split_bytes=split_bytes,
            )
        except RuntimeError as e:
            msg = str(e)
            if "end-of-archive index" in msg and md5s and len(md5s) == len(names):
                return throttled_edit(
                    client, chat_id, msg_id,
                    "❌ All parts verified byte-exact against their split-time checksums, "
                    "but the SOURCE zip was already truncated when split.",
                    force=True,
                )
            raise
    except CancelledError:
        throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)
    except Exception as e:
        logger.exception("unzip-local job failed")
        throttled_edit(client, chat_id, msg_id, f"❌ <code>{esc(str(e)[:300])}</code>", force=True)
    finally:
        state.drop_job(task_id)
        shutil.rmtree(task_dir, ignore_errors=True)


def run_unzip_urls_job(client, chat_id, msg_id, urls, task_id, reply_to,
                       dest="telegram", folder=None, file_anchor=None,
                       password=None, split_bytes=None):
    """MULTIPART from links: fetches each part via global source fetcher, then unpacks."""
    task_dir = os.path.join(config.DOWNLOAD_DIR, task_id)
    os.makedirs(task_dir, exist_ok=True)
    try:
        segs = {u: u.split("?")[0].rsplit("/", 1)[-1] for u in urls}
        vols = {u: s for u, s in segs.items() if _volume_key(s)}
        if len(vols) < 2:
            return throttled_edit(
                client, chat_id, msg_id,
                "❌ Pass at least TWO part links (<code>.001</code>+<code>.002</code>, <code>.part1.rar</code>…).",
                force=True,
            )
        try:
            anchor_name, ordered_names = _pick_anchor(list(vols.values()))
        except ValueError as e:
            return throttled_edit(client, chat_id, msg_id, f"❌ {esc(str(e))}", force=True)
        urls_by_name = {}
        for u, s in vols.items():
            urls_by_name.setdefault(s, []).append(u)

        for i, nm in enumerate(ordered_names, 1):
            if state.is_cancelled(task_id):
                return throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)
            q = urls_by_name.get(nm) or []
            if not q:
                return throttled_edit(
                    client, chat_id, msg_id,
                    f"❌ No link left for part <code>{esc(nm)}</code>.", force=True,
                )
            u = q.pop(0)
            net_helpers.fetch_source_to_dir(
                u, task_dir, chat_id, msg_id, task_id, client,
                password=password, label=f"📦 Part {i}/{len(ordered_names)}",
            )

        anchor_path = os.path.join(task_dir, anchor_name)
        if not os.path.exists(anchor_path):
            cand = [n for n in os.listdir(task_dir) if n.lower() == anchor_name.lower()]
            if not cand:
                return throttled_edit(client, chat_id, msg_id,
                                      "❌ Anchor volume didn't download.", force=True)
            anchor_path = os.path.join(task_dir, cand[0])
        _finish_unzip(
            client, chat_id, msg_id, task_id, anchor_path, task_dir, reply_to,
            dest=dest, folder=folder, force_7z=True, file_anchor=file_anchor,
            password=password, split_bytes=split_bytes,
        )
    except CancelledError:
        throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)
    except Exception as e:
        logger.exception("unzip-urls job failed")
        throttled_edit(client, chat_id, msg_id, f"❌ <code>{esc(str(e)[:300])}</code>", force=True)
    finally:
        state.drop_job(task_id)
        shutil.rmtree(task_dir, ignore_errors=True)


def run_unzip_drive_job(client, chat_id, msg_id, drive_folder_id, task_id, reply_to,
                        dest="telegram", folder=None, file_anchor=None,
                        password=None, split_bytes=None):
    """Unpack multipart sets OR standalone archives (.rar/.zip/.7z/…) from a Drive folder."""
    task_dir = os.path.join(config.DOWNLOAD_DIR, task_id)
    dl_dir = os.path.join(task_dir, "src")
    out_dir = os.path.join(task_dir, "extracted")
    os.makedirs(dl_dir, exist_ok=True)
    try:
        acct = state.get_drive_account(chat_id)
        meta = drive.get_file_any(drive_folder_id, account=acct)
        src_acct = (meta or {}).get("_account") or acct
        files = drive.list_folder_any(drive_folder_id, account=src_acct)
        non_dirs = [f for f in files if f.get("mimeType") != FOLDER_MIME and f.get("name")]

        parts = [f for f in non_dirs if _volume_key(f["name"])]
        plain_archives = [f for f in non_dirs if not _volume_key(f["name"]) and archives.is_archive_name(f["name"])]
        targets = parts if parts else plain_archives
        if not targets:
            return throttled_edit(
                client, chat_id, msg_id,
                "❌ No archive or multi-volume parts found in that Drive folder "
                "(<code>.rar .zip .7z .tar.* .001 .partN.rar .z01…</code>).",
                force=True,
            )

        # Include matching .zip/.rar anchor if .zNN/.rNN parts exist
        if parts:
            for pa in plain_archives:
                if pa["name"].lower().endswith((".zip", ".rar")) and pa not in targets:
                    targets.append(pa)

        for i, f in enumerate(targets, 1):
            if state.is_cancelled(task_id):
                return throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)
            nm = f["name"]
            want_hint = int(f.get("size") or 0)
            _dcb = ui.make_progress_cb(
                client, chat_id, msg_id, task_id,
                "⬇️", f"Downloading from Drive ({i}/{len(targets)})",
                filename=nm, total_hint=want_hint,
            )
            _dcb(0, want_hint)
            local = os.path.join(dl_dir, safe_filename(nm, f"part_{i:03d}"))
            drive.download_file_content(
                f["id"], local, task_id=task_id,
                mime_type=f.get("mimeType"), progress_cb=_dcb, account=src_acct,
            )
            want = int(f.get("size") or 0)
            got = os.path.getsize(local)
            if want and got != want:
                return throttled_edit(
                    client, chat_id, msg_id,
                    f"❌ <code>{esc(nm)}</code> downloaded broken: {fmtsz(got)} of {fmtsz(want)}.",
                    force=True,
                )

        root_lbl = safe_filename((meta or {}).get("name"), "extracted")
        target_folder = (
            f"{folder.strip('/')}/{root_lbl}" if (dest == "drive" and folder and root_lbl)
            else (root_lbl if (dest == "drive" and root_lbl) else folder)
        )
        disp = LiveDispatcher(
            client, chat_id, msg_id, out_dir, dest,
            reply_to=file_anchor, task_id=task_id,
            folder=target_folder, watch=False,
            preserve_tree=True, split_bytes=split_bytes,
            title=root_lbl,
        )
        try:
            def _urep(txt, force=False):
                try:
                    disp.set_stage_line(txt, force=force)
                except Exception:
                    pass

            n_arch, arch_errs = archives.unpack_dir_archives(
                dl_dir, out_dir, password=password,
                report=_urep, cancelled=lambda: state.is_cancelled(task_id),
                on_file_ready=disp.submit,
                has_inflight_fn=lambda: disp.pending_count() > 0,
            )
            if state.is_cancelled(task_id):
                disp.stop()
                return throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)
            disp.set_stage_line(None)
            sent, failed = disp.finalize(timeout=3600)
            if state.is_cancelled(task_id):
                return throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)
            _render_unzip_summary(
                client, chat_id, msg_id, reply_to, dest, target_folder,
                disp, sent, failed, extract_errs=arch_errs,
            )
        except BaseException:
            disp.stop()
            raise
    except CancelledError:
        throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)
    except Exception as e:
        logger.exception("unzip-drive job failed")
        throttled_edit(client, chat_id, msg_id, f"❌ <code>{esc(str(e)[:300])}</code>", force=True)
    finally:
        state.drop_job(task_id)
        shutil.rmtree(task_dir, ignore_errors=True)


def run_unzip_url_job(client, chat_id, msg_id, url, task_id, reply_to,
                      dest="telegram", folder=None, file_anchor=None,
                      password=None, split_bytes=None):
    """Fetch ANY archive link (Drive .rar/.zip/.7z, Gofile, Bunkr, gallery-dl,
    or direct HTTP), unpack all archives inside, and deliver."""
    task_dir = os.path.join(config.DOWNLOAD_DIR, task_id)
    dl_dir = os.path.join(task_dir, "src")
    out_dir = os.path.join(task_dir, "extracted")
    os.makedirs(dl_dir, exist_ok=True)
    try:
        throttled_edit(client, chat_id, msg_id, "⬇️ Fetching source…", markup=cancel_kb(task_id), force=True)
        got_files = net_helpers.fetch_source_to_dir(
            url, dl_dir, chat_id, msg_id, task_id, client, password=password,
        )
        if state.is_cancelled(task_id):
            return throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)
        if not got_files:
            return throttled_edit(
                client, chat_id, msg_id,
                "❌ Couldn't download anything from that link.", force=True,
            )

        # Check whether at least one downloaded file is an archive or multipart volume
        has_any_archive = any(
            archives.is_archive_file(fp) or archives.volume_key(fp)
            for fp in got_files
        )
        if not has_any_archive:
            sample = ", ".join(os.path.basename(p) for p in got_files[:3])
            return throttled_edit(
                client, chat_id, msg_id,
                f"❌ That link didn't contain a supported archive (got: <code>{esc(sample[:120])}</code>).",
                force=True,
            )

        root_lbl = None
        if len(got_files) == 1:
            st = os.path.splitext(os.path.basename(got_files[0]))[0]
            if st.lower().endswith(".tar"):
                st = os.path.splitext(st)[0]
            root_lbl = safe_filename(st, "extracted")

        disp = LiveDispatcher(
            client, chat_id, msg_id, out_dir, dest,
            reply_to=file_anchor, task_id=task_id,
            folder=folder, watch=False,
            preserve_tree=True, split_bytes=split_bytes,
            title=root_lbl or "Unpacked",
        )
        try:
            def _urep(txt, force=False):
                try:
                    disp.set_stage_line(txt, force=force)
                except Exception:
                    pass

            n_arch, arch_errs = archives.unpack_dir_archives(
                dl_dir, out_dir, password=password,
                report=_urep, cancelled=lambda: state.is_cancelled(task_id),
                on_file_ready=disp.submit,
                has_inflight_fn=lambda: disp.pending_count() > 0,
            )
            if state.is_cancelled(task_id):
                disp.stop()
                return throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)
            disp.set_stage_line(None)
            sent, failed = disp.finalize(timeout=3600)
            if state.is_cancelled(task_id):
                return throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)
            _render_unzip_summary(
                client, chat_id, msg_id, reply_to, dest, folder,
                disp, sent, failed, extract_errs=arch_errs,
            )
        except BaseException:
            disp.stop()
            raise
    except CancelledError:
        throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)
    except Exception as e:
        logger.exception("unzip-url job failed")
        throttled_edit(client, chat_id, msg_id, f"❌ <code>{esc(str(e)[:300])}</code>", force=True)
    finally:
        state.drop_job(task_id)
        shutil.rmtree(task_dir, ignore_errors=True)


@app.on_message(filters.command(["zipmulti", "zipmultim"]) & Authorized)
@guarded
def cmd_zipmulti(client, message):
    """/zipmulti (→Telegram) / /zipmultim (→Drive): interactive collector."""
    dest = "drive" if message.command[0] == "zipmultim" else "telegram"
    if dest == "drive" and not drive.enabled():
        return message.reply_text("☁️ Drive isn't configured — use <code>/zipmulti</code> instead.")
    _parts = (message.text or message.caption or "").split(maxsplit=1)
    raw = _parts[1] if len(_parts) > 1 else ""
    raw, flags = extract_global_flags(raw)
    _sb = flags["split_bytes"]
    links, rename, folder = parse_payload(raw)
    status = message.reply_text(
        "🗜 <b>Zip-multi session started</b>\n\n"
        "Send or forward files, photos, videos, or links one by one. "
        "When everything is in, tap a destination button below to zip & upload.",
        reply_markup=_zm_kb(_sb),
    )
    set_zip_multi(message.chat.id, dest, rename, folder, status.id)
    if _sb:
        _s = get_zip_multi(message.chat.id)
        if _s:
            _s["split_bytes"] = _sb
    for u in links:
        add_zip_multi_item(message.chat.id, "url", u, 0)


@app.on_message(filters.command(["zip", "zipl", "zipm"]) & Authorized)
@guarded
def cmd_zip(client, message):
    """Zip-leech (/zip /zipl → Telegram) / zip-mirror (/zipm → Drive)."""
    dest = "drive" if message.command[0] == "zipm" else "telegram"
    if dest == "drive" and not drive.enabled():
        return message.reply_text("☁️ Drive isn't configured — use <code>/zipl</code> to get the archive here.")

    _parts = (message.text or message.caption or "").split(maxsplit=1)
    raw = _parts[1] if len(_parts) > 1 else ""
    raw, flags = extract_global_flags(raw)
    _sb = flags["split_bytes"]
    links, rename, folder = parse_payload(raw)

    sources = []
    reply = message.reply_to_message
    if reply and reply.media:
        if getattr(reply, "media_group_id", None):
            try:
                for gm in client.get_media_group(message.chat.id, reply.id):
                    if gm.media:
                        sources.append(("msg", gm))
            except Exception:
                sources.append(("msg", reply))
        else:
            sources.append(("msg", reply))
    elif reply:
        for u in config.URL_RE.findall(reply.text or reply.caption or ""):
            links.append(trim_url_tail(u))
    for u in links:
        sources.append(("url", u))

    if not sources:
        return message.reply_text(
            "⚠️ Reply to one or more files with <code>/zipl</code> (or <code>/zipm</code>), or pass link(s):\n"
            "<code>/zipl &lt;link1&gt; &lt;link2&gt; | name.zip [-s 500m] [#folder]</code>"
        )

    task_id = new_task_id()
    tag = "→☁️ Drive" if dest == "drive" else "→📱 Telegram"
    label = f"<code>{esc(rename)}</code>" if rename else f"— <code>{esc(task_id)}</code>"
    status = message.reply_text(
        f"📦 Queued <code>/{esc(message.command[0])}</code> {tag} {label}",
        reply_markup=cancel_kb(task_id),
    )
    task_dir = os.path.join(config.DOWNLOAD_DIR, task_id)
    state.register_job(task_id, message.chat.id, status.id, "zip", task_dir)
    state.task_queue.put((
        run_zip_job,
        (client, message.chat.id, status.id, sources, task_id, message.id,
         dest, rename, folder, file_anchor(message), _sb, flags["password"]),
    ))


def run_zip_job(client, chat_id, msg_id, sources, task_id, reply_to, dest, rename, folder,
                file_anchor=None, split_bytes=None, password=None):
    task_dir = os.path.join(config.DOWNLOAD_DIR, task_id)
    work = os.path.join(task_dir, "files")
    os.makedirs(work, exist_ok=True)
    try:
        got, failed = [], []
        total_src = len(sources)
        for i, (kind, obj) in enumerate(sources, 1):
            if state.is_cancelled(task_id):
                break
            throttled_edit(
                client, chat_id, msg_id,
                f"⬇️ Gathering source {i}/{total_src}…", markup=cancel_kb(task_id),
            )
            try:
                if kind == "msg":
                    sub = os.path.join(work, f"m{i:03d}")
                    os.makedirs(sub, exist_ok=True)
                    _mobj = obj.document or obj.video or obj.audio
                    _mname = getattr(_mobj, "file_name", None) or f"media_{i}"
                    _msize = int(getattr(_mobj, "file_size", 0) or 0)
                    _tgcb = ui.make_progress_cb(
                        client, chat_id, msg_id, task_id,
                        "⬇️", f"Fetching Telegram Source ({i}/{total_src})",
                        filename=_mname, total_hint=_msize,
                    )
                    fp = client.download_media(obj, file_name=os.path.join(sub, ""), progress=_tgcb)
                    if fp:
                        _base = os.path.basename(fp)
                        _dst = os.path.join(work, _base)
                        if os.path.exists(_dst):
                            _stem, _ext = os.path.splitext(_base)
                            _n = 2
                            while os.path.exists(_dst):
                                _dst = os.path.join(work, f"{_stem} ({_n}){_ext}")
                                _n += 1
                        try:
                            os.replace(fp, _dst)
                            fp = _dst
                        except OSError:
                            pass
                        got.append(fp)
                else:
                    sub = os.path.join(work, f"src{i:02d}") if total_src > 1 else work
                    os.makedirs(sub, exist_ok=True)
                    fps = net_helpers.fetch_source_to_dir(
                        obj, sub, chat_id, msg_id, task_id, client, password=password,
                    )
                    if fps:
                        got.extend(fps)
                    else:
                        failed.append(f"{str(obj)[:60]}: empty download")
            except CancelledError:
                raise
            except Exception as e:
                logger.warning(f"[{task_id}] zip source failed ({kind}): {e}")
                failed.append(str(obj)[:60])

        if state.is_cancelled(task_id):
            return throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)
        if not got:
            return throttled_edit(client, chat_id, msg_id,
                                   "❌ Nothing could be gathered for zipping.", force=True)

        if rename:
            zip_name = rename if rename.lower().endswith(".zip") else rename + ".zip"
            zip_name = safe_filename(zip_name, f"{task_id}.zip")
        else:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            base = safe_filename(folder, "bundle") if folder else "bundle"
            zip_name = f"{base}-{stamp}.zip"
        zpath = os.path.join(task_dir, zip_name)
        _zcb = ui.make_progress_cb(
            client, chat_id, msg_id, task_id,
            "📦", "Zipping Archive", filename=zip_name,
        )
        zip_dir(work, zpath, progress_cb=_zcb,
                cancelled=lambda: state.is_cancelled(task_id))

        size = os.path.getsize(zpath)
        if dest == "drive":
            _ucb = ui.make_progress_cb(
                client, chat_id, msg_id, task_id,
                "☁️", "Uploading to Drive", filename=zip_name, total_hint=size,
            )
            _ucb(0, size)
            info = drive.upload_file_full(
                zpath, progress_cb=_ucb, task_id=task_id, rename=zip_name,
                folder=folder, chat_id=chat_id,
            )
            summary = f"✅ Zipped <code>{len(got)}</code> file(s) → ☁️ Drive"
            kb = None
            if info:
                summary += f"\n{info['link']}"
                kb = mk_kb(info, [[
                    InlineKeyboardButton("🔗 Get link", callback_data=f"qlink:{info['id']}"),
                    InlineKeyboardButton("🗑 Delete", callback_data=f"qdel:{info['id']}"),
                ]])
            throttled_edit(client, chat_id, msg_id, summary, markup=kb, force=True)
        else:
            uploader.upload_to_telegram(
                client, chat_id, zpath, msg_id,
                reply_to=file_anchor, task_id=task_id, split_bytes=split_bytes,
            )
            summary = f"✅ Zipped <code>{len(got)}</code> file(s) — <code>{fmtsz(size)}</code>"
            if failed:
                summary += (
                    f"\n⚠️ {len(failed)} source(s) failed:"
                    f"\n<code>{esc(chr(10).join(failed[:5]))}</code>"
                )
            throttled_edit(client, chat_id, msg_id, summary, force=True)
        autoclean_if_enabled(client, chat_id, msg_id, reply_to, dest)
    except CancelledError:
        throttled_edit(client, chat_id, msg_id, "🛑 Cancelled.", force=True)
    except Exception as e:
        logger.exception("zip job failed")
        throttled_edit(client, chat_id, msg_id, f"❌ <code>{esc(str(e)[:300])}</code>", force=True)
    finally:
        state.drop_job(task_id)
        shutil.rmtree(task_dir, ignore_errors=True)
