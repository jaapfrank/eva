"""PersonDirectory <-> Telegram ingress, PostgreSQL principal authority, and bindings bridge (#190)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
from typing import Any
from uuid import UUID, uuid5

import sqlalchemy as sa

from eva.adapters.credentials.telegram_bindings import load_principal_bindings
from eva.adapters.postgres.current_catalog import metadata
from eva.adapters.postgres.operational_timeline import PostgresOperationalTimeline, TimelineScope
from eva.application.household_head_settings import HouseholdHeadSettings, INVITE_TOKEN_PATTERN
from eva.application.telegram_ingress import TelegramInboundMessage, TelegramPrincipalBinding, TelegramPrincipalBindings
from eva.contracts.base import JsonValue
from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.evidence import EvidenceEnvelopeV2
from eva.data_paths import core_model_provider_dir

_LOG = logging.getLogger(__name__)
_START_INVITE_RE = re.compile(r"^(?:/start(?:@[A-Za-z0-9_]+)?\s+)?(inv_[A-Za-z0-9_-]{42,46})$")
_SECRET_CMD_RE = re.compile(r"^/(?:kluis|wachtwoord)(?:@[A-Za-z0-9_]+)?(?:\s+|$)", re.I)
_MUTATING_OWNER_CMDS = frozenset({"/uitnodigen", "/intrekken", "/heractiveren", "/rol", "/woonplaats", "/eva"})
_RETENTION_POLICY = "retention:dashboard-owner:10y"


def extract_invite_token(text: str | None) -> str | None:
    if not text:
        return None
    m = _START_INVITE_RE.fullmatch(text.strip())
    return m.group(1) if m is not None and INVITE_TOKEN_PATTERN.fullmatch(m.group(1)) else None


def is_secret_slash_command(text: str | None) -> bool:
    return bool(text and _SECRET_CMD_RE.match(text.strip()))


def _atomic_write_json_if_changed(path: Path, payload: dict[str, Any]) -> bool:
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    if path.is_file():
        try:
            if path.read_bytes() == encoded:
                return False
        except OSError:
            pass
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.parent / f".{path.name}.{secrets.token_hex(6)}.tmp"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, encoded)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(str(tmp), str(path))
    return True


def _parse_uuid(value: str | None) -> UUID | None:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = UUID(value.strip())
        return parsed if str(parsed) == value.strip().lower() else None
    except ValueError:
        return None


def _build_evidence_row(
    *, tenant: UUID, inst: UUID, bid: UUID, pid: UUID, ev_id: UUID, subj_hash: bytes, captured_at: datetime, retention_until: datetime
) -> dict[str, Any]:
    ts_iso = captured_at.strftime("%Y-%m-%dT%H:%M:%SZ")
    ret_iso = retention_until.strftime("%Y-%m-%dT%H:%M:%SZ")
    subj: dict[str, JsonValue] = {
        "binding_id": str(bid), "channel": "private", "installation_id": str(inst),
        "principal_id": str(pid), "provider": "telegram", "subject_sha256": subj_hash.hex(), "tenant_id": str(tenant),
    }
    subj_sha = canonical_sha256(subj)
    ev = EvidenceEnvelopeV2.model_validate({
        "schema_version": 2, "contract": "EvidenceEnvelope/v2", "evidence_id": str(ev_id), "tenant_id": str(tenant),
        "aggregate_type": "telegram_person_binding", "aggregate_id": str(bid), "sequence": 1,
        "idempotency_key": "invite-verification:v1", "producer": "eva.person_directory.bridge",
        "subject_contract": "TelegramPersonBinding/v1", "subject_id": str(bid), "subject_payload_sha256": subj_sha,
        "object_ref_id": None, "object_sha256": None, "predecessor_sha256": None, "provenance_refs": [],
        "captured_at": ts_iso, "privacy_class": "restricted", "retention_until": ret_iso,
    })
    payload = ev.model_dump(mode="json")
    return {
        "tenant_id": tenant, "installation_id": inst, "evidence_id": ev_id, "aggregate_type": ev.aggregate_type,
        "aggregate_id": ev.aggregate_id, "sequence": 1, "idempotency_key": ev.idempotency_key, "producer": ev.producer,
        "subject_contract": ev.subject_contract, "subject_id": ev.subject_id, "subject_payload_sha256": bytes.fromhex(subj_sha),
        "object_ref_id": None, "object_sha256": None, "predecessor_sha256": None, "provenance_refs": [],
        "captured_at": captured_at, "privacy_class": "restricted", "retention_policy_id": _RETENTION_POLICY,
        "retention_until": retention_until, "payload": payload, "payload_sha256": bytes.fromhex(canonical_sha256(payload)),
    }


class PersonDirectoryTelegramBridge:
    """Keep HouseholdHeadSettings, PostgreSQL principals/bindings, and Telegram bindings in lockstep."""

    def __init__(
        self, *, engine: sa.Engine | None, provider: Any, bindings_file: str | Path | None = None,
        mp_dir: Path | str | None = None, owner_principal_id: str | None = None, owner_binding_id: str | None = None,
        authority_tenant_id: str | None = None, authority_installation_id: str | None = None,
    ) -> None:
        self._engine = engine
        self._provider = provider
        self._bindings_path = Path(bindings_file) if bindings_file else None
        self._mp_dir = Path(mp_dir) if mp_dir else core_model_provider_dir()
        self._owner_pid = (owner_principal_id or os.environ.get("EVA_RUNTIME_PRINCIPAL_ID", "")).strip()
        self._owner_bid = (owner_binding_id or os.environ.get("EVA_DASHBOARD_PRINCIPAL_BINDING_ID", "")).strip()
        self._auth_tenant = _parse_uuid(authority_tenant_id or os.environ.get("EVA_DASHBOARD_TENANT_ID", ""))
        self._auth_inst = _parse_uuid(authority_installation_id or os.environ.get("EVA_DASHBOARD_INSTALLATION_ID", ""))
        self._bootstrapped = False

    def hh_state_mtime_ns(self) -> int:
        state_file = self._mp_dir / "household-head-state.json"
        try:
            return state_file.stat().st_mtime_ns if state_file.is_file() else 0
        except OSError:
            return 0

    def _hh(self) -> HouseholdHeadSettings | None:
        if (self._mp_dir / "household-head-state.json").is_file():
            return HouseholdHeadSettings(self._mp_dir)
        # A delivery address or the order of the file cannot establish ownership.
        # Leave recoverable bindings untouched when the directory is incomplete.
        if not self._owner_pid or self._bindings_path is None:
            return None
        try:
            rows = load_principal_bindings(str(self._bindings_path)).bindings
        except (OSError, RuntimeError, TypeError, ValueError, AttributeError):
            return None
        owners = [r for r in rows if r.principal_id == self._owner_pid
                  and type(r.telegram_user_id) is int and str(r.telegram_user_id) in r.allowed_chat_ids
                  and (not self._owner_bid or r.principal_binding_id in (None, self._owner_bid))]
        if len(owners) != 1:
            return None
        return HouseholdHeadSettings(self._mp_dir, owner_telegram_id=owners[0].telegram_user_id)

    def bootstrap(self, *, now: datetime | None = None) -> TelegramPrincipalBindings | None:
        if not self._bootstrapped:
            self._bootstrapped = True
            call_fn = getattr(self._provider, "_call", None)
            if callable(call_fn):
                try:
                    me = call_fn("getMe", {}, maximum_response_bytes=4096)
                    hh = self._hh()
                    if hh is not None and isinstance(me, dict) and isinstance(me.get("username"), str):
                        hh.register_bot_username(me["username"], force=True, now=now)
                except Exception:
                    pass
        return self.sync_all(now=now)

    def _sync_postgres_principals(self, members: list[dict[str, Any]], *, now: datetime) -> dict[int, tuple[str, str]]:
        rebound_ids: dict[int, tuple[str, str]] = {}
        if self._engine is None or self._auth_tenant is None or self._auth_inst is None:
            return rebound_ids
        if self._engine.url.get_backend_name() != "postgresql":
            return rebound_ids
        installations = metadata.tables["eva_core.installations"]
        principals = metadata.tables["eva_core.principals"]
        bindings = metadata.tables["eva_core.principal_bindings"]
        evidence_tbl = metadata.tables["eva_evidence.evidence_envelopes"]
        scope = TimelineScope(self._auth_tenant, self._auth_inst)
        captured_at = now.astimezone(UTC).replace(microsecond=0)
        retention_until = captured_at + timedelta(days=3650)
        owner_bid_uuid, owner_pid_uuid = _parse_uuid(self._owner_bid), _parse_uuid(self._owner_pid)

        try:
            with self._engine.begin() as conn:
                PostgresOperationalTimeline(self._engine, scope)._scope(conn)
                inst_ok = conn.execute(sa.select(installations.c.installation_id).where(
                    installations.c.tenant_id == self._auth_tenant, installations.c.installation_id == self._auth_inst,
                )).one_or_none()
                if inst_ok is None:
                    return rebound_ids

                existing_tg = conn.execute(sa.select(
                    bindings.c.principal_binding_id, bindings.c.principal_id,
                    bindings.c.external_subject_sha256, bindings.c.status, bindings.c.revision,
                ).where(
                    bindings.c.tenant_id == self._auth_tenant,
                    bindings.c.provider_id == "telegram", bindings.c.channel_id == "private",
                )).all()
                by_subj = {bytes(r.external_subject_sha256): r for r in existing_tg}
                seen_subj: set[bytes] = set()

                for m in members:
                    if m.get("role") == "gezinshoofd":
                        continue
                    tg_id = m.get("telegram_user_id")
                    pid, bid = _parse_uuid(m.get("principal_id")), _parse_uuid(m.get("principal_binding_id"))
                    if pid is None or bid is None or not isinstance(tg_id, int) or isinstance(tg_id, bool) or tg_id < 1:
                        continue
                    subj_hash = hashlib.sha256(f"eva2-telegram-person-v1:{tg_id}".encode("utf-8")).digest()
                    seen_subj.add(subj_hash)
                    prior = by_subj.get(subj_hash)
                    if prior is not None:
                        pid, bid = prior.principal_id, prior.principal_binding_id
                        if str(pid) != m.get("principal_id") or str(bid) != m.get("principal_binding_id"):
                            m["principal_id"], m["principal_binding_id"] = str(pid), str(bid)
                            rebound_ids[tg_id] = (str(pid), str(bid))

                    is_active = m.get("status") == "active"
                    disp_name = str(m.get("display_name") or "Gezinslid")[:80]
                    ev_id = uuid5(bid, f"telegram-person-verification:v1:{subj_hash.hex()}")
                    try:
                        with conn.begin_nested():
                            existing_p = conn.execute(sa.select(principals.c.status, principals.c.revision).where(
                                principals.c.tenant_id == self._auth_tenant, principals.c.principal_id == pid,
                            )).one_or_none()
                            desired_p = "active" if is_active else "disabled"
                            if existing_p is None:
                                if not is_active:
                                    continue
                                conn.execute(sa.insert(principals).values(
                                    tenant_id=self._auth_tenant, principal_id=pid, principal_type="human",
                                    status="active", display_name=disp_name, privacy_class="restricted", revision=1,
                                    retention_policy_id=_RETENTION_POLICY, retention_until=retention_until,
                                    created_at=captured_at, updated_at=captured_at,
                                ))
                            elif existing_p.status != desired_p:
                                conn.execute(sa.update(principals).where(
                                    principals.c.tenant_id == self._auth_tenant, principals.c.principal_id == pid,
                                ).values(
                                    status=desired_p, display_name=disp_name, revision=int(existing_p.revision) + 1,
                                    retention_until=retention_until, updated_at=captured_at,
                                ))

                            if prior is None and is_active:
                                ev_exists = conn.execute(sa.select(evidence_tbl.c.evidence_id).where(
                                    evidence_tbl.c.tenant_id == self._auth_tenant,
                                    evidence_tbl.c.installation_id == self._auth_inst,
                                    evidence_tbl.c.evidence_id == ev_id,
                                )).one_or_none()
                                if ev_exists is None:
                                    conn.execute(sa.insert(evidence_tbl).values(**_build_evidence_row(
                                        tenant=self._auth_tenant, inst=self._auth_inst, bid=bid, pid=pid,
                                        ev_id=ev_id, subj_hash=subj_hash, captured_at=captured_at, retention_until=retention_until,
                                    )))
                                conn.execute(sa.insert(bindings).values(
                                    tenant_id=self._auth_tenant, principal_binding_id=bid, principal_id=pid,
                                    provider_id="telegram", channel_id="private", external_subject_sha256=subj_hash,
                                    verification_evidence_id=ev_id, status="verified", verified_at=captured_at,
                                    revision=1, retention_policy_id=_RETENTION_POLICY, retention_until=retention_until,
                                    created_at=captured_at, updated_at=captured_at,
                                ))
                            elif prior is not None:
                                desired_b = "verified" if is_active else "revoked"
                                if prior.status != desired_b:
                                    conn.execute(sa.update(bindings).where(
                                        bindings.c.tenant_id == self._auth_tenant, bindings.c.principal_binding_id == bid,
                                    ).values(
                                        status=desired_b, revision=int(prior.revision) + 1,
                                        retention_until=retention_until, updated_at=captured_at,
                                    ))
                    except Exception as m_exc:
                        _LOG.warning("PersonDirectory PG member sync failed: %s", type(m_exc).__name__)

                for subj_bytes, orphan in by_subj.items():
                    if subj_bytes in seen_subj:
                        continue
                    if (owner_bid_uuid and orphan.principal_binding_id == owner_bid_uuid) or (
                        owner_pid_uuid and orphan.principal_id == owner_pid_uuid
                    ):
                        continue
                    try:
                        with conn.begin_nested():
                            if orphan.status != "revoked":
                                conn.execute(sa.update(bindings).where(
                                    bindings.c.tenant_id == self._auth_tenant,
                                    bindings.c.principal_binding_id == orphan.principal_binding_id,
                                ).values(status="revoked", revision=int(orphan.revision) + 1, updated_at=captured_at))
                            p_row = conn.execute(sa.select(principals.c.status, principals.c.revision).where(
                                principals.c.tenant_id == self._auth_tenant, principals.c.principal_id == orphan.principal_id,
                            )).one_or_none()
                            if p_row is not None and p_row.status == "active":
                                conn.execute(sa.update(principals).where(
                                    principals.c.tenant_id == self._auth_tenant, principals.c.principal_id == orphan.principal_id,
                                ).values(status="disabled", revision=int(p_row.revision) + 1, updated_at=captured_at))
                    except Exception as o_exc:
                        _LOG.warning("PersonDirectory PG orphan revoke failed: %s", type(o_exc).__name__)
        except Exception as sync_exc:
            _LOG.warning("PersonDirectory PG sync unavailable: %s", type(sync_exc).__name__)
        return rebound_ids

    def sync_all(self, *, now: datetime | None = None) -> TelegramPrincipalBindings | None:
        current = (now or datetime.now(UTC)).replace(microsecond=0)
        hh = self._hh()
        if hh is None:
            return None
        members = [dict(m) for m in (hh.status(now=current).get("members") or []) if isinstance(m, dict)]
        rebound_ids = self._sync_postgres_principals(members, now=current)
        if rebound_ids and hh.state_file.is_file():
            try:
                with hh._locked():
                    raw_hh = hh._read_unlocked(current)
                    dirty = False
                    for m_row in raw_hh.get("members") or []:
                        tg_v = m_row.get("telegram_user_id") if isinstance(m_row, dict) else None
                        if isinstance(tg_v, int) and tg_v in rebound_ids:
                            m_row["principal_id"], m_row["principal_binding_id"] = rebound_ids[tg_v]
                            dirty = True
                    if dirty:
                        hh._write_unlocked(raw_hh)
            except Exception:
                pass

        if self._bindings_path is None:
            return None
        existing_by_tg: dict[int, dict[str, Any]] = {}
        if self._bindings_path.is_file():
            try:
                for item in json.loads(self._bindings_path.read_text(encoding="utf-8")).get("bindings") or []:
                    if isinstance(item, dict) and isinstance(item.get("telegram_user_id"), int):
                        existing_by_tg[int(item["telegram_user_id"])] = dict(item)
            except Exception:
                pass

        strict_rows: list[dict[str, Any]] = []
        seen_tg: set[int] = set()
        for m in members:
            tg_id = m.get("telegram_user_id")
            if m.get("status") != "active" or not isinstance(tg_id, int) or isinstance(tg_id, bool) or tg_id < 1 or tg_id in seen_tg:
                continue
            seen_tg.add(tg_id)
            prior = existing_by_tg.get(tg_id)
            is_owner = m.get("role") == "gezinshoofd"
            if is_owner and prior is not None:
                pid = str(prior.get("principal_id") or self._owner_pid or m.get("principal_id"))
                bid = str(prior.get("principal_binding_id") or self._owner_bid or m.get("principal_binding_id"))
                chats = sorted(set([str(tg_id), *[str(c) for c in (prior.get("allowed_chat_ids") or [])]]))
            elif is_owner:
                pid, bid, chats = str(self._owner_pid or m.get("principal_id")), str(self._owner_bid or m.get("principal_binding_id")), [str(tg_id)]
            else:
                pid, bid = str(m.get("principal_id")), str(m.get("principal_binding_id"))
                chats = sorted(set([str(tg_id), *[str(c) for c in (prior.get("allowed_chat_ids") or [])]])) if prior is not None else [str(tg_id)]
            strict_rows.append({"telegram_user_id": tg_id, "principal_id": pid, "principal_binding_id": bid, "allowed_chat_ids": chats})

        if not strict_rows and existing_by_tg:
            strict_rows = list(existing_by_tg.values())
        if not strict_rows:
            return None

        _atomic_write_json_if_changed(self._bindings_path, {"contract": "EvaTelegramPrincipalBindings/v2", "bindings": strict_rows})
        return TelegramPrincipalBindings(tuple(
            TelegramPrincipalBinding(int(r["telegram_user_id"]), str(r["principal_id"]), tuple(r["allowed_chat_ids"]), str(r["principal_binding_id"]) if r.get("principal_binding_id") else None)
            for r in strict_rows
        ))

    def try_redeem_invite(self, message: TelegramInboundMessage, *, now: datetime | None = None) -> tuple[str, str, TelegramPrincipalBindings | None] | None:
        if message.chat_id != str(message.sender_id):
            return None
        token = extract_invite_token(message.text)
        if token is None:
            return None
        hh = self._hh()
        if hh is None:
            return None
        redeemed = hh.redeem_telegram_invite(raw_token=token, telegram_user_id=message.sender_id, now=now)
        if redeemed is None or not redeemed.get("admitted"):
            return None
        updated_bindings = self.sync_all(now=now)
        resolved_pid = updated_bindings.resolve_sender(message.sender_id) if updated_bindings is not None else None
        return str(resolved_pid or redeemed["member"].get("principal_id") or f"person-{message.sender_id}"), str(redeemed["welcome_text"]), updated_bindings

    def handle_command(self, message: TelegramInboundMessage, *, now: datetime | None = None) -> tuple[str, TelegramPrincipalBindings | None] | None:
        if message.chat_id != str(message.sender_id) or not message.text or not message.text.strip().startswith("/"):
            return None
        raw = message.text.strip()
        is_secret = is_secret_slash_command(raw)
        hh = self._hh()
        if hh is None:
            return None
        reply = hh.handle_owner_telegram_command(telegram_user_id=message.sender_id, chat_id=message.chat_id, text=raw, now=now)
        if reply is None:
            reply = hh.handle_member_telegram_command(telegram_user_id=message.sender_id, chat_id=message.chat_id, text=raw, now=now)
        if reply is None:
            return None
        if is_secret and callable(getattr(self._provider, "_call", None)):
            try:
                self._provider._call("deleteMessage", {"chat_id": message.chat_id, "message_id": message.message_id}, maximum_response_bytes=2048)
            except Exception:
                pass
        cmd = raw.split(maxsplit=1)[0].split("@", 1)[0].lower()
        return reply, (self.sync_all(now=now) if cmd in _MUTATING_OWNER_CMDS else None)
