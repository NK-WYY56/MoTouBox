"""Read-only root persistence helpers (dedicated /data partition OR OverlayFS lower mirror).

Persistence priority:
1. Dedicated `/data` block-device partition (recommended final production layout):
   - Mirrors user files/dirs atomically into `/data/persist/<rel_path>` + `os.sync()`.
   - NEVER calls `mount -o remount,rw` on `/media/root-ro`, keeping the OS root 100%
     permanently read-only and immune to sudden motorcycle power cuts.
   - Restored cleanly on boot by `siqi-data-restore.service` before networking/BT/relay.
2. Fallback when running Debian `overlayroot` on a single-partition TF card (`/media/root-ro`):
   - Briefly remounts `/media/root-ro` `rw`, atomically mirrors updated files/dirs,
     calls `os.sync()`, and attempts `remount,ro`.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Optional

logger = logging.getLogger("siqi.persist")

_OVERLAY_LOCK = threading.Lock()
DATA_MOUNT_PATH = Path("/data")
DATA_PERSIST_SUBDIR = "persist"


def detect_data_partition(mount_path: Path = DATA_MOUNT_PATH, mounts_file: str = "/proc/mounts") -> Optional[Path]:
    """Return `/data/persist` if a dedicated block-device `/data` partition is mounted, else None."""
    target = str(mount_path)
    if not mount_path.is_dir():
        return None
    try:
        for line in Path(mounts_file).read_text(encoding="utf-8", errors="replace").splitlines():
            parts = line.split()
            if len(parts) >= 3 and parts[1] == target and parts[0].startswith("/dev/"):
                return mount_path / DATA_PERSIST_SUBDIR
    except OSError:
        pass
    return None


def detect_overlay_lower(mounts_file: str = "/proc/mounts") -> Optional[Path]:
    """Return lower read-only root mount path if OverlayFS is active, else None."""
    for candidate in ("/media/root-ro", "/ro"):
        p = Path(candidate)
        if p.is_dir():
            try:
                mounts = Path(mounts_file).read_text(encoding="utf-8", errors="replace")
                if f" {candidate} " in mounts:
                    return p
            except OSError:
                pass
    return None


def get_persist_mode() -> str:
    """Return active persistence mode for status & diagnostics."""
    if detect_data_partition() is not None:
        return "data_partition"
    if detect_overlay_lower() is not None:
        return "overlay_remount"
    return "rw_root"


def _fsync_file(path: Path) -> None:
    try:
        fd = os.open(str(path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def fsync_dir(path: Path) -> None:
    """Flush directory entry metadata (rename/create/unlink) to disk for power-loss safety."""
    try:
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        fd = os.open(str(path), flags)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def atomic_write_text(path: Path, content: str, *, mode: Optional[int] = None) -> None:
    """Power-loss-safe atomic text write: temp file -> flush + fsync -> rename -> fsync parent dir."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(content)
        fh.flush()
        try:
            os.fsync(fh.fileno())
        except OSError:
            pass
    if mode is not None:
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
    os.replace(tmp, path)
    fsync_dir(path.parent)


