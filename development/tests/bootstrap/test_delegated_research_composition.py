"""Provider-free checks for identical core/worker research composition."""
import asyncio
from dataclasses import replace
from pathlib import Path
import urllib.request

import pytest
from eva.bootstrap import delegated_work_service as service
from eva.bootstrap import delegated_research as research_module
from eva.bootstrap.delegated_work_service import OpenAIDelegatedWorkSettings
from eva.bootstrap.delegated_research import build_public_research_composition
from eva.contracts.runtime_budget import RuntimeResourceBudgetError
from tests.model.test_pydantic_conversation_model import _runtime_budget

ENV = {"EVA_DATABASE_DSN_FILE":"/run/eva/database-dsn",
    "EVA_MODEL_ACCESS_LEASE_FILE":"/run/eva/model-lease/auth.json",
    "EVA_RUNTIME_TENANT_ID":"tenant:test", "EVA_RUNTIME_INSTALLATION_ID":"installation:test",
    "EVA_DELEGATED_WORKER_ID":"worker:test", "EVA_RUNTIME_RESOURCE_BUDGET_FILE":"/run/eva/budget.json"}

@pytest.mark.parametrize('value',['TRUE','1','yes',' false','', 'False'])
def test_research_switch_rejects_non_boolean_strings(value):
    with pytest.raises(RuntimeError):
        OpenAIDelegatedWorkSettings.from_environment(ENV | {'EVA_DELEGATED_RESEARCH_ENABLED':value})


def test_default_worker_does_not_require_a_research_budget():
    settings=OpenAIDelegatedWorkSettings.from_environment({k:v for k,v in ENV.items() if k!='EVA_RUNTIME_RESOURCE_BUDGET_FILE'})
    assert settings.research_enabled is False and settings.research_budget_file is None
    with pytest.raises(RuntimeError):
        OpenAIDelegatedWorkSettings.from_environment({k:v for k,v in ENV.items() if k!='EVA_RUNTIME_RESOURCE_BUDGET_FILE'} | {'EVA_DELEGATED_RESEARCH_ENABLED':'true'})


def fixtures(monkeypatch):
    budget=_runtime_budget(max_input_tokens=65536)
    monkeypatch.setattr('eva.bootstrap.delegated_work_provider.validate_delegated_model_access_lease',lambda path:None)
    monkeypatch.setattr('eva.adapters.credentials.runtime_files.read_private_runtime_file_bytes',lambda path,**kw:budget.to_bytes())
    monkeypatch.setattr(urllib.request,'urlopen',lambda *a,**kw:pytest.fail('composition cannot contact provider'))
    return budget


def test_core_and_worker_factories_have_identical_release_and_budget(monkeypatch):
    budget=fixtures(monkeypatch)
    settings=OpenAIDelegatedWorkSettings.from_environment(ENV | {'EVA_DELEGATED_RESEARCH_ENABLED':'true'})
    core_model,core_profile=build_public_research_composition(model_access_lease_file=settings.model_access_lease_file,resource_budget=budget)
    worker_model,worker_profile=service._research_composition(settings)
    assert core_profile==worker_profile and core_profile.release==worker_profile.release
    assert core_model.research_configuration_sha256()==worker_model.research_configuration_sha256()
    assert worker_model._resource_budget==budget
    payload = worker_model.research_request_payload(question="Find official speech documentation", options=())
    assert "max_tool_calls" not in payload  # Rejected by the subscription endpoint.
    assert "maximaal 3 webacties" in payload["instructions"]
    assert worker_profile.maximum_tool_calls == 3
    assert payload["model"] == "gpt-6.3-astra"
    assert payload["reasoning"]["effort"] == "max"
    assert worker_profile.maximum_cost_usd_micros == 572_288
    previous_hash = worker_model.research_configuration_sha256()
    worker_model._reasoning_effort = "high"
    assert worker_model.research_configuration_sha256() != previous_hash
    worker_model._reasoning_effort = "max"
    assert worker_model._model=='gpt-6.3-astra' and worker_model._reasoning_effort=='max'
    assert worker_model._research_timeout_seconds==60 and worker_profile.maximum_tool_calls==3
    assert worker_profile.maximum_input_tokens==65536 and worker_profile.maximum_output_tokens==1200
    for field in ['research_tenant_id','research_installation_id']:
        with pytest.raises(RuntimeResourceBudgetError):
            service._research_composition(replace(settings,**{field:'other'}))


def test_enabled_entrypoint_reuses_worker_service_composition(monkeypatch):
    fixtures(monkeypatch)
    settings=OpenAIDelegatedWorkSettings.from_environment(ENV | {'EVA_DELEGATED_RESEARCH_ENABLED':'true'})
    observed=[]
    async def composed(actual,model,profile,*,once,household_authority,digital_settings):
        assert household_authority is None and digital_settings is None
        observed.append((actual,profile,once)); return 'completed'
    monkeypatch.setattr(research_module,'serve_research_enabled_work',composed)
    assert asyncio.run(service.serve_openai_delegated_work(settings,once=True))=='completed'
    assert len(observed)==1 and observed[0][0]==settings and observed[0][2] is True


