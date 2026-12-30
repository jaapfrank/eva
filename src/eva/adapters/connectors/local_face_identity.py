"""Optional local enrolled-face similarity; never authentication or enrollment.

The legacy thresholds are reused for compatibility, not calibrated probabilities.
Only a confirmed human-enrolled profile may supply a candidate label. Image bytes
and embeddings stay inside this transport and never appear in observations.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
import hashlib
from importlib import import_module
import json
from pathlib import Path
import struct

import httpx2 as httpx

from eva.adapters.connectors.home_assistant_camera import CameraSnapshot


CONTRACT = "EvaLocalFaceObservation/v1"
EVIDENCE_KIND = "face_similarity_candidate_not_authentication"
MAX_FACES = 8
MAX_RESPONSE_BYTES = 524_288


def local_http_endpoint(endpoint: str, *, loopback: bool = False) -> str:
    if not import_module("eva_text_rs").vision_origin(endpoint, True, loopback):
        raise ValueError("face endpoint must be an explicit local HTTP origin")
    return endpoint.rstrip("/")


@dataclass(frozen=True, slots=True, init=False)
class EnrolledFaceProfile:
    person_label: str = field(repr=False)
    _packed: bytes = field(repr=False)
    quality: float | None

    def __init__(self, person_label: str, vector: tuple[float, ...], quality: float | None) -> None:
        native = import_module("eva_text_rs")
        self._initialize(native.face_metadata(person_label, quality), native.face_packed(vector), quality)

    def _initialize(self, label: str, packed: bytes, quality: float | None) -> None:
        object.__setattr__(self, "person_label", label)
        object.__setattr__(self, "_packed", packed)
        object.__setattr__(self, "quality", quality)

    @property
    def vector(self) -> tuple[float, ...]:
        """Only materialize individual floats when the caller actually needs them."""
        return struct.unpack("<512d", self._packed)

    @classmethod
    def from_blob(cls, label: str, blob: bytes, quality: float | None) -> EnrolledFaceProfile:
        native = import_module("eva_text_rs")
        profile = object.__new__(cls)
        packed = native.face_blob(blob)
        profile._initialize(native.face_metadata(label, quality), packed, quality)
        return profile


def read_enrolled_profiles(path: str | Path) -> tuple[tuple[EnrolledFaceProfile, ...], str]:
    """Read the existing ArcFace rows, including WAL, without changing its schema."""
    # The HTTP-only container client has no SQLite dependency. Profiles are
    # opened exclusively by the optional host bridge.
    import sqlite3
    resolved = Path(path).resolve(strict=True)
    try:
        with sqlite3.connect(resolved.as_uri() + "?mode=ro", uri=True, timeout=2) as connection:
            connection.execute("PRAGMA query_only=ON")
            rows = connection.execute(
                "SELECT id,person,vec,quality FROM faces "
                "WHERE backend='arcface' AND coalesce(active,1)!=0 ORDER BY id LIMIT 4097"
            ).fetchall()
    except sqlite3.Error:
        raise RuntimeError("enrolled face profiles are unavailable") from None
    if len(rows) > 4096:
        raise ValueError("enrolled profile set exceeds the reader bound")
    profiles = []
    digest = hashlib.sha256()
    for identifier, person, blob, quality in rows:
        profiles.append(EnrolledFaceProfile.from_blob(person, blob, quality))
        digest.update(json.dumps([identifier, person, quality], ensure_ascii=False,
                                 separators=(",", ":"), allow_nan=False).encode())
        digest.update(blob)
    return tuple(profiles), digest.hexdigest()


def match_face(vector: object, profiles: tuple[EnrolledFaceProfile, ...], *, area: int,
               require_unique: bool = False) -> dict:
    return import_module("eva_text_rs").face_match_row(vector, profiles, area, require_unique)


def face_observation(snapshot: CameraSnapshot, result: dict,
                     profiles: tuple[EnrolledFaceProfile, ...], *,
                     profile_revision: str, backend_revision: str) -> dict:
    return import_module("eva_text_rs").local_face_observe(
        snapshot.sha256, result, profiles, profile_revision, backend_revision, datetime.now(UTC).isoformat(),
    )


def validate_face_observation(payload: object, image_sha256: str, revision: str) -> dict:
    import_module("eva_text_rs").local_face_validate(payload, image_sha256, revision)
    return payload


class LocalFaceIdentityHttpAnalyzer:
    def __init__(self, *, endpoint: str, token: str, revision: str):
        self.endpoint = local_http_endpoint(endpoint)
        if not isinstance(token, str) or not 32 <= len(token) <= 4096 or any(not 33 <= ord(c) <= 126 for c in token):
            raise ValueError("face bridge bearer token is required")
        if not isinstance(revision, str) or not revision.strip() or len(revision) > 200:
            raise ValueError("face backend revision is required")
        self._token = token
        self.revision = revision

    def analyze(self, snapshot: CameraSnapshot) -> dict:
        with httpx.Client(timeout=15, follow_redirects=False, trust_env=False) as client:
            with client.stream("POST", self.endpoint + "/analyze", content=snapshot.data,
                    headers={"Authorization": "Bearer " + self._token,
                             "Content-Type": snapshot.content_type,
                             "X-Image-SHA256": snapshot.sha256}) as response:
                if response.status_code != 200:
                    raise RuntimeError(f"local face bridge returned HTTP {response.status_code}")
                body = bytearray()
                for chunk in response.iter_bytes():
                    body.extend(chunk)
                    if len(body) > 16_384:
                        raise RuntimeError("local face observation exceeds limit")
        return validate_face_observation(json.loads(body), snapshot.sha256, self.revision)