def _copy_file_atomic(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.sync_tmp")
    shutil.copy2(src, tmp)
    _fsync_file(tmp)
    tmp.replace(dst)
    fsync_dir(dst.parent)
    os.sync()


def _copy_dir_inplace_atomic(src: Path, dst: Path, *, prune: bool = True) -> int:
    """OverlayFS-safe per-file atomic tree sync.

    CRITICAL: Never renames or deletes the top-level `dst` directory itself! Renaming a live
    OverlayFS lowerdir (like `/media/root-ro/var/lib/bluetooth`) triggers EXDEV/EBUSY/ESTALE
    and causes Bluetooth LinkKeys to vanish on reboot.
    """
    dst.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(dst, src.stat().st_mode & 0o7777)
    except OSError:
        pass

    copied_files: set[Path] = set()
    copied_dirs: set[Path] = set()
    files_written = 0

    for item in sorted(src.rglob("*")):
        rel = item.relative_to(src)
        target = dst / rel
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(target, item.stat().st_mode & 0o7777)
            except OSError:
                pass
            copied_dirs.add(rel)
        elif item.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(f".{target.name}.sync_tmp")
            shutil.copy2(item, tmp)
            _fsync_file(tmp)
            tmp.replace(target)
            fsync_dir(target.parent)
            copied_files.add(rel)
            files_written += 1

    if prune:
        for existing in sorted(dst.rglob("*"), reverse=True):
            rel = existing.relative_to(dst)
            if existing.is_file():
                if rel not in copied_files:
                    try:
                        existing.unlink()
                    except OSError:
                        pass
            elif existing.is_dir():
                if rel not in copied_dirs:
                    try:
                        existing.rmdir()
                    except OSError:
                        pass

    os.sync()
    return files_written


def sync_file_to_overlay_lower(path: str | Path, *, data_root: Optional[Path] = None) -> bool:
    """Persist a single file to `/data/persist` (preferred) or OverlayFS lower root."""
    src = Path(path).resolve()
    if not src.is_file():
        return False
    rel = str(src).lstrip("/")

    # 1. Preferred: dedicated /data partition (zero remount of OS root!)
    data_persist = data_root if data_root is not None else detect_data_partition()
    if data_persist is not None:
        with _OVERLAY_LOCK:
            try:
                _copy_file_atomic(src, data_persist / rel)
                return True
            except Exception as exc:
                logger.warning("/data file sync failed for %s: %s", src, exc)
                return False

    # 2. Fallback: OverlayFS lower root mirror
    lower = detect_overlay_lower()
    if lower is None:
        return False
    dst = lower / rel
    with _OVERLAY_LOCK:
        try:
            subprocess.run(
                ["mount", "-o", "remount,rw", str(lower)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=5.0,
            )
            try:
                _copy_file_atomic(src, dst)
            finally:
                subprocess.run(
                    ["mount", "-o", "remount,ro", str(lower)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=5.0,
                )
            return True
        except Exception as exc:
            logger.warning("OverlayFS file sync failed for %s: %s", src, exc)
            return False


def sync_dir_to_overlay_lower(
    path: str | Path,
    *,
    data_root: Optional[Path] = None,
    lower_root: Optional[Path] = None,
    prune: bool = True,
) -> bool:
    """Persist a directory tree (e.g. /var/lib/bluetooth) to `/data/persist` or OverlayFS lower."""
    src = Path(path).resolve()
    if not src.is_dir():
        return False
    rel = str(src).lstrip("/")

    # 1. Preferred: dedicated /data partition (zero remount of OS root!)
    data_persist = data_root if data_root is not None else detect_data_partition()
    if data_persist is not None:
        with _OVERLAY_LOCK:
            try:
                n = _copy_dir_inplace_atomic(src, data_persist / rel, prune=prune)
                logger.info("Persisted %s -> %s (%d files)", src, data_persist / rel, n)
                return True
            except Exception as exc:
                logger.warning("/data dir sync failed for %s: %s", src, exc)
                return False

    # 2. Fallback: OverlayFS lower root mirror (in-place per-file atomic sync!)
    lower = lower_root if lower_root is not None else detect_overlay_lower()
    if lower is None:
        return False
    dst = lower / rel
    with _OVERLAY_LOCK:
        try:
            remounted = False
            if lower_root is None:
                subprocess.run(
                    ["mount", "-o", "remount,rw", str(lower)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=True,
                    timeout=5.0,
                )
                remounted = True
            try:
                n = _copy_dir_inplace_atomic(src, dst, prune=prune)
                logger.info("Persisted %s -> %s (%d files)", src, dst, n)
            finally:
                if remounted:
                    subprocess.run(
                        ["mount", "-o", "remount,ro", str(lower)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                        timeout=5.0,
                    )
            return True
        except Exception as exc:
            logger.warning("OverlayFS dir sync failed for %s: %s", src, exc)
            return False
