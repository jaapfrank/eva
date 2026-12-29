"""Resolve local ArcFace observations against current household identities."""
from __future__ import annotations

from collections import defaultdict
import sqlite3
from typing import Any

from eva.adapters.connectors.local_face_identity import EnrolledFaceProfile, match_face
from eva.operations.camera_identity import correction_quality


def normalized(value: object) -> str:
    return " ".join(value.split()).casefold() if isinstance(value, str) else ""


def eligible(member: dict[str, Any]) -> bool:
    return (member.get("status") == "active" and bool(normalized(member.get("member_id")))
            and bool(normalized(member.get("display_name")))
            and member.get("role") in ("gezinshoofd", "gezin", "familie_extern", "bekende"))


class FaceDirectory:
    """An ID is authoritative. A legacy label can only name one unambiguous member."""

    def __init__(self, status: dict[str, Any]) -> None:
        self.ids: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.names: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in status.get("members") or ():
            if isinstance(row, dict):
                self.ids[normalized(row.get("member_id"))].append(row)
                self.names[normalized(row.get("display_name"))].append(row)

    def lookup(self, value: str, *, id_only: bool = False) -> dict[str, Any] | None:
        key = normalized(value)
        if not key:
            return None
        rows = self.ids.get(key) or (() if id_only else self.names.get(key, ()))
        if not rows:
            return None
        if len(rows) != 1 or len(self.ids[normalized(rows[0].get("member_id"))]) != 1:
            raise ValueError("Deze naam is niet eenduidig. Kies één persoon uit de personenlijst.")
        return rows[0]

    def require(self, value: str) -> dict[str, Any]:
        person = self.lookup(value)
        if person is None:
            raise ValueError("Kies een bestaande persoon uit de personenlijst.")
        if not eligible(person):
            raise PermissionError("Een gast of inactieve persoon krijgt geen gezichtsprofiel.")
        return person

    def binding(self, member_id: str | None, label: str) -> dict[str, Any] | None:
        # Never attach an old ID's samples to someone who now uses its display name.
        try:
            if not member_id and normalized(label) in self.ids and normalized(label) in self.names:
                if self.ids[normalized(label)] != self.names[normalized(label)]:
                    return None
            member = self.lookup(member_id or label, id_only=bool(member_id))
        except ValueError:
            return None
        return member if member and eligible(member) else None

    def profiles(self, conn: sqlite3.Connection) -> tuple[EnrolledFaceProfile, ...]:
        """Keep legacy schema and float32 bounds, but rank by person ID, not display name."""
        has_ids = any(row[1] == "member_id" for row in conn.execute("PRAGMA table_info(faces)"))
        rows = conn.execute(
            "SELECT person, vec, quality, " + ("member_id" if has_ids else "NULL") +
            " FROM faces WHERE backend='arcface' AND coalesce(active,1)!=0 ORDER BY id LIMIT 4097"
        ).fetchall()
        if len(rows) > 4096:
            raise ValueError("enrolled profile set exceeds the reader bound")
        result = []
        for label, blob, quality, member_id in rows:
            person = self.binding(member_id, label)
            if person is None:
                continue
            result.append(EnrolledFaceProfile.from_blob(person["member_id"], blob, quality))
        return tuple(result)

    def observation(self, detection: dict[str, Any], profiles: tuple[EnrolledFaceProfile, ...],
                    *, allow_exact_vector: bool = False) -> dict[str, Any]:
        box = detection.get("bbox")
        item: dict[str, Any] = {"bbox": list(box) if isinstance(box, (list, tuple)) else [],
                                "status": "unknown"}
        metrics = ("det_score", "sharpness", "frontal_pose")
        for key in metrics:
            value = detection.get(key)
            if allow_exact_vector and key not in detection and key != "det_score":
                continue
            item[key] = (float(value) if isinstance(value, (int, float))
                         and not isinstance(value, bool) and 0 < value <= 1 else 0.0)
        if (len(item["bbox"]) != 4 or any(item.get(k) == 0 for k in metrics)
                or not isinstance(detection.get("embedding"), (list, tuple))):
            return item
        candidate = self.match(detection, profiles)
        if any(k not in item for k in metrics) and candidate.get("similarity_ppm") != 1_000_000:
            return item
        return item | candidate

    def match(self, detection: dict[str, Any], profiles: tuple[EnrolledFaceProfile, ...]) -> dict[str, Any]:
        if not profiles:
            return {"status": "unknown"}
        match = match_face(detection["embedding"], profiles, area=int(detection.get("oppervlak") or 0),
                           require_unique=True)
        if match["status"] != "known_candidate":
            return match
        member_id = match["person_label"]
        member = self.lookup(member_id, id_only=True)
        if member is None or not eligible(member):
            return {"status": "unknown"}
        return dict(match, member_id=member_id, role=member["role"], person_label=member["display_name"])


def single_correction_face(faces: list[dict[str, Any]]) -> tuple[dict[str, Any], float]:
    """Never infer which person the owner meant from size or existing candidates."""
    if len(faces) > 1:
        raise ValueError("Meerdere gezichten zichtbaar. Kies een foto met één persoon.")
    face = faces[0] if faces else {}
    quality = correction_quality(face)
    if quality is None:
        raise ValueError("Kies een scherpe foto waarop één gezicht duidelijk van voren te zien is.")
    return face, round(quality, 4)
