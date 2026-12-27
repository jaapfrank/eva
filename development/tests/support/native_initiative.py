"""Synthetic owner and costless initiative binding shared by the PostgreSQL tests."""

from dataclasses import replace
from datetime import UTC, datetime
import json

import pytest

from eva.adapters.postgres import initiative_execution as native
from eva.adapters.postgres.conversation_actions import PostgresPersonalInterestStore
from eva.adapters.postgres.owner_initiatives import PostgresOwnerInitiatives
from eva.adapters.postgres.sensory_events import PostgresSensoryEventStore
from eva.application.free_will import FreeWillDecision, PersonalInitiativeProposal
from eva.bootstrap.native_initiative_work import configured_initiative_authority
from tests.postgres.test_delegated_work_store import _id, _seed_authority
from tests.postgres.test_sensory_admission import _event

NOW = datetime(2026, 8, 26, 12, 0, tzinfo=UTC)


@pytest.fixture
def costless_native(postgres_engine, tmp_path, monkeypatch):
    label = "costless-" + tmp_path.name
    authority, _, binding = _seed_authority(postgres_engine, label)
    owner = _id(label, "principal")
    tenant, installation = "native-" + label, "home"
    source = PostgresSensoryEventStore(postgres_engine, tenant_id=tenant,
        installation_id=installation, initiative_principal_id=str(owner))
    source.retain(replace(_event(label), occurred_at=NOW))
    sensory_claim = source.claim_next(now=NOW)
    assert sensory_claim is not None
    source.complete(sensory_claim, FreeWillDecision("silence", "Relevant idea", 0, "fixture",
        initiative=PersonalInitiativeProposal("Useful contribution", "Known owner context", "Prepare useful material")), now=NOW)
    store = PostgresPersonalInterestStore(postgres_engine)
    claim = store.claim_next(tenant_id=tenant, installation_id=installation, now=NOW)
    assert claim is not None and claim.execution_mode == "autonomous_task"
    control = PostgresOwnerInitiatives(postgres_engine, tenant_id=tenant,
        installation_id=installation, owner=owner, binding=binding, authority_scope=authority)
    class FixedTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW
    monkeypatch.setattr(native, "datetime", FixedTime)
    args = {"type": "object", "properties": {"path": {"type": "string", "const": str(tmp_path / "result.txt")},
        "content": {"type": "string", "maxLength": 1000}}, "required": ["path", "content"], "additionalProperties": False}
    policy = {"contract": "EvaCostlessInitiativeMandate/v1", "mandate_id": "owner-costless-v1",
        "owner_principal_id": str(owner), "tenant_scope": str(control._scope.tenant_id),
        "installation_scope": str(control._scope.installation_id), "enabled": True,
        "authorization_source": "explicit owner test mandate", "capabilities": [{
            "action_name": "save_private_result", "configuration_sha256": "a" * 64,
            "tool_name": "private.write", "observation_tool_name": "private.read",
            "new_cost_eur_cents": 0, "new_obligation": False,
            "data_scope": "owner_private_local", "communication_scope": "none",
            "cost_evidence": "local filesystem, no metered provider or external recipient",
            "execute_schema": args, "observe_schema": args}]}
    path = tmp_path / "mandate.json"
    path.write_text(json.dumps(policy)); path.chmod(0o600)
    monkeypatch.setenv("EVA_INITIATIVE_MANDATE_FILE", str(path))
    auth = configured_initiative_authority(control)
    return auth, claim, store, control, source, path, policy
