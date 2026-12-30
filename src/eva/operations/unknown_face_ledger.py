"""Bounded local ledger of unrecognised camera faces so Eva can ask "Wie is dit?" (#191).

Eva keeps only a rounded 512-D ArcFace vector per *open* cluster (never an image) in
`unknown-faces.json` (`0600`, max 24 clusters, 14 day TTL). A sharp, enrollable unknown face
is asked about at most 3 times (once per 24 h, max 8 questions per day household-wide). The owner
answers with a name; the existing `enroll_face` action then stores the profile locally and later
sightings resolve to that person instead of landing in this ledger.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
import secrets
import threading
from typing import Any

from eva.adapters.local_tokenizer import native_text
from eva.operations.mcp_plugins.common import private_file_lock, read_private_json, write_private_json

UNKNOWN_FACES_FILE = "unknown-faces.json"
MAX_CLUSTERS = 24
CLUSTER_TTL_S = 14 * 86_400
SAME_PERSON_COSINE = 0.36
MIN_FACE_AREA_PX = 1_100
MIN_DET_SCORE = 0.60
MIN_SHARPNESS = 0.40
MIN_FRONTAL_POSE = 0.40
GLOBAL_ASK_COOLDOWN_S = 600.0
MAX_ASKS_PER_DAY = 8
REASK_AFTER_S = 86_400.0
MAX_ASKS_PER_CLUSTER = 3

_LOCK = threading.Lock()


def clean_camera_label(label: str) -> str:
    """`G5 tuin High resolution channel` -> `G5 tuin` for spoken and written messages."""
    return native_text().camera_clean_label(label or "")


def split_unknown_embeddings(faces: list[dict[str, Any]]) -> list[tuple[tuple[float, ...], dict[str, Any]]]:
    return native_text().display_unknown(faces, MIN_FACE_AREA_PX, MIN_DET_SCORE, MIN_SHARPNESS, MIN_FRONTAL_POSE)


def unknown_scene_marker(camera_label: str) -> str:
    """Scene text stored with the snapshot so the owner's later answer can be linked via `enroll_face`."""
    return (
        f"Onbekend gezicht bij {clean_camera_label(camera_label)}, nog niet benoemd. "
        "Gebruik enroll_face alleen bij een expliciet verzoek met een geverifieerde bron."
    )


def camera_place(label: str) -> str:
    return native_text().camera_place(label or "")


def who_is_this_text(camera_label: str, snapshot_id: str) -> str:
    """A Telegram photo is bound by its verified receipt, never by its visible caption."""
    return f"Wie is dat{camera_place(camera_label)}?"


class UnknownFaceLedger:
    """Thread- and process-safe (separate ledger lock) `0600` cluster store for unnamed faces."""

    def __init__(self, directory: Path | str) -> None:
        self.path = Path(directory) / UNKNOWN_FACES_FILE

    def observe(
        self,
        candidates: list[tuple[tuple[float, ...], dict[str, Any]]],
        *,
        snapshot_id: str,
        camera_label: str,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Record sightings; return the clusters Eva should ask the owner about right now."""
        if not candidates:
            return []
        now_s = (now or datetime.now(UTC)).timestamp()
        limits = (MAX_CLUSTERS, CLUSTER_TTL_S, SAME_PERSON_COSINE, GLOBAL_ASK_COOLDOWN_S,
                  MAX_ASKS_PER_DAY, REASK_AFTER_S, MAX_ASKS_PER_CLUSTER)
        with _LOCK, private_file_lock(self.path.with_name("unknown-faces.ledger")):
            current = read_private_json(self.path, {"clusters": [], "ask_log": []})
            doc, to_ask = native_text().display_clusters(
                current, candidates, snapshot_id, camera_label, now_s, limits, secrets.token_hex,
            )
            write_private_json(self.path, doc)
        return to_ask
