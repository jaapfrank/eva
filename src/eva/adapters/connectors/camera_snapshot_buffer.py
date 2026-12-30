"""Bounded rolling ring-buffer for recent camera motion-event and owner snapshots.

Stores at most `max_items` validated still frames with strict `0700`/`0600`
filesystem permissions and automatic TTL + count eviction. Never exposes public
paths or unauthenticated access.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import re
from eva.adapters.local_tokenizer import native_text
import threading
from typing import Any, Iterator

from eva.adapters.connectors.camera_observer import HomeAssistantCameraDiscovery
from eva.adapters.connectors.home_assistant_camera import CameraSnapshot, HomeAssistantCameraSource
from eva.private_files import private_lock, private_reader, read_private_bytes, replace_private_bytes
from eva.data_paths import LEGACY_RUNTIME_ROOT, configured_data_dir, model_provider_dir


def _read_secret_file(path_value: str) -> str:
    path = Path(path_value)
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8").strip()

_INDEX_LIMIT = 4_194_304
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def camera_file_matches(path: Path, digest: str) -> bool:
    """Check the current file, never rely on a prior capture or index hash alone."""
    with private_reader(path, 2_097_152) as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == digest


class CameraSnapshotRingBuffer:
    """Thread-safe, TTL-bounded local ring-buffer of recent camera snapshots."""

    def __init__(
        self,
        directory: str | Path | None = None,
        *,
        max_items: int = 48,
        ttl_seconds: int = 72 * 3600,
    ) -> None:
        if max_items < 1 or max_items > 256 or ttl_seconds < 60:
            raise ValueError("camera snapshot buffer bounds are invalid")
        if directory is not None:
            raw_dir: str | Path = directory
        elif os.environ.get("EVA_CAMERA_SNAPSHOT_DIR", "").strip():
            raw_dir = os.environ["EVA_CAMERA_SNAPSHOT_DIR"].strip()
        elif os.environ.get("EVA_MODEL_PROVIDER_DIRECTORY", "").strip():
            raw_dir = Path(os.environ["EVA_MODEL_PROVIDER_DIRECTORY"].strip()) / "camera-snapshots"
        elif configured_data_dir() is not None or (
            os.access(LEGACY_RUNTIME_ROOT / "work", os.W_OK)
            or (LEGACY_RUNTIME_ROOT / "work" / "model-providers").is_dir()
        ):
            raw_dir = model_provider_dir() / "camera-snapshots"
        elif os.access("/var/lib/eva/work", os.W_OK) or os.path.isdir("/var/lib/eva/work/camera-snapshots"):
            raw_dir = "/var/lib/eva/work/camera-snapshots"
        else:
            raw_dir = "/var/lib/eva/work/model-providers/camera-snapshots"
        self.directory = Path(raw_dir)
        self.max_items = max_items
        self.ttl_seconds = ttl_seconds
        self._index_path = self.directory / "index.json"
        self._lock_path = self.directory / ".buffer.lock"
        self._lock = threading.RLock()

    @contextmanager
    def _locked(self) -> Iterator[None]:
        with self._lock, private_lock(self._lock_path):
            yield

    def _write_private_bytes(self, path: Path, payload: bytes) -> None:
        replace_private_bytes(path, payload, sync="required", reject_symlink=True)

    def _window_unlocked(
        self, *, now: datetime, incoming: dict[str, Any] | None = None,
    ) -> tuple[list[dict[str, Any]], list[str], bool]:
        try:
            raw = json.loads(read_private_bytes(self._index_path, _INDEX_LIMIT))
            if (not isinstance(raw, dict) or not isinstance(raw.get("items"), list)
                    or raw.get("contract", "EvaCameraSnapshotBuffer/v1") != "EvaCameraSnapshotBuffer/v1"):
                raise ValueError("invalid camera index")
            items = raw["items"]
        except FileNotFoundError:
            items = []
        except (OSError, ValueError, RecursionError):
            if incoming is not None:
                raise  # Never replace an unreadable archive or publish an untracked image.
            return [], [], False

        def fresh(stamp: str) -> bool | None:
            try:
                captured = datetime.fromisoformat(stamp)
            except ValueError:
                return None
            if captured.tzinfo is None:
                captured = captured.replace(tzinfo=UTC)
            return (now - captured).total_seconds() <= self.ttl_seconds

        kept, expired = native_text().snapshot_window(
            items, self.directory, self.max_items, fresh, incoming,
        )
        return kept, expired, len(kept) != len(items)

    def _load_entries_unlocked(self, *, now: datetime) -> list[dict[str, Any]]:
        kept, expired, changed = self._window_unlocked(now=now)
        if changed:
            self._save_entries_unlocked(kept)
            for name in expired:
                self._evict(name)
        return kept

    def _evict(self, name: str) -> None:
        try:
            (self.directory / name).unlink(missing_ok=True)
        except OSError:
            pass

    def _save_entries_unlocked(self, items: list[dict[str, Any]]) -> None:
        doc = {"contract": "EvaCameraSnapshotBuffer/v1", "items": items}
        encoded = (json.dumps(doc, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(encoded) > _INDEX_LIMIT:
            raise ValueError("camera index too large")
        self._write_private_bytes(self._index_path, encoded)

    def record_snapshot(
        self,
        snapshot: CameraSnapshot,
        *,
        area_id: str = "",
        camera_label: str = "",
        event_occurred_at: str | None = None,
        scene_description: str | None = None,
        source_kind: str = "motion_event",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        ts = now or datetime.now(UTC)
        stamp = snapshot.retrieved_at.astimezone(UTC).isoformat().replace("+00:00", "Z")
        entry = native_text().camera_record(
            snapshot, area_id or "", camera_label or "", event_occurred_at or "", scene_description or "", source_kind, stamp,
        )
        with self._locked():
            kept, expired, _ = self._window_unlocked(now=ts, incoming=entry)
            path = self.directory / entry["filename"]
            # Repeated stills update their metadata but need no second fsync
            # of identical image bytes. Repair corrupt or truncated files.
            created = False
            try:
                unchanged = camera_file_matches(path, entry["image_sha256"])
            except FileNotFoundError:
                created, unchanged = True, False
            except ValueError:
                unchanged = False
            if not unchanged:
                self._write_private_bytes(path, snapshot.data)
            try:
                self._save_entries_unlocked(kept)
            except BaseException:
                if created:
                    self._evict(entry["filename"])
                raise
            # No previous file can be evicted until its replacement index is durable.
            for name in expired:
                self._evict(name)
        return entry

    def list_recent(
        self,
        *,
        camera_entity_id: str | None = None,
        area_id: str | None = None,
        limit: int = 12,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        ts = now or datetime.now(UTC)
        with self._locked():
            items = self._load_entries_unlocked(now=ts)
        return native_text().camera_select(items, "", camera_entity_id or "", area_id or "", limit, False)

    def get_snapshot(
        self,
        identifier: str | None = None,
        *,
        camera_entity_id: str | None = None,
        area_id: str | None = None,
        now: datetime | None = None,
    ) -> tuple[dict[str, Any], bytes] | None:
        ts = now or datetime.now(UTC)
        ident = (identifier or "").strip().lower()
        with self._locked():
            items = self._load_entries_unlocked(now=ts)
            selected_rows = native_text().camera_select(items, ident, camera_entity_id or "", area_id or "", 1, True)
            if not selected_rows:
                return None
            selected = selected_rows[0]
            file_path = self.directory / selected.pop("filename")
            try:
                raw_bytes = read_private_bytes(file_path, 2_097_152)
            except (OSError, ValueError):
                return None
        expected_sha = selected.get("image_sha256")
        if not isinstance(expected_sha, str) or not _SHA256_RE.match(expected_sha):
            return None
        if hashlib.sha256(raw_bytes).hexdigest() != expected_sha:
            return None
        return selected, raw_bytes


def _fetch_ha_state_cameras(base_url: str, token: str) -> dict[str, str]:
    from eva.adapters.connectors.home_assistant_rooms import ha_http_request

    status, _, raw = ha_http_request(base_url, token, "GET", "/api/states", timeout=3.5, max_bytes=2 * 1024 * 1024)
    if status != 200 or not raw:
        return {}
    try:
        return native_text().camera_labels(json.loads(raw.decode("utf-8", errors="replace")))
    except ValueError:
        return {}


def discover_configured_cameras() -> list[dict[str, Any]]:
    base_url = os.environ.get("EVA_HOME_ASSISTANT_URL", "").strip()
    token_file = os.environ.get("EVA_HOME_ASSISTANT_TOKEN_FILE", "").strip()
    if not base_url or not token_file:
        return []
    try:
        token = _read_secret_file(token_file)
        if not token:
            return []
        state_labels: dict[str, str] = {}
        try:
            # One authenticated get_states frame serves registry joins and
            # independent camera labels, including cameras without a trigger.
            devices = HomeAssistantCameraDiscovery(base_url=base_url, token=token).discover(labels=state_labels).devices
        except Exception:
            state_labels = _fetch_ha_state_cameras(base_url, token)
            devices = ()
        return native_text().camera_devices(devices, state_labels)
    except Exception:
        return []


def _match_camera_entry(cams: list[dict[str, Any]], target_cam: str, target_area: str) -> dict[str, Any] | None:
    return native_text().camera_match(cams, target_cam, target_area)


def capture_live_configured_camera(
    *, camera_entity_id: str | None = None, area_or_hint: str | None = None,
    inventory: list[dict[str, Any]] | None = None,
) -> tuple[CameraSnapshot, str]:
    base_url = os.environ.get("EVA_HOME_ASSISTANT_URL", "").strip()
    token_file = os.environ.get("EVA_HOME_ASSISTANT_TOKEN_FILE", "").strip()
    if not base_url or not token_file:
        raise RuntimeError("camera connector is not configured")
    token = _read_secret_file(token_file)
    if not token:
        raise RuntimeError("camera credential is empty")
    cams = discover_configured_cameras() if inventory is None else inventory
    if not cams:
        raise RuntimeError("no configured cameras discovered")
    target_cam = (camera_entity_id or "").strip()
    target_area = (area_or_hint or "").strip()
    matched = _match_camera_entry(cams, target_cam, target_area)
    if matched is None:
        raise RuntimeError("no matching configured camera discovered")
    resolved_cam = str(matched["camera_entity_id"])
    resolved_area = str(matched.get("label") or matched.get("area_id") or target_area)
    snap = HomeAssistantCameraSource(base_url=base_url, token=token).snapshot(resolved_cam)
    return snap, resolved_area


__all__ = [
    "CameraSnapshotRingBuffer",
    "capture_live_configured_camera",
    "discover_configured_cameras",
]
