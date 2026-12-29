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
from urllib.parse import urlsplit

from eva.adapters.local_tokenizer import native_text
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

_DUTCH_WEEKDAYS = (
    "maandag",
    "dinsdag",
    "woensdag",
    "donderdag",
    "vrijdag",
    "zaterdag",
    "zondag",
)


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
    _SHARED_VISUAL_LOCK = threading.Lock()
    _SHARED_VISUAL_CONTEXT: OrderedDict[str, dict[str, Any]] = OrderedDict()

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
        key = str(base.resolve(strict=False))
        with self._SHARED_BIOMETRICS_LOCK:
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
        ts = _iso(now)
        return {
            "contract": "EvaHoloStageStore/v1",
            "revision": 1,
            "updated_at": ts,
            "active_card_focus": "none",
            "lan_stage_origin": "",
            "conjured_cards": [],
            "live_utterance": None,
            "stage_animation": None,
            "shopping_list": [],
            "household_notes": [
                {
                    "note_id": "lola_kookdagen",
                    "member": "Lola",
                    "title": "Lola's vaste kookdagen",
                    "detail_nl": "Maandag en dinsdag kookt Lola (favoriet: verse sushi & pokébowls).",
                    "days": ["maandag", "dinsdag"],
                },
                {
                    "note_id": "gezin_kern",
                    "member": "Jaap & Lola",
                    "title": "Gezinsagenda & Somtoday",
                    "detail_nl": "Alleen zichtbaar wanneer geen onbekenden of gasten meekijken.",
                    "days": [],
                },
            ],
            "spotlights": [],
            "device_grants": [],
        }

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
            os.fchmod(fd, 0o600)
            os.write(
                fd,
                json.dumps(state, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8"),
            )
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
        os.replace(str(tmp), str(self.state_file))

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
        with self._locked():
            state = self._read_unlocked(ts)
            self._conjure_in_state_unlocked(state, card_kind, ts=ts, ttl_minutes=ttl_minutes)
            state["updated_at"] = _iso(ts)
            self._write_unlocked(state)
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
        with self._locked():
            state = self._read_unlocked(ts)
            remaining = native_text().stage_dismiss(state, target, allow_private, PRIVATE_STAGE_CARD_KINDS)
            state["updated_at"] = _iso(ts)
            self._write_unlocked(state)
            return remaining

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
        spoken = _strip_markdown_for_speech(eva_text)[:900]
        if not spoken:
            return {}
        clean_user = re.sub(r"\s+", " ", (speaker_text or "")).strip()[:300]
        clamped_ttl = max(5, min(300, int(ttl_seconds)))
        utt = {
            "utterance_id": "utt_" + secrets.token_hex(6),
            "speaker_text": clean_user,
            "eva_text": spoken,
            "privacy_level": privacy_level,
            "created_at": _iso(ts),
            "expires_at": _iso(ts + timedelta(seconds=clamped_ttl)),
        }
        with self._locked():
            state = self._read_unlocked(ts)
            state["live_utterance"] = utt
            state["updated_at"] = _iso(ts)
            self._write_unlocked(state)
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
        with self._locked():
            state = self._read_unlocked(ts)
            item = native_text().stage_shopping_add(
                state, clean_label, quantity or "", added_by or "gezin", _iso(ts), ts,
                MAX_SHOPPING_ITEMS, ShoppingListItem,
            )
            self._conjure_in_state_unlocked(state, "shopping_list", ts=ts)
            state["updated_at"] = _iso(ts)
            self._write_unlocked(state)
            return item

    def toggle_or_remove_shopping_item(
        self,
        *,
        target: str,
        action: Literal["toggle", "remove", "clear_checked"],
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        ts = _utc_now(now)
        with self._locked():
            state = self._read_unlocked(ts)
            items = native_text().stage_shopping_edit(state, target or "", action, _iso(ts), ShoppingListItem)
            state["updated_at"] = _iso(ts)
            self._write_unlocked(state)
            return items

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
        with self._locked():
            state = self._read_unlocked(ts)
            state["stage_animation"] = anim
            state["updated_at"] = _iso(ts)
            self._write_unlocked(state)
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
        with self._locked():
            state = self._read_unlocked(ts)
            cards = [c for c in (state.get("spotlights") or []) if isinstance(c, dict)]
            cards.insert(0, card.model_dump(mode="json"))
            state["spotlights"] = cards[:MAX_SPOTLIGHT_CARDS]
            self._conjure_in_state_unlocked(state, "custom_spotlight", ts=ts, ttl_minutes=clamped_ttl)
            state["updated_at"] = _iso(ts)
            self._write_unlocked(state)
        return card

    def dismiss_spotlight_card(
        self, card_id: str, *, allow_private: bool = True, now: datetime | None = None
    ) -> None:
        ts = _utc_now(now)
        with self._locked():
            state = self._read_unlocked(ts)
            native_text().stage_hide_spotlight(state, card_id, allow_private)
            state["updated_at"] = _iso(ts)
            self._write_unlocked(state)

    # --- Scoped Stage Device Pairing Tokens (Chromecast / UniFi Screen / Eva Pocket) ---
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
        clean_room = re.sub(r"[^a-z0-9_-]+", "_", (room_id or "woonkamer").lower()).strip("_")[:40] or "woonkamer"
        clamped_ttl = max(1, min(2160, int(ttl_hours)))
        raw_token = "stg_" + secrets.token_urlsafe(32)
        token_sha256 = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        grant_id = "stg_" + token_sha256[:12]
        created_iso = _iso(ts)
        expires_iso = _iso(ts + timedelta(hours=clamped_ttl))

        record = {
            "grant_id": grant_id,
            "token_sha256": token_sha256,
            "label": clean_label,
            "form_factor": form_factor,
            "room_id": clean_room,
            "allow_private_cards_when_alone": allow_private_cards_when_alone,
            "allow_owner_voice": allow_owner_voice,
            "status": "active",
            "created_at": created_iso,
            "expires_at": expires_iso,
        }
        with self._locked():
            state = self._read_unlocked(ts)
            summary = native_text().stage_pair(state, record, MAX_DEVICE_GRANTS, StageDeviceGrantSummary)
            state["updated_at"] = created_iso
            self._write_unlocked(state)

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
            state = self._read_unlocked(ts)
            return native_text().stage_authenticate(state, candidate_hash, hmac.compare_digest)

    @staticmethod
    def validate_lan_stage_origin(origin: str) -> str:
        clean = (origin or "").strip().rstrip("/")
        if not 10 <= len(clean) <= 128 or any(ord(c) < 33 or ord(c) > 126 for c in clean):
            raise ValueError("Ongeldige LAN HoloStage-origin")
        parts = urlsplit(clean)
        if (
            parts.scheme not in ("http", "https")
            or not parts.hostname
            or parts.username
            or parts.password
            or parts.path
            or parts.query
            or parts.fragment
        ):
            raise ValueError("LAN HoloStage-origin moet http(s)://<lan-ip>:<poort> zijn")
        if not is_safe_lan_ipv4(parts.hostname, allow_docker_bridge=False):
            raise ValueError("LAN HoloStage-origin vereist een veilig lokaal RFC1918 IPv4-adres")
        if parts.port is not None and not (1024 <= parts.port <= 65535):
            raise ValueError("LAN HoloStage-poort moet tussen 1024 en 65535 liggen")
        return clean

    def set_lan_stage_origin(self, origin: str, *, now: datetime | None = None) -> str:
        clean = self.validate_lan_stage_origin(origin)
        ts = _utc_now(now)
        with self._locked():
            state = self._read_unlocked(ts)
            state["lan_stage_origin"] = clean
            state["updated_at"] = _iso(ts)
            self._write_unlocked(state)
        return clean

    def get_lan_stage_origin(self, *, now: datetime | None = None) -> str:
        env_raw = os.environ.get("EVA_HOLOSTAGE_LAN_ORIGIN", "").strip()
        if env_raw:
            try:
                return self.validate_lan_stage_origin(env_raw)
            except ValueError:
                pass
        ts = _utc_now(now)
        raw = self._read_readonly(ts)
        stored = str(raw.get("lan_stage_origin") or "").strip()
        if stored:
            try:
                return self.validate_lan_stage_origin(stored)
            except ValueError:
                pass
        file_origin = self.directory / "holostage_lan_origin.txt"
        if file_origin.is_file():
            try:
                return self.validate_lan_stage_origin(file_origin.read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                return ""
        return ""

    @staticmethod
    def validate_public_stage_origin(origin: str) -> str:
        clean = (origin or "").strip().rstrip("/")
        if not 12 <= len(clean) <= 160 or any(ord(c) < 33 or ord(c) > 126 for c in clean):
            raise ValueError("Ongeldige publieke HTTPS HoloStage-origin")
        parts = urlsplit(clean)
        host = (parts.hostname or "").lower()
        if (
            parts.scheme != "https"
            or not host
            or host in {"localhost", "127.0.0.1", "::1"}
            or "." not in host
            or parts.username
            or parts.password
            or parts.path
            or parts.query
            or parts.fragment
        ):
            raise ValueError("Publieke HoloStage-origin moet https://<domein> zijn")
        if parts.port is not None and parts.port not in (443, 8443, 10000):
            raise ValueError("Publieke HTTPS HoloStage-poort moet 443, 8443 of 10000 zijn")
        return clean

    def set_public_stage_origin(self, origin: str, *, now: datetime | None = None) -> str:
        clean = self.validate_public_stage_origin(origin)
        ts = _utc_now(now)
        with self._locked():
            state = self._read_unlocked(ts)
            state["public_stage_origin"] = clean
            state["updated_at"] = _iso(ts)
            self._write_unlocked(state)
        return clean

    def get_public_stage_origin(self, *, now: datetime | None = None) -> str:
        env_raw = os.environ.get("EVA_HOLOSTAGE_PUBLIC_ORIGIN", "").strip()
        if env_raw:
            try:
                return self.validate_public_stage_origin(env_raw)
            except ValueError:
                pass
        file_origin = self.directory / "holostage_public_origin.txt"
        if file_origin.is_file():
            try:
                return self.validate_public_stage_origin(file_origin.read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                pass
        ts = _utc_now(now)
        raw = self._read_readonly(ts)
        stored = str(raw.get("public_stage_origin") or "").strip()
        if stored:
            try:
                return self.validate_public_stage_origin(stored)
            except ValueError:
                return ""
        return ""

    def revoke_device_grant(self, grant_id: str, *, now: datetime | None = None) -> None:
        ts = _utc_now(now)
        with self._locked():
            state = self._read_unlocked(ts)
            native_text().stage_grant_edit(state, grant_id, StageDeviceGrantSummary, None)
            state["updated_at"] = _iso(ts)
            self._write_unlocked(state)

    def set_device_owner_voice(
        self, grant_id: str, *, allow_owner_voice: bool, now: datetime | None = None
    ) -> dict[str, Any]:
        ts = _utc_now(now)
        with self._locked():
            state = self._read_unlocked(ts)
            summary = native_text().stage_grant_edit(state, grant_id, StageDeviceGrantSummary, bool(allow_owner_voice))
            state["updated_at"] = _iso(ts)
            self._write_unlocked(state)
            return summary

    def _visual_store_key(self) -> str:
        return str(self.directory.resolve(strict=False))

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
        clean_source = re.sub(r"\s+", " ", (source_label or "Eva Pocket Camera")).strip()[:64] or "Eva Pocket Camera"
        clamped_ttl = max(10, min(180, int(ttl_seconds)))
        entry = {
            "observation_id": "vis_" + secrets.token_hex(6),
            "summary_nl": clean_summary,
            "source_label": clean_source,
            "image_sha256": (image_sha256 or "")[:64],
            "captured_at": _iso(ts),
            "expires_at": _iso(ts + timedelta(seconds=clamped_ttl)),
            "_captured_epoch": ts.timestamp(),
            "_expires_epoch": ts.timestamp() + clamped_ttl,
        }
        key = self._visual_store_key()
        with self._SHARED_VISUAL_LOCK:
            self._SHARED_VISUAL_CONTEXT[key] = entry
            self._SHARED_VISUAL_CONTEXT.move_to_end(key)
            while len(self._SHARED_VISUAL_CONTEXT) > 16:
                self._SHARED_VISUAL_CONTEXT.popitem(last=False)
        return self._public_visual_entry(entry, ts)

    @staticmethod
    def _public_visual_entry(entry: dict[str, Any], ts: datetime) -> dict[str, Any]:
        rem = max(0, int(round(float(entry.get("_expires_epoch", 0.0)) - ts.timestamp())))
        age = max(0, int(round(ts.timestamp() - float(entry.get("_captured_epoch", ts.timestamp())))))
        return {
            "observation_id": str(entry["observation_id"]),
            "summary_nl": str(entry["summary_nl"]),
            "source_label": str(entry["source_label"]),
            "image_sha256": str(entry.get("image_sha256") or ""),
            "captured_at": str(entry["captured_at"]),
            "expires_at": str(entry["expires_at"]),
            "age_seconds": age,
            "remaining_seconds": rem,
        }

    def get_ephemeral_visual_context(self, *, now: datetime | None = None) -> dict[str, Any] | None:
        ts = _utc_now(now)
        if self.biometrics.is_privacy_shield_active(now=ts)[0]:
            self.clear_ephemeral_visual_context()
            return None
        key = self._visual_store_key()
        with self._SHARED_VISUAL_LOCK:
            entry = self._SHARED_VISUAL_CONTEXT.get(key)
            if entry is None:
                return None
            if float(entry.get("_expires_epoch", 0.0)) <= ts.timestamp():
                self._SHARED_VISUAL_CONTEXT.pop(key, None)
                return None
            if ts.timestamp() < float(entry.get("_captured_epoch", 0.0)) - 2.0:
                return None
            return self._public_visual_entry(entry, ts)

    def clear_ephemeral_visual_context(self) -> bool:
        key = self._visual_store_key()
        with self._SHARED_VISUAL_LOCK:
            return self._SHARED_VISUAL_CONTEXT.pop(key, None) is not None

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

        weekday_nl = _DUTCH_WEEKDAYS[ts.weekday()]
        is_lola_cook_day = weekday_nl in ("maandag", "dinsdag")

        redacted_count = 0
        if allow_private:
            household_today: dict[str, Any] | None = {
                "weekday_nl": weekday_nl,
                "lola_cooking_today": is_lola_cook_day,
                "headline_nl": (
                    f"Vandaag ({weekday_nl}): Lola kookt vanavond!"
                    if is_lola_cook_day
                    else f"Vandaag ({weekday_nl}): gewone gezinsdag voor Jaap & Lola."
                ),
                "notes": list(raw.get("household_notes") or []),
            }
            visitors_card = list(bio_snap.get("visitors_review") or [])
        else:
            household_today = None
            visitors_card = []
            redacted_count += 2

        native = native_text()
        visible_spotlights, visible_conjured, visible_utterance, animation, hidden = native.stage_cards(
            raw, allow_private, VALID_STAGE_CARD_KINDS, PRIVATE_STAGE_CARD_KINDS
        )
        redacted_count += hidden
        rooms_out, cast_targets = native.stage_home(hp_status, viewer_kind == "owner")

        grants_summary = native.stage_grants(raw, MAX_DEVICE_GRANTS, StageDeviceGrantSummary) if viewer_kind == "owner" else []

        return {
            "contract": "EvaHoloStageState/v1",
            "observed_at": _iso(ts),
            "viewer": {
                "kind": viewer_kind,
                "label": viewer_label,
                "form_factor": form_factor,
                "private_cards_visible": allow_private,
                "can_use_camera": (viewer_kind == "owner" or allow_owner_voice) and form_factor != "tv_cast",
                "can_use_owner_voice": (viewer_kind == "owner" or allow_owner_voice) and form_factor != "tv_cast",
                "redacted_cards_count": redacted_count,
            },
            "visual_copilot": (
                {
                    "active": True,
                    "observation_id": vis_ctx["observation_id"],
                    "source_label": vis_ctx["source_label"],
                    "expires_at": vis_ctx["expires_at"],
                    "remaining_seconds": vis_ctx["remaining_seconds"],
                }
                if vis_ctx is not None and (viewer_kind == "owner" or allow_owner_voice)
                else {"active": False, "observation_id": None, "source_label": None, "expires_at": None, "remaining_seconds": 0}
            ),
            "eva": {
                "display_name": str(eva_profile.get("display_name") or "Eva"),
                "persona_summary": str(eva_profile.get("persona_summary") or ""),
                "glb_asset_url": "/internal/v1/dashboard/holostage/assets/eva.glb",
            },
            "privacy_shield": {
                "active": shield_active,
                "reason": bio_snap["privacy_shield_reason"],
                "gaze_to_talk_active": bio_snap["gaze_to_talk_active"],
                "household_candidate": bio_snap["household_candidate"] if allow_private else None,
            },
            "live_utterance": visible_utterance,
            "stage_animation": animation,
            "cards": {
                "active_focus": str(visible_conjured[0] if visible_conjured else "none"),
                "conjured_cards": visible_conjured,
                "shopping_list": list(raw.get("shopping_list") or []),
                "household_today": household_today,
                "home_overview": {
                    "rooms": rooms_out,
                    "cast_targets": cast_targets,
                },
                "visitors_review": visitors_card,
                "spotlights": visible_spotlights,
            },
            "biometrics_admin": bio_snap["speaker_biometrics"] if viewer_kind == "owner" else None,
            "device_grants": grants_summary if viewer_kind == "owner" else [],
            "lan_stage_origin": self.get_lan_stage_origin(now=ts) if viewer_kind == "owner" else None,
            "public_stage_origin": self.get_public_stage_origin(now=ts) if viewer_kind == "owner" else None,
        }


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
