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
from eva.application.task_runtime import engine
import re
import secrets
from typing import Any, Callable, Iterator, Literal
from uuid import NAMESPACE_URL, UUID, uuid5

RoleKind = Literal["gezinshoofd", "gezin", "familie_extern", "bekende", "gast"]
InviteRoleKind = Literal["gezin", "familie_extern", "bekende", "gast"]

DEFAULT_OWNER_TELEGRAM_ID = 1000000001
DEFAULT_LOLA_TELEGRAM_ID = 1000000002
INVITE_TOKEN_PATTERN = re.compile(r"^inv_[A-Za-z0-9_-]{42,46}$")
BOT_USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_]{3,64}$")


def normalize_person_role(raw: str) -> InviteRoleKind:
    return engine().household_role(raw)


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
    return engine().household_clean(value, field_name, max_len)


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

    def _locked(self):
        return _household_lock(self.directory, self.lock_file)

    def _default_state(self, now: datetime) -> dict[str, Any]:
        return engine().household_default(self.owner_telegram_id, _iso(now))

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

        if engine().household_state(self, raw, now, _iso(now)):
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
        return engine().household_status(state, _iso(current))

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
        return engine().household_sender(state, telegram_user_id, provisioned)

    def active_telegram_bindings(self, *, now: datetime | None = None) -> dict[str, Any]:
        current = _utc_now(now)
        state = self._read_readonly(current)
        return engine().household_bindings(state)

    def _change_profile(self, now, changes):
        current = _utc_now(now)
        with self._locked():
            state = self._read_unlocked(current)
            if engine().household_profile(state, _iso(current), changes):
                self._write_unlocked(state)
        return self.status(now=current)

    def update_eva_profile(
        self,
        *,
        display_name: str | None = None,
        persona_summary: str | None = None,
        tone_guidelines: str | None = None,
        household_rules: list[str] | tuple[str, ...] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        return self._change_profile(now, dict(display_name=display_name, persona_summary=persona_summary,
                                              tone_guidelines=tone_guidelines, household_rules=household_rules))

    def rollback_eva_profile(self, *, now: datetime | None = None) -> dict[str, Any]:
        return self._change_profile(now, None)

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
        if type(ttl_hours) is not int or not 1 <= ttl_hours <= 168:
            raise ValueError("Geldigheid moet tussen 1 en 168 uur liggen")
        current = _utc_now(now)
        raw_token = f"inv_{secrets.token_urlsafe(32)}"
        data = dict(token=raw_token, invite_id=f"inv-{secrets.token_hex(6)}", label=label, role=role,
                    home_location=home_location, notes=notes, bot_username=bot_username,
                    token_sha256=hashlib.sha256(raw_token.encode("ascii")).hexdigest(),
                    expires_at=_iso(current + timedelta(hours=ttl_hours)))
        with self._locked():
            state = self._read_unlocked(current)
            result = engine().household_invite(state, data, _iso(current))
            self._write_unlocked(state)
        return {**result, "state": self.status(now=current)}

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

            result = engine().household_redeem(
                state, matched_invite, telegram_user_id, first_name or "", username, _iso(current))
            if result is not None:
                self._write_unlocked(state)
            return result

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
        data = dict(action=action, target=target, role=role, display_name=display_name,
                    telegram_user_id=telegram_user_id, home_location=home_location, notes=notes,
                    require_new=require_new, validate_new_member=validate_new_member)
        with self._locked():
            state = self._read_unlocked(current)
            owner = self.owner_telegram_id if action == "upsert_member" else None
            engine().household_update(state, data, _iso(current), owner)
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

        return engine().household_context(state, principal_id, conversation_id, self.owner_telegram_id,
                                          self.state_file.is_file())

    def handle_member_telegram_command(
        self,
        *,
        telegram_user_id: int,
        chat_id: str,
        text: str,
        now: datetime | None = None,
    ) -> str | None:
        """Deterministic slash-commands available to any active bound member in their private DM."""
        parsed = engine().household_command(telegram_user_id, chat_id, text, None)
        if parsed is None:
            return None
        return self._member_command(telegram_user_id, parsed, _utc_now(now))

    def _member_command(self, sender, parsed, current):
        command, arg, _ = parsed
        state = self._read_readonly(current)
        decision = engine().household_member_command(self, state, sender, command, arg, current)
        if not isinstance(decision, dict):
            return decision
        from eva.operations.personal_briefing_daemon import PersonalBriefingService
        root = self.directory.parent.parent if self.directory.name == "model-providers" else self.directory.parent
        if decision["kind"] == "home_zone":
            from eva.operations.home_zone import configured_home_town
            town = configured_home_town(root)
            if self._read_readonly(current) != state:
                return None
            return f"Volgens de thuiszone van Home Assistant wonen we in {town}." if town else decision["fallback"]
        res = PersonalBriefingService(root).build_and_deliver_briefing(**decision)
        return str(res.get("text_nl") or "Geen overzicht beschikbaar.")

    def handle_owner_telegram_command(
        self,
        *,
        telegram_user_id: int,
        chat_id: str,
        text: str,
        now: datetime | None = None,
    ) -> str | None:
        """Deterministic, zero-token Gezinshoofd slash-commands strictly limited to the owner's private DM."""
        native = engine()
        parsed = native.household_command(telegram_user_id, chat_id, text, self.owner_telegram_id)
        if parsed is None:
            return None
        current = _utc_now(now)
        cmd, arg, member = parsed
        if member:
            return self._member_command(telegram_user_id, parsed, current)
        try:
            response = native.household_owner_command(self, cmd, arg, current)
            if response is not None:
                return response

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
