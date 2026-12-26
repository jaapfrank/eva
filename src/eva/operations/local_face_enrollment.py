"""0600 SQLite `faces.db` enrollment & recognition store against `PersonDirectory` (#191)."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
import os
from pathlib import Path
import re
import secrets
import sqlite3
import struct
import threading
from typing import Any

from eva.adapters.connectors.local_face_identity import EnrolledFaceProfile
from eva.operations.camera_identity import confirmed
from eva.operations.face_profile_binding import FaceDirectory, eligible, single_correction_face
from eva.application.household_head_settings import HouseholdHeadSettings
from eva.data_paths import model_provider_dir
from eva.operations.local_arcface_onnx import (
    LocalArcFaceEngine,
    PINNED_MODEL_HASHES,
    RecognitionUnavailable,
    get_shared_arcface_engine,
    resolve_pinned_buffalo_models,
)


class VisitorConflict(ValueError):
    """The proposed visitor would compete with an existing face profile."""


class LocalFaceEnrollmentStore:
    """Manages `0o600` `faces.db` enrollment & local camera face matching against `PersonDirectory`."""

    def __init__(
        self,
        directory: Path | str | None = None,
        *,
        household_settings: HouseholdHeadSettings | None = None,
        model_root: Path | str | None = None,
    ) -> None:
        self.directory = Path(directory) if directory is not None else model_provider_dir()
        self.db_path = self.directory / "faces.db"
        self.household_settings = household_settings or HouseholdHeadSettings(self.directory)
        self.model_root = model_root
        self._write_lock = threading.Lock()

    def _chmod_db_files(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            p = Path(f"{self.db_path}{suffix}")
            if not p.is_symlink() and p.is_file():
                try:
                    os.chmod(p, 0o600)
                except OSError:
                    pass

    def _ensure_schema(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(self.db_path), flags, 0o600)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        with closing(sqlite3.connect(self.db_path, timeout=5.0)) as conn, conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS faces ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "person TEXT NOT NULL, "
                "vec BLOB NOT NULL, "
                "quality REAL, "
                "backend TEXT NOT NULL DEFAULT 'arcface', "
                "active INTEGER NOT NULL DEFAULT 1, "
                "member_id TEXT, "
                "created_at TEXT)"
            )
            cols = {r[1] for r in conn.execute("PRAGMA table_info(faces)").fetchall()}
            if "member_id" not in cols:
                conn.execute("ALTER TABLE faces ADD COLUMN member_id TEXT")
            if "created_at" not in cols:
                conn.execute("ALTER TABLE faces ADD COLUMN created_at TEXT")
            conn.commit()
        self._chmod_db_files()

    def resolve_or_create_person(self, person_or_member_id: str, *, default_role: str = "bekende") -> dict[str, Any]:
        if (default_role or "").strip().lower() == "gast":
            raise PermissionError("Tijdelijke gasten worden niet biometrisch opgeslagen")
        clean = " ".join((person_or_member_id or "").split())
        if not clean or len(clean) > 64:
            raise ValueError("Geef een naam of persoons-ID op voor gezichtsherkenning")
        directory = FaceDirectory(self.household_settings.status())
        if directory.lookup(clean) is not None:
            return directory.require(clean)
        role_norm = default_role if default_role in {"gezin", "familie_extern", "bekende"} else "bekende"
        updated = self.household_settings.update_member_or_invite(
            action="upsert_member",
            target="",
            role=role_norm,  # type: ignore[arg-type]
            display_name=clean,
            notes="Gezicht lokaal geregistreerd",
        )
        return FaceDirectory(updated).require(clean)

    def enroll_correction(self, image_bytes: bytes, *, person_or_member_id: str,
                          revalidate: Callable[[], None] | None = None) -> dict[str, Any]:
        """Only for an owner-confirmed reply to this exact photo, never a recognition hint."""
        member = FaceDirectory(self.household_settings.status()).require(person_or_member_id)
        if not isinstance(image_bytes, bytes) or not image_bytes:
            raise ValueError("De oorspronkelijke foto ontbreekt.")
        engine = get_shared_arcface_engine(self.model_root)
        if engine is None:
            raise RuntimeError("De lokale gezichtsmodellen zijn niet beschikbaar.")
        face, quality = single_correction_face(engine.extract_faces(image_bytes, det_thresh=0.50, max_faces=8))
        if revalidate is not None:
            revalidate()
        return self._store_sample(member, face["embedding"], quality, correction=face, revalidate=revalidate)

    def enroll_new_visitor(self, image_bytes: bytes, *, display_name: str,
                          revalidate: Callable[[], None] | None = None,
                          validate_new_member: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
        """Only after explicit owner confirmation for a single verified Telegram photo."""
        if not image_bytes or FaceDirectory(self.household_settings.status()).lookup(display_name):
            raise ValueError("Kies een nieuw, eenduidig bezoekersprofiel.")
        engine = get_shared_arcface_engine(self.model_root)
        if engine is None:
            raise RuntimeError("De lokale gezichtsmodellen zijn niet beschikbaar.")
        face, quality = single_correction_face(engine.extract_faces(image_bytes, det_thresh=0.50, max_faces=8))
        if revalidate is not None:
            revalidate()
        # Test recognition before creating a person. An ambiguous existing
        # match can be reported as unknown, so evaluate the proposed margin too.
        status = self.household_settings.status()
        pending = {"member_id": "pending-visitor-" + secrets.token_hex(16), "role": "bekende",
                   "display_name": display_name, "status": "active"}
        directory = FaceDirectory(status)
        profiles = self._profiles(directory)
        preview = FaceDirectory({"members": [*status["members"], pending]})
        candidate = EnrolledFaceProfile(pending["member_id"], tuple(face["embedding"]), quality)
        check = confirmed([preview.observation(face, (*profiles, candidate))])
        if (confirmed([directory.observation(face, profiles)]) or not check
                or check.get("member_id") != pending["member_id"]):
            raise VisitorConflict("Dit gezicht is niet uniek.")
        return self._store_sample(pending, face["embedding"], quality, correction=face,
                                  allow_reassignment=False, revalidate=revalidate, new_visitor=True,
                                  validate_new_member=validate_new_member)

    def enroll_embedding(
        self,
        *,
        person_or_member_id: str,
        embedding: list[float] | tuple[float, ...],
        quality: float = 0.85,
        default_role: str = "bekende",
    ) -> dict[str, Any]:
        member = self.resolve_or_create_person(person_or_member_id, default_role=default_role)
        return self._store_sample(member, embedding, quality)

    def _store_sample(
        self, member: dict[str, Any], embedding: list[float] | tuple[float, ...], quality: float,
        *, correction: dict[str, Any] | None = None, allow_reassignment: bool = True,
        revalidate: Callable[[], None] | None = None, new_visitor: bool = False,
        validate_new_member: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        profile = EnrolledFaceProfile(str(member["display_name"]), tuple(embedding), float(quality))
        blob = struct.pack("<512f", *profile.vector)
        member_id = str(member["member_id"])
        now_iso = datetime.now(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._write_lock:
            self._ensure_schema()
            with closing(sqlite3.connect(self.db_path, timeout=5.0)) as conn, conn:
                # Serialize across stores and workers before testing for the exact float32 copy.
                conn.execute("BEGIN IMMEDIATE")
                status = self.household_settings.status()
                if new_visitor:
                    if correction is None or allow_reassignment or FaceDirectory(status).lookup(member["display_name"]):
                        raise VisitorConflict("De naam is inmiddels in gebruik.")
                    # Prove the tentative sample under the SQLite write lock before
                    # creating a person. A rejected sample never creates an empty profile.
                    status = {"members": [*status["members"], member]}
                directory = FaceDirectory(status)
                current = directory.lookup(member_id, id_only=True)
                if (not current or not eligible(current) or any(
                        current.get(k) != member.get(k) for k in (
                            "member_id", "principal_id", "principal_binding_id", "display_name", "role"))):
                    raise PermissionError("De gekozen persoon is tijdens de controle gewijzigd.")
                copies = conn.execute(
                    "SELECT id, member_id, person FROM faces WHERE backend='arcface' "
                    "AND coalesce(active,1)!=0 AND vec=? ORDER BY id DESC", (blob,)
                ).fetchall()
                if copies:
                    if (correction is None or not allow_reassignment) and any(
                            directory.binding(mid, label) != current for _, mid, label in copies):
                        raise ValueError("Dit gezicht is al anders geregistreerd. Bevestig eerst de juiste persoon.")
                    sample_id, previous_id, previous_name = copies[0]
                    if previous_id != member_id or previous_name != current["display_name"]:
                        conn.execute("UPDATE faces SET person=?, member_id=?, quality=?, created_at=? WHERE id=?",
                                     (current["display_name"], member_id, quality, now_iso, sample_id))
                    conn.executemany("DELETE FROM faces WHERE id=?", [(i,) for i, _, _ in copies[1:]])
                else:
                    sample_id = conn.execute(
                        "INSERT INTO faces (person, vec, quality, backend, active, member_id, created_at) "
                        "VALUES (?, ?, ?, 'arcface', 1, ?, ?)",
                        (current["display_name"], blob, round(quality, 4), member_id, now_iso),
                    ).lastrowid
                # Preserve the existing per-person bound. A namesake's rows never count toward it.
                rows = conn.execute(
                    "SELECT id FROM faces WHERE backend='arcface' AND coalesce(active,1)!=0 "
                    "AND member_id=? ORDER BY (id=?) DESC,id DESC", (member_id, sample_id)
                ).fetchall()
                conn.executemany("DELETE FROM faces WHERE id=?", rows[12:])
                total_active = min(12, len(rows))
                if correction is not None:
                    # Check the stored float32 profile against all other identities before commit.
                    # Ambiguous recognition rolls back reassignment and duplicate removal together.
                    proof = confirmed([directory.observation(correction, directory.profiles(conn))])
                    if not proof or proof.get("member_id") != member_id:
                        raise ValueError("Ik kan dit gezicht nog niet eenduidig onderscheiden.")
                    # A blocked write or verification may outlive the owner's authority.
                    if revalidate is not None:
                        revalidate()
                    if new_visitor:
                        updated = self.household_settings.update_member_or_invite(
                            action="upsert_member", role="bekende", display_name=member["display_name"],
                            notes="Gezicht lokaal geregistreerd", require_new=True,
                            validate_new_member=validate_new_member)
                        added = FaceDirectory(updated).require(member["display_name"])
                        if (added.get("role") != "bekende" or added.get("display_name") != member["display_name"]
                                or added.get("telegram_user_id") is not None):
                            raise PermissionError("De gekozen naam is al gekoppeld.")
                        conn.execute("UPDATE faces SET member_id=? WHERE id=? AND member_id=?",
                                     (added["member_id"], sample_id, member_id))
                        member, member_id = added, added["member_id"]
            self._chmod_db_files()
        if correction is not None:
            observed = confirmed(self._match_frame([correction])[0])
            if (not observed or observed.get("member_id") != member_id
                    or observed.get("person_label") != member["display_name"]):
                raise RuntimeError("De gecorrigeerde herkenning kon niet worden bevestigd.")
        q_clamped = max(0.0, min(1.0, float(quality)))
        return {
            "ok": True,
            "member_id": str(member["member_id"]),
            "display_name": str(member["display_name"]),
            "role": str(member["role"]),
            "samples": total_active,
            "quality": round(q_clamped, 3),
            "quality_pct": round(q_clamped * 100),
            "quality_ppm": round(q_clamped * 1_000_000),
            "cloud_storage": False,
        }

    def inspect_photo_diagnostics(self, image_bytes: bytes) -> dict[str, int]:
        """Return integer-only image resolution and face detection facts for honest receipts."""
        from eva.operations.protect_highres_capture import image_dimensions

        w, h = image_dimensions(image_bytes)
        diag: dict[str, int] = {
            "image_width_px": w,
            "image_height_px": h,
            "faces_detected": 0,
            "largest_face_area_px": 0,
            "largest_det_score_pct": 0,
        }
        try:
            engine = get_shared_arcface_engine(self.model_root)
            if engine is None or not image_bytes:
                return diag
            faces = engine.extract_faces(image_bytes, det_thresh=0.35, max_faces=4)
            diag["faces_detected"] = len(faces)
            if faces:
                largest = max(faces, key=lambda f: int(f.get("oppervlak") or 0))
                diag["largest_face_area_px"] = max(0, int(largest.get("oppervlak") or 0))
                diag["largest_det_score_pct"] = max(0, min(100, round(float(largest.get("det_score") or 0.0) * 100)))
        except Exception:
            pass
        return diag

    def enroll_photo(
        self,
        *,
        person_or_member_id: str,
        image_bytes: bytes,
        default_role: str = "bekende",
    ) -> dict[str, Any]:
        engine = get_shared_arcface_engine(self.model_root)
        if engine is None:
            raise RuntimeError("Lokale gezichtsmodellen (buffalo_l ONNX) zijn nog niet beschikbaar op deze installatie")
        faces = engine.extract_faces(image_bytes, det_thresh=0.52, max_faces=4)
        valid = [f for f in faces if int(f["oppervlak"]) >= 1100 and float(f["det_score"]) >= 0.55]
        if not valid:
            raise ValueError("Geen scherp gezicht herkend op deze foto — kijk recht in de camera met voldoende licht")
        if len(valid) > 1:
            # A resident standing next to a newcomer: enroll the person Eva does not know yet, but only when
            # the given name is not already one of the recognised people in the photo (never re-label them).
            matched = self.match_detections(valid)
            named = {
                str(m.get(key) or "").casefold()
                for m in matched if m["status"] == "known_candidate" for key in ("person_label", "member_id")
            } - {""}
            wanted = re.sub(r"\s+", " ", (person_or_member_id or "").strip()).casefold()
            biggest = max(int(f["oppervlak"]) for f in valid)
            unnamed = [
                f for f, m in zip(valid, matched)
                if m["status"] != "known_candidate" and int(f["oppervlak"]) >= biggest * 0.35
            ]
            if wanted not in named and len(unnamed) == 1:
                valid = unnamed
        if len(valid) > 1 and int(valid[1]["oppervlak"]) > int(valid[0]["oppervlak"]) * 0.45:
            raise ValueError("Meerdere gezichten zichtbaar op de foto — gebruik een foto met één persoon in beeld")
        chosen = valid[0]
        qual = round(
            min(1.0, 0.45 * float(chosen["det_score"]) + 0.30 * float(chosen["sharpness"]) + 0.25 * float(chosen["frontal_pose"])),
            4,
        )
        res = self.enroll_embedding(
            person_or_member_id=person_or_member_id,
            embedding=chosen["embedding"],
            quality=qual,
            default_role=default_role,
        )
        res["faces_detected"] = len(faces)
        res["largest_face_area_px"] = max(0, int(chosen.get("oppervlak") or 0))
        res["largest_det_score_pct"] = max(0, min(100, round(float(chosen.get("det_score") or 0.0) * 100)))
        return res

    def delete_person_faces(self, person_or_member_id: str) -> int:
        clean = (person_or_member_id or "").strip()
        if not clean or not self.db_path.is_file() or self.db_path.is_symlink():
            return 0
        with self._write_lock:
            directory = FaceDirectory(self.household_settings.status())
            try:
                member = directory.lookup(clean)
            except ValueError:
                return 0  # A duplicate name is not an instruction to erase both people.
            member_id = member["member_id"] if member else clean
            legacy = member["display_name"] if member else clean
            self._ensure_schema()
            with closing(sqlite3.connect(self.db_path, timeout=5.0)) as conn, conn:
                cur = conn.execute(
                    "DELETE FROM faces WHERE member_id=? OR "
                    "(coalesce(member_id,'')='' AND lower(person)=lower(?))",
                    (member_id, legacy if len(directory.names.get(legacy.casefold(), [])) < 2 else ""),
                )
                removed = int(cur.rowcount or 0)
            self._chmod_db_files()
            return removed

    def _profiles(self, directory: FaceDirectory) -> tuple[EnrolledFaceProfile, ...]:
        if not self.db_path.is_file() or self.db_path.is_symlink():
            return ()
        try:
            uri = self.db_path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=2.0)) as conn:
                return directory.profiles(conn)
        except (sqlite3.Error, OSError, TypeError, ValueError):
            return ()

    def status_summary(self) -> dict[str, Any]:
        st = self.household_settings.status()
        counts = Counter(p.person_label for p in self._profiles(FaceDirectory(st)))
        people_out = [
            {
                "member_id": str(m.get("member_id") or ""),
                "display_name": str(m.get("display_name") or ""),
                "role": str(m.get("role") or ""),
                "enrolled": counts.get(str(m.get("member_id") or ""), 0) > 0,
                "sample_count": counts.get(str(m.get("member_id") or ""), 0),
            }
            for m in (st.get("members") or [])
            if isinstance(m, dict) and eligible(m)
        ]
        deps_ok = True
        try:
            import numpy as _np_chk  # type: ignore[import-not-found]
            import onnxruntime as _ort_chk  # type: ignore[import-not-found]
            from PIL import Image as _pil_chk  # type: ignore[import-not-found]

            _ = (_np_chk, _ort_chk, _pil_chk)
        except Exception:
            deps_ok = False
        return {
            "contract": "EvaLocalFaceBiometricsSummary/v1",
            "models_ready": deps_ok and (resolve_pinned_buffalo_models(self.model_root) is not None),
            "cloud_storage": False,
            "total_profiles": sum(counts.values()),
            "people": people_out,
        }

    def match_detections(self, detections: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # Older vector-only callers have no pose or sharpness. Never fabricate
        # these measurements, and require complete measurements for camera input.
        return self._match_frame(detections, allow_exact_vector=True)[0]

    def _match_frame(self, detections: list[dict[str, Any]], *,
                     allow_exact_vector: bool = False) -> tuple[list[dict[str, Any]], bool]:
        directory = FaceDirectory(self.household_settings.status())
        profiles = self._profiles(directory)
        faces = [directory.observation(det, profiles, allow_exact_vector=allow_exact_vector)
                 for det in detections[:8]]
        return faces, bool(profiles)

    def analyze_image_bytes(self, image_bytes: bytes) -> dict[str, Any]:
        engine = get_shared_arcface_engine(self.model_root)
        if engine is None:
            return {"models_ready": False, "faces": []}
        try:
            detections = engine.extract_faces(image_bytes)
        except RecognitionUnavailable:
            return {"models_ready": False, "faces": []}
        faces, _ = self._match_frame(detections)
        return {"models_ready": True, "faces": faces}

    def analyze_image_bytes_with_embeddings(self, image_bytes: bytes) -> dict[str, Any]:
        """Like `analyze_image_bytes`, plus a private `_embedding` per face for the unknown-face ledger.

        Callers must pop `_embedding` immediately; it never leaves the reflex process.
        """
        engine = get_shared_arcface_engine(self.model_root)
        if engine is None:
            return {"models_ready": False, "faces": []}
        try:
            detections = engine.extract_faces(image_bytes)
        except RecognitionUnavailable:
            return {"models_ready": False, "faces": []}
        faces, profiles_ready = self._match_frame(detections)
        for face, det in zip(faces, detections[:8]):
            face["_embedding"] = [float(v) for v in det["embedding"]]
        return {"models_ready": True, "profiles_ready": profiles_ready, "faces": faces}


__all__ = [
    "LocalArcFaceEngine",
    "LocalFaceEnrollmentStore",
    "PINNED_MODEL_HASHES",
    "get_shared_arcface_engine",
    "resolve_pinned_buffalo_models",
]
