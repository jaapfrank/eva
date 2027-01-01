"""Fase 4B — Multi-Frame Face Tracklet Fusion, Local Speaker Biometrics, Visitor Anti-Spam & Bystander Privacy Shield.

 Core guarantees:
1. Candidate presence only (`biometric_candidate_not_authentication`): never mints authority or bypasses owner gates.
2. Household boundary strictly honors active `gezinshoofd` / `gezin` members from `HouseholdHeadSettings`;
   non-resident labels (neighbors, extended family, guests) are classified as
   `non_household_acquaintance` and immediately activate the Bystander Privacy Shield.
3. Zero "Wie is dit?" spam: fleeting or blurry unknown faces are ignored; only sharp, frontal, lingering
   visitors (>= 3 sharp frames and >= 4.0s dwell) appear quietly on the bounded Visitor Review card,
   retaining zero images and zero face embeddings.
4. Local Rust CPU 64-D Mel-cepstral + prosodic voiceprint engine (plus 192-D ECAPA-TDNN vector
   compatibility) stored atomically (`0o600`) with zero cloud storage and zero vector disclosure.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
from importlib import import_module
import json
import os
from pathlib import Path
import secrets
import threading
from typing import Any, Iterator

from eva.application.task_runtime import engine
from eva.data_paths import runtime_data_dir
from eva.adapters.local_tokenizer import native_text
from eva.application.household_head_settings import (
    HouseholdHeadSettings, _household_lock, _iso, _parse_iso_offset as _parse_iso,
)
from eva.contracts.holostage import BiometricFrameFaceInput, VisitorClassification, VisitorReviewEntry

FACE_EVIDENCE_KIND = "face_tracklet_candidate_not_authentication"
VOICE_EVIDENCE_KIND = "voice_similarity_candidate_not_authentication"

MAX_VISITOR_CARDS = 24
VISITOR_COOLDOWN_SECONDS = 900.0
SHIELD_HOLD_SECONDS = 25.0

MAX_PCM_BYTES = 320_000  # 10 seconds at 16 kHz mono s16le
PCM_SAMPLE_RATE = 16_000
ECAPA_VOICEPRINT_DIM = 192
MIN_SPEECH_PCM_BYTES = 8_000  # 0.25s @ 16 kHz mono s16le of Silero-confirmed speech


def _biometrics() -> Any:
    """Load on demand so installer tools can import this module before setup."""
    module = import_module("eva_text_rs")
    if getattr(module, "BIOMETRICS_VERSION", None) != 1:
        raise RuntimeError("Missing or incompatible speaker biometrics runtime")
    return module


def _utc_now(now: datetime | None = None) -> datetime:
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    return current.astimezone(UTC)


def _atomic_write_json_0600(directory: Path, prefix: str, target: Path, payload: dict[str, Any]) -> None:
    tmp = directory / f"{prefix}.tmp.{os.getpid()}.{secrets.token_hex(6)}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(tmp), flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        remaining = memoryview(json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8"))
        while remaining:
            written = os.write(fd, remaining)
            if written <= 0:
                raise OSError("incomplete biometric state write")
            remaining = remaining[written:]
        os.fsync(fd)
    except Exception:
        os.close(fd)
        try:
            os.unlink(str(tmp))
        except OSError:
            pass
        raise
    else:
        os.close(fd)
    try:
        os.replace(str(tmp), str(target))
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def _normalize_vector(values: list[float] | tuple[float, ...], expected_dim: int) -> tuple[float, ...]:
    if not isinstance(values, (list, tuple)) or len(values) != expected_dim:
        raise ValueError(f"voiceprint vector must contain {expected_dim} finite floats")
    return _biometrics().speaker_embedding(values)[1]


_ONNX_ECAPA_LOCK = threading.Lock()
_ONNX_ECAPA_SESSION: Any | None = None
_ONNX_ECAPA_PROBED_PATH: str | None = None


def extract_ecapa192_onnx_if_available(pcm_bytes: bytes) -> tuple[float, ...] | None:
    """Extract a 192-D neural ECAPA-TDNN speaker embedding via local ONNX Runtime when a model file is present."""
    global _ONNX_ECAPA_SESSION, _ONNX_ECAPA_PROBED_PATH
    if not isinstance(pcm_bytes, (bytes, bytearray)) or len(pcm_bytes) < 6400 or len(pcm_bytes) % 2 != 0:
        return None
    model_path_raw = os.environ.get("EVA_SPEAKER_ONNX_MODEL", "").strip()
    if not model_path_raw:
        default_cand = (runtime_data_dir() / "models" / "ecapa_tdnn_192.onnx")
        if default_cand.is_file():
            model_path_raw = str(default_cand)
    if not model_path_raw or not Path(model_path_raw).is_file():
        return None
    with _ONNX_ECAPA_LOCK:
        if _ONNX_ECAPA_SESSION is None or _ONNX_ECAPA_PROBED_PATH != model_path_raw:
            try:
                import onnxruntime as ort  # type: ignore[import-not-found]

                opts = ort.SessionOptions()
                opts.intra_op_num_threads = 2
                opts.inter_op_num_threads = 1
                _ONNX_ECAPA_SESSION = ort.InferenceSession(
                    model_path_raw, sess_options=opts, providers=["CPUExecutionProvider"]
                )
                _ONNX_ECAPA_PROBED_PATH = model_path_raw
            except Exception:
                _ONNX_ECAPA_SESSION = None
                _ONNX_ECAPA_PROBED_PATH = model_path_raw
                return None
        sess = _ONNX_ECAPA_SESSION
    if sess is None:
        return None
    try:
        import numpy as np  # type: ignore[import-not-found]

        wav = np.frombuffer(pcm_bytes, dtype="<i2").astype(np.float32) / 32768.0
        peak = float(np.max(np.abs(wav)))
        if peak < 0.01:
            return None
        wav = (wav / peak).reshape(1, -1)
        in_name = sess.get_inputs()[0].name
        out = sess.run(None, {in_name: wav})[0]
        flat = [float(x) for x in np.asarray(out).reshape(-1)]
        if len(flat) == ECAPA_VOICEPRINT_DIM:
            return _normalize_vector(flat, ECAPA_VOICEPRINT_DIM)
    except Exception:
        return None
    return None


def _validate_pcm(pcm: bytes | bytearray) -> None:
    if not isinstance(pcm, (bytes, bytearray)) or len(pcm) < 6400:
        raise ValueError("Spraakfragment is te kort (minimaal 0,2s 16 kHz PCM vereist)")
    if len(pcm) > MAX_PCM_BYTES or len(pcm) % 2:
        raise ValueError("Ongeldige PCM-framegrootte voor lokale stemanalyse")


def extract_pcm16_voiceprint(pcm_bytes: bytes | bytearray) -> tuple[tuple[float, ...], dict[str, Any]]:
    """Extract a gain-invariant 64-D Mel-cepstral + prosodic voiceprint from 16 kHz mono s16le PCM."""
    _validate_pcm(pcm_bytes)
    values = _biometrics().voiceprint(bytes(pcm_bytes))
    # Keep the original decimal rounding used in stored enrollments and pitch gates.
    return tuple(values[:64]), {
        "voiced_frames": int(values[64]),
        "pitched_frames": int(values[65]),
        "f0_median_hz": round(values[66], 1) if values[65] else None,
        "voicing_ratio": round(values[67], 3),
        "rms_mean": round(values[68], 1),
    }


def _speaker_sample(pcm: bytes, directory: Path) -> tuple[bytes, float | None]:
    """Use the same current utterance for enrollment and matching, including gain."""
    try:
        from eva.operations.sherpa_speaker_bridge import extract_sherpa_vad_speech_pcm

        speech = extract_sherpa_vad_speech_pcm(pcm, biometric_dir=directory)
    except Exception:
        speech = None
    if speech is None:
        return pcm, None
    seconds = len(speech) / (PCM_SAMPLE_RATE * 2)
    if len(speech) < MIN_SPEECH_PCM_BYTES:
        return b"", seconds
    try:
        from eva.operations.sherpa_speaker_bridge import normalize_pcm16_loudness

        return normalize_pcm16_loudness(speech, target_rms=4200.0, max_gain=5.0), seconds
    except Exception:
        return speech, seconds


class LocalSpeakerBiometrics:
    """Atomic `0o600` local speaker voiceprint store strictly for active household members."""

    def __init__(self, directory: Path | str, household_settings: HouseholdHeadSettings) -> None:
        self.directory = Path(directory)
        self.household_settings = household_settings
        self.state_file = self.directory / "biometric-voiceprints.json"
        self.lock_file = self.directory / ".biometric-voiceprints.lock"

    def _locked(self):
        return _household_lock(self.directory, self.lock_file)

    def _active_household_map(self, now: datetime) -> dict[str, dict[str, Any]]:
        return self._active_members(self.household_settings.status(now=now))

    @staticmethod
    def _active_members(st: dict[str, Any]) -> dict[str, dict[str, Any]]:
        return engine().presence_members(st)

    def _snapshot_unlocked(self) -> bytes:
        if not self.state_file.is_file():
            return b""
        try:
            return self.state_file.read_bytes()
        except OSError:
            return b""

    def _read_unlocked(self) -> dict[str, Any]:
        if not self.state_file.is_file():
            return {"contract": "EvaLocalVoiceprints/v1", "profiles": {}}
        return self._decode_snapshot()

    def _decode_snapshot(self, data: bytes | None = None) -> dict[str, Any]:
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8") if data is None else data.decode("utf-8"))
            if isinstance(raw, dict) and raw.get("contract") == "EvaLocalVoiceprints/v1":
                return raw
        except Exception:
            pass
        return {"contract": "EvaLocalVoiceprints/v1", "profiles": {}}

    def _write_unlocked(self, data: dict[str, Any]) -> None:
        _atomic_write_json_0600(self.directory, ".biometric-voiceprints", self.state_file, data)

    def enroll_pcm(self, *, member_id: str, pcm_bytes: bytes, now: datetime | None = None) -> dict[str, Any]:
        ts = _utc_now(now)
        allowed = self._active_household_map(ts)
        if member_id not in allowed:
            raise PermissionError("Steminscriptie is uitsluitend toegestaan voor actieve gezinsleden")
        if not isinstance(pcm_bytes, (bytes, bytearray)) or not 6400 <= len(pcm_bytes) <= MAX_PCM_BYTES or len(pcm_bytes) % 2:
            raise ValueError("Ongeldige PCM-framegrootte voor lokale stemanalyse")
        pcm_bytes, _ = _speaker_sample(bytes(pcm_bytes), self.directory)
        if not pcm_bytes:
            raise ValueError("Onvoldoende spraak voor steminscriptie")
        vec, meta = extract_pcm16_voiceprint(pcm_bytes)
        updates = [("dsp64", vec, meta)]
        for vector, space in self._neural_features(pcm_bytes, None):
            source = "ecapa192_onnx" if space == "ecapa192" else space
            updates.append((space, vector, {**meta, "source": source}))
        return self._enroll(member_id, updates, ts, now, allowed[member_id])

    @contextmanager
    def _enrollment_members(self, now: datetime | None) -> Iterator[dict[str, dict[str, Any]]]:
        # Lock order: voiceprints, then household. Do not call status() while
        # holding the household lock: it would acquire the same lock again.
        settings = self.household_settings
        if isinstance(settings, HouseholdHeadSettings):
            with settings._locked():
                yield self._active_members(settings._read_unlocked(_utc_now(now)))
        else:
            yield self._active_household_map(_utc_now(now))

    def _enroll(
        self, member_id: str,
        updates: list[tuple[str, tuple[float, ...], dict[str, Any]]],
        timestamp: datetime, now: datetime | None, member: dict[str, Any],
    ) -> dict[str, Any]:
        # Run expensive inference outside the lock. Commit the entire utterance
        # only after the final membership check, never one space at a time.
        with self._locked():
            state = self._enrollment_state()
            identity = ("principal_id", "principal_binding_id", "role", "display_name")
            expected = tuple(member.get(key) for key in identity)
            display = str(member["display_name"])
            result = engine().presence_enroll(
                _biometrics(), state, member_id, display, updates, _iso(timestamp))
            with self._enrollment_members(now) as current:
                final = current.get(member_id)
                if final is None or tuple(final.get(key) for key in identity) != expected:
                    raise PermissionError("Steminscriptie is uitsluitend toegestaan voor actieve gezinsleden")
                self._write_unlocked(state)
            return result

    def _enrollment_state(self) -> dict[str, Any]:
        # Recognition can abstain on unreadable data. Enrollment must never
        # overwrite that file with a new, empty household.
        if not self.state_file.is_file():
            return {"contract": "EvaLocalVoiceprints/v1", "profiles": {}}
        def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            value = dict(pairs)
            if len(value) != len(pairs):
                raise ValueError("Dubbele sleutel in stemprofielen")
            return value

        state = json.loads(self.state_file.read_text(encoding="utf-8"), object_pairs_hook=unique)
        if (not isinstance(state, dict) or state.get("contract") != "EvaLocalVoiceprints/v1"
                or not isinstance(state.get("profiles"), dict)):
            raise ValueError("Ongeldig bestand met stemprofielen")
        return state

    def enroll_embedding(
        self, *, member_id: str, embedding: list[float] | tuple[float, ...], now: datetime | None = None
    ) -> dict[str, Any]:
        ts = _utc_now(now)
        allowed = self._active_household_map(ts)
        if member_id not in allowed:
            raise PermissionError("Steminscriptie is uitsluitend toegestaan voor actieve gezinsleden")
        space, vec = _biometrics().speaker_embedding(embedding, enrolling=True)
        return self._enroll(member_id, [(space, vec, {"source": space})], ts, now, allowed[member_id])

    def delete_voiceprint(self, member_id: str) -> bool:
        with self._locked():
            state = self._read_unlocked()
            profiles = dict(state.get("profiles") or {})
            if member_id not in profiles:
                return False
            profiles.pop(member_id, None)
            state["profiles"] = profiles
            self._write_unlocked(state)
            return True

    def _active_spaces(self, ts: datetime) -> set[str] | None:
        allowed = self._active_household_map(ts)
        if not self.state_file.is_file():
            return set()
        with self._locked():
            snapshot = self._snapshot_unlocked()
        names = _biometrics().speaker_spaces(snapshot, json.dumps(tuple(allowed)).encode("ascii"))
        return set(names) if names is not None else None

    def prepare_models(self) -> None:
        spaces = self._active_spaces(_utc_now(None))
        if spaces:
            from eva.operations.sherpa_speaker_bridge import prepare_speech_models

            prepare_speech_models(self.directory, spaces)

    def match_pcm(self, pcm_bytes: bytes, *, now: datetime | None = None) -> dict[str, Any]:
        ts = _utc_now(now)
        _validate_pcm(pcm_bytes)
        spaces = self._active_spaces(ts)
        if spaces is None:
            return {"status": "unknown_voice", "evidence_kind": VOICE_EVIDENCE_KIND}
        if not spaces:
            return {"status": "unconfigured", "evidence_kind": VOICE_EVIDENCE_KIND}

        sample, seconds = _speaker_sample(bytes(pcm_bytes), self.directory)
        meta = {}
        vec = None
        if sample or seconds is None:
            try:
                vec, meta = extract_pcm16_voiceprint(sample)
            except ValueError:
                pass  # The signal gate distinguishes confirmed whispers from silence.
        voiced = int(meta.get("voiced_frames") or 0)
        pitched = int(meta.get("pitched_frames") or 0)
        rejected = _biometrics().speaker_signal(
            bool(sample), seconds, voiced if vec is not None else None, pitched,
            float(meta.get("voicing_ratio") or 0.0),
        )
        if rejected is not None:
            return rejected
        if vec is None:
            raise RuntimeError("Missing speaker features after signal gate")
        pitch = meta.get("f0_median_hz")
        observed = float(pitch) if isinstance(pitch, (int, float)) and pitched >= 3 else None
        # Try only enrolled models. Each scorer refreshes consent and references;
        # only an unconfigured model permits moving on to another one.
        for vector, space in self._neural_features(sample, spaces):
            result = self._match_vector(vector, space=space, now=ts, observed_f0_hz=observed,
                                        require_f0=True, dsp_vector=vec, require_support=True)
            if result.get("status") != "unconfigured":
                break
        else:
            result = self._match_vector(vec, space="dsp64", now=ts, observed_f0_hz=observed,
                                        require_f0=True, live_pcm=sample)
        result["voiced_frames"] = voiced
        if observed is not None:
            result["f0_median_hz"] = round(observed, 1)
        return result

    def _neural_features(self, sample: bytes, spaces: set[str] | None) -> Iterator[tuple[tuple[float, ...], str]]:
        if spaces is None or any(name.startswith("sherpa") for name in spaces):
            try:
                from eva.operations.sherpa_speaker_bridge import extract_sherpa_speaker_embedding

                hit = extract_sherpa_speaker_embedding(sample, biometric_dir=self.directory, enrolled_spaces=spaces)
            except Exception:
                hit = None
            if hit is not None:
                yield hit
        if spaces is None or "ecapa192" in spaces:
            vector = extract_ecapa192_onnx_if_available(sample)
            if vector is not None:
                yield vector, "ecapa192"

    def match_embedding(
        self, embedding: list[float] | tuple[float, ...], *, now: datetime | None = None
    ) -> dict[str, Any]:
        ts = _utc_now(now)
        space, vec = _biometrics().speaker_embedding(embedding, enrolling=False)
        return self._match_vector(vec, space=space, now=ts)

    @staticmethod
    def _native_result(hit: tuple[int, float, float], active: tuple[str, ...],
                       allowed: dict[str, dict[str, Any]], space: str) -> dict[str, Any]:
        return _biometrics().speaker_result(hit, active, allowed, space)

    def _match_vector(
        self,
        vec: tuple[float, ...],
        *,
        space: str,
        now: datetime,
        observed_f0_hz: float | None = None,
        require_f0: bool = False,
        live_pcm: bytes | None = None,
        dsp_vector: tuple[float, ...] | None = None,
        require_support: bool = False,
    ) -> dict[str, Any]:
        # Re-read both membership and the enrolled snapshot after inference.
        # A stale pre-inference list must never supply an identity.
        allowed = self._active_household_map(now)
        if not self.state_file.is_file():
            return {"status": "unconfigured", "evidence_kind": VOICE_EVIDENCE_KIND}
        with self._locked():
            snapshot = self._snapshot_unlocked()
        active = tuple(allowed)
        pitch = observed_f0_hz if observed_f0_hz is not None and 65 <= observed_f0_hz <= 380 else 0.0
        mode = 3 if require_support else int(require_f0)
        hit = _biometrics().speaker_score(
            snapshot, json.dumps(active).encode("ascii"), space, vec, pitch, mode, dsp_vector, live_pcm,
        )
        if hit is None:
            # A damaged paired enrollment cannot silently become neural-only.
            if require_f0 or require_support or live_pcm is not None:
                return {"status": "unknown_voice", "evidence_kind": VOICE_EVIDENCE_KIND}
            raise ValueError("Ongeldig stemprofiel")
        return self._native_result(hit, active, allowed, space)

    def status_summary(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Public status summary without disclosing any stored voiceprint vectors."""
        ts = _utc_now(now)
        allowed = self._active_household_map(ts)
        snapshot = b""
        if self.state_file.is_file():
            with self._locked():
                snapshot = self._snapshot_unlocked()
        stats = _biometrics().speaker_profile_stats(snapshot, tuple(allowed)) if snapshot else {}
        return engine().presence_summary(allowed, stats, VOICE_EVIDENCE_KIND)


