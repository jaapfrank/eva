#!/usr/bin/env python3
"""Materialize the exact React-admin build as sealed Python package data."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path, PurePosixPath


ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "development/tools" / "project-dashboard" / "dist"
DESTINATION = ROOT / "src" / "eva" / "adapters" / "api" / "dashboard_static"
VITE_MANIFEST = "asset-manifest.json"
SEALED_MANIFEST = "eva-dashboard-assets.json"
ALLOWED_SUFFIXES = {".css", ".html", ".js"}


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _safe_relative(value: str) -> str:
    if not re.fullmatch(r"assets/index-[A-Za-z0-9_-]+[.](?:js|css)", value):
        raise RuntimeError("dashboard build contains an unsafe path")
    path = PurePosixPath(value)
    return path.as_posix()


def _source_files() -> dict[str, bytes]:
    manifest_path = SOURCE / VITE_MANIFEST
    if not manifest_path.is_file() or manifest_path.is_symlink():
        raise RuntimeError("dashboard build manifest is missing")
    try:
        vite = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RuntimeError("dashboard build manifest is invalid") from error
    entry = vite.get("index.html") if isinstance(vite, dict) else None
    if not isinstance(entry, dict) or entry.get("isEntry") is not True:
        raise RuntimeError("dashboard build has no unique application entry")
    names = {"index.html", _safe_relative(str(entry.get("file", "")))}
    css = entry.get("css")
    if not isinstance(css, list) or len(css) != 1:
        raise RuntimeError("dashboard build must have exactly one stylesheet")
    names.add(_safe_relative(str(css[0])))
    if (len(names) != 3 or not entry["file"].endswith(".js") or not css[0].endswith(".css")
            or SOURCE.is_symlink() or (SOURCE / "assets").is_symlink()):
        raise RuntimeError("unsupported dashboard build layout")
    files: dict[str, bytes] = {}
    for name in sorted(names):
        path = SOURCE / name
        if path.is_symlink() or not path.is_file() or path.suffix not in ALLOWED_SUFFIXES:
            raise RuntimeError("dashboard build contains an unsupported asset")
        content = path.read_bytes()
        if not content:
            raise RuntimeError("dashboard build contains an empty asset")
        files[name] = content
    return files


def _react_admin_version() -> str:
    project = ROOT / "development/tools" / "project-dashboard"
    try:
        package = json.loads((project / "package.json").read_text(encoding="utf-8"))
        lock = json.loads((project / "package-lock.json").read_text(encoding="utf-8"))
        declared = package["dependencies"]["react-admin"]
        locked = lock["packages"][""]["dependencies"]["react-admin"]
        resolved = lock["packages"]["node_modules/react-admin"]["version"]
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise RuntimeError("dashboard React-admin dependency evidence is missing") from error
    if (
        not isinstance(resolved, str)
        or re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", resolved) is None
        or declared != resolved
        or locked != resolved
    ):
        raise RuntimeError("dashboard React-admin dependency evidence differs")
    return resolved


def _sealed_manifest(files: dict[str, bytes]) -> bytes:
    package_lock = (
        ROOT / "development/tools" / "project-dashboard" / "package-lock.json"
    ).read_bytes()
    payload = {
        "contract": "EvaDashboardAssets/v1",
        "entry": "index.html",
        "files": {
            name: {"sha256": _sha256(content), "size": len(content)}
            for name, content in sorted(files.items())
        },
        "package_lock_sha256": _sha256(package_lock),
        "react_admin": _react_admin_version(),
        "schema_version": 1,
    }
    return (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _expected() -> dict[str, bytes]:
    files = _source_files()
    return {**files, SEALED_MANIFEST: _sealed_manifest(files)}


def _actual() -> dict[str, bytes]:
    if not DESTINATION.exists():
        return {}
    if DESTINATION.is_symlink() or not DESTINATION.is_dir():
        raise RuntimeError("dashboard package asset path is unsafe")
    assets = DESTINATION / "assets"
    if assets.is_symlink():
        raise RuntimeError("dashboard assets directory is a link")
    paths = [DESTINATION / "index.html", DESTINATION / SEALED_MANIFEST,
             *assets.glob("index-*.js"), *assets.glob("index-*.css")]
    if any(path.is_symlink() for path in paths):
        raise RuntimeError("dashboard package assets contain a link")
    return {path.relative_to(DESTINATION).as_posix(): path.read_bytes()
            for path in paths if path.is_file()}


def materialize() -> None:
    expected, actual = _expected(), _actual()
    # Voice, wall and school resources share this directory. Retire only old
    # Vite bundles whose content is verified against the previous manifest.
    stale = actual.keys() - expected.keys()
    if stale:
        records = json.loads(actual[SEALED_MANIFEST])["files"]
        for name in stale:
            if _sha256(actual[name]) != records.get(_safe_relative(name), {}).get("sha256"):
                raise RuntimeError("dashboard asset is untracked or locally modified")
    for name, content in expected.items():
        target = DESTINATION / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    for name in stale:
        (DESTINATION / name).unlink()
    check()


def check() -> None:
    expected = _expected()
    actual = _actual()
    if actual != expected:
        missing = sorted(set(expected) - set(actual))
        extra = sorted(set(actual) - set(expected))
        changed = sorted(name for name in set(actual) & set(expected) if actual[name] != expected[name])
        raise RuntimeError(
            f"dashboard package assets differ: missing={missing}, extra={extra}, changed={changed}"
        )


def main() -> int:
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--materialize", action="store_true")
    mode.add_argument("--check", action="store_true")
    arguments = parser.parse_args()
    materialize() if arguments.materialize else check()
    print(json.dumps({"contract": "EvaDashboardAssetBuildReceipt/v1", "status": "passed"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
