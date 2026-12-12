#!/usr/bin/env python3
"""Build a verified offline OTA upgrade archive (`motou-box-vX.Y.Z.ota.tar.gz`) for Motou Box.

Usage:
    python3 SiQiZero3W/tools/build_ota.py --version 1.2.0 --notes "极简UI + 网页配网 + OTA"
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import tarfile
import time
import zipfile
from pathlib import Path


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build_ota(project_root: Path, output_path: Path, version: str, notes: str) -> Path:
    include_dirs = ("relay", "system")
    files_manifest: dict[str, str] = {}
    entries: list[tuple[str, bytes, int]] = []

    for sub in include_dirs:
        base = project_root / sub
        if not base.is_dir():
            continue
        for fpath in sorted(base.rglob("*")):
            if not fpath.is_file():
                continue
            if "__pycache__" in fpath.parts or fpath.name.startswith("._") or fpath.name == ".DS_Store":
                continue
            rel = fpath.relative_to(project_root).as_posix()
            raw = fpath.read_bytes()
            files_manifest[rel] = sha256_bytes(raw)
            mode = 0o755 if fpath.suffix == ".sh" else 0o644
            entries.append((rel, raw, mode))

    manifest = {
        "product": "motou-box",
        "version": version,
        "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "notes": notes,
        "files": files_manifest,
    }
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    version_bytes = (version + "\n").encode("utf-8")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    all_files = [
        ("VERSION", version_bytes, 0o644),
        ("manifest.json", manifest_bytes, 0o644),
        *entries,
    ]
    if output_path.suffix.lower() == ".zip":
        with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for rel, raw, _mode in all_files:
                zf.writestr(rel, raw)
    else:
        with tarfile.open(output_path, "w:gz") as tf:
            for rel, raw, mode in all_files:
                ti = tarfile.TarInfo(name=rel)
                ti.size = len(raw)
                ti.mode = mode
                ti.mtime = int(time.time())
                tf.addfile(ti, io.BytesIO(raw))

    return output_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Build Motou Box offline OTA package")
    parser.add_argument("--version", default="1.0.0", help="Firmware version string (e.g. 1.0.0)")
    parser.add_argument("--notes", default="", help="Short release notes")
    parser.add_argument("--out", default="", help="Optional output .ota.tar.gz or .ota.zip path")
    parser.add_argument("--both", action="store_true", help="Build both .ota.tar.gz and .ota.zip (iOS Safari friendly)")
    args = parser.parse_args()

    project_root = Path(__file__).resolve().parents[1]
    if args.both and not args.out:
        for ext in ("ota.tar.gz", "ota.zip"):
            out = project_root / "dist" / f"motou-box-v{args.version}.{ext}"
            built = build_ota(project_root, out, args.version, args.notes)
            print(f"Built OTA package: {built} ({built.stat().st_size} bytes)")
        return 0
    out = Path(args.out) if args.out else project_root / "dist" / f"motou-box-v{args.version}.ota.tar.gz"
    built = build_ota(project_root, out, args.version, args.notes)
    print(f"Built OTA package: {built} ({built.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
