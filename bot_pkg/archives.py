"""Unified archive detection, multi-volume handling, and extraction toolkit.

Supports:
  • All common archive formats: zip, rar (RAR4/RAR5), 7z, tar, tar.gz/tgz,
    tar.bz2/tbz2, tar.xz/txz, tar.zst/tzst, gz, bz2, xz, zst, lz, lzma, lz4,
    cab, iso, wim, arj, lzh, cpio, rpm, deb, xar, dmg, cbz, cbr, cb7, apk, etc.
  • Magic-byte + 7z header probing so extensionless or weirdly named files
    (e.g. Drive / Gofile / Bunkr / CDN downloads) are still recognized as archives.
  • Multi-volume sets (.part1.rar, .7z.001, .zip.001, .001, .z01+.zip, .r00+.rar,
    and AzBot's own .part001 byte-split sets with EOCD validation & zip -FF repair).
  • Password-protected archives (-p <password>) with non-blocking stdin=DEVNULL
    so 7z never hangs waiting for interactive terminal input.
  • ZipSlip & zip-bomb guards on Python zipfile extraction.
"""
import os
import re
import shutil
import subprocess
import tarfile
import time
import zipfile

from . import config, state, log, ui
from .utils import fmtsz, fmt_time, smooth_speed, zip_tail_ok

logger = log.get(__name__)

ARCHIVE_EXTS = (
    ".zip", ".rar", ".7z",
    ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tbz",
    ".tar.xz", ".txz", ".tar.zst", ".tzst", ".tar.lz", ".tar.lzma", ".tlz",
    ".gz", ".bz2", ".xz", ".zst", ".lz", ".lzma", ".lz4",
    ".cab", ".iso", ".wim", ".swm", ".esd", ".arj", ".lzh", ".lha",
    ".cpio", ".rpm", ".deb", ".xar", ".dmg",
    ".cbz", ".cbr", ".cb7", ".cbt",
    ".apk", ".jar", ".war", ".ear", ".xpi", ".crx",
)

# Extensions that wrap a single compressed stream (often containing a .tar)
_SINGLE_STREAM_EXTS = (".gz", ".bz2", ".xz", ".zst", ".lz", ".lzma", ".lz4")

_VOL_PATTERNS = (
    (re.compile(r"\.part(\d+)\.rar$", re.I), "part"),
    (re.compile(r"\.part(\d{3})$", re.I), "part"),
    (re.compile(r"\.(\d{3})$", re.I), "num"),
    (re.compile(r"\.(z\d{2})$", re.I), "z"),
    (re.compile(r"\.(r\d{2})$", re.I), "r"),
)

# Magic-byte signatures for archive formats (extension-independent detection)
_ARCHIVE_MAGIC = (
    (0, b"Rar!\x1a\x07\x01\x00", "rar5"),
    (0, b"Rar!\x1a\x07\x00", "rar"),
    (0, b"7z\xbc\xaf\x27\x1c", "7z"),
    (0, b"PK\x03\x04", "zip"),
    (0, b"PK\x05\x06", "zip"),
    (0, b"PK\x07\x08", "zip"),
    (0, b"\x1f\x8b", "gz"),
    (0, b"BZh", "bz2"),
    (0, b"\xfd7zXZ\x00", "xz"),
    (0, b"\x28\xb5\x2f\xfd", "zst"),
    (0, b"MSCF", "cab"),
    (0, b"!<arch>\n", "ar"),
    (0, b"\xed\xab\xee\xdb", "rpm"),
    (0, b"xar!", "xar"),
    (0, b"MSWIM\x00\x00\x00", "wim"),
    (0, b"\x04\x22\x4d\x18", "lz4"),
    (257, b"ustar", "tar"),
    (32769, b"CD001", "iso"),
)

