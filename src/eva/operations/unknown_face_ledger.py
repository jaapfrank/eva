"""Bounded local ledger of unrecognised camera faces so Eva can ask "Wie is dit?" (#191).

Eva keeps only a rounded 512-D ArcFace vector per *open* cluster (never an image) in
`unknown-faces.json` (`0600`, max 24 clusters, 14 day TTL). A sharp, enrollable unknown face
is asked about at most 3 times (once per 24 h, max 8 questions per day household-wide). The owner
answers with a name; the existing `enroll_face` action then stores the profile locally and later
sightings resolve to that person instead of landing in this ledger.
"""

from __future__ import annotations

from datetime import UTC, datetime
import math
from pathlib import Path
import re
import secrets
import threading
from typing import Any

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
EMBEDDING_DIM = 512

_CAMERA_LABEL_SUFFIX_RE = re.compile(
    r"\s+(?:high|medium|low)\s+resolution\s+channel(?:\s+\d+)?$", re.IGNORECASE
)
_LOCK = threading.Lock()


def clean_camera_label(label: str) -> str:
    """`G5 tuin High resolution channel` -> `G5 tuin` for spoken and written messages."""
    cleaned = _CAMERA_LABEL_SUFFIX_RE.sub("", (label or "").strip()).strip()
    return cleaned or (label or "").strip() or "de camera"


def _unit(vec: list[float] | tuple[float, ...]) -> tuple[float, ...] | None:
    if len(vec) != EMBEDDING_DIM:
        return None
    try:
        vals = [float(v) for v in vec]
    except (TypeError, ValueError):
        return None
    norm = math.sqrt(sum(v * v for v in vals))
    if not math.isfinite(norm) or norm <= 1e-9:
        return None
    return tuple(v / norm for v in vals)


