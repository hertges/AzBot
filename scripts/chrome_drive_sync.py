#!/usr/bin/env python3
"""Pull/push /config/.config/chromium as AzBotData/chromium_profile.tar.gz."""
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time

sys.path.insert(0, "/app")

PROFILE_DIR = os.environ.get("CHROME_PROFILE_DIR", "/config/.config/chromium")
ARCHIVE_NAME = os.environ.get("CHROME_ARCHIVE_NAME", "chromium_profile.tar.gz")
SYNC_INTERVAL = int(os.environ.get("CHROME_SYNC_INTERVAL_S", "300") or 300)

EXCLUDES = [
    "--exclude=*/Cache/*",
    "--exclude=*/Code Cache/*",
    "--exclude=*/GPUCache/*",
    "--exclude=*/Dawn*Cache/*",
    "--exclude=*/GrShaderCache/*",
    "--exclude=*/ShaderCache/*",
    "--exclude=*/Service Worker/CacheStorage/*",
    "--exclude=*/Service Worker/ScriptCache/*",
    "--exclude=*/Crash Reports/*",
    "--exclude=Singleton*",
    "--exclude=Lockfile",
    "--exclude=*.lock",
]


def _drive_ctx():
    from bot_pkg import datastore, drive
    srv = drive.get_service(datastore._account())
    folder_id = datastore._ensure_path("")
    return srv, folder_id, drive


def pull():
    srv, folder_id, drive = _drive_ctx()
    if not srv or not folder_id:
        print("[chrome-sync] Drive not configured — skipping restore")
        return False

    from googleapiclient.http import MediaIoBaseDownload
    safe = drive.escape_q(ARCHIVE_NAME)
    q = f"name = '{safe}' and '{folder_id}' in parents and trashed = false"
    res = srv.files().list(q=q, fields="files(id, size)", pageSize=1).execute()
    files = res.get("files", [])
    if not files:
        print(f"[chrome-sync] No {ARCHIVE_NAME} in Drive yet (fresh profile)")
        return False

    tmp_arc = os.path.join(tempfile.gettempdir(), ARCHIVE_NAME + ".dl")
    try:
        req = srv.files().get_media(fileId=files[0]["id"])
        with open(tmp_arc, "wb") as fh:
            dl = MediaIoBaseDownload(fh, req, chunksize=8 * 1024 * 1024)
            done = False
            while not done:
                _, done = dl.next_chunk(num_retries=3)

        os.makedirs(PROFILE_DIR, exist_ok=True)
        with tarfile.open(tmp_arc, "r:gz") as tf:
            try:
                tf.extractall(PROFILE_DIR, filter="data")
            except TypeError:
                tf.extractall(PROFILE_DIR)

        # Clean stale lock files and ensure linuxserver's abc user owns /config
        for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            p = os.path.join(PROFILE_DIR, name)
            if os.path.lexists(p):
                os.unlink(p)
        subprocess.run(["chown", "-R", "abc:abc", "/config/.config"], check=False)
        print(f"[chrome-sync] Restored Chromium profile from Drive ({os.path.getsize(tmp_arc) // 1024} KB)")
        return True
    finally:
        if os.path.exists(tmp_arc):
            os.remove(tmp_arc)


def push():
    if not os.path.isdir(PROFILE_DIR) or not os.listdir(PROFILE_DIR):
        print("[chrome-sync] Profile dir empty — nothing to back up")
        return False

    srv, folder_id, drive = _drive_ctx()
    if not srv or not folder_id:
        print("[chrome-sync] Drive not configured — skipping backup")
        return False

    tmp_arc = os.path.join(tempfile.gettempdir(), ARCHIVE_NAME + ".ul")
    try:
        # --ignore-failed-read & --warning=no-file-changed prevent tar from
        # failing if Chromium modifies a SQLite WAL file mid-snapshot.
        cmd = [
            "tar", "-czf", tmp_arc,
            "--ignore-failed-read", "--warning=no-file-changed",
            *EXCLUDES,
            "-C", PROFILE_DIR, ".",
        ]
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if r.returncode not in (0, 1) or not os.path.exists(tmp_arc):
            print(f"[chrome-sync] tar failed (rc={r.returncode}): {r.stderr[:200]}")
            return False

        from googleapiclient.http import MediaFileUpload
        safe = drive.escape_q(ARCHIVE_NAME)
        q = f"name = '{safe}' and '{folder_id}' in parents and trashed = false"
        existing = srv.files().list(q=q, fields="files(id)", pageSize=1).execute().get("files", [])
        media = MediaFileUpload(tmp_arc, mimetype="application/gzip",
                                chunksize=8 * 1024 * 1024, resumable=True)
        if existing:
            req = srv.files().update(fileId=existing[0]["id"], media_body=media, fields="id")
        else:
            req = srv.files().create(
                body={"name": ARCHIVE_NAME, "parents": [folder_id]},
                media_body=media, fields="id",
            )
        resp = None
        while resp is None:
            _, resp = req.next_chunk(num_retries=3)

        print(f"[chrome-sync] Backed up Chromium profile to Drive ({os.path.getsize(tmp_arc) // 1024} KB)")
        return True
    finally:
        if os.path.exists(tmp_arc):
            os.remove(tmp_arc)


def loop():
    stop = {"flag": False}

    def _on_term(_sig, _frame):
        stop["flag"] = True

    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)

    while not stop["flag"]:
        for _ in range(SYNC_INTERVAL):
            if stop["flag"]:
                break
            time.sleep(1)
        try:
            push()
        except Exception as e:
            print(f"[chrome-sync] backup error: {e}")


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "push"
    if mode == "pull":
        pull()
    elif mode == "push":
        push()
    elif mode == "loop":
        loop()
