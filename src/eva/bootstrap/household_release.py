"""Fingerprint the installed Core at startup, without recording machine paths."""
from __future__ import annotations

import hashlib
from pathlib import Path
import sys


def _release_id(root: Path, provider, overlay: Path | None) -> str:
    digest = hashlib.sha256()

    def include(name, content):
        digest.update(name.encode("utf-8") + b"\0" + hashlib.sha256(content).digest())

    include("worker", provider.worker_program_sha256.encode("ascii"))
    for path in sorted(root.rglob("*.py")):
        if path.is_file():
            include(path.relative_to(root).as_posix(), path.read_bytes())
    assets = root / "adapters/api/dashboard_static/eva-dashboard-assets.json"
    if assets.is_file():
        include("dashboard", assets.read_bytes())
    if overlay is not None:
        # The local loader verifies the combined program and asset manifest
        # before activating source overrides. Its reported __file__ may still
        # point at the base installation, so include both identities.
        include("loader", overlay.read_bytes())
        include("overrides", overlay.with_name("manifest.json").read_bytes())
    return f"rel-{digest.hexdigest()[:16]}-{provider.engine_release_sha256[:16]}"


def household_release_id(provider) -> str:
    import eva

    overlay = None
    if any(type(finder).__module__ == "sitecustomize" and type(finder).__name__ == "PatchFinder"
           for finder in sys.meta_path):
        filename = sys.modules["sitecustomize"].__file__
        if not filename:
            raise RuntimeError("Cannot identify the active source overlay")
        overlay = Path(filename)
    return _release_id(Path(eva.__path__[0]), provider, overlay)