# Extensions that are technically ZIP containers (e.g. docx/xlsx/pptx/odt/epub)
# which users normally want as documents unless explicitly targeted by /unzip.
_OFFICE_ZIP_EXTS = (".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".epub")


def volume_key(fname):
    """(base, kind, numstr) when fname is a multi-volume PART, else None."""
    base_name = os.path.basename(fname)
    low = base_name.lower()
    for pat, kind in _VOL_PATTERNS:
        m = pat.search(low)
        if m:
            return (base_name[:m.start()], kind, m.group(1))
    return None


def vol_sort_key(name):
    """Download/display order: the anchor volume (.001 / part1 / .zip / .rar)
    sorts first, then its numbered siblings."""
    low = os.path.basename(name).lower()
    v = volume_key(name)
    if not v:
        return (0, 0, low)
    _base, kind, num = v
    if kind in ("part", "num"):
        return (1, int(num), low)
    if kind == "z":
        return (0, 0 if low.endswith(".zip") else int(num[1:]), low)
    return (0, 0 if low.endswith(".rar") else int(num[1:]), low)


def pick_anchor(names):
    """Returns (anchor_volume, ordered_part_names) for a set of sibling
    volume names. Raises ValueError when the first volume is missing."""
    names = sorted(set(names), key=vol_sort_key)
    first = names[0]
    v = volume_key(first)
    if not v:
        return first, names
    base, kind, num = v
    if kind == "num" and num != "001":
        first = next((n for n in names if n.lower().endswith(".001")), None)
    elif kind == "part":
        cands = [
            (int(volume_key(n)[2]), n)
            for n in names
            if (volume_key(n) or ("", None, ""))[0].lower() == base.lower()
            and (volume_key(n) or ("", None, ""))[1] == "part"
        ]
        first = min(cands)[1] if cands else None
    elif kind == "z":
        first = next((n for n in names if n.lower().endswith(".zip")), None)
    elif kind == "r":
        first = next((n for n in names if n.lower().endswith(".rar")), None)
    if not first:
        if kind == "part":
            missing = f"{base}.part1(.rar)"
        else:
            missing = {"num": base + ".001", "z": base + ".zip", "r": base + ".rar"}[kind]
        raise ValueError(f"First volume is missing: {missing}")
    return first, names


def is_archive_name(name):
    """Fast filename-based archive check (includes multipart extensions)."""
    if not name:
        return False
    low = os.path.basename(str(name)).lower()
    if any(low.endswith(e) for e in ARCHIVE_EXTS):
        return True
    return volume_key(low) is not None


def detect_archive_magic(fpath):
    """Inspect magic bytes at known offsets. Returns format string or None."""
    try:
        with open(fpath, "rb") as fh:
            head = fh.read(512)
            for off, sig, fmt in _ARCHIVE_MAGIC:
                if off + len(sig) <= len(head):
                    if head[off:off + len(sig)] == sig:
                        return fmt
            # ISO9660 primary volume descriptor at 32769
            try:
                if os.path.getsize(fpath) > 32775:
                    fh.seek(32769)
                    if fh.read(5) == b"CD001":
                        return "iso"
            except OSError:
                pass
    except OSError:
        return None
    return None


def _probe_7z(fpath):
    """Ask 7z whether `fpath` is a recognized archive (fast header-only list)."""
    if not shutil.which("7z"):
        return False
    try:
        r = subprocess.run(
            ["7z", "l", "-slt", "-p", fpath],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=20,
        )
        out = (r.stdout or b"").decode("utf-8", "ignore") + "\n" + (r.stderr or b"").decode("utf-8", "ignore")
        low = out.lower()
        if "cannot open the file as archive" in low or "is not archive" in low:
            return False
        if "wrong password" in low or "encrypted" in low:
            return True  # It IS an archive, just password-protected!
        if r.returncode == 0 and "type =" in low:
            # Reject false positives where 7z treats raw PE/ELF/HTML as a container
            m = re.search(r"type\s*=\s*([^\r\n]+)", out, re.I)
            if m:
                t = m.group(1).strip().lower()
                if t in ("pe", "elf", "macho", "pdf", "swf", "flv", "mbr", "gpt", "uefi"):
                    return False
            return True
    except Exception:
        pass
    return False


def is_archive_file(fpath, strict_office=False):
    """True if `fpath` on disk is an archive we can unpack (by extension,
    magic bytes, zipfile/tarfile check, or 7z header probe).

    strict_office=True skips Office/EPUB documents (used by auto-extract on
    mixed folders so .docx/.epub files aren't exploded into XML parts)."""
    if not fpath or not os.path.isfile(fpath):
        return False
    try:
        if os.path.getsize(fpath) < 4:
            return False
    except OSError:
        return False
    low = os.path.basename(fpath).lower()
    if strict_office and low.endswith(_OFFICE_ZIP_EXTS):
        return False
    # Never treat common media/web/text files as archives even if 7z could inspect them
    if low.endswith((
        ".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".ts", ".flv",
        ".mp3", ".flac", ".m4a", ".wav", ".ogg", ".opus",
        ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg",
        ".html", ".htm", ".txt", ".json", ".xml", ".css", ".js", ".pdf",
    )):
        return False
    if is_archive_name(fpath):
        # Verify it's not actually an HTML error page saved with a .rar/.zip name
        try:
            with open(fpath, "rb") as fh:
                head = fh.read(256).lstrip().lower()
            if head.startswith((b"<!doctype html", b"<html", b"<head", b"<?xml")):
                return False
        except OSError:
            pass
        return True
    if detect_archive_magic(fpath):
        return True
    if zipfile.is_zipfile(fpath):
        return True
    try:
        if tarfile.is_tarfile(fpath):
            return True
    except Exception:
        pass
    return _probe_7z(fpath)


def _safe_extract_zip(src, dest_dir, password=None, max_entries=100000,
                      report=None, cancelled=None):
    """ZipSlip-proof extraction using Python's zipfile with live chunked progress.
    Falls back to 7z automatically if the archive uses AES encryption."""
    base = os.path.realpath(dest_dir)
    pwd_bytes = password.encode("utf-8") if password else None
    try:
        with zipfile.ZipFile(src) as zf:
            infos = zf.infolist()
            if len(infos) > max_entries:
                raise RuntimeError(f"archive blocked: {len(infos)} entries (>{max_entries})")
            total = sum(i.file_size for i in infos)
            free_b = state.disk_free_mb() * 1024 * 1024
            if total + config.MIN_FREE_MB * 1024 * 1024 > free_b:
                raise RuntimeError(f"archive blocked: unpacks to {fmtsz(total)} with {fmtsz(free_b)} free")
            for info in infos:
                if info.create_system == 3 and ((info.external_attr >> 16) & 0o170000) == 0o120000:
                    raise RuntimeError(f"archive blocked: symlink entry {info.filename[:80]}")
                target = os.path.realpath(os.path.join(base, info.filename.replace("\\", "/").lstrip("/")))
                if target != base and not target.startswith(base + os.sep):
                    raise RuntimeError(f"archive blocked: unsafe entry {info.filename[:80]}")

            done_b = 0
            samples = []
            last_edit = 0.0
            n_items = len(infos)
            for idx, info in enumerate(infos, 1):
                if cancelled and cancelled():
                    raise state.CancelledError("cancelled by user")
                rel = info.filename.replace("\\", "/").lstrip("/")
                if not rel:
                    continue
                target = os.path.join(base, rel)
                if info.is_dir():
                    os.makedirs(target, exist_ok=True)
                    continue
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with zf.open(info, "r", pwd=pwd_bytes) as src_fh, open(target, "wb") as dst_fh:
                    while True:
                        if cancelled and cancelled():
                            raise state.CancelledError("cancelled by user")
                        chunk = src_fh.read(4 * 1024 * 1024)
                        if not chunk:
                            break
                        dst_fh.write(chunk)
                        done_b += len(chunk)
                        now = time.time()
                        if report and (now - last_edit >= 2.0 or done_b == total):
                            last_edit = now
                            samples.append((done_b, now))
                            if len(samples) > 6:
                                samples.pop(0)
                            spd = smooth_speed(samples)
                            eta = None
                            if total > done_b > 0 and len(samples) >= 2:
                                dt = samples[-1][1] - samples[0][1]
                                db = samples[-1][0] - samples[0][0]
                                if dt > 0 and db > 0:
                                    eta = fmt_time(int((total - done_b) / (db / dt)))
                            report(ui.transfer_card(
                                "📦", "Extracting ZIP", os.path.basename(rel),
                                done_b, total,
                                speed=spd if spd != "…" else None,
                                eta=eta,
                                extra_line=f"File <code>{idx}/{n_items}</code>",
                            ), force=(done_b == total))
            return zf.namelist()
    except (NotImplementedError, RuntimeError) as e:
        low = str(e).lower()
        if "compression method is not supported" in low or "password required" in low or "bad password" in low:
            if shutil.which("7z"):
                return _extract_with_7z(src, dest_dir, password=password, report=report, cancelled=cancelled)
        if "password" in low:
            raise RuntimeError(
                "Archive is password-protected (or wrong password). Pass <code>-p yourpassword</code>."
            )
        raise


def _safe_extract_tar(src, dest_dir, max_entries=100000, report=None, cancelled=None):
    """ZipSlip-proof tar / tar.gz / tar.bz2 / tar.xz extraction with live progress."""
    base = os.path.realpath(dest_dir)
    with tarfile.open(src, "r:*") as tf:
        members = tf.getmembers()
        if len(members) > max_entries:
            raise RuntimeError(f"archive blocked: {len(members)} entries (>{max_entries})")
        total = sum(m.size for m in members if m.isfile())
        free_b = state.disk_free_mb() * 1024 * 1024
        if total + config.MIN_FREE_MB * 1024 * 1024 > free_b:
            raise RuntimeError(f"archive blocked: unpacks to {fmtsz(total)} with {fmtsz(free_b)} free")
        safe_members = []
        for m in members:
            if m.issym() or m.islnk():
                continue
            target = os.path.realpath(os.path.join(base, m.name.replace("\\", "/").lstrip("/")))
            if target != base and not target.startswith(base + os.sep):
                raise RuntimeError(f"archive blocked: unsafe entry {m.name[:80]}")
            safe_members.append(m)

        done_b = 0
        samples = []
        last_edit = 0.0
        n_items = len(safe_members)
        for idx, m in enumerate(safe_members, 1):
            if cancelled and cancelled():
                raise state.CancelledError("cancelled by user")
            rel = m.name.replace("\\", "/").lstrip("/")
            if not rel:
                continue
            target = os.path.join(base, rel)
            if m.isdir():
                os.makedirs(target, exist_ok=True)
                continue
            if not m.isfile():
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            src_fh = tf.extractfile(m)
            if src_fh is None:
                continue
            with src_fh, open(target, "wb") as dst_fh:
                while True:
                    if cancelled and cancelled():
                        raise state.CancelledError("cancelled by user")
                    chunk = src_fh.read(4 * 1024 * 1024)
                    if not chunk:
                        break
                    dst_fh.write(chunk)
                    done_b += len(chunk)
                    now = time.time()
                    if report and (now - last_edit >= 2.0 or done_b == total):
                        last_edit = now
                        samples.append((done_b, now))
                        if len(samples) > 6:
                            samples.pop(0)
                        spd = smooth_speed(samples)
                        report(ui.transfer_card(
                            "📦", "Extracting TAR", os.path.basename(rel),
                            done_b, total,
                            speed=spd if spd != "…" else None,
                            extra_line=f"File <code>{idx}/{n_items}</code>",
                        ), force=(done_b == total))
        return [m.name for m in safe_members]


def _extract_with_7z(src, dest_dir, password=None, report=None, cancelled=None):
    """Run 7z extraction with streamed progress, non-blocking DEVNULL stdin,
    and password handling."""
    if not shutil.which("7z"):
        raise RuntimeError("No extractor available (install p7zip-full / 7z).")
    os.makedirs(dest_dir, exist_ok=True)
    run_dir = os.path.dirname(src) or dest_dir
    logp = os.path.join(run_dir, f"__7z_{int(time.time() * 1000) % 100000}.log")

    args = ["7z", "x", "-y", f"-o{dest_dir}", "-bsp1", "-bso0"]
    if password is not None:
        args.append(f"-p{password}")
    else:
        args.append("-p")  # empty password -> fail fast instead of hanging on prompt
    args.append(src)

    proc = subprocess.Popen(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    last_edit = 0.0
    t0 = time.time()
    try:
        with open(logp, "wb") as lf:
            while True:
                if cancelled and cancelled():
                    try:
                        proc.terminate()
                        proc.wait(timeout=4)
                    except Exception:
                        proc.kill()
                    raise state.CancelledError("cancelled by user")
                chunk = proc.stdout.read(1024)
                if not chunk:
                    break
                lf.write(chunk)
                now = time.time()
                if report and now - last_edit >= 2.0:
                    pct = re.findall(rb"(\d{1,3})%", chunk)
                    if pct:
                        last_edit = now
                        pct_val = min(100, int(pct[-1].decode()))
                        try:
                            src_sz = os.path.getsize(src)
                        except OSError:
                            src_sz = 0
                        report(ui.transfer_card(
                            "📦", "Extracting Archive", os.path.basename(src),
                            pct_val, 100,
                            pct_override=pct_val,
                            eta=f"elapsed {fmt_time(int(now - t0))}",
                            size_text=f"<code>{fmtsz(src_sz)}</code> archive" if src_sz else None,
                        ))
                if time.time() - t0 > 14400:
                    proc.terminate()
                    raise RuntimeError("7z extraction timed out")
            proc.wait()
        if proc.returncode != 0:
            tail = ""
            try:
                with open(logp, "rb") as fh:
                    fh.seek(max(0, os.path.getsize(logp) - 2048))
                    tail = fh.read().decode("utf-8", "ignore").strip()
            except OSError:
                pass
            low = tail.lower()
            if "wrong password" in low or "can not open encrypted" in low or "enter password" in low:
                raise RuntimeError(
                    "Archive is password-protected (or wrong password). Pass <code>-p yourpassword</code>."
                )
            raise RuntimeError(f"7z failed: {tail[:300]}")
        return os.listdir(dest_dir)
    finally:
        try:
            proc.stdout.close()
        except Exception:
            pass
        try:
            if os.path.exists(logp):
                os.remove(logp)
        except OSError:
            pass


def extract_archive(src, dest_dir, password=None, report=None, cancelled=None):
    """Extract any single archive into dest_dir. Handles zip, rar, 7z, tar.*,
    gz/bz2/xz/zst, iso, cab, etc. Automatically unpacks inner .tar from .tar.gz/.tar.zst."""
    os.makedirs(dest_dir, exist_ok=True)
    low = os.path.basename(src).lower()
    magic = detect_archive_magic(src)

    # 1. Plain tar / tar.gz / tar.bz2 / tar.xz (one-pass extraction via tarfile)
    if (low.endswith((".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tbz", ".tar.xz", ".txz"))
            or magic == "tar"):
        try:
            return _safe_extract_tar(src, dest_dir, report=report, cancelled=cancelled)
        except Exception as e:
            logger.debug(f"tarfile failed for {src} ({e}) — trying 7z")

    # 2. Plain ZIP (fast stdlib, auto-falls back to 7z for AES-encrypted zips)
    if zipfile.is_zipfile(src) and magic != "rar" and magic != "rar5":
        return _safe_extract_zip(src, dest_dir, password=password, report=report, cancelled=cancelled)

    # 3. Everything else (RAR/RAR5, 7z, tar.zst, cab, iso, wim, gz, bz2, xz, zst…)
    entries = _extract_with_7z(src, dest_dir, password=password, report=report, cancelled=cancelled)

    # 4. If 7z unpacked a single compressed wrapper (.tar.gz / .tar.zst -> inner .tar),
    # unpack the inner .tar automatically so the user gets the real files.
    if len(entries) == 1:
        inner = os.path.join(dest_dir, entries[0])
        if os.path.isfile(inner) and (inner.lower().endswith(".tar") or detect_archive_magic(inner) == "tar"):
            try:
                _safe_extract_tar(inner, dest_dir)
                os.remove(inner)
                return os.listdir(dest_dir)
            except Exception as e:
                logger.debug(f"inner tar unpack skipped for {inner}: {e}")
    return entries


def extract_multipart(anchor, dest_dir, password=None, report=None, cancelled=None):
    """Multi-volume extraction: chains .part1.rar / .001 / .z01+.zip / .r00+.rar
    via 7z, and reassembles AzBot's raw byte-split .partNNN slices before unpacking."""
    if not shutil.which("7z"):
        raise RuntimeError("Multi-part archives need 7z (apt install p7zip-full).")
    os.makedirs(dest_dir, exist_ok=True)
    run_dir = os.path.dirname(anchor)
    m = re.search(r"^(?P<base>.+)\.part(?P<num>\d+)$", os.path.basename(anchor), re.I)
    src = anchor
    temps = []

    def _stop():
        if cancelled and cancelled():
            raise state.CancelledError("cancelled by user")

    if m:
        pad = len(m.group("num"))
        siblings = []
        for n in os.listdir(run_dir):
            sm = re.match(r"^(?P<base>.+)\.part(?P<num>\d+)$", n, re.I)
            if sm and sm.group("base").lower() == m.group("base").lower():
                siblings.append((int(sm.group("num")), os.path.join(run_dir, n)))
        siblings.sort()
        nums = [num for num, _ in siblings]
        gaps = [
            f"{m.group('base')}.part{n:0{pad}d}"
            for n in range(nums[0], nums[-1] + 1)
            if n not in set(nums)
        ]
        if gaps:
            raise RuntimeError(
                f"Missing part(s): {', '.join(gaps)} — found only "
                + ", ".join(
                    f"{os.path.basename(p)} ({fmtsz(os.path.getsize(p))})"
                    for _, p in siblings
                )
            )
        if len(siblings) == 1:
            src = siblings[0][1]
        else:
            total_join = sum(os.path.getsize(p) for _, p in siblings)
            _free_b = state.disk_free_mb() * 1024 * 1024
            if _free_b <= total_join + config.MIN_FREE_MB * 1024 * 1024:
                raise RuntimeError(
                    f"Not enough free disk to reassemble ({fmtsz(total_join)} of parts, "
                    f"{fmtsz(_free_b)} free) — free space with /clean or handle the "
                    f"parts on a bigger machine."
                )
            src = os.path.join(run_dir, f"__concat_{m.group('base')}"[:150])
            temps.append(src)
            copied = 0
            r_samples = []
            r_last = 0.0
            with open(src, "wb") as out:
                for _, p in siblings:
                    with open(p, "rb") as fh:
                        while True:
                            _stop()
                            piece = fh.read(1024 * 1024 * 8)
                            if not piece:
                                break
                            out.write(piece)
                            copied += len(piece)
                            now = time.time()
                            if report and (now - r_last >= 2.0 or copied == total_join):
                                r_last = now
                                r_samples.append((copied, now))
                                if len(r_samples) > 6:
                                    r_samples.pop(0)
                                spd = smooth_speed(r_samples)
                                report(ui.transfer_card(
                                    "🧩", "Reassembling Parts", m.group("base"),
                                    copied, total_join,
                                    speed=spd if spd != "…" else None,
                                ), force=(copied == total_join))

        if m.group("base").lower().endswith(".zip") and not zip_tail_ok(src):
            fixed = None
            why = None
            if not shutil.which("zip"):
                why = "the `zip` binary is missing"
            elif state.ram_free_mb() < 80:
                why = f"low RAM ({state.ram_free_mb()}MB free, repair needs ≥80MB)"
            else:
                need = os.path.getsize(src)
                if state.disk_free_mb() * 1024 * 1024 <= need + config.MIN_FREE_MB * 1024 * 1024:
                    why = "not enough free disk for the rebuilt copy"
            if why is None:
                fixed = os.path.join(run_dir, f"__fixed_{m.group('base')}"[:150])
                temps.append(fixed)
                if report:
                    report(
                        "🛠 Rebuilding zip index (zip -FF) — no % for this phase, "
                        "can take minutes…",
                        force=True,
                    )
                t0 = time.time()
                with open(fixed + ".log", "wb") as lf:
                    proc = subprocess.Popen(
                        ["zip", "-q", "-FF", src, "--out", fixed],
                        stdout=lf,
                        stderr=subprocess.STDOUT,
                        stdin=subprocess.PIPE,
                    )
                    while proc.poll() is None:
                        _stop()
                        if time.time() - t0 > 3600:
                            proc.terminate()
                            raise RuntimeError("zip -FF repair timed out")
                        try:
                            proc.stdin.write(b"y\n")
                            proc.stdin.flush()
                        except (BrokenPipeError, OSError):
                            pass
                        time.sleep(1)
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
                entries = 0
                try:
                    with zipfile.ZipFile(fixed) as zf:
                        entries = len(zf.namelist())
                except Exception as e:
                    logger.warning(f"zip -FF output unreadable: {e}")
                if proc.returncode != 0 or entries == 0 or not zip_tail_ok(fixed):
                    fixed = None
                    why = (
                        f"repair recovered only {entries} entr"
                        f"{'y' if entries == 1 else 'ies'} — the tail is damaged"
                    )
            if fixed:
                src = fixed
            else:
                sizes = ", ".join(
                    f"{os.path.basename(p)}={fmtsz(os.path.getsize(p))}"
                    for _, p in siblings
                )
                extra = f" (auto-repair skipped: {why})" if why else ""
                raise RuntimeError(
                    f"The reassembled zip has no end-of-archive index — the split "
                    f"continues past {os.path.basename(siblings[-1][1])}, a part is "
                    f"corrupt, or the source zip itself was already incomplete when "
                    f"split. Fetch/send {m.group('base')}.part{nums[-1] + 1:0{pad}d} "
                    f"onward if it exists. Parts joined: {sizes}.{extra}"
                )

    try:
        return _extract_with_7z(src, dest_dir, password=password, report=report, cancelled=cancelled)
    finally:
        for t in temps:
            try:
                os.remove(t)
            except OSError:
                pass


def unpack_dir_archives(src_dir, out_dir, password=None, report=None, cancelled=None,
                        delete_archives=True):
    """Inspect all downloaded files under `src_dir`:
      • Groups any multi-volume sets per directory and unpacks each set once.
      • Unpacks every standalone archive (.rar/.zip/.7z/.tar.*/extensionless).
      • Moves non-archive files into `out_dir` preserving relative subdirs.
      • Deletes each archive immediately after successful unpack (low-disk safety).
    Returns (archives_unpacked, errors_list)."""
    os.makedirs(out_dir, exist_ok=True)
    archives_done = 0
    errors = []

    for root, _, files in os.walk(src_dir):
        if not files:
            continue
        rel_root = os.path.relpath(root, src_dir)
        if rel_root == ".":
            rel_root = ""

        # Group multi-volume sets within this directory
        vol_groups = {}   # (base_lower, kind) -> [full_paths]
        singles = []
        for fn in sorted(files):
            fp = os.path.join(root, fn)
            if not os.path.isfile(fp) or os.path.getsize(fp) == 0:
                continue
            vk = volume_key(fn)
            if vk:
                key = (vk[0].lower(), vk[1])
                vol_groups.setdefault(key, []).append(fp)
            else:
                singles.append(fp)

        # Attach .zip / .rar anchors to matching .zNN / .rNN groups
        remaining_singles = []
        for fp in singles:
            low = os.path.basename(fp).lower()
            attached = False
            if low.endswith(".zip"):
                stem = os.path.basename(fp)[:-4].lower()
                if (stem, "z") in vol_groups:
                    vol_groups[(stem, "z")].append(fp)
                    attached = True
            elif low.endswith(".rar"):
                stem = os.path.basename(fp)[:-4].lower()
                if (stem, "r") in vol_groups:
                    vol_groups[(stem, "r")].append(fp)
                    attached = True
            if not attached:
                remaining_singles.append(fp)

        # 1. Extract multi-volume groups
        for (base_l, _kind), paths in vol_groups.items():
            if cancelled and cancelled():
                raise state.CancelledError("cancelled by user")
            names = [os.path.basename(p) for p in paths]
            try:
                anchor_nm, _ordered = pick_anchor(names)
                anchor_fp = next(p for p in paths if os.path.basename(p) == anchor_nm)
                sub_name = os.path.splitext(base_l)[0] if base_l.endswith(ARCHIVE_EXTS) else base_l
                target_dir = os.path.join(out_dir, rel_root, sub_name) if rel_root else os.path.join(out_dir, sub_name)
                if report:
                    report(f"📦 Unpacking multipart <code>{anchor_nm[:60]}</code>…", force=True)
                extract_multipart(anchor_fp, target_dir, password=password, report=report, cancelled=cancelled)
                archives_done += 1
                if delete_archives:
                    for p in paths:
                        try:
                            os.remove(p)
                        except OSError:
                            pass
            except state.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"multipart unpack failed for {base_l}: {e}")
                errors.append(f"{base_l}: {e}")

        # 2. Extract standalone archives or move plain files
        only_one_archive = (
            len(remaining_singles) == 1
            and not vol_groups
            and not rel_root
            and is_archive_file(remaining_singles[0], strict_office=True)
        )
        for fp in remaining_singles:
            if cancelled and cancelled():
                raise state.CancelledError("cancelled by user")
            fn = os.path.basename(fp)
            if is_archive_file(fp, strict_office=True):
                stem = os.path.splitext(fn)[0]
                if stem.lower().endswith(".tar"):
                    stem = os.path.splitext(stem)[0]
                if only_one_archive:
                    target_dir = os.path.join(out_dir, stem or "extracted")
                else:
                    target_dir = os.path.join(out_dir, rel_root, stem or "extracted") if rel_root else os.path.join(out_dir, stem or "extracted")
                try:
                    if report:
                        report(f"📦 Unpacking <code>{fn[:60]}</code>…", force=True)
                    extract_archive(fp, target_dir, password=password, report=report, cancelled=cancelled)
                    archives_done += 1
                    if delete_archives:
                        try:
                            os.remove(fp)
                        except OSError:
                            pass
                except state.CancelledError:
                    raise
                except Exception as e:
                    logger.warning(f"archive unpack failed for {fn}: {e}")
                    errors.append(f"{fn}: {e}")
            else:
                # Non-archive file: move into out_dir preserving relative path
                dst_dir = os.path.join(out_dir, rel_root) if rel_root else out_dir
                os.makedirs(dst_dir, exist_ok=True)
                dst = os.path.join(dst_dir, fn)
                if os.path.exists(dst):
                    s, ex = os.path.splitext(fn)
                    n = 2
                    while os.path.exists(os.path.join(dst_dir, f"{s} ({n}){ex}")):
                        n += 1
                    dst = os.path.join(dst_dir, f"{s} ({n}){ex}")
                try:
                    shutil.move(fp, dst)
                except OSError:
                    shutil.copy2(fp, dst)

    return archives_done, errors
