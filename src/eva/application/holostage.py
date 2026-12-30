"""Fase 4A & 4C — Eva HoloStage Shared Stage Engine, Scoped Device Grants & Sub-300ms Clause Speech Chunker.

Provides one unified 3D + visual-card stage across:
- Owner Web Cockpit (`cockpit`)
- UniFi Screen wall kiosk with Gaze-to-Talk & hardware AEC (`unifi_screen`)
- Google Cast / Android TV 10-foot receiver (`tv_cast`)
- `Eva Pocket` mobile PWA (`pocket`)

Security & Privacy Invariants:
- Scoped `stg_<256-bit>` device tokens are stored strictly as SHA-256 digests in `0o600` atomic storage.
- Private cards (`household_today`, `visitors_review`, `private_household` spotlights) are redacted
  SERVER-SIDE before serialization whenever `BiometricPresenceFusion.is_privacy_shield_active()` is True
  or when accessed by a non-private ambient stage token (`allow_private_cards_when_alone == False`).
"""

from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime, timedelta
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import threading
from typing import Any, Iterator, Literal

from eva.adapters.local_tokenizer import native_text
from eva.application.task_runtime import engine
from eva.data_paths import core_model_provider_dir
from eva.application.biometric_presence import BiometricPresenceFusion
from eva.application.home_proprioception import HomeProprioceptionManager, is_safe_lan_ipv4
from eva.application.household_head_settings import (
    HouseholdHeadSettings, _clean_text, _ensure_household_dir, _iso, _parse_iso_offset as _parse_iso, _utc_now,
)
from eva.contracts.holostage import (
    ShoppingListItem,
    StageCardKind,
    StageDeviceGrantSummary,
    StageFormFactor,
    StageSpotlightCard,
)

STAGE_TOKEN_PATTERN = re.compile(r"^stg_[A-Za-z0-9_-]{40,48}$")
MAX_SHOPPING_ITEMS = 64
MAX_SPOTLIGHT_CARDS = 8
MAX_DEVICE_GRANTS = 24
VALID_STAGE_CARD_KINDS: tuple[StageCardKind, ...] = (
    "shopping_list",
    "household_today",
    "home_overview",
    "visitors_review",
    "custom_spotlight",
)
PRIVATE_STAGE_CARD_KINDS: frozenset[str] = frozenset({"household_today", "visitors_review"})

def _strip_markdown_for_speech(text: str) -> str:
    return native_text().spoken_text(text)


class SentenceBoundaryChunker:
    """One native speech buffer per streamed reply, shared across channels."""

    def __init__(self, *, first_clause_min_words: int = 5, steady_min_words: int = 9) -> None:
        self._native = native_text().SpeechChunks(
            max(3, first_clause_min_words), max(5, steady_min_words)
        )

    def feed(self, delta: str) -> list[str]:
        return self._native.feed(delta) if delta else []

    def flush(self) -> list[str]:
        return self._native.flush()


