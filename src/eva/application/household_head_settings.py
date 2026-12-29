"""Owner (Gezinshoofd) household membership, 1-click cryptographic Telegram invites, and live Eva tuning."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
try:
    import fcntl
except ImportError:  # pragma: no cover - Windows host preflight
    fcntl = None  # type: ignore[assignment]
import hashlib
import hmac
import json
import os
from pathlib import Path

from eva.data_paths import core_model_provider_dir
import re
import secrets
from typing import Any, Callable, Iterator, Literal
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

RoleKind = Literal["gezinshoofd", "gezin", "familie_extern", "bekende", "gast"]
InviteRoleKind = Literal["gezin", "familie_extern", "bekende", "gast"]

DEFAULT_OWNER_TELEGRAM_ID = 1000000001
DEFAULT_LOLA_TELEGRAM_ID = 1000000002
INVITE_TOKEN_PATTERN = re.compile(r"^inv_[A-Za-z0-9_-]{42,46}$")
BOT_USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_]{3,64}$")

_ASSIGNABLE_ROLES: tuple[InviteRoleKind, ...] = (
    "gezin",
    "familie_extern",
    "bekende",
    "gast",
)
_ROLE_ALIASES: dict[str, InviteRoleKind] = {
    "gezin": "gezin",
    "household": "gezin",
    "huisgenoot": "gezin",
    "kerngezin": "gezin",
    "familie_extern": "familie_extern",
    "familie": "familie_extern",
    "ouder": "familie_extern",
    "moeder": "familie_extern",
    "vader": "familie_extern",
    "extern": "familie_extern",
    "remote_family": "familie_extern",
    "bekende": "bekende",
    "vriend": "bekende",
    "buur": "bekende",
    "contact": "bekende",
    "known_contact": "bekende",
    "gast": "gast",
    "guest": "gast",
    "bezoeker": "gast",
}


def normalize_person_role(raw: str) -> InviteRoleKind:
    key = (raw or "").strip().lower()
    if key not in _ROLE_ALIASES:
        raise ValueError(
            "Rol moet 'gezin', 'familie_extern', 'bekende' of 'gast' zijn"
        )
    return _ROLE_ALIASES[key]


def _canonical_uuid_or_derive(value: Any, *, namespace_tag: str, seed: str) -> str:
    if isinstance(value, str) and value.strip():
        try:
            parsed = UUID(value.strip())
            if str(parsed) == value.strip().lower():
                return str(parsed)
        except ValueError:
            pass
    return str(uuid5(NAMESPACE_URL, f"eva2:{namespace_tag}:{seed}"))


DEFAULT_EVA_PROFILE: dict[str, Any] = {
    "display_name": "Eva",
    "persona_summary": (
        "Warme, nuchtere, gevatte en proactieve digitale huisgenoot van het gezin — "
        "denkt zelf mee en pakt direct door zonder ambtelijke of stijve helpdesk-toon."
    ),
    "tone_guidelines": (
        "Praat natuurlijk en menselijk Nederlands. Kort en vlot waar het kan, grondig waar het helpt, "
        "met af en toe subtiele droge humor."
    ),
    "household_rules": [
        "Het kerngezin bestaat uitsluitend uit het gezinshoofd en de gekoppelde gezinsleden die in huis wonen.",
        "Andere personen (familie elders, buren, bekenden of gasten) horen niet bij het woonhuis; deel nooit privégegevens, agenda's of gesprekken van gezinsleden met derden.",
        "Val het gezin niet lastig met losse 'wie is dit?'-vragen bij vage of voorbijlopende camerabeelden.",
    ],
}


def _utc_now(now: datetime | None = None) -> datetime:
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    return current.astimezone(UTC).replace(microsecond=0)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def _parse_iso_offset(raw: str) -> datetime:
    return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(UTC)


def _ensure_household_dir(directory: Path) -> None:
    created = not directory.exists()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if created:
        os.chmod(directory, 0o700)


@contextmanager
def _household_lock(directory: Path, lock_file: Path) -> Iterator[None]:
    _ensure_household_dir(directory)
    fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _clean_text(value: str, *, field_name: str, max_len: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} moet tekst zijn")
    cleaned = re.sub(r"\s+", " ", value).strip()
    if not cleaned:
        raise ValueError(f"{field_name} mag niet leeg zijn")
    if len(cleaned) > max_len:
        raise ValueError(f"{field_name} is te lang (max {max_len} tekens)")
    return cleaned


class HouseholdHeadSettings:
    """Atomic, file-locked Gezinshoofd control store (`0o600`) for people, invites, and Eva's live profile."""

    def __init__(
        self,
        directory: Path | str | None = None,
        *,
        owner_telegram_id: int | None = None,
    ) -> None:
        base = Path(directory) if directory else core_model_provider_dir()
        self.directory = base
        self.state_file = base / "household-head-state.json"
        self.lock_file = base / ".household-head-state.lock"
        self._explicit_owner_telegram_id = (
            int(owner_telegram_id) if owner_telegram_id is not None else None
        )

    @property
    def owner_telegram_id(self) -> int:
        if self._explicit_owner_telegram_id is not None:
            return self._explicit_owner_telegram_id
        if self.state_file.is_file():
            try:
                raw = json.loads(self.state_file.read_text(encoding="utf-8"))
                for m in raw.get("members") or []:
                    if isinstance(m, dict) and m.get("role") == "gezinshoofd":
                        tg_id = m.get("telegram_user_id")
                        if isinstance(tg_id, int) and not isinstance(tg_id, bool) and tg_id > 0:
                            return tg_id
            except Exception:
                pass
        env_chat = os.environ.get("EVA_TELEGRAM_PROACTIVE_CHAT_ID", "").strip()
        if env_chat.isdigit() and int(env_chat) > 0:
            return int(env_chat)
        return DEFAULT_OWNER_TELEGRAM_ID

    def _normalize_member_record(self, m: dict[str, Any], *, now_str: str) -> tuple[dict[str, Any], bool]:
        changed = False
        role_raw = str(m.get("role") or "gast").strip().lower()
        if role_raw == "gezinshoofd":
            role: RoleKind = "gezinshoofd"
        else:
            try:
                role = normalize_person_role(role_raw)
            except ValueError:
                role = "gast"
        if m.get("role") != role:
            m["role"] = role
            changed = True

        mid = str(m.get("member_id") or "").strip()
        if not mid:
            mid = "owner" if role == "gezinshoofd" else f"{role}-{secrets.token_hex(4)}"
            m["member_id"] = mid
            changed = True

        env_owner_pid = os.environ.get("EVA_RUNTIME_PRINCIPAL_ID", "").strip() if role == "gezinshoofd" else ""
        env_owner_bid = os.environ.get("EVA_DASHBOARD_PRINCIPAL_BINDING_ID", "").strip() if role == "gezinshoofd" else ""
        desired_pid = _canonical_uuid_or_derive(
            env_owner_pid or m.get("principal_id"),
            namespace_tag="person",
            seed=mid,
        )
        desired_bid = _canonical_uuid_or_derive(
            env_owner_bid or m.get("principal_binding_id"),
            namespace_tag="binding",
            seed=mid,
        )
        if m.get("principal_id") != desired_pid:
            m["principal_id"] = desired_pid
            changed = True
        if m.get("principal_binding_id") != desired_bid:
            m["principal_binding_id"] = desired_bid
            changed = True
        if "home_location" not in m or not isinstance(m.get("home_location"), str):
            m["home_location"] = ""
            changed = True
        m.setdefault("added_at", now_str)
        m.setdefault("updated_at", now_str)
        return m, changed

    def _locked(self):
        return _household_lock(self.directory, self.lock_file)

    def _default_state(self, now: datetime) -> dict[str, Any]:
        now_str = _iso(now)
        return {
            "contract": "EvaHouseholdHeadState/v1",
            "revision": 1,
            "updated_at": now_str,
            "telegram_bot_username": "",
            "eva_profile": {
                "display_name": DEFAULT_EVA_PROFILE["display_name"],
                "persona_summary": DEFAULT_EVA_PROFILE["persona_summary"],
                "tone_guidelines": DEFAULT_EVA_PROFILE["tone_guidelines"],
                "household_rules": list(DEFAULT_EVA_PROFILE["household_rules"]),
            },
            "previous_eva_profile": None,
            "members": [
                self._normalize_member_record(
                    {
                        "member_id": "owner-jaap",
                        "display_name": "Jaap",
                        "role": "gezinshoofd",
                        "telegram_user_id": self.owner_telegram_id,
                        "status": "active",
                        "home_location": "",
                        "notes": "Gezinshoofd & eigenaar",
                        "added_at": now_str,
                        "updated_at": now_str,
                    },
                    now_str=now_str,
                )[0],
                self._normalize_member_record(
                    {
                        "member_id": "family-lola",
                        "display_name": "Lola",
                        "role": "gezin",
                        "telegram_user_id": DEFAULT_LOLA_TELEGRAM_ID,
                        "status": "active",
                        "home_location": "",
                        "notes": "Kerngezin",
                        "added_at": now_str,
                        "updated_at": now_str,
                    },
                    now_str=now_str,
                )[0],
            ],
            "invites": [],
        }

    def _read_readonly(self, now: datetime) -> dict[str, Any]:
        """Read current state without creating storage directories or files when unprovisioned."""
        if not self.state_file.is_file():
            return self._default_state(now)
        with self._locked():
            return self._read_unlocked(now)

    def _read_unlocked(self, now: datetime) -> dict[str, Any]:
        if not self.state_file.is_file():
            return self._default_state(now)
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or raw.get("contract") != "EvaHouseholdHeadState/v1":
                raise ValueError("invalid state contract")
        except Exception:
            try:
                quarantine = self.directory / f"household-head-state.corrupt-{int(now.timestamp())}.json"
                os.replace(str(self.state_file), str(quarantine))
            except OSError:
                pass
            state = self._default_state(now)
            self._write_unlocked(state)
            return state

        # Ensure owner anchor is always active and present, and normalize UUIDs/roles
        now_str = _iso(now)
        members = [m for m in (raw.get("members") or []) if isinstance(m, dict)]
        dirty = False
        has_owner = any(
            m.get("role") == "gezinshoofd"
            and (
                self._explicit_owner_telegram_id is None
                or m.get("telegram_user_id") == self._explicit_owner_telegram_id
            )
            for m in members
        )
        if not has_owner:
            members.insert(
                0,
                {
                    "member_id": "owner-jaap",
                    "display_name": "Jaap",
                    "role": "gezinshoofd",
                    "telegram_user_id": self.owner_telegram_id,
                    "status": "active",
                    "home_location": "",
                    "notes": "Gezinshoofd & eigenaar",
                    "added_at": now_str,
                    "updated_at": now_str,
                },
            )
            dirty = True
        for m in members:
            _, m_changed = self._normalize_member_record(m, now_str=now_str)
            if m_changed:
                dirty = True
        raw["members"] = members
        owner_entry = next((m for m in members if m.get("role") == "gezinshoofd"), None)
        if owner_entry and raw.get("owner_principal_id") != owner_entry.get("principal_id"):
            raw["owner_principal_id"] = owner_entry.get("principal_id")
            dirty = True

        # Expire stale pending invites automatically
        for inv in raw.get("invites") or []:
            if isinstance(inv, dict) and inv.get("status") == "pending":
                try:
                    if _parse_iso(str(inv["expires_at"])) <= now:
                        inv["status"] = "expired"
                        dirty = True
                except Exception:
                    inv["status"] = "expired"
                    dirty = True
        if dirty:
            self._write_unlocked(raw)
        return raw

    def _write_unlocked(self, state: dict[str, Any]) -> None:
        _ensure_household_dir(self.directory)
        tmp_path = self.directory / f".household-head-state.{secrets.token_hex(6)}.tmp"
        encoded = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, encoded)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(str(tmp_path), str(self.state_file))

    def status(self, *, now: datetime | None = None) -> dict[str, Any]:
        current = _utc_now(now)
        state = self._read_readonly(current)
        public_invites = [
            {
                "invite_id": inv["invite_id"],
                "label": inv["label"],
                "role": inv["role"],
                "notes": inv.get("notes", ""),
                "status": inv["status"],
                "created_at": inv["created_at"],
                "expires_at": inv["expires_at"],
                "redeemed_by_telegram_id": inv.get("redeemed_by_telegram_id"),
                "redeemed_at": inv.get("redeemed_at"),
            }
            for inv in state.get("invites", [])
            if isinstance(inv, dict)
        ]
        return {
            "contract": "EvaHouseholdHeadView/v1",
            "revision": int(state.get("revision", 1)),
            "updated_at": state.get("updated_at", _iso(current)),
            "can_rollback_profile": state.get("previous_eva_profile") is not None,
            "telegram_bot_username": state.get("telegram_bot_username", ""),
            "telegram_privacy_mode": "strict_default_deny_256bit_invite_only",
            "eva_profile": dict(state["eva_profile"]),
            "members": [dict(m) for m in state.get("members", [])],
            "invites": public_invites[:20],
        }

    def register_bot_username(
        self,
        bot_username: str,
        *,
        force: bool = False,
        now: datetime | None = None,
    ) -> None:
        cleaned = (bot_username or "").strip().lstrip("@")
        if not cleaned or not BOT_USERNAME_PATTERN.fullmatch(cleaned):
            return
        current = _utc_now(now)
        with self._locked():
            state = self._read_unlocked(current)
            existing = str(state.get("telegram_bot_username") or "").strip()
            if (not existing or force) and existing != cleaned:
                state["telegram_bot_username"] = cleaned
                state["updated_at"] = _iso(current)
                self._write_unlocked(state)

    def resolve_telegram_sender(
        self,
        telegram_user_id: int,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Strictly resolve whether a Telegram sender is admitted and their role without mutating disk."""
        current = _utc_now(now)
        provisioned = self.state_file.is_file()
        state = self._read_readonly(current)
        matched = next(
            (m for m in state.get("members", []) if m.get("telegram_user_id") == telegram_user_id),
            None,
        )
        if matched is not None:
            admitted = matched.get("status") == "active"
            return {
                "admitted": admitted,
                "role": matched["role"],
                "display_name": matched["display_name"],
                "provisioned": provisioned,
            }
        if provisioned:
            return {
                "admitted": False,
                "role": None,
                "display_name": "",
                "provisioned": True,
            }
        # Unprovisioned fallback (synthetic unit tests without household-head-state.json)
        return {
            "admitted": True,
            "role": "gezin",
            "display_name": "Gesprekspartner",
            "provisioned": False,
        }

    def active_telegram_bindings(self, *, now: datetime | None = None) -> dict[str, Any]:
        current = _utc_now(now)
        state = self._read_readonly(current)
        active_ids: list[int] = []
        paused_ids: list[int] = []
        members_summary: list[dict[str, Any]] = []
        for m in state.get("members", []):
            tg_id = m.get("telegram_user_id")
            if isinstance(tg_id, int) and not isinstance(tg_id, bool) and tg_id > 0:
                if m.get("status") == "active":
                    active_ids.append(tg_id)
                else:
                    paused_ids.append(tg_id)
                members_summary.append(
                    {
                        "member_id": m["member_id"],
                        "principal_id": m.get("principal_id", ""),
                        "principal_binding_id": m.get("principal_binding_id", ""),
                        "display_name": m["display_name"],
                        "role": m["role"],
                        "home_location": m.get("home_location", ""),
                        "telegram_user_id": tg_id,
                        "status": m["status"],
                    }
                )
        return {
            "contract": "EvaActiveTelegramBindings/v1",
            "revision": int(state.get("revision", 1)),
            "active_telegram_user_ids": sorted(set(active_ids)),
            "paused_telegram_user_ids": sorted(set(paused_ids)),
            "members": members_summary,
        }

    def update_eva_profile(
        self,
        *,
        display_name: str | None = None,
        persona_summary: str | None = None,
        tone_guidelines: str | None = None,
        household_rules: list[str] | tuple[str, ...] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        current = _utc_now(now)
        with self._locked():
            state = self._read_unlocked(current)
            old_profile = {
                "display_name": state["eva_profile"]["display_name"],
                "persona_summary": state["eva_profile"]["persona_summary"],
                "tone_guidelines": state["eva_profile"]["tone_guidelines"],
                "household_rules": list(state["eva_profile"]["household_rules"]),
            }
            new_profile = dict(old_profile)
            if display_name is not None:
                new_profile["display_name"] = _clean_text(
                    display_name, field_name="Naam", max_len=40
                )
            if persona_summary is not None:
                new_profile["persona_summary"] = _clean_text(
                    persona_summary, field_name="Persoonlijkheid", max_len=600
                )
            if tone_guidelines is not None:
                new_profile["tone_guidelines"] = _clean_text(
                    tone_guidelines, field_name="Spreekstijl", max_len=600
                )
            if household_rules is not None:
                if not isinstance(household_rules, (list, tuple)) or len(household_rules) > 24:
                    raise ValueError("Maximaal 24 huisregels toegestaan")
                cleaned_rules = [
                    _clean_text(str(item), field_name="Huisregel", max_len=280)
                    for item in household_rules
                    if str(item).strip()
                ]
                new_profile["household_rules"] = cleaned_rules

            if new_profile != old_profile:
                state["previous_eva_profile"] = old_profile
                state["eva_profile"] = new_profile
                state["revision"] = int(state.get("revision", 1)) + 1
                state["updated_at"] = _iso(current)
                self._write_unlocked(state)
        return self.status(now=current)

    def rollback_eva_profile(self, *, now: datetime | None = None) -> dict[str, Any]:
        current = _utc_now(now)
        with self._locked():
            state = self._read_unlocked(current)
            prev = state.get("previous_eva_profile")
            if not isinstance(prev, dict):
                raise ValueError("Er is geen eerdere versie om naar terug te keren")
            current_copy = dict(state["eva_profile"])
            state["eva_profile"] = prev
            state["previous_eva_profile"] = current_copy
            state["revision"] = int(state.get("revision", 1)) + 1
            state["updated_at"] = _iso(current)
            self._write_unlocked(state)
        return self.status(now=current)

    def create_invite(
        self,
        *,
        label: str,
        role: str = "gast",
        home_location: str = "",
        notes: str = "",
        ttl_hours: int = 24,
        bot_username: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        clean_label = _clean_text(label, field_name="Naam voor uitnodiging", max_len=64)
        norm_role = normalize_person_role(role)
        if not isinstance(ttl_hours, int) or isinstance(ttl_hours, bool) or not 1 <= ttl_hours <= 168:
            raise ValueError("Geldigheid moet tussen 1 en 168 uur liggen")
        clean_notes = re.sub(r"\s+", " ", (notes or "")).strip()[:200]
        clean_loc = re.sub(r"\s+", " ", (home_location or "")).strip()[:120]
        current = _utc_now(now)

        raw_token = f"inv_{secrets.token_urlsafe(32)}"
        token_sha256 = hashlib.sha256(raw_token.encode("ascii")).hexdigest()
        invite_id = f"inv-{secrets.token_hex(6)}"
        expires = current + timedelta(hours=ttl_hours)

        with self._locked():
            state = self._read_unlocked(current)
            if bot_username:
                cleaned_bot = bot_username.strip().lstrip("@")
                if BOT_USERNAME_PATTERN.fullmatch(cleaned_bot):
                    state["telegram_bot_username"] = cleaned_bot
            active_bot = state.get("telegram_bot_username") or ""
            record = {
                "invite_id": invite_id,
                "label": clean_label,
                "role": norm_role,
                "home_location": clean_loc,
                "notes": clean_notes,
                "token_sha256": token_sha256,
                "status": "pending",
                "created_at": _iso(current),
                "expires_at": _iso(expires),
                "redeemed_by_telegram_id": None,
                "redeemed_at": None,
            }
            invites = [record, *[i for i in state.get("invites", []) if isinstance(i, dict)]][:40]
            state["invites"] = invites
            state["revision"] = int(state.get("revision", 1)) + 1
            state["updated_at"] = _iso(current)
            self._write_unlocked(state)

        deep_link = (
            f"https://t.me/{active_bot}?start={raw_token}"
            if active_bot
            else f"tg://resolve?start={raw_token}"
        )
        return {
            "invite_id": invite_id,
            "label": clean_label,
            "role": norm_role,
            "home_location": clean_loc,
            "expires_at": _iso(expires),
            "start_command": f"/start {raw_token}",
            "deep_link": deep_link,
            "bot_username": active_bot,
            "state": self.status(now=current),
        }

    def redeem_telegram_invite(
        self,
        *,
        raw_token: str,
        telegram_user_id: int,
        first_name: str = "",
        username: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Atomically verify and burn a single-use 256-bit invite token. Returns None on any mismatch."""
        candidate = (raw_token or "").strip()
        if not INVITE_TOKEN_PATTERN.fullmatch(candidate):
            return None
        if not isinstance(telegram_user_id, int) or isinstance(telegram_user_id, bool) or telegram_user_id < 1:
            return None
        if telegram_user_id == self.owner_telegram_id:
            return None
        candidate_hash = hashlib.sha256(candidate.encode("ascii")).hexdigest()
        current = _utc_now(now)

        with self._locked():
            state = self._read_unlocked(current)
            matched_invite: dict[str, Any] | None = None
            for inv in state.get("invites", []):
                if not isinstance(inv, dict) or inv.get("status") != "pending":
                    continue
                stored_hash = str(inv.get("token_sha256") or "")
                if len(stored_hash) == 64 and hmac.compare_digest(candidate_hash, stored_hash):
                    matched_invite = inv
                    break

            if matched_invite is None:
                return None

            try:
                if _parse_iso(str(matched_invite["expires_at"])) <= current:
                    matched_invite["status"] = "expired"
                    self._write_unlocked(state)
                    return None
            except Exception:
                return None

            # Burn token immediately (single-use)
            matched_invite["status"] = "redeemed"
            matched_invite["redeemed_by_telegram_id"] = telegram_user_id
            matched_invite["redeemed_at"] = _iso(current)

            try:
                role: RoleKind = normalize_person_role(str(matched_invite.get("role") or "gast"))
            except ValueError:
                role = "gast"
            chosen_name = matched_invite["label"] or _clean_text(
                first_name or f"Lid {telegram_user_id}", field_name="Naam", max_len=64
            )
            inv_loc = str(matched_invite.get("home_location") or "").strip()[:120]
            note_parts = [matched_invite.get("notes", "")]
            if username:
                note_parts.append(f"@{username.lstrip('@')[:40]}")
            merged_notes = " · ".join(p for p in note_parts if p).strip()

            existing_member = next(
                (
                    m
                    for m in state.get("members", [])
                    if m.get("telegram_user_id") == telegram_user_id
                    or (
                        not m.get("telegram_user_id")
                        and str(m.get("display_name") or "").strip().lower() == chosen_name.lower()
                        and m.get("role") == role
                    )
                ),
                None,
            )
            now_str = _iso(current)
            if existing_member is not None:
                if existing_member.get("role") != "gezinshoofd":
                    existing_member["role"] = role
                    existing_member["display_name"] = chosen_name
                existing_member["telegram_user_id"] = telegram_user_id
                existing_member["status"] = "active"
                if inv_loc:
                    existing_member["home_location"] = inv_loc
                if merged_notes:
                    existing_member["notes"] = merged_notes
                existing_member["updated_at"] = now_str
                self._normalize_member_record(existing_member, now_str=now_str)
                member_out = dict(existing_member)
            else:
                default_note = {
                    "gezin": "Uitgenodigd gezinslid",
                    "familie_extern": "Uitgenodigd familielid (eigen woonplaats)",
                    "bekende": "Bekende van het gezin",
                    "gast": "Uitgenodigde gast",
                }.get(role, "Uitgenodigde gast")
                new_rec, _ = self._normalize_member_record(
                    {
                        "member_id": f"{role}-{telegram_user_id}",
                        "principal_id": str(uuid4()),
                        "principal_binding_id": str(uuid4()),
                        "display_name": chosen_name,
                        "role": role,
                        "telegram_user_id": telegram_user_id,
                        "status": "active",
                        "home_location": inv_loc,
                        "notes": merged_notes or default_note,
                        "added_at": now_str,
                        "updated_at": now_str,
                    },
                    now_str=now_str,
                )
                state.setdefault("members", []).append(new_rec)
                member_out = dict(new_rec)

            state["revision"] = int(state.get("revision", 1)) + 1
            state["updated_at"] = now_str
            self._write_unlocked(state)

            eva_name = state["eva_profile"]["display_name"]
            owner_m = next((m for m in state.get("members", []) if m.get("role") == "gezinshoofd"), None)
            owner_lbl = str(owner_m.get("display_name") or "het gezinshoofd") if owner_m else "het gezinshoofd"

        if member_out["role"] in ("gezin", "gezinshoofd"):
            role_welcome = (
                f"Hoi {member_out['display_name']}! Welkom thuis — je bent nu gekoppeld aan {eva_name} binnen het gezin. "
                "Zeg gerust gedag of vraag me alles wat je wilt weten."
            )
        elif member_out["role"] == "familie_extern":
            loc_hint = (
                f" Je woonplaats staat op {member_out['home_location']}."
                if member_out.get("home_location")
                else " Tip: stuur `/woonplaats <Jouw plaats>` zodat ik weer en routes precies op jouw woonplaats afstem."
            )
            role_welcome = (
                f"Hoi {member_out['display_name']}! Wat leuk dat we gekoppeld zijn — ik ben {eva_name}. "
                f"Je hebt bij mij je eigen persoonlijke assistent en geheugen.{loc_hint}"
            )
        else:
            role_welcome = (
                f"Hoi {member_out['display_name']}! Leuk je te ontmoeten — {owner_lbl} heeft je gekoppeld aan {eva_name}. "
                "Waar kan ik je mee helpen?"
            )
        return {
            "admitted": True,
            "member": member_out,
            "invite_id": matched_invite["invite_id"],
            "welcome_text": role_welcome,
        }

    def update_member_or_invite(
        self,
        *,
        action: Literal[
            "pause_member",
            "activate_member",
            "remove_member",
            "set_role",
            "set_home_location",
            "revoke_invite",
            "upsert_member",
        ],
        target: str = "",
        role: str = "gast",
        display_name: str = "",
        telegram_user_id: int | None = None,
        home_location: str | None = None,
        notes: str = "",
        require_new: bool = False,
        validate_new_member: Callable[[dict[str, Any]], None] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        current = _utc_now(now)
        now_str = _iso(current)
        needle = (target or "").strip().lower()
        with self._locked():
            state = self._read_unlocked(current)
            if action == "revoke_invite":
                inv = next(
                    (
                        i
                        for i in state.get("invites", [])
                        if i.get("invite_id", "").lower() == needle or i.get("label", "").lower() == needle
                    ),
                    None,
                )
                if inv is None:
                    raise ValueError("Uitnodiging niet gevonden")
                inv["status"] = "revoked"
            elif action == "upsert_member":
                clean_name = _clean_text(display_name, field_name="Naam", max_len=64)
                norm_role = normalize_person_role(role)
                if telegram_user_id is not None and (
                    not isinstance(telegram_user_id, int)
                    or isinstance(telegram_user_id, bool)
                    or telegram_user_id < 1
                ):
                    raise ValueError("Ongeldig Telegram-gebruikersnummer")
                if telegram_user_id == self.owner_telegram_id:
                    raise ValueError("Het gezinshoofd-account kan niet worden overschreven")
                existing = next(
                    (
                        m
                        for m in state.get("members", [])
                        if (telegram_user_id is not None and m.get("telegram_user_id") == telegram_user_id)
                        or (needle and m.get("member_id", "").lower() == needle)
                        or (needle and m.get("principal_id", "").lower() == needle)
                    ),
                    None,
                )
                if require_new and (existing is not None or any(
                        " ".join(str(m.get(field, "")).split()).casefold() == clean_name.casefold()
                        for m in state.get("members", []) for field in ("member_id", "display_name"))):
                    raise ValueError("De naam is inmiddels in gebruik.")
                clean_notes = re.sub(r"\s+", " ", (notes or "")).strip()[:200]
                clean_loc = (
                    re.sub(r"\s+", " ", home_location).strip()[:120]
                    if isinstance(home_location, str)
                    else None
                )
                if existing is not None:
                    if existing.get("role") == "gezinshoofd":
                        raise ValueError("Het gezinshoofd kan niet van rol veranderen")
                    existing["display_name"] = clean_name
                    existing["role"] = norm_role
                    if telegram_user_id is not None:
                        existing["telegram_user_id"] = telegram_user_id
                    if clean_loc is not None:
                        existing["home_location"] = clean_loc
                    if clean_notes:
                        existing["notes"] = clean_notes
                    existing["status"] = "active"
                    existing["updated_at"] = now_str
                    self._normalize_member_record(existing, now_str=now_str)
                else:
                    member_id = (
                        f"{norm_role}-{telegram_user_id}"
                        if telegram_user_id
                        else f"{norm_role}-{secrets.token_hex(4)}"
                    )
                    new_rec, _ = self._normalize_member_record(
                        {
                            "member_id": member_id,
                            "principal_id": str(uuid4()),
                            "principal_binding_id": str(uuid4()),
                            "display_name": clean_name,
                            "role": norm_role,
                            "telegram_user_id": telegram_user_id,
                            "status": "active",
                            "home_location": clean_loc or "",
                            "notes": clean_notes or norm_role,
                            "added_at": now_str,
                            "updated_at": now_str,
                        },
                        now_str=now_str,
                    )
                    if validate_new_member is not None:
                        validate_new_member(state)
                    state.setdefault("members", []).append(new_rec)
            else:
                member = next(
                    (
                        m
                        for m in state.get("members", [])
                        if m.get("member_id", "").lower() == needle
                        or m.get("principal_id", "").lower() == needle
                        or m.get("display_name", "").lower() == needle
                        or str(m.get("telegram_user_id") or "") == needle
                    ),
                    None,
                )
                if member is None:
                    if action in ("pause_member", "remove_member"):
                        inv = next(
                            (
                                i
                                for i in state.get("invites", [])
                                if i.get("status") == "pending"
                                and (i.get("invite_id", "").lower() == needle or i.get("label", "").lower() == needle)
                            ),
                            None,
                        )
                        if inv is not None:
                            inv["status"] = "revoked"
                            state["revision"] = int(state.get("revision", 1)) + 1
                            state["updated_at"] = now_str
                            self._write_unlocked(state)
                            return self.status(now=current)
                    raise ValueError(f"Persoon '{target}' niet gevonden")
                if action == "set_home_location":
                    member["home_location"] = re.sub(r"\s+", " ", (home_location or "")).strip()[:120]
                    member["updated_at"] = now_str
                else:
                    if member.get("role") == "gezinshoofd":
                        raise ValueError("Het gezinshoofd kan niet worden gepauzeerd of verwijderd")
                    if action == "pause_member":
                        member["status"] = "paused"
                        member["updated_at"] = now_str
                    elif action == "activate_member":
                        member["status"] = "active"
                        member["updated_at"] = now_str
                    elif action == "remove_member":
                        state["members"] = [m for m in state["members"] if m is not member]
                    elif action == "set_role":
                        member["role"] = normalize_person_role(role)
                        member["updated_at"] = now_str

            state["revision"] = int(state.get("revision", 1)) + 1
            state["updated_at"] = now_str
            self._write_unlocked(state)
        return self.status(now=current)

    def set_home_location(
        self,
        *,
        target: str,
        home_location: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        return self.update_member_or_invite(
            action="set_home_location",
            target=target,
            home_location=home_location,
            now=now,
        )

    def build_turn_context(
        self,
        *,
        principal_id: str,
        conversation_id: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Resolve speaker identity, access status, and Gezinshoofd instructions for a live turn."""
        current = _utc_now(now)
        state = self._read_readonly(current)

        profile = state["eva_profile"]
        members = state.get("members", [])

        tg_id: int | None = None
        if principal_id.startswith("telegram:"):
            suffix = principal_id.removeprefix("telegram:")
            if suffix.isdigit():
                tg_id = int(suffix)
        elif conversation_id.startswith("telegram:"):
            suffix = conversation_id.removeprefix("telegram:").split(":", 1)[0]
            if suffix.isdigit():
                tg_id = int(suffix)

        matched: dict[str, Any] | None = None
        clean_pid = (principal_id or "").strip()
        room_member_slug = (
            clean_pid.removeprefix("household-member:").strip().lower()
            if clean_pid.startswith("household-member:")
            else ""
        )
        if conversation_id.startswith("dashboard:") or tg_id == self.owner_telegram_id:
            matched = next((m for m in members if m.get("role") == "gezinshoofd"), None)
        elif tg_id is not None:
            matched = next((m for m in members if m.get("telegram_user_id") == tg_id), None)
        if matched is None and clean_pid:
            matched = next(
                (
                    m
                    for m in members
                    if m.get("principal_id") == clean_pid
                    or m.get("member_id") == clean_pid
                    or (
                        room_member_slug
                        and (
                            str(m.get("member_id") or "").lower() == room_member_slug
                            or str(m.get("display_name") or "").strip().lower() == room_member_slug
                        )
                    )
                ),
                None,
            )

        if matched is not None and matched.get("status") != "active":
            return {
                "allowed": False,
                "speaker_name": matched["display_name"],
                "speaker_role": matched["role"],
                "home_location": str(matched.get("home_location") or ""),
                "member_id": str(matched.get("member_id") or ""),
                "person_principal_id": str(matched.get("principal_id") or ""),
                "eva_display_name": profile["display_name"],
                "eva_persona_summary": profile["persona_summary"],
                "self_context_note": "",
            }

        if matched is None and tg_id is not None and self.state_file.is_file():
            return {
                "allowed": False,
                "speaker_name": "Onbekend",
                "speaker_role": "gast",
                "home_location": "",
                "member_id": "",
                "person_principal_id": "",
                "eva_display_name": profile["display_name"],
                "eva_persona_summary": profile["persona_summary"],
                "self_context_note": "",
            }

        speaker_name = matched["display_name"] if matched else "Gesprekspartner"
        home_loc = str(matched.get("home_location") or "").strip() if matched else ""
        member_id_out = str(matched.get("member_id") or "") if matched else ""
        person_pid_out = str(matched.get("principal_id") or "") if matched else ""
        if matched is not None:
            speaker_role: RoleKind = matched["role"]
        elif (
            conversation_id.startswith(("whatsapp:", "household:guest:"))
            or clean_pid == "guest-room-visitor"
            or (
                self.state_file.is_file()
                and conversation_id
                and not conversation_id.startswith("dashboard:")
            )
        ):
            speaker_role = "gast"
        else:
            speaker_role = "gezin"

        if speaker_role in ("gast", "bekende"):
            rel_lbl = "bekende van het gezin" if speaker_role == "bekende" else "uitgenodigde gast buiten het kerngezin"
            guest_note = (
                f"Actief profiel voor {profile['display_name']}: {profile['persona_summary']} "
                f"Spreekstijl: {profile['tone_guidelines']} "
                f"Huidige gesprekspartner: {speaker_name} ({rel_lbl}). "
                "Wees vriendelijk en behulpzaam, maar deel NOOIT privéherinneringen, agenda's, geldzaken, "
                "interne huisregels, andere gastnamen of privégesprekken van het gezin, en bedien geen huisapparaten."
            )
            return {
                "allowed": True,
                "speaker_name": speaker_name,
                "speaker_role": speaker_role,
                "home_location": home_loc,
                "member_id": member_id_out,
                "person_principal_id": person_pid_out,
                "eva_display_name": profile["display_name"],
                "eva_persona_summary": profile["persona_summary"],
                "self_context_note": guest_note,
            }

        if speaker_role == "familie_extern":
            loc_clause = (
                f"Woonplaats van {speaker_name}: {home_loc} (gebruik deze plaats voor lokaal weer, nieuws en vertrekroutes). "
                if home_loc
                else "Woonplaats nog niet ingesteld (kan via `/woonplaats <Plaats>`). "
            )
            ext_note = (
                f"Actief profiel voor {profile['display_name']}: {profile['persona_summary']} "
                f"Spreekstijl: {profile['tone_guidelines']} "
                f"Huidige gesprekspartner: {speaker_name} (familielid met eigen huishouden buiten het woonhuis van het gezinshoofd). "
                f"{loc_clause}"
                "Help warm en persoonlijk vanuit haar/zijn eigen privé-geheugen, eigen vragen en familie-berichten. "
                "Bedien NOOIT lampen, verwarming, deuren, camera's of schermen van het woonhuis van het gezinshoofd "
                "en deel geen privégesprekken van andere gezinsleden."
            )
            return {
                "allowed": True,
                "speaker_name": speaker_name,
                "speaker_role": "familie_extern",
                "home_location": home_loc,
                "member_id": member_id_out,
                "person_principal_id": person_pid_out,
                "eva_display_name": profile["display_name"],
                "eva_persona_summary": profile["persona_summary"],
                "self_context_note": ext_note,
            }

        household_names = [
            f"{m['display_name']} ({m['role']})"
            for m in members
            if m.get("status") == "active" and m.get("role") in ("gezinshoofd", "gezin")
        ]
        remote_family_names = [
            f"{m['display_name']}" + (f" ({m['home_location']})" if m.get("home_location") else "")
            for m in members
            if m.get("status") == "active" and m.get("role") == "familie_extern"
        ]
        guests_names = [
            m["display_name"]
            for m in members
            if m.get("status") == "active" and m.get("role") in ("gast", "bekende")
        ]

        rules_block = "; ".join(profile.get("household_rules") or [])
        loc_note = f" Woonplaats: {home_loc}." if home_loc else ""
        if speaker_role == "gezinshoofd":
            role_note = (
                f"Huidige gesprekspartner: {speaker_name} (gezinshoofd & eigenaar).{loc_note} "
                "Volledige regie over Eva en het huishouden."
            )
        else:
            role_note = (
                f"Huidige gesprekspartner: {speaker_name} (gezinslid binnen het kerngezin).{loc_note} "
                "Stem warm en persoonlijk af op eigen voorkeuren en context."
            )

        note_parts = [
            f"Actief Gezinshoofd-profiel voor {profile['display_name']} (v{state.get('revision', 1)}): "
            f"{profile['persona_summary']} Spreekstijl: {profile['tone_guidelines']}",
            role_note,
            f"Actieve gezinsleden: {', '.join(household_names)}."
            + (f" Gekoppelde familie elders: {', '.join(remote_family_names)}." if remote_family_names else "")
            + (f" Gekoppelde bekenden/gasten: {', '.join(guests_names)}." if guests_names else ""),
        ]
        if rules_block:
            note_parts.append(f"Vaste huisregels van het gezinshoofd: {rules_block}")

        return {
            "allowed": True,
            "speaker_name": speaker_name,
            "speaker_role": speaker_role,
            "home_location": home_loc,
            "member_id": member_id_out,
            "person_principal_id": person_pid_out,
            "eva_display_name": profile["display_name"],
            "eva_persona_summary": profile["persona_summary"],
            "self_context_note": " ".join(note_parts),
        }

    def handle_member_telegram_command(
        self,
        *,
        telegram_user_id: int,
        chat_id: str,
        text: str,
        now: datetime | None = None,
    ) -> str | None:
        """Deterministic slash-commands available to any active bound member in their private DM."""
        if chat_id != str(telegram_user_id):
            return None
        raw = (text or "").strip()
        if not raw.startswith("/"):
            return None
        parts = raw.split(maxsplit=1)
        cmd = parts[0].split("@", 1)[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        if cmd not in {"/woonplaats", "/weer", "/route", "/dagoverzicht", "/weekoverzicht"}:
            return None
        current = _utc_now(now)
        state = self._read_readonly(current)
        matched = next(
            (
                m
                for m in state.get("members", [])
                if m.get("telegram_user_id") == telegram_user_id and m.get("status") == "active"
            ),
            None,
        )
        if matched is None:
            return None
        if cmd in {"/weer", "/route", "/dagoverzicht", "/weekoverzicht"}:
            if matched.get("role") not in {"gezinshoofd", "gezin", "familie_extern"}:
                return None
            from eva.operations.personal_briefing_daemon import PersonalBriefingService

            kind_map = {
                "/weer": "weer",
                "/route": "eerste_afspraak_route",
                "/dagoverzicht": "dagoverzicht",
                "/weekoverzicht": "weekoverzicht",
            }
            rt_root = self.directory.parent.parent if self.directory.name == "model-providers" else self.directory.parent
            res = PersonalBriefingService(rt_root).build_and_deliver_briefing(
                kind=kind_map[cmd],
                target_person=str(matched["member_id"]),
                caller_member_id=str(matched["member_id"]),
                caller_role=str(matched["role"]),
                deliver_telegram=False,
                now=current,
            )
            return str(res.get("text_nl") or "Geen overzicht beschikbaar.")
        if not arg:
            cur_loc = str(matched.get("home_location") or "").strip()
            return (
                f"Jouw ingestelde woonplaats is: {cur_loc}"
                if cur_loc
                else "Je hebt nog geen woonplaats ingesteld. Stuur `/woonplaats <Plaatsnaam>` (bijv. `/woonplaats Groningen`)."
            )
        if matched.get("role") == "gezinshoofd":
            tokens = arg.split(maxsplit=1)
            if len(tokens) == 2:
                other = next(
                    (
                        m
                        for m in state.get("members", [])
                        if m.get("display_name", "").lower() == tokens[0].lower()
                        or m.get("member_id", "").lower() == tokens[0].lower()
                    ),
                    None,
                )
                if other is not None:
                    self.set_home_location(
                        target=str(other["member_id"]),
                        home_location=tokens[1],
                        now=current,
                    )
                    return f"Woonplaats van '{other['display_name']}' is ingesteld op '{tokens[1].strip()}'."
        self.set_home_location(
            target=str(matched["member_id"]),
            home_location=arg,
            now=current,
        )
        return f"Jouw woonplaats is ingesteld op '{arg.strip()}'."

    def handle_owner_telegram_command(
        self,
        *,
        telegram_user_id: int,
        chat_id: str,
        text: str,
        now: datetime | None = None,
    ) -> str | None:
        """Deterministic, zero-token Gezinshoofd slash-commands strictly limited to the owner's private DM."""
        owner_id = self.owner_telegram_id
        if telegram_user_id != owner_id or chat_id != str(owner_id):
            return None
        raw = (text or "").strip()
        if not raw.startswith("/"):
            return None
        parts = raw.split(maxsplit=1)
        cmd = parts[0].split("@", 1)[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        if cmd in {"/woonplaats", "/weer", "/route", "/dagoverzicht", "/weekoverzicht"}:
            return self.handle_member_telegram_command(
                telegram_user_id=telegram_user_id,
                chat_id=chat_id,
                text=text,
                now=now,
            )
        current = _utc_now(now)

        try:
            if cmd in ("/gezin", "/leden"):
                st = self.status(now=current)
                lines = ["Gezinshoofd-overzicht (gekoppelde personen):"]
                for m in st["members"]:
                    status_lbl = "actief" if m["status"] == "active" else "gepauzeerd"
                    tg_lbl = f"Telegram {m['telegram_user_id']}" if m.get("telegram_user_id") else "nog geen Telegram"
                    loc_lbl = f" · 📍 {m['home_location']}" if m.get("home_location") else ""
                    lines.append(f"- {m['display_name']} [{m['role']}] · {status_lbl} ({tg_lbl}){loc_lbl}")
                pending = [i for i in st["invites"] if i["status"] == "pending"]
                if pending:
                    lines.append("\nOpen eenmalige uitnodigingen:")
                    for inv in pending:
                        lines.append(f"- {inv['label']} [{inv['role']}] · geldig t/m {inv['expires_at']} ({inv['invite_id']})")
                lines.append(
                    "\nSnelcommando's:\n"
                    "/uitnodigen <Naam> [gezin|familie_extern|bekende|gast] — maak eenmalige 1-klik link\n"
                    "/rol <Naam> <gezin|familie_extern|bekende|gast> — wijzig rol\n"
                    "/woonplaats <Naam> <Plaats> — stel woonplaats in voor weer & routes\n"
                    "/intrekken <Naam> — pauzeer persoon of trek link in\n"
                    "/heractiveren <Naam> — activeer gepauzeerde persoon\n"
                    "/eva — bekijk of wijzig Eva's stijl & huisregels\n"
                    "/netwerk — scan je thuisnetwerk op apparaten & camera's\n"
                    "/koppel <apparaat-id> [kamer] — keur apparaat goed & activeer orgaan\n"
                    "/kluis <apparaat-id> <geheim> — sla wachtwoord versleuteld op (buiten LLM & gewist uit chat)\n"
                    "/huisveld — bekijk ruimtelijk bewegingsveld & actieve organen"
                )
                return "\n".join(lines)

            if cmd == "/uitnodigen":
                if not arg:
                    return (
                        "Gebruik: /uitnodigen <Naam> [gezin|familie_extern|bekende|gast]\n"
                        "Voorbeelden:\n"
                        "- `/uitnodigen Dochter gezin`\n"
                        "- `/uitnodigen Mama familie_extern`\n"
                        "- `/uitnodigen Bezoeker gast`"
                    )
                tokens = arg.split()
                role: InviteRoleKind = "gast"
                if len(tokens) >= 2 and tokens[-1].lower() in _ROLE_ALIASES:
                    role = normalize_person_role(tokens[-1])
                    name = " ".join(tokens[:-1])
                else:
                    name = arg
                created = self.create_invite(label=name, role=role, now=current)
                if created["bot_username"]:
                    return (
                        f"Eenmalige uitnodigingslink aangemaakt voor {created['label']} (rol: {created['role']}, 24 uur geldig):\n"
                        f"{created['deep_link']}\n\n"
                        "Stuur deze link door. Zodra diegene op 'Start' tikt, koppelt Eva automatisch met gescheiden privacygrens en verbrandt de link direct."
                    )
                return (
                    f"Eenmalige uitnodiging aangemaakt voor {created['label']} (rol: {created['role']}, 24 uur geldig).\n"
                    f"Laat diegene dit eenmalige startbericht naar jouw Eva-bot sturen:\n{created['start_command']}"
                )

            if cmd == "/intrekken":
                if not arg:
                    return "Gebruik: /intrekken <Naam of uitnodigings-ID>"
                self.update_member_or_invite(action="pause_member", target=arg, now=current)
                return f"Toegang of uitnodiging voor '{arg}' is direct ingetrokken/gepauzeerd."

            if cmd == "/heractiveren":
                if not arg:
                    return "Gebruik: /heractiveren <Naam>"
                self.update_member_or_invite(action="activate_member", target=arg, now=current)
                return f"Toegang voor '{arg}' is weer geactiveerd."

            if cmd == "/rol":
                tokens = arg.rsplit(maxsplit=1)
                if len(tokens) != 2 or tokens[1].lower() not in _ROLE_ALIASES:
                    return "Gebruik: /rol <Naam> <gezin|familie_extern|bekende|gast>"
                new_role = normalize_person_role(tokens[1])
                self.update_member_or_invite(action="set_role", target=tokens[0], role=new_role, now=current)
                return f"Rol van '{tokens[0]}' is gewijzigd naar '{new_role}'."

            if cmd == "/eva":
                if not arg:
                    st = self.status(now=current)
                    prof = st["eva_profile"]
                    rules = "\n".join(
                        f"{idx}. {r}" for idx, r in enumerate(prof["household_rules"], start=1)
                    ) or "(geen)"
                    return (
                        f"Eva-profiel (v{st['revision']}):\n"
                        f"- Naam: {prof['display_name']}\n"
                        f"- Persoonlijkheid: {prof['persona_summary']}\n"
                        f"- Spreekstijl: {prof['tone_guidelines']}\n"
                        f"- Huisregels:\n{rules}\n\n"
                        "Aanpassen:\n"
                        "/eva persoonlijkheid <nieuwe omschrijving>\n"
                        "/eva stijl <nieuwe spreekstijl>\n"
                        "/eva regel + <nieuwe huisregel>\n"
                        "/eva regel - <nummer>\n"
                        "/eva herstel"
                    )
                sub_parts = arg.split(maxsplit=1)
                sub = sub_parts[0].lower()
                rest = sub_parts[1].strip() if len(sub_parts) > 1 else ""
                if sub == "herstel":
                    st = self.rollback_eva_profile(now=current)
                    return f"Eva-profiel teruggezet naar vorige versie (nu v{st['revision']})."
                if sub == "naam" and rest:
                    st = self.update_eva_profile(display_name=rest, now=current)
                    return f"Naam bijgewerkt naar '{st['eva_profile']['display_name']}' (v{st['revision']})."
                if sub in ("persoonlijkheid", "karakter") and rest:
                    st = self.update_eva_profile(persona_summary=rest, now=current)
                    return f"Eva's persoonlijkheid is bijgewerkt (v{st['revision']})."
                if sub in ("stijl", "toon") and rest:
                    st = self.update_eva_profile(tone_guidelines=rest, now=current)
                    return f"Eva's spreekstijl is bijgewerkt (v{st['revision']})."
                if sub == "regel" and rest.startswith("+"):
                    rule_text = rest[1:].strip()
                    st_before = self.status(now=current)
                    rules = [*st_before["eva_profile"]["household_rules"], rule_text]
                    st = self.update_eva_profile(household_rules=rules, now=current)
                    return f"Huisregel toegevoegd (#{len(st['eva_profile']['household_rules'])}, v{st['revision']})."
                if sub == "regel" and rest.startswith("-"):
                    num_str = rest[1:].strip()
                    if not num_str.isdigit():
                        return "Gebruik: /eva regel - <regelnummer>"
                    idx = int(num_str) - 1
                    st_before = self.status(now=current)
                    rules = list(st_before["eva_profile"]["household_rules"])
                    if not 0 <= idx < len(rules):
                        return f"Regelnummer {idx + 1} bestaat niet."
                    removed = rules.pop(idx)
                    st = self.update_eva_profile(household_rules=rules, now=current)
                    return f"Huisregel verwijderd ('{removed}', v{st['revision']})."
                return (
                    "Onbekend /eva-subcommando. Gebruik /eva voor het overzicht, of pas alles "
                    "visueel aan in het Gezinshoofd-paneel van het dashboard."
                )

            if cmd in ("/netwerk", "/scan", "/apparaten"):
                from eva.application.home_proprioception import HomeProprioceptionManager

                hp = HomeProprioceptionManager(self.directory)
                subnets = [s.strip() for s in arg.split(",") if s.strip()] if arg else None
                st = hp.run_lan_scan(subnets=subnets, max_subnets=3 if subnets else 1, now=current)
                devs = st["devices"]
                if not devs:
                    return (
                        f"LAN-scan uitgevoerd op {', '.join(st['scanned_subnets']) or 'lokaal netwerk'} — "
                        "nog geen ondersteunde slimme apparaten gevonden.\n"
                        "Tip: zit je IoT/camera-apparatuur op een apart VLAN? Stuur bijv. `/scan 10.0.30.0/24`."
                    )
                lines = [f"Thuisnetwerk-scan ({', '.join(st['scanned_subnets'])}):"]
                pending = [d for d in devs if d["consent_status"] == "pending_consent"]
                approved = [d for d in devs if d["consent_status"] == "approved"]
                if pending:
                    lines.append("\nWacht op jouw toestemming:")
                    for d in pending:
                        auth_lbl = (
                            "wachtwoord nodig"
                            if d["auth_requirement"] in ("password_or_token", "rtsp_credentials")
                            else ("Hue-knop" if d["auth_requirement"] == "pairing_button" else "direct")
                        )
                        lines.append(f"- {d['display_name']} [{d['device_id']}] · {auth_lbl}")
                if approved:
                    lines.append("\nGekoppeld & actief:")
                    for d in approved:
                        vault_lbl = " · 🔐 kluis actief" if d.get("has_credential") else ""
                        lines.append(
                            f"- {d['display_name']} [{d['device_id']}] ({d['room_id']}){vault_lbl}"
                        )
                lines.append(
                    "\nActies:\n"
                    "/koppel <apparaat-id> [kamer] — geef toestemming & activeer\n"
                    "/negeer <apparaat-id> — negeer apparaat\n"
                    "/kluis <apparaat-id> <wachtwoord/token> — versleuteld opslaan buiten LLM"
                )
                return "\n".join(lines)

            if cmd == "/koppel":
                if not arg:
                    return "Gebruik: /koppel <apparaat-id> [optioneel kamernaam]"
                from eva.application.home_proprioception import HomeProprioceptionManager

                hp = HomeProprioceptionManager(self.directory)
                parts_k = arg.split(maxsplit=1)
                dev_ref = parts_k[0]
                room_ref = parts_k[1].strip() if len(parts_k) > 1 else None
                st = hp.set_device_consent(
                    device_id=dev_ref,
                    consent_status="approved",
                    room_id=room_ref,
                    now=current,
                )
                matched_id = st.get("matched_device_id")
                matched_dev = next(
                    (d for d in st["devices"] if d["device_id"] == matched_id),
                    None,
                )
                if matched_dev and matched_dev["kind"] == "philips_hue_bridge" and not matched_dev.get("has_credential"):
                    try:
                        hp.pair_philips_hue_bridge(matched_dev["device_id"], now=current)
                        return (
                            f"Philips Hue Bridge '{matched_dev['display_name']}' is goedgekeurd én direct gekoppeld "
                            "met een sleutel in mijn versleutelde kluis!"
                        )
                    except (ValueError, RuntimeError) as hue_err:
                        return f"Hue Bridge goedgekeurd. Nog 1 stap voor koppeling: {hue_err}"
                if (
                    matched_dev
                    and matched_dev["auth_requirement"] in ("password_or_token", "rtsp_credentials")
                    and not matched_dev.get("has_credential")
                ):
                    return (
                        f"'{matched_dev['display_name']}' is goedgekeurd (digitaal orgaan klaar in kamer '{matched_dev['room_id']}').\n"
                        f"Stuur nu veilig het wachtwoord of token met:\n"
                        f"/kluis {matched_dev['device_id']} <wachtwoord-of-token>\n"
                        "(Ik sla dit AES-256 versleuteld op buiten het taalmodel en wis je bericht direct uit de chat.)"
                    )
                dev_label = matched_dev["display_name"] if matched_dev else dev_ref
                return f"'{dev_label}' is goedgekeurd en het digitale orgaan is direct geactiveerd."

            if cmd == "/negeer":
                if not arg:
                    return "Gebruik: /negeer <apparaat-id>"
                from eva.application.home_proprioception import HomeProprioceptionManager

                hp = HomeProprioceptionManager(self.directory)
                hp.set_device_consent(device_id=arg, consent_status="ignored", now=current)
                return f"Apparaat '{arg}' staat op genegeerd; ik vraag er niet meer om."

            if cmd == "/kamer":
                tokens = arg.split(maxsplit=1)
                if len(tokens) != 2:
                    return "Gebruik: /kamer <apparaat-id> <kamernaam>"
                from eva.application.home_proprioception import HomeProprioceptionManager

                hp = HomeProprioceptionManager(self.directory)
                hp.assign_device_room(device_id=tokens[0], room_id=tokens[1], now=current)
                return f"Apparaat '{tokens[0]}' is gekoppeld aan ruimte '{tokens[1]}'."

            if cmd == "/huisveld":
                from eva.application.home_proprioception import HomeProprioceptionManager

                hp = HomeProprioceptionManager(self.directory)
                st = hp.status(now=current)
                lines = ["Ruimtelijk Aanwezigheidsveld & Digitale Organen (0 tokens):"]
                if st["rooms"]:
                    for r in st["rooms"]:
                        pct = int(round(r["occupancy_probability"] * 100))
                        mot = int(round(r["motion_energy"] * 100))
                        mods = ", ".join(r["active_modalities"]) or "rust"
                        lines.append(f"- {r['room_id']}: aanwezigheid {pct}% · beweging {mot}% ({mods})")
                else:
                    lines.append("- Nog geen actieve kamer-signalen gemeten.")
                if st["organs"]:
                    lines.append(f"\nActieve digitale organen ({len(st['organs'])}):")
                    for org in st["organs"]:
                        lines.append(f"- {org['organ_id']} [{org['organ_type']}] · {org['status']}: {org['last_result_summary']}")
                lines.append(f"\nVersleutelde kluis-items: {st['vault_entries_count']}")
                return "\n".join(lines)

            if cmd in ("/kluis", "/wachtwoord"):
                if not arg or len(arg.split(maxsplit=1)) < 2:
                    return (
                        "Gebruik: /kluis <apparaat-id> <wachtwoord-of-token>\n"
                        "Dit wordt vóór het taalmodel onderschept, AES-256-GCM versleuteld opgeslagen "
                        "en direct uit de Telegram-chat verwijderd."
                    )
                dev_id, secret_val = arg.split(maxsplit=1)
                from eva.application.home_proprioception import HomeProprioceptionManager

                hp = HomeProprioceptionManager(self.directory)
                meta = hp.store_device_secret(
                    device_ref=dev_id,
                    raw_secret=secret_val,
                    now=current,
                )
                return (
                    f"🔐 Geheim veilig versleuteld opgeslagen in mijn kluis voor '{meta['device_id']}' "
                    "(buiten het taalmodel en buiten het gesprekslogboek)."
                )
        except (ValueError, PermissionError, RuntimeError) as exc:
            return f"Kon wijziging niet toepassen: {exc}"

        return None


__all__ = [
    "DEFAULT_EVA_PROFILE",
    "DEFAULT_LOLA_TELEGRAM_ID",
    "DEFAULT_OWNER_TELEGRAM_ID",
    "HouseholdHeadSettings",
    "INVITE_TOKEN_PATTERN",
    "InviteRoleKind",
    "RoleKind",
    "normalize_person_role",
]
