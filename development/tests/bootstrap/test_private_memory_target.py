"""Private source readers always resolve the current trusted binding snapshot."""
import json
from types import SimpleNamespace
from uuid import UUID

import pytest

from eva.adapters.credentials import telegram_bindings
from eva.application.telegram_ingress import (
    TelegramPrincipalBinding, TelegramPrincipalBindings, private_memory_target,
)
from eva.bootstrap import private_conversation_resources as resources
from eva.bootstrap.runtime import PostgresHindsightMemoryRuntime
from tests.bootstrap.test_private_conversation_resources import settings


def test_private_memory_resolves_current_binding_on_every_source_lookup(monkeypatch):
    cfg = settings()
    member, grant = UUID(int=11), UUID(int=12)
    entry = dict(telegram_user_id=101, allowed_chat_ids=["101"],
                 principal_id=str(member), principal_binding_id=str(grant))
    reads = []

    def read(path, *, setting_name):
        reads.append(path)
        return json.dumps({"contract": "EvaTelegramPrincipalBindings/v2", "bindings": [entry]})

    monkeypatch.setattr(telegram_bindings, "read_runtime_secret_file", read)
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    monkeypatch.delenv("EVA_MAXIMUM_REPLY_WORDS", raising=False)
    path = cfg.telegram_principal_bindings_file

    def current():
        return telegram_bindings.load_principal_bindings(path)

    runtime = object.__new__(PostgresHindsightMemoryRuntime)
    vars(runtime).update(_engine=None, _runtime_tenant_id=cfg.background_tenant_id,
        _runtime_installation_id=cfg.background_installation_id,
        _dashboard_owner_principal_id=UUID(cfg.background_principal_id),
        _dashboard_principal_binding_id=UUID(cfg.dashboard_principal_binding_id),
        _dashboard_authority_scope=object(), _telegram_principal_bindings=current(),
        _telegram_principal_bindings_loader=current)
    memory = {}
    monkeypatch.setattr(resources, "HindsightMemoryEngine", lambda config, **kw: memory.update(kw))
    monkeypatch.setattr(resources.PostgresOwnerMemorySources, "selected_private_sources",
        lambda self, query, refs, *, now: (self._owner, self._binding))
    resources.build_private_conversation_resources(
        cfg, object(), group_consent=None, household_voice=None, identity_pack=None, refresh_on_start=False)
    lookup = memory["private_source_resolver"]
    query = SimpleNamespace(principal_id="telegram:101", query_purpose="private_conversation")
    assert runtime.private_person_memory_sources()._owner == UUID(cfg.background_principal_id)
    reads.clear()
    assert lookup(query, ()) == (member, grant)
    assert runtime.private_person_memory_sources(query.principal_id)._binding == grant
    assert runtime.private_person_memory_sources(str(member))._owner == member
    # Same path and JSON size, but a different sender. Neither reader may trust the old object.
    entry.update(telegram_user_id=202, allowed_chat_ids=["202"])
    assert lookup(query, ()) == ()
    with pytest.raises(LookupError, match="not bound"):
        runtime.private_person_memory_sources(query.principal_id)
    query.principal_id = "telegram:202"
    assert lookup(query, ()) == (member, grant)
    assert reads == [path] * 6


def test_private_index_keeps_bridge_ambiguity_and_rejects_group_only_alias():
    owner, binding = UUID(int=1), UUID(int=2)
    group = TelegramPrincipalBinding(101, str(owner), ("-999",), str(binding))
    direct = TelegramPrincipalBinding(102, str(owner), ("102",), str(binding))
    other = TelegramPrincipalBinding(103, str(owner), ("103",), str(binding))
    current = TelegramPrincipalBindings((group, direct))
    assert current.contains_binding(principal_id=str(owner), principal_binding_id=binding)
    assert private_memory_target("telegram:102", owner=owner, binding=binding, bindings=current) == (owner, binding)
    with pytest.raises(LookupError):
        private_memory_target("telegram:101", owner=owner, binding=binding, bindings=current)
    with pytest.raises(ValueError, match="ambiguous"):
        private_memory_target(str(owner), owner=owner, binding=binding,
                              bindings=TelegramPrincipalBindings((group, direct, other)))


def test_private_index_skips_legacy_and_never_rescans_all_senders(monkeypatch):
    owner, binding, member, grant = (UUID(int=i) for i in range(1, 5))
    current = TelegramPrincipalBindings((
        TelegramPrincipalBinding(101, str(member), ("101",)),
        TelegramPrincipalBinding(102, str(member), ("102",), str(grant)),
        TelegramPrincipalBinding(103, "not-a-uuid", ("103",), str(grant)),
        TelegramPrincipalBinding(104, str(member), ("104",), str(UUID(int=5))),
    ))
    monkeypatch.setattr(current, "_by_user", object())
    assert private_memory_target(str(member), owner=owner, binding=binding, bindings=current) == (member, grant)
    assert current.private_bridge_principal(principal_id=str(member), principal_binding_id=grant) == "telegram:102"
    with pytest.raises(LookupError, match="invalid"):
        private_memory_target("telegram:103", owner=owner, binding=binding, bindings=current)
    with pytest.raises(LookupError, match="not bound"):
        private_memory_target("telegram:101", owner=owner, binding=binding, bindings=current)