class HoloStageManager:
    """Atomic, file-locked (`0o600`) shared visual stage & scoped device pairing manager."""

    _SHARED_BIOMETRICS_LOCK = threading.Lock()
    _SHARED_BIOMETRICS: OrderedDict[str, BiometricPresenceFusion] = OrderedDict()
    _SHARED_VISUAL_CONTEXT: Any = None

    def __init__(
        self,
        directory: Path | str | None = None,
        *,
        household_settings: HouseholdHeadSettings | None = None,
        proprioception: HomeProprioceptionManager | None = None,
    ) -> None:
        base = Path(directory) if directory else core_model_provider_dir()
        self.directory = base
        self.state_file = base / "holostage-state.json"
        self.lock_file = base / ".holostage-state.lock"
        self.household_settings = household_settings or HouseholdHeadSettings(base)
        self.proprioception = proprioception or HomeProprioceptionManager(base)
        key = self._visual_key = str(base.resolve(strict=False))
        with self._SHARED_BIOMETRICS_LOCK:
            if HoloStageManager._SHARED_VISUAL_CONTEXT is None:
                HoloStageManager._SHARED_VISUAL_CONTEXT = engine().StageVisuals()
            bio = self._SHARED_BIOMETRICS.get(key)
            if bio is None:
                bio = BiometricPresenceFusion(base, self.household_settings)
                self._SHARED_BIOMETRICS[key] = bio
                while len(self._SHARED_BIOMETRICS) > 16:
                    self._SHARED_BIOMETRICS.popitem(last=False)
            else:
                self._SHARED_BIOMETRICS.move_to_end(key)
        self.biometrics = bio

    @contextmanager
    def _locked(self) -> Iterator[None]:
        _ensure_household_dir(self.directory)
        fd = os.open(str(self.lock_file), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _default_state(self, now: datetime) -> dict[str, Any]:
        return engine().stage_initial_state(_iso(now))

    def _read_unlocked(self, now: datetime) -> dict[str, Any]:
        if not self.state_file.is_file():
            return self._default_state(now)
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or raw.get("contract") != "EvaHoloStageStore/v1":
                raise ValueError("invalid holostage contract")
        except Exception:
            return self._default_state(now)

        if native_text().expire_stage(raw, now, _parse_iso, VALID_STAGE_CARD_KINDS):
            self._write_unlocked(raw)
        return raw

    def _read_readonly(self, now: datetime) -> dict[str, Any]:
        if not self.state_file.is_file():
            return self._default_state(now)
        with self._locked():
            return self._read_unlocked(now)

    def _write_unlocked(self, state: dict[str, Any]) -> None:
        state["revision"] = int(state.get("revision", 0)) + 1
        tmp = self.directory / f".holostage-state.tmp.{os.getpid()}.{secrets.token_hex(6)}"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(tmp), flags, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(json.dumps(state, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode())
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self.state_file)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    @contextmanager
    def _edit(self, ts: datetime) -> Iterator[dict[str, Any]]:
        with self._locked():
            state = self._read_unlocked(ts)
            yield state
            state["updated_at"] = _iso(ts)
            self._write_unlocked(state)

    @staticmethod
    def _conjure_in_state_unlocked(
        state: dict[str, Any],
        card_kind: StageCardKind,
        *,
        ts: datetime,
        ttl_minutes: int = 15,
    ) -> None:
        clamped = max(1, min(1440, int(ttl_minutes)))
        native_text().stage_conjure(
            state, card_kind, _iso(ts), _iso(ts + timedelta(minutes=clamped)), len(VALID_STAGE_CARD_KINDS)
        )

    def conjure_card(
        self,
        card_kind: StageCardKind,
        *,
        ttl_minutes: int = 15,
        allow_private: bool = True,
        now: datetime | None = None,
    ) -> list[str]:
        if card_kind not in VALID_STAGE_CARD_KINDS:
            raise ValueError("Onbekend podiumkaarttype")
        if card_kind in PRIVATE_STAGE_CARD_KINDS and not allow_private:
            raise PermissionError("Privé-gezinskaart kan niet op een gedeeld of afgeschermd scherm worden getoond")
        ts = _utc_now(now)
        with self._edit(ts) as state:
            self._conjure_in_state_unlocked(state, card_kind, ts=ts, ttl_minutes=ttl_minutes)
            return [str(x["card_kind"]) for x in state["conjured_cards"]]

    def dismiss_conjured_card(
        self,
        card_kind: str | None = None,
        *,
        allow_private: bool = True,
        now: datetime | None = None,
    ) -> list[str]:
        ts = _utc_now(now)
        target = (card_kind or "all").strip()
        with self._edit(ts) as state:
            return native_text().stage_dismiss(state, target, allow_private, PRIVATE_STAGE_CARD_KINDS)

    def record_stage_utterance(
        self,
        *,
        eva_text: str,
        speaker_text: str = "",
        privacy_level: Literal["shared", "private_household"] = "shared",
        ttl_seconds: int = 45,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        ts = _utc_now(now)
        spoken = _strip_markdown_for_speech(eva_text)
        if not spoken:
            return {}
        ttl = max(5, min(300, int(ttl_seconds)))
        utt = engine().stage_utterance(
            secrets.token_hex(6), spoken, speaker_text or "", privacy_level, _iso(ts), _iso(ts + timedelta(seconds=ttl)),
        )
        with self._edit(ts) as state:
            state["live_utterance"] = utt
        return utt

    # --- Shopping List Operations ---
    def add_shopping_item(
        self,
        *,
        label: str,
        quantity: str = "",
        added_by: str = "gezin",
        now: datetime | None = None,
    ) -> ShoppingListItem:
        ts = _utc_now(now)
        clean_label = _clean_text(label, field_name="Boodschap", max_len=120)
        with self._edit(ts) as state:
            item = native_text().stage_shopping_add(
                state, clean_label, quantity or "", added_by or "gezin", _iso(ts), ts,
                MAX_SHOPPING_ITEMS, ShoppingListItem,
            )
            self._conjure_in_state_unlocked(state, "shopping_list", ts=ts)
            return item

    def toggle_or_remove_shopping_item(
        self,
        *,
        target: str,
        action: Literal["toggle", "remove", "clear_checked"],
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        ts = _utc_now(now)
        with self._edit(ts) as state:
            return native_text().stage_shopping_edit(state, target or "", action, _iso(ts), ShoppingListItem)

    def apply_spoken_stage_side_effects(
        self,
        text: str,
        *,
        speaker_name: str = "gezin",
        allow_private: bool = True,
        now: datetime | None = None,
    ) -> list[str]:
        """Fast (<1ms) deterministic stage card update & conjure-on-demand when asked to show/hide cards."""
        if not isinstance(text, str) or not text.strip():
            return []
        return native_text().stage_spoken(self, text, speaker_name, allow_private, _utc_now(now))

    def trigger_stage_animation(
        self,
        *,
        effect: str = "aurora_reveal",
        label_nl: str = "",
        privacy_level: Literal["shared", "private_household"] = "shared",
        ttl_seconds: int = 24,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        ts = _utc_now(now)
        ttl = max(6, min(120, int(ttl_seconds)))
        anim = native_text().stage_animation(
            "anim_" + secrets.token_hex(6), effect, label_nl or "", privacy_level,
            _iso(ts), _iso(ts + timedelta(seconds=ttl)),
        )
        with self._edit(ts) as state:
            state["stage_animation"] = anim
        return anim

    # --- Spotlight Cards ("Op het scherm toveren") ---
    def summon_spotlight_card(
        self,
        *,
        title: str,
        body_nl: str,
        items: list[str] | None = None,
        theme: str = "spotlight",
        privacy_level: Literal["shared", "private_household"] = "shared",
        ttl_minutes: int = 60,
        now: datetime | None = None,
    ) -> StageSpotlightCard:
        ts = _utc_now(now)
        clean_title = _clean_text(title, field_name="Kaarttitel", max_len=96)
        clean_body = _clean_text(body_nl, field_name="Kaartinhoud", max_len=800)
        clean_items = [_clean_text(str(x), field_name="Kaartregel", max_len=140) for x in (items or [])[:16] if str(x).strip()]
        clean_theme = native_text().stage_theme(theme)
        clamped_ttl = max(1, min(1440, int(ttl_minutes)))
        card_id = "card_" + secrets.token_hex(5)
        card = StageSpotlightCard(
            card_id=card_id,
            title=clean_title,
            body_nl=clean_body,
            items=clean_items,
            theme=clean_theme,
            privacy_level=privacy_level,
            created_at=_iso(ts),
            expires_at=_iso(ts + timedelta(minutes=clamped_ttl)),
        )
        with self._edit(ts) as state:
            cards = [c for c in (state.get("spotlights") or []) if isinstance(c, dict)]
            cards.insert(0, card.model_dump(mode="json"))
            state["spotlights"] = cards[:MAX_SPOTLIGHT_CARDS]
            self._conjure_in_state_unlocked(state, "custom_spotlight", ts=ts, ttl_minutes=clamped_ttl)
        return card

    def dismiss_spotlight_card(
        self, card_id: str, *, allow_private: bool = True, now: datetime | None = None
    ) -> None:
        ts = _utc_now(now)
        with self._edit(ts) as state:
            native_text().stage_hide_spotlight(state, card_id, allow_private)

    # --- Scoped Stage Device Pairing Tokens (Chromecast / UniFi Screen / Eva Pocket) ---
    def active_device_grants(self, *, now: datetime | None = None) -> list[dict[str, Any]]:
        """Read the same redacted owner grants without building cards or scanning devices."""
        ts = _utc_now(now)
        raw = self._read_readonly(ts)
        if self.biometrics.is_privacy_shield_active(now=ts)[0]:
            self.clear_ephemeral_visual_context()
        grants = native_text().stage_grants(raw, MAX_DEVICE_GRANTS, StageDeviceGrantSummary)
        return [dict(grant) for grant in grants if grant.get("status") == "active"]

    def issue_device_token(
        self,
        *,
        label: str,
        form_factor: StageFormFactor,
        room_id: str = "woonkamer",
        allow_private_cards_when_alone: bool = False,
        allow_owner_voice: bool = False,
        ttl_hours: int = 720,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        ts = _utc_now(now)
        clean_label = _clean_text(label, field_name="Schermnaam", max_len=80)
        hours = max(1, min(2160, int(ttl_hours)))
        raw_token = "stg_" + secrets.token_urlsafe(32)
        record = engine().stage_grant(
            hashlib.sha256(raw_token.encode("utf-8")).hexdigest(), clean_label, form_factor,
            room_id or "woonkamer", allow_private_cards_when_alone, allow_owner_voice,
            _iso(ts), _iso(ts + timedelta(hours=hours)),
        )
        with self._edit(ts) as state:
            summary = native_text().stage_pair(state, record, MAX_DEVICE_GRANTS, StageDeviceGrantSummary)

        return {
            "grant": summary,
            "raw_token": raw_token,
            "pair_path": f"/internal/v1/dashboard/holostage?mode={form_factor}#{raw_token}",
        }

    def authenticate_device_token(
        self, raw_token: str | None, *, now: datetime | None = None
    ) -> dict[str, Any] | None:
        if not isinstance(raw_token, str) or not STAGE_TOKEN_PATTERN.match(raw_token):
            return None
        ts = _utc_now(now)
        candidate_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        if not self.state_file.is_file():
            return None
        with self._locked():
            return native_text().stage_authenticate(self._read_unlocked(ts), candidate_hash, hmac.compare_digest)

    @staticmethod
    def validate_lan_stage_origin(origin: str) -> str:
        return engine().stage_origin(origin or "", False, is_safe_lan_ipv4)

    @staticmethod
    def validate_public_stage_origin(origin: str) -> str:
        return engine().stage_origin(origin or "", True, is_safe_lan_ipv4)

    def set_lan_stage_origin(self, origin: str, *, now: datetime | None = None) -> str:
        clean = self.validate_lan_stage_origin(origin)
        with self._edit(_utc_now(now)) as state:
            state["lan_stage_origin"] = clean
        return clean

    def set_public_stage_origin(self, origin: str, *, now: datetime | None = None) -> str:
        clean = self.validate_public_stage_origin(origin)
        with self._edit(_utc_now(now)) as state:
            state["public_stage_origin"] = clean
        return clean

    def _origin(self, public: bool, now: datetime | None, state: dict[str, Any] | None = None) -> str:
        """Prefer the environment, then LAN settings or the public tunnel's current file."""
        scope = "public" if public else "lan"
        validate = self.validate_public_stage_origin if public else self.validate_lan_stage_origin
        sources = ("env", "file", "store") if public else ("env", "store", "file")
        for source in sources:
            try:
                if source == "env":
                    value = os.environ.get(f"EVA_HOLOSTAGE_{scope.upper()}_ORIGIN", "")
                elif source == "store":
                    raw = state if state is not None else self._read_readonly(_utc_now(now))
                    value = str(raw.get(f"{scope}_stage_origin") or "")
                else:
                    path = self.directory / f"holostage_{scope}_origin.txt"
                    if not path.is_file():
                        continue
                    value = path.read_text(encoding="utf-8")
                if value.strip():
                    return validate(value)
            except (OSError, ValueError):
                continue
        return ""

    def get_lan_stage_origin(self, *, now: datetime | None = None) -> str:
        return self._origin(False, now)

    def get_public_stage_origin(self, *, now: datetime | None = None) -> str:
        return self._origin(True, now)

    def revoke_device_grant(self, grant_id: str, *, now: datetime | None = None) -> None:
        ts = _utc_now(now)
        with self._edit(ts) as state:
            native_text().stage_grant_edit(state, grant_id, StageDeviceGrantSummary, None)

    def set_device_owner_voice(
        self, grant_id: str, *, allow_owner_voice: bool, now: datetime | None = None
    ) -> dict[str, Any]:
        ts = _utc_now(now)
        with self._edit(ts) as state:
            return native_text().stage_grant_edit(state, grant_id, StageDeviceGrantSummary, bool(allow_owner_voice))

    def record_ephemeral_visual_context(
        self,
        *,
        summary_nl: str,
        source_label: str = "Eva Pocket Camera",
        image_sha256: str = "",
        ttl_seconds: int = 90,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        ts = _utc_now(now)
        if self.biometrics.is_privacy_shield_active(now=ts)[0]:
            self.clear_ephemeral_visual_context()
            raise PermissionError("Privéschild is actief: camerawaarneming wordt niet aangenomen")
        clean_summary = _clean_text(summary_nl, field_name="Visuele waarneming", max_len=950)
        ttl = max(10, min(180, int(ttl_seconds)))
        return self._SHARED_VISUAL_CONTEXT.put(
            self._visual_key, secrets.token_hex(6), clean_summary, source_label or "", image_sha256 or "",
            _iso(ts), _iso(ts + timedelta(seconds=ttl)), int(ts.timestamp()), ttl,
        )

    def get_ephemeral_visual_context(self, *, now: datetime | None = None) -> dict[str, Any] | None:
        ts = _utc_now(now)
        if self.biometrics.is_privacy_shield_active(now=ts)[0]:
            self.clear_ephemeral_visual_context()
            return None
        return self._SHARED_VISUAL_CONTEXT.get(self._visual_key, int(ts.timestamp()))

    def clear_ephemeral_visual_context(self) -> bool:
        return self._SHARED_VISUAL_CONTEXT.clear(self._visual_key)

    # --- Full Stage Payload with Strict Server-Side Privacy Redaction ---
    def conversation_card_names(self, *, now: datetime) -> list[str]:
        """Only read card names for a private turn. Avoid device scans and the biometric admin snapshot."""
        raw = self._read_readonly(now)
        if self.biometrics.is_privacy_shield_active(now=now)[0]:
            return []
        return native_text().stage_cards(raw, True, VALID_STAGE_CARD_KINDS, PRIVATE_STAGE_CARD_KINDS)[1]

    def build_stage_state(
        self,
        *,
        viewer_kind: Literal["owner", "private_stage", "ambient_stage"] = "owner",
        viewer_label: str = "Gezinshoofd Cockpit",
        form_factor: StageFormFactor = "cockpit",
        allow_owner_voice: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        ts = _utc_now(now)
        raw = self._read_readonly(ts)
        bio_snap = self.biometrics.snapshot(now=ts)
        shield_active = bool(bio_snap["privacy_shield_active"])
        if shield_active:
            self.clear_ephemeral_visual_context()
        allow_private = (viewer_kind in ("owner", "private_stage")) and not shield_active
        vis_ctx = self.get_ephemeral_visual_context(now=ts) if allow_private else None

        hh_status = self.household_settings.status(now=ts)
        eva_profile = hh_status.get("eva_profile") or {}
        hp_status = self.proprioception.status(now=ts)

        native = native_text()
        owner = viewer_kind == "owner"
        visible = native.stage_cards(raw, allow_private, VALID_STAGE_CARD_KINDS, PRIVATE_STAGE_CARD_KINDS)
        # Reuse the locked snapshot. Both origins and cards reflect one revision.
        admin = (
            native.stage_grants(raw, MAX_DEVICE_GRANTS, StageDeviceGrantSummary),
            self._origin(False, ts, raw), self._origin(True, ts, raw),
        ) if owner else None
        return engine().stage_view(
            raw, bio_snap, eva_profile, (viewer_kind, viewer_label, form_factor, allow_owner_voice),
            _iso(ts), ts.weekday(), visible, native.stage_home(hp_status, owner), admin, vis_ctx,
        )


def resolve_stage_manager(runtime: Any) -> HoloStageManager:
    existing = getattr(runtime, "_holostage_manager", None)
    if isinstance(existing, HoloStageManager):
        return existing
    ctrl = getattr(runtime, "_model_provider_control", None) or getattr(runtime, "_optional_model_providers", None)
    settings = getattr(ctrl, "settings", None)
    directory = getattr(settings, "directory", None) or core_model_provider_dir()
    mgr = HoloStageManager(directory)
    try:
        setattr(runtime, "_holostage_manager", mgr)
    except Exception:
        pass
    return mgr


__all__ = [
    "resolve_stage_manager",
    "HoloStageManager",
    "PRIVATE_STAGE_CARD_KINDS",
    "STAGE_TOKEN_PATTERN",
    "SentenceBoundaryChunker",
    "VALID_STAGE_CARD_KINDS",
]