def test_check_validates_research_config_without_provider_or_worker_run(monkeypatch):
    fixtures(monkeypatch)
    settings=OpenAIDelegatedWorkSettings.from_environment(ENV | {'EVA_DELEGATED_RESEARCH_ENABLED':'true'})
    checked=[]
    original=service._research_composition
    def capture(value):
        result=original(value)
        checked.append(result[1].release)
        return result
    monkeypatch.setattr(service,'_research_composition',capture)
    monkeypatch.setattr('eva.bootstrap.delegated_work_provider.verify_delegated_provider_dependencies',lambda:None)
    monkeypatch.setattr(service,'read_runtime_secret_file',lambda *a,**kw:'postgresql://unused/test')
    class Connection:
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def scalar(self,statement): return service._SCHEMA_HEAD
    class Engine:
        def connect(self): return Connection()
        def dispose(self): pass
    monkeypatch.setattr(service.sa,'create_engine',lambda *a,**kw:Engine())
    assert service.check_openai_delegated_work(settings) is None
    assert len(checked)==1


def test_research_tool_limit_is_bound_to_configuration(monkeypatch):
    budget = fixtures(monkeypatch)
    model, profile = build_public_research_composition(model_access_lease_file=Path("/run/eva/model-lease/auth.json"), resource_budget=budget)
    original = model.research_configuration_sha256()
    model._research_maximum_tool_calls = 2
    assert model.research_configuration_sha256() != original
    assert "maximaal 2 webacties" in model.research_request_payload(question="HTTP", options=("HTTP",))["instructions"]


def test_topic_answer_depth_is_bound_without_changing_comparison_or_limits(monkeypatch):
    from eva.adapters.model import pydantic_conversation as provider
    budget = fixtures(monkeypatch)
    model, profile = build_public_research_composition(
        model_access_lease_file=Path("/run/eva/model-lease/auth.json"), resource_budget=budget)
    arguments = {"question": "Wat wordt morgen de temperatuur in Amsterdam?", "options": ("Amsterdam",)}
    topic = model.research_request_payload(**arguments, research_mode="topic")
    comparison = model.research_request_payload(**arguments, research_mode="comparison")
    assert "one to three sentences" in topic["instructions"]
    assert "at least one primary source" in topic["instructions"]
    assert "uncertainty" in topic["instructions"]
    assert "explicitly requests detailed research" in topic["instructions"]
    assert comparison["instructions"].startswith(provider._CURRENT_RESEARCH_INSTRUCTIONS)
    for field in ("model", "reasoning", "tools", "input", "stream", "store"):
        assert topic[field] == comparison[field]
    assert "maximaal 3 webacties" in topic["instructions"]
    before = model.research_configuration_sha256()
    monkeypatch.setattr(provider, "_TOPIC_RESEARCH_INSTRUCTIONS", "changed policy")
    assert model.research_configuration_sha256() != before


def test_appliance_binds_household_to_the_running_research_model(tmp_path, monkeypatch):
    import json
    from eva.operations.appliance_setup import ApplianceSetupService
    budget = fixtures(monkeypatch)
    service = object.__new__(ApplianceSetupService)
    service.runtime_root = tmp_path
    lease = tmp_path / "lease"
    policy = tmp_path / "voice.json"
    monkeypatch.setattr(service, "_ha_voice_policy_path", lambda: policy)
    monkeypatch.setattr(service, "_ha_voice_token_path", lambda: tmp_path / "token")
    for folder in ("private", "identity"):
        (tmp_path / folder).mkdir(mode=0o700)
    for artifact in (lease, tmp_path / "token", tmp_path / "identity/current.json", tmp_path / "identity/trust.json"):
        artifact.write_bytes(b"fixture")
    (tmp_path / "private/runtime-budget.json").write_bytes(budget.to_bytes())
    ids = dict(tenant_id=budget.tenant_id, installation_id=budget.installation_id)
    policy.write_text(json.dumps(dict(**ids, state="enabled", owner_principal_id="owner", policy_id="test",
        household_id="home", principal_binding_id="binding", consent_operation_id="consent",
        devices={"test": "test"}, effective_at="2026-10-10T00:00:00Z", expires_at="2026-12-31T23:59:59Z")))
    policy.chmod(0o600)
    config = service._provision_household_work_files({"ids": ids}, lease_file=lease)
    assert config is not None
    current = json.loads(Path(json.loads(config.read_bytes())["research_policy_file"]).read_bytes())
    _, profile = build_public_research_composition(model_access_lease_file=lease, resource_budget=budget)
    assert current["provider_configuration_sha256"] == profile.configuration_sha256