def _cosine(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    return sum(x * y for x, y in zip(a, b))


def _bbox_area(face: dict[str, Any]) -> int:
    box = face.get("bbox")
    if not isinstance(box, (list, tuple)) or len(box) != 4:
        return 0
    try:
        return max(0, int(box[2]) - int(box[0])) * max(0, int(box[3]) - int(box[1]))
    except (TypeError, ValueError):
        return 0


def split_unknown_embeddings(faces: list[dict[str, Any]]) -> list[tuple[tuple[float, ...], dict[str, Any]]]:
    """Strip the private `_embedding` key from every face and return sharp, enrollable unknown faces."""
    out: list[tuple[tuple[float, ...], dict[str, Any]]] = []
    for face in faces:
        raw = face.pop("_embedding", None)
        if face.get("status") != "unknown" or raw is None:
            continue
        if (
            _bbox_area(face) < MIN_FACE_AREA_PX
            or float(face.get("det_score") or 0.0) < MIN_DET_SCORE
            or float(face.get("sharpness") or 0.0) < MIN_SHARPNESS
            or float(face.get("frontal_pose") or 0.0) < MIN_FRONTAL_POSE
        ):
            continue
        vec = _unit(raw)
        if vec is not None:
            out.append((vec, face))
    return out


def unknown_scene_marker(camera_label: str) -> str:
    """Scene text stored with the snapshot so the owner's later answer can be linked via `enroll_face`."""
    return (
        f"Onbekend gezicht bij {clean_camera_label(camera_label)}, nog niet benoemd. "
        "Gebruik enroll_face alleen bij een expliciet verzoek met een geverifieerde bron."
    )


_PLACES = {
    "tuin": "in de tuin", "achtertuin": "in de achtertuin", "voortuin": "in de voortuin",
    "yard": "in de tuin", "garden": "in de tuin", "oprit": "op de oprit", "driveway": "op de oprit",
    "schuur": "bij de schuur", "garage": "bij de garage", "terras": "op het terras",
    "achterdeur": "bij de achterdeur", "voordeur": "bij de voordeur", "poort": "bij de poort",
    "deurbel": "bij de deur", "doorbell": "bij de deur", "carport": "bij de carport",
}


def camera_place(label: str) -> str:
    """A place in a sentence. Keep the original label and snapshot ID in local records only."""
    label = (label or "").strip()
    words = re.sub(r"^(?:binary_sensor|camera)\.", "", label, flags=re.I).replace("_", " ")
    words = re.sub(r"\b(?:person detected|persoon gedetecteerd|person|persoon)(?: \d+)?$", "", words, flags=re.I)
    words = re.sub(r"\s+(?:high|medium|low)(?: \d+)?$", "", clean_camera_label(words), flags=re.I)
    words = re.sub(r"\b(?:unifi|protect|g\d+|pro|poe|bullet|turret|dome|flex|instant|ultra|camera|cam|ai)\b",
                   "", words, flags=re.I)
    place = " ".join(words.split()).strip(" -")
    area = re.sub(r"^(?:de|het) ", "", place.casefold()).removesuffix("camera").strip()
    if area in _PLACES:
        return " " + _PLACES[area]
    if (re.match(r"(?:binary_sensor|camera)\.", label, re.I) or not area or area in {"de", "unknown", "onbekend"}
            or not re.fullmatch(r"[^\W\d_][\w ’'-]{1,39}", place)):
        return ""
    if re.match(r"(?:bij|in|op|aan|naast|onder) ", place, re.I):
        return " " + place[0].lower() + place[1:]
    return f" bij {place}"


def who_is_this_text(camera_label: str, snapshot_id: str) -> str:
    """A Telegram photo is bound by its verified receipt, never by its visible caption."""
    return f"Wie is dat{camera_place(camera_label)}?"


class UnknownFaceLedger:
    """Thread- and process-safe (separate ledger lock) `0600` cluster store for unnamed faces."""

    def __init__(self, directory: Path | str) -> None:
        self.path = Path(directory) / UNKNOWN_FACES_FILE

    def _load(self, now_s: float) -> dict[str, Any]:
        doc = read_private_json(self.path, {"clusters": [], "ask_log": []})
        clusters: list[dict[str, Any]] = []
        for c in doc.get("clusters") or []:
            try:
                if isinstance(c, dict) and now_s - float(c.get("last_seen_s") or 0.0) <= CLUSTER_TTL_S:
                    clusters.append(c)
            except (TypeError, ValueError):
                continue
        asks = [float(t) for t in (doc.get("ask_log") or []) if isinstance(t, (int, float)) and now_s - float(t) <= 86_400]
        return {"clusters": clusters, "ask_log": asks}

    def _save(self, doc: dict[str, Any]) -> None:
        doc["clusters"] = sorted(doc["clusters"], key=lambda c: float(c.get("last_seen_s") or 0.0))[-MAX_CLUSTERS:]
        write_private_json(self.path, {"contract": "EvaUnknownFaces/v1", **doc})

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
        to_ask: list[dict[str, Any]] = []
        with _LOCK, private_file_lock(self.path.with_name("unknown-faces.ledger")):
            doc = self._load(now_s)
            for vec, face in candidates:
                quality = round(
                    0.45 * float(face.get("det_score") or 0.0)
                    + 0.30 * float(face.get("sharpness") or 0.0)
                    + 0.25 * float(face.get("frontal_pose") or 0.0),
                    3,
                )
                best: dict[str, Any] | None = None
                best_cos = 0.0
                for cluster in doc["clusters"]:
                    ref = _unit(cluster.get("embedding") or [])
                    if ref is None:
                        continue
                    cos = _cosine(vec, ref)
                    if cos > best_cos:
                        best, best_cos = cluster, cos
                if best is not None and best_cos >= SAME_PERSON_COSINE:
                    cluster = best
                    cluster["sightings"] = int(cluster.get("sightings") or 0) + 1
                    cluster["last_seen_s"] = now_s
                    if quality > float(cluster.get("quality") or 0.0):
                        cluster.update(
                            embedding=[round(v, 4) for v in vec],
                            quality=quality,
                            snapshot_id=snapshot_id,
                            camera_label=camera_label,
                        )
                else:
                    cluster = {
                        "cluster_id": "unk_" + secrets.token_hex(5),
                        "embedding": [round(v, 4) for v in vec],
                        "quality": quality,
                        "snapshot_id": snapshot_id,
                        "camera_label": camera_label,
                        "first_seen_s": now_s,
                        "last_seen_s": now_s,
                        "sightings": 1,
                        "asked_at_s": [],
                    }
                    doc["clusters"].append(cluster)

                asked = [float(t) for t in (cluster.get("asked_at_s") or [])]
                due = (
                    len(asked) < MAX_ASKS_PER_CLUSTER
                    and (not asked or now_s - asked[-1] >= REASK_AFTER_S)
                    and (not doc["ask_log"] or now_s - max(doc["ask_log"]) >= GLOBAL_ASK_COOLDOWN_S)
                    and len(doc["ask_log"]) < MAX_ASKS_PER_DAY
                )
                if due:
                    asked.append(now_s)
                    cluster["asked_at_s"] = asked
                    doc["ask_log"].append(now_s)
                    to_ask.append(
                        {
                            "cluster_id": cluster["cluster_id"],
                            "snapshot_id": snapshot_id,
                            "camera_label": camera_label,
                            "sightings": cluster["sightings"],
                        }
                    )
            self._save(doc)
        return to_ask
