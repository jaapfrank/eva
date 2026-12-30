"""Resolve local ArcFace observations against current household identities."""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from typing import Any

from eva.adapters.connectors.local_face_identity import EnrolledFaceProfile
from eva.adapters.local_tokenizer import native_text


def normalized(value: object) -> str:
    return native_text().face_name(value)


def eligible(member: dict[str, Any]) -> bool:
    return native_text().face_eligible(member)


class FaceDirectory:
    """An ID is authoritative. A legacy label can only name one unambiguous member."""

    def __init__(self, status: dict[str, Any]) -> None:
        self.ids, self.names = native_text().face_index(status)

    def lookup(self, value: str, *, id_only: bool = False) -> dict[str, Any] | None:
        return native_text().face_lookup(self.ids, self.names, value, id_only)

    def require(self, value: str) -> dict[str, Any]:
        person = self.lookup(value)
        if person is None:
            raise ValueError("Kies een bestaande persoon uit de personenlijst.")
        if not eligible(person):
            raise PermissionError("Een gast of inactieve persoon krijgt geen gezichtsprofiel.")
        return person

    def binding(self, member_id: str | None, label: str) -> dict[str, Any] | None:
        return native_text().face_binding(self.ids, self.names, member_id, label)

    def profiles(self, conn: sqlite3.Connection) -> tuple[EnrolledFaceProfile, ...]:
        """Keep legacy schema and float32 bounds, but rank by person ID, not display name."""
        return tuple(self.iter_profiles(conn))

    def iter_profiles(self, conn: sqlite3.Connection) -> Iterator[EnrolledFaceProfile]:
        """Do not retain a second copy of all stored vectors alongside normalized profiles."""
        has_ids = any(row[1] == "member_id" for row in conn.execute("PRAGMA table_info(faces)"))
        rows = conn.execute(
            "SELECT person, vec, quality, " + ("member_id" if has_ids else "NULL") +
            " FROM faces WHERE backend='arcface' AND coalesce(active,1)!=0 ORDER BY id LIMIT 4097"
        )
        for index, (label, blob, quality, member_id) in enumerate(rows):
            if index >= 4096:
                raise ValueError("enrolled profile set exceeds the reader bound")
            person = self.binding(member_id, label)
            if person is not None:
                yield EnrolledFaceProfile.from_blob(person["member_id"], blob, quality)

    def observation(self, detection: dict[str, Any], profiles: tuple[EnrolledFaceProfile, ...],
                    *, allow_exact_vector: bool = False) -> dict[str, Any]:
        return native_text().face_project(self, detection, profiles, allow_exact_vector)

    def match(self, detection: dict[str, Any], profiles: tuple[EnrolledFaceProfile, ...]) -> dict[str, Any]:
        return native_text().face_bound_match(self, detection, profiles)


def single_correction_face(faces: list[dict[str, Any]]) -> tuple[dict[str, Any], float]:
    """Never infer which person the owner meant from size or existing candidates."""
    return native_text().face_correction(faces)
