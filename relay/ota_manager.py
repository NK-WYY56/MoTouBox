"""Offline phone-upload OTA firmware manager with validation, backup, and rollback.

Designed so a rider or developer only needs to connect a phone to the box's 5GHz
Wi-Fi (`KOVE`), open `http://192.168.50.1:8080`, and upload an `.ota.tar.gz` or `.zip`
package — zero internet, zero SSH, zero TF card pulling required.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, Callable, Optional

from .persist import (
    _OVERLAY_LOCK,
    _fsync_file,
    atomic_write_text,
    detect_data_partition,
    detect_overlay_lower,
    fsync_dir,
    get_persist_mode,
    sync_dir_to_overlay_lower,
    sync_file_to_overlay_lower,
)

logger = logging.getLogger("siqi.ota")

DEFAULT_VERSION = "1.0.31"
MAX_OTA_BYTES = 32 * 1024 * 1024  # 32 MB hard safety ceiling
IN_PROGRESS_MARKER = ".ota_in_progress"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_safe_member_path(name: str) -> bool:
    if not name or name.startswith("/") or name.startswith("\\"):
        return False
    parts = Path(name).parts
    return ".." not in parts


def _detect_readonly_overlay() -> Optional[Path]:
    """Return lower read-only root mount path if Debian overlayroot is active."""
    lower = detect_overlay_lower()
    if lower is not None and (lower / "opt").is_dir():
        return lower
    return None


class OtaManager:
    """Validates, stages, backs up, installs, and rolls back offline OTA packages."""

    def __init__(
        self,
        install_dir: str = "/opt/siqi-relay",
        backup_dir: str = "/var/lib/siqi/ota_backup",
        restart_fn: Optional[Callable[[], None]] = None,
    ) -> None:
        self.install_dir = Path(install_dir)
        self.backup_dir = Path(backup_dir)
        self._restart_fn = restart_fn or self._default_restart
        self._lock = threading.Lock()

    def current_version(self) -> str:
        ver_file = self.install_dir / "VERSION"
        try:
            if ver_file.exists():
                txt = ver_file.read_text(encoding="utf-8").strip()
                if txt:
                    return txt
        except OSError:
            pass
        return DEFAULT_VERSION

    def backup_version(self) -> Optional[str]:
        ver_file = self.backup_dir / "VERSION"
        if not (self.backup_dir / "relay").is_dir():
            return None
        try:
            if ver_file.exists():
                return ver_file.read_text(encoding="utf-8").strip() or "prev"
        except OSError:
            pass
        return "prev"

    def get_status(self) -> dict[str, Any]:
        ro_base = _detect_readonly_overlay()
        bver = self.backup_version()
        return {
            "version": self.current_version(),
            "has_backup": bver is not None,
            "backup_version": bver,
            "readonly_root": ro_base is not None,
            "persist_mode": get_persist_mode(),
        }

    def apply_archive(self, archive_bytes: bytes, filename: str = "update.ota.tar.gz") -> dict[str, Any]:
        """Extract, verify manifest + syntax, back up current code, swap atomically, and restart."""
        if not archive_bytes:
            raise ValueError("升级包为空")
        if len(archive_bytes) > MAX_OTA_BYTES:
            raise ValueError("升级包超过 32MB 上限")

        with self._lock:
            with tempfile.TemporaryDirectory(prefix="siqi-ota-") as tmp:
                stage = Path(tmp) / "extract"
                stage.mkdir(parents=True, exist_ok=True)
                self._extract_safe(archive_bytes, filename, stage)

                root = self._locate_package_root(stage)
                staged_relay = root / "relay"
                if not (staged_relay / "main.py").is_file():
                    raise ValueError("升级包缺少 relay/main.py，不是有效的摩投盒子固件包")

                manifest = self._verify_manifest(root)
                new_version = str(manifest.get("version") or "").strip()
                if not new_version and (root / "VERSION").is_file():
                    new_version = (root / "VERSION").read_text(encoding="utf-8").strip()
                if not new_version:
                    new_version = f"ota-{time.strftime('%Y%m%d-%H%M')}"

                # Pre-flight validation: compile every .py file BEFORE touching production!
                self._preflight_validate(root, staged_relay)

                # Save rollback backup of current relay and arm power-loss recovery marker BEFORE swapping!
                prev_version = self.current_version()
                self._save_backup(prev_version)
                self._write_in_progress_marker(prev_version, new_version)

                # Apply to live install_dir (and dedicated /data partition or OverlayFS lower root)
                self._copy_tree_into(root, self.install_dir, new_version)
                try:
                    import compileall

                    compileall.compile_dir(str(self.install_dir / "relay"), force=True, quiet=2)
                except Exception:
                    pass
                self._persist_ota_state(root, new_version)
                self._sync_boot_tuning_units(root)
                # Clear power-loss marker ONLY after all files + persistent mirror are safely synced!
                self._clear_in_progress_marker()
                # Also flush current /var/lib/bluetooth LinkKeys to persistent storage before restart/reboot!
                if sys.platform == "linux" and str(self.install_dir) == "/opt/siqi-relay":
                    sync_dir_to_overlay_lower("/var/lib/bluetooth")

                try:
                    os.sync()
                except Exception:
                    pass

                logger.info("OTA upgrade applied: %s -> %s", prev_version, new_version)
                self._schedule_restart()
                return {
                    "ok": True,
                    "previous_version": prev_version,
                    "version": new_version,
                    "notes": str(manifest.get("notes", "")),
                    "restarting": True,
                }

    def rollback(self) -> dict[str, Any]:
        """Restore the previous backed-up relay version and restart the service."""
        with self._lock:
            b_relay = self.backup_dir / "relay"
            if not (b_relay / "main.py").is_file():
                raise ValueError("没有可回滚的历史固件备份")
            target_ver = self.backup_version() or DEFAULT_VERSION
            self._copy_tree_into(self.backup_dir, self.install_dir, target_ver)
            self._persist_ota_state(self.backup_dir, target_ver)
            self._clear_in_progress_marker()
            try:
                os.sync()
            except Exception:
                pass
            logger.info("OTA rollback restored version %s", target_ver)
            self._schedule_restart()
            return {"ok": True, "version": target_ver, "restarting": True}

    def recover_interrupted_upgrade(self) -> Optional[dict[str, Any]]:
        """Auto-rollback on startup if a sudden ignition power cut interrupted an OTA swap."""
        with self._lock:
            marker_path = self.backup_dir / IN_PROGRESS_MARKER
            if not marker_path.is_file():
                return None
            marker_info: dict[str, Any] = {}
            try:
                raw = json.loads(marker_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    marker_info = raw
            except Exception:
                pass

            b_relay = self.backup_dir / "relay"
            if not (b_relay / "main.py").is_file():
                logger.warning("Stale OTA in-progress marker found without valid backup; clearing marker")
                self._clear_in_progress_marker()
                return {"recovered": False, "stale_marker_cleared": True, "interrupted": marker_info}

            target_ver = self.backup_version() or str(marker_info.get("from") or DEFAULT_VERSION)
            logger.error(
                "Detected interrupted OTA upgrade (%s -> %s) after sudden power loss -> auto-rolling back to %s",
                marker_info.get("from", "?"),
                marker_info.get("to", "?"),
                target_ver,
            )
            self._copy_tree_into(self.backup_dir, self.install_dir, target_ver)
            self._persist_ota_state(self.backup_dir, target_ver)
            self._clear_in_progress_marker()
            try:
                os.sync()
            except Exception:
                pass
            return {
                "recovered": True,
                "restored_version": target_ver,
                "interrupted": marker_info,
            }

    def _write_in_progress_marker(self, prev_version: str, new_version: str) -> None:
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        marker_path = self.backup_dir / IN_PROGRESS_MARKER
        payload = json.dumps(
            {"from": prev_version, "to": new_version, "ts": int(time.time())},
            ensure_ascii=False,
        )
        atomic_write_text(marker_path, payload + "\n")
        if (self.backup_dir / "relay").is_dir():
            sync_dir_to_overlay_lower(self.backup_dir, prune=True)
        else:
            sync_file_to_overlay_lower(marker_path)
        try:
            os.sync()
        except Exception:
            pass

    def _clear_in_progress_marker(self) -> None:
        marker_path = self.backup_dir / IN_PROGRESS_MARKER
        try:
            if marker_path.exists():
                marker_path.unlink()
                fsync_dir(self.backup_dir)
        except OSError:
            pass
        if (self.backup_dir / "relay").is_dir():
            sync_dir_to_overlay_lower(self.backup_dir, prune=True)

    @staticmethod
    def _extract_safe(archive_bytes: bytes, filename: str, dest: Path) -> None:
        lower = filename.lower()
        bio = io.BytesIO(archive_bytes)
        if lower.endswith(".zip") or archive_bytes[:4] == b"PK\x03\x04":
            with zipfile.ZipFile(bio, "r") as zf:
                for info in zf.infolist():
                    if not _is_safe_member_path(info.filename):
                        raise ValueError(f"升级包含非法路径: {info.filename}")
                    if info.is_dir():
                        (dest / info.filename).mkdir(parents=True, exist_ok=True)
                    else:
                        target = dest / info.filename
                        target.parent.mkdir(parents=True, exist_ok=True)
                        with zf.open(info, "r") as src, target.open("wb") as out:
                            shutil.copyfileobj(src, out)
            return

        try:
            with tarfile.open(fileobj=bio, mode="r:*") as tf:
                for member in tf.getmembers():
                    if member.name in (".", "./"):
                        continue
                    if member.issym() or member.islnk() or member.isdev():
                        raise ValueError(f"升级包不允许符号链接或设备文件: {member.name}")
                    if not _is_safe_member_path(member.name):
                        raise ValueError(f"升级包含非法路径: {member.name}")
                    if member.isdir():
                        (dest / member.name).mkdir(parents=True, exist_ok=True)
                    elif member.isfile():
                        target = dest / member.name
                        target.parent.mkdir(parents=True, exist_ok=True)
                        src = tf.extractfile(member)
                        if src is not None:
                            with src, target.open("wb") as out:
                                shutil.copyfileobj(src, out)
        except tarfile.TarError as exc:
            raise ValueError(f"无法解析升级包（仅支持 .tar.gz / .tgz / .zip）: {exc}") from exc

    @staticmethod
    def _locate_package_root(stage: Path) -> Path:
        if (stage / "relay").is_dir():
            return stage
        subdirs = [p for p in stage.iterdir() if p.is_dir() and not p.name.startswith(".")]
        if len(subdirs) == 1 and (subdirs[0] / "relay").is_dir():
            return subdirs[0]
        raise ValueError("升级包目录结构不正确（需要包含 relay/ 目录）")

    @staticmethod
    def _verify_manifest(root: Path) -> dict[str, Any]:
        mpath = root / "manifest.json"
        if not mpath.is_file():
            return {}
        try:
            manifest = json.loads(mpath.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ValueError(f"manifest.json 解析失败: {exc}") from exc
        if not isinstance(manifest, dict):
            raise ValueError("manifest.json 格式无效")
        files = manifest.get("files")
        if isinstance(files, dict):
            for rel, expected_hash in files.items():
                if not _is_safe_member_path(rel):
                    raise ValueError(f"manifest 包含非法路径: {rel}")
                fpath = root / rel
                if not fpath.is_file():
                    raise ValueError(f"升级包缺少校验文件: {rel}")
                actual = _sha256_file(fpath)
                if actual.lower() != str(expected_hash).lower():
                    raise ValueError(f"文件 SHA-256 校验失败: {rel}")
        return manifest

    @staticmethod
    def _preflight_validate(root: Path, staged_relay: Path) -> None:
        py_files = [str(p) for p in staged_relay.rglob("*.py") if not p.name.startswith("._")]
        if not py_files:
            raise ValueError("升级包 relay/ 中没有 Python 文件")
        res = subprocess.run(
            [sys.executable, "-m", "py_compile", *py_files],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=20.0,
        )
        if res.returncode != 0:
            raise ValueError(f"升级包语法校验失败: {res.stdout.strip()}")

        env = dict(os.environ)
        env["PYTHONPATH"] = str(root)
        smoke = subprocess.run(
            [
                sys.executable,
                "-c",
                "import relay.main, relay.launcher_ui, relay.web_portal, relay.wifi_manager, relay.ota_manager",
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=15.0,
        )
        if smoke.returncode != 0:
            raise ValueError(f"升级包导入自检失败: {smoke.stdout.strip()}")

    def _save_backup(self, prev_version: str) -> None:
        cur_relay = self.install_dir / "relay"
        if not cur_relay.is_dir():
            return
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        b_relay = self.backup_dir / "relay"
        if b_relay.exists():
            shutil.rmtree(b_relay)
        shutil.copytree(cur_relay, b_relay, ignore=shutil.ignore_patterns("__pycache__", "._*"))
        for copied in b_relay.rglob("*"):
            if copied.is_file():
                _fsync_file(copied)
        fsync_dir(b_relay)
        atomic_write_text(self.backup_dir / "VERSION", prev_version + "\n")

    @staticmethod
    def _copy_tree_into(src_root: Path, dst_root: Path, version: str) -> None:
        """OverlayFS-safe per-file atomic tree sync (avoids EXDEV on lowerdir directory rename)."""
        dst_root.mkdir(parents=True, exist_ok=True)
        for sub in ("relay", "system", "tests"):
            s = src_root / sub
            if not s.is_dir():
                continue
            d = dst_root / sub
            d.mkdir(parents=True, exist_ok=True)
            copied_rel: set[Path] = set()
            touched_dirs: set[Path] = {d}
            for item in sorted(s.rglob("*")):
                if "__pycache__" in item.parts or item.name.startswith("._") or item.name == ".DS_Store":
                    continue
                rel = item.relative_to(s)
                target = d / rel
                if item.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    touched_dirs.add(target)
                elif item.is_file():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    tmp = target.with_name(f".{target.name}.ota_tmp")
                    shutil.copy2(item, tmp)
                    _fsync_file(tmp)
                    tmp.replace(target)
                    touched_dirs.add(target.parent)
                    copied_rel.add(rel)
            # Prune stale regular files that were removed in the new release (never rename dirs)
            for existing in sorted(d.rglob("*"), reverse=True):
                if "__pycache__" in existing.parts:
                    continue
                if existing.is_file():
                    rel = existing.relative_to(d)
                    if rel not in copied_rel:
                        try:
                            existing.unlink()
                            touched_dirs.add(existing.parent)
                        except OSError:
                            pass
            for td in touched_dirs:
                fsync_dir(td)
        atomic_write_text(dst_root / "VERSION", version + "\n")

    def _persist_ota_state(self, src_root: Path, version: str) -> None:
        """Persist OTA files + backup into `/data/persist` (preferred) or OverlayFS lower root."""
        data_persist = detect_data_partition()
        if data_persist is not None:
            rel_install = str(self.install_dir).lstrip("/")
            rel_backup = str(self.backup_dir).lstrip("/")
            with _OVERLAY_LOCK:
                try:
                    self._copy_tree_into(src_root, data_persist / rel_install, version)
                    if (self.backup_dir / "relay").is_dir():
                        b_ver = self.backup_version() or DEFAULT_VERSION
                        self._copy_tree_into(self.backup_dir, data_persist / rel_backup, b_ver)
                    os.sync()
                except Exception as exc:
                    logger.warning("/data OTA sync warning: %s", exc)
            return

        ro_base = _detect_readonly_overlay()
        if ro_base is not None:
            self._sync_to_overlay_lower(ro_base, src_root, version)

    def _sync_to_overlay_lower(self, ro_base: Path, src_root: Path, version: str) -> None:
        """Persist OTA update and rollback backup onto read-only OverlayFS lower partition."""
        rel_install = str(self.install_dir).lstrip("/")
        lower_dst = ro_base / rel_install
        rel_backup = str(self.backup_dir).lstrip("/")
        lower_backup = ro_base / rel_backup
        with _OVERLAY_LOCK:
            try:
                subprocess.run(["mount", "-o", "remount,rw", str(ro_base)], check=True, timeout=5.0)
                try:
                    self._copy_tree_into(src_root, lower_dst, version)
                    if (self.backup_dir / "relay").is_dir():
                        b_ver = self.backup_version() or DEFAULT_VERSION
                        self._copy_tree_into(self.backup_dir, lower_backup, b_ver)
                    os.sync()
                finally:
                    subprocess.run(
                        ["mount", "-o", "remount,ro", str(ro_base)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                        timeout=5.0,
                    )
            except Exception as exc:
                logger.warning("OverlayFS lower sync warning: %s", exc)

    def _sync_boot_tuning_units(self, src_root: Path) -> None:
        """Update existing siqi-power-tune unit/script on production Linux so OTA unlocks boot speedups too."""
        if sys.platform != "linux" or str(self.install_dir) != "/opt/siqi-relay":
            return
        if hasattr(os, "geteuid") and os.geteuid() != 0:
            return
        pairs = (
            (src_root / "system" / "siqi-power-tune.service", Path("/etc/systemd/system/siqi-power-tune.service"), 0o644),
            (src_root / "system" / "siqi-bt-hci.service", Path("/etc/systemd/system/siqi-bt-hci.service"), 0o644),
            (src_root / "system" / "power_tune.sh", Path("/usr/local/bin/siqi-power-tune.sh"), 0o755),
        )
        updated_unit = False
        for src, dst, mode in pairs:
            if not src.is_file() or not dst.is_file():
                continue
            try:
                new_bytes = src.read_bytes()
                if dst.read_bytes() == new_bytes:
                    continue
                tmp = dst.with_name(f".{dst.name}.ota_tmp")
                tmp.write_bytes(new_bytes)
                os.chmod(tmp, mode)
                tmp.replace(dst)
                sync_file_to_overlay_lower(dst)
                if dst.suffix == ".service":
                    updated_unit = True
                logger.info("OTA synced system boot file: %s", dst)
            except Exception as exc:
                logger.debug("Optional OTA system file sync skipped for %s: %s", dst, exc)
        if updated_unit:
            try:
                subprocess.run(["systemctl", "daemon-reload"], check=False, timeout=5.0)
            except Exception:
                pass

    def _schedule_restart(self) -> None:
        def _delayed() -> None:
            time.sleep(1.5)
            self._restart_fn()

        threading.Thread(target=_delayed, name="OtaRestart", daemon=True).start()

    @staticmethod
    def _default_restart() -> None:
        subprocess.run(["systemctl", "restart", "siqi-relay.service"], check=False, timeout=15.0)