class BiometricPresenceFusion:
    """Multi-frame camera tracklet fuser, quiet visitor ledger, speaker matcher & bystander privacy shield."""

    def __init__(self, directory: Path | str, household_settings: HouseholdHeadSettings) -> None:
        self.directory = Path(directory)
        self.household_settings = household_settings
        self.speaker = LocalSpeakerBiometrics(self.directory, household_settings)
        self.visitor_file = self.directory / "holostage-visitors.json"
        self.visitor_lock_file = self.directory / ".holostage-visitors.lock"

        self._mem_lock = threading.Lock()
        self._tracklets = native_text().DisplayTracks()
        self._last_household_candidate: dict[str, Any] | None = None
        self._last_household_seen_at: datetime | None = None
        self._shield_until: datetime | None = None
        self._shield_reason: str = ""
        self._manual_shield_lock: bool = False
        self._gaze_engaged_until: datetime | None = None

    def _visitor_locked(self):
        return _household_lock(self.directory, self.visitor_lock_file)

    def observe_camera_frame(
        self,
        *,
        source_id: str,
        room_id: str = "woonkamer",
        faces: list[BiometricFrameFaceInput | dict[str, Any]],
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Fuse multi-frame face detections, update quiet visitor ledger & trigger Bystander Privacy Shield."""
        ts = _utc_now(now)
        parsed_faces = [
            f if isinstance(f, BiometricFrameFaceInput) else BiometricFrameFaceInput.model_validate(f)
            for f in faces[:8]
        ]

        # Read the active directory at most once per frame, outside the in-memory lock.
        known = any(f.status == "known_candidate" and f.person_label for f in parsed_faces)
        status = self.household_settings.status(now=ts) if known else {}
        with self._mem_lock:
            visitor = engine().presence_visual(
                self, parsed_faces, source_id or "", room_id or "", ts, _iso(ts), status,
                FACE_EVIDENCE_KIND, SHIELD_HOLD_SECONDS)

        if visitor is not None:
            with self._visitor_locked():
                rows = self._read_visitors_unlocked()
                native_text().display_visitor(
                    rows, visitor, _iso(ts), ts.timestamp(), _parse_iso, VisitorReviewEntry, VISITOR_COOLDOWN_SECONDS,
                )
                self._write_visitors_unlocked(rows)
        return self.snapshot(now=ts)

    def observe_voice_pcm(self, pcm_bytes: bytes, *, now: datetime | None = None) -> dict[str, Any]:
        ts = _utc_now(now)
        return self.apply_voice_match(self.speaker.match_pcm(pcm_bytes, now=ts), now=ts)

    def apply_voice_match(self, match: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
        """Apply one locally verified observation without re-running inference under the live lock."""
        ts = _utc_now(now)
        with self._mem_lock:
            engine().presence_voice(self, match, ts, VOICE_EVIDENCE_KIND, SHIELD_HOLD_SECONDS)
        return match

    def set_manual_privacy_shield(self, locked: bool, *, now: datetime | None = None) -> dict[str, Any]:
        ts = _utc_now(now)
        with self._mem_lock:
            engine().presence_shield(self, ts, bool(locked))
        return self.snapshot(now=ts)

    def _read_visitors_unlocked(self) -> list[dict[str, Any]]:
        if not self.visitor_file.is_file():
            return []
        try:
            raw = json.loads(self.visitor_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("visitors"), list):
                return [v for v in raw["visitors"] if isinstance(v, dict)]
        except Exception:
            pass
        return []

    def _write_visitors_unlocked(self, rows: list[dict[str, Any]]) -> None:
        bounded = native_text().display_visitors(rows, MAX_VISITOR_CARDS)
        _atomic_write_json_0600(
            self.directory,
            ".holostage-visitors",
            self.visitor_file,
            {"contract": "EvaVisitorReviewLedger/v1", "visitors": bounded},
        )

    def classify_visitor(
        self,
        *,
        visitor_id: str,
        classification: VisitorClassification,
        note_nl: str = "",
    ) -> list[dict[str, Any]]:
        with self._visitor_locked():
            out = engine().presence_classify(
                self._read_visitors_unlocked(), visitor_id, classification, note_nl or "", VisitorReviewEntry)
            self._write_visitors_unlocked(out)
            return out

    def list_visitors(self) -> list[dict[str, Any]]:
        if not self.visitor_file.is_file():
            return []
        with self._visitor_locked():
            return self._read_visitors_unlocked()

    def is_privacy_shield_active(self, *, now: datetime | None = None) -> tuple[bool, str]:
        ts = _utc_now(now)
        with self._mem_lock:
            return engine().presence_shield(self, ts, None)

    def snapshot(self, *, now: datetime | None = None) -> dict[str, Any]:
        ts = _utc_now(now)
        # Disk access must not delay a newly arriving shield signal. Recheck
        # privacy with the candidate and visitor list in one critical section.
        visitors = [] if self.is_privacy_shield_active(now=ts)[0] else self.list_visitors()
        summary = self.speaker.status_summary(now=ts)
        with self._mem_lock:
            return engine().presence_snapshot(self, ts, _iso(ts), summary, visitors)


__all__ = [
    "BiometricPresenceFusion",
    "FACE_EVIDENCE_KIND",
    "LocalSpeakerBiometrics",
    "VOICE_EVIDENCE_KIND",
    "extract_pcm16_voiceprint",
]
