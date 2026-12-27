"""Learning projection uses owned receipts, without running an improvement."""
from datetime import timedelta
from types import SimpleNamespace
import hashlib
import json
import pytest
import sqlalchemy as sa
from sqlalchemy.exc import OperationalError
from tests.postgres.test_dashboard_work_context import context_engine, runtime, digital
from tests.postgres.test_private_work_return import setup, NOW
from tests.postgres.test_delegated_work_store import principal_bindings
from eva.adapters.postgres.owner_initiatives import PostgresOwnerInitiatives
from eva.adapters.postgres.operational_timeline import PostgresOperationalTimeline
from eva.bootstrap.dashboard_learning import initiative_history
from eva.contracts.canonical_json import canonical_sha256


@pytest.fixture(autouse=True)
def isolated_learning_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))


def prepared(engine, label, monkeypatch):
    import eva.bootstrap.dashboard_learning as module
    from datetime import datetime
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None): return NOW + timedelta(seconds=20)
    monkeypatch.setattr(module, 'datetime', Clock)
    service, turn, _ = setup(engine, label, voice=False)
    r = runtime(service, turn)
    owner = PostgresOwnerInitiatives(engine, tenant_id=turn.tenant_id,
        installation_id=turn.installation_id, owner=service.owner_principal_id,
        binding=service.principal_binding_id, authority_scope=service.store.scope)
    r._owner_initiatives = lambda: owner
    r._memory = SimpleNamespace(_bank_id=lambda *args: 'existing-bank',
        _recall_style_mirror=lambda bank, person: 'Owned derived style')
    return r, service, turn, owner


def event(owner, thread, name, data, seconds=0):
    PostgresOperationalTimeline(owner._engine, owner._scope).create_thread(
        thread_id=thread, checkpoint_id='checkpoint:'+thread, event_type=name,
        data=data, occurred_at=NOW + timedelta(seconds=seconds))


def test_reflection_and_later_context_are_same_owner_and_exact_digest(context_engine, monkeypatch):
    r, service, turn, owner = prepared(context_engine, 'learning-reflection', monkeypatch)
    principal = str(service.owner_principal_id)
    event(owner, 'own-reflection', 'MEMORY_REFLECTION_COMPLETED', {
        'principal_sha256':hashlib.sha256(principal.encode()).hexdigest(),
        'after_content_sha256':'a'*64, 'before_content_sha256':'b'*64, 'source_fact_count':3})
    event(owner, 'foreign-reflection', 'MEMORY_REFLECTION_COMPLETED', {
        'principal_sha256':hashlib.sha256(b'other-person').hexdigest(), 'after_content_sha256':'f'*64})
    event(owner, 'wrong-person-context', 'CONVERSATION_MODEL_MEMORY_CONTEXT', {
        'principal_id':'other-person', 'style_mirror_sha256':'a'*64}, 1)
    assert initiative_history(r)['learning']['reflections'][0]['later_context_at'] is None
    event(owner, 'own-context', 'CONVERSATION_MODEL_MEMORY_CONTEXT', {
        'principal_id':principal, 'style_mirror_sha256':'a'*64}, 2)
    result = initiative_history(r)['learning']['reflections']
    assert len(result)==1 and result[0]['changed'] and result[0]['later_context_at']
    assert 'geen bewezen gedragsverbetering' in result[0]['meaning']
    with context_engine.begin() as conn:
        conn.execute(principal_bindings.update().where(
            principal_bindings.c.principal_binding_id==service.principal_binding_id).values(status='revoked'))
    with pytest.raises(Exception): initiative_history(r)


def test_component_request_is_not_application_and_no_raw_patch_is_exposed(context_engine, monkeypatch):
    r, service, turn, owner = prepared(context_engine, 'learning-component', monkeypatch)
    wid, _ = digital(service, turn)
    from eva.contracts.delegated_digital_work import DelegatedDigitalWorkSpec
    spec = service.store.load(wid, **service._owner).spec
    assert isinstance(spec, DelegatedDigitalWorkSpec)
    for step, (name, result) in enumerate([
        ('compare_own_component_improvements', {'state':'baseline_retained'}),
        ('apply_reviewed_component_improvement', {'state':'completed','installed':True}),
        ('get_reviewed_component_application', {'state':'completed','installed':True}),
    ]):
        thread='component-draft:'+canonical_sha256({'execution':spec.execution_id,
            'source':spec.source.model_dump(mode='json'), 'step':step})
        event(owner, thread, 'COMPONENT_ACTION_RECORDED', {'name':name,
            'arguments':{'patch':'PRIVATE RAW PATCH'},
            'output':{'status':'verified','operation_result':result}}, step)
    result=initiative_history(r)
    items=result['learning']['components']
    assert len(items)==3
    assert next(x for x in items if x['stage']=='selection')['reference_retained']
    assert not next(x for x in items if x['stage']=='application_request')['applied']
    assert next(x for x in items if x['stage']=='application_status')['applied']
    assert 'PRIVATE RAW PATCH' not in json.dumps(result)
    other, _, _, _=prepared(context_engine, 'learning-component-other', monkeypatch)
    assert initiative_history(other)['learning']['components']==[]


def test_decision_measurements_are_owner_scoped_after_restart(context_engine, monkeypatch, tmp_path):
    from unittest.mock import Mock
    from eva.application.outcome_learning import Case
    from eva.bootstrap.dashboard_learning import _principals
    from eva.operations.aide2_decisions import scope_key, update

    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    runtime, service, source, _ = prepared(context_engine, "decision-scope", monkeypatch)
    assert not initiative_history(runtime)["learning"]["core_learning"]
    scopes = [scope_key(source.tenant_id, source.installation_id, who) for who in _principals(service)]
    cases = [Case("service", True, ("ok",), group=n) for n in range(4)]
    update(Mock(), tmp_path, scopes, cases, 0, NOW)
    report = initiative_history(runtime)["learning"]["core_learning"]
    assert report["holdout_after"] == 2 and report["impact"][0]["opportunities"] == 0
    assert "scopes" not in report and "program" not in report
    other, _, _, _ = prepared(context_engine, "decision-other", monkeypatch)
    assert not initiative_history(other)["learning"]["core_learning"]


def test_dashboard_links_only_the_original_private_job_and_reports_stop(context_engine, monkeypatch, tmp_path):
    from eva.bootstrap.dashboard_learning import _work_steps
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    runtime, service, source, owner = prepared(context_engine, "trace-private", monkeypatch)
    wid, _ = digital(service, source)
    digest = canonical_sha256([source.tenant_id, source.installation_id, source.principal_id,
                               source.conversation_id, source.message_id])
    def read(now):
        rows: list[dict] = [dict(id=digest, steps=[]), dict(id="a"*64, steps=[])]
        works = service.store.list_owned(**service._owner, limit=65)
        with owner._engine.begin() as conn:
            owner._authorize(conn, NOW)
            _work_steps(conn, owner, works, rows, now)
        assert not rows[1]["steps"] and wid not in repr(rows) and source.text not in repr(rows)
        return [s["status"] for s in rows[0]["steps"]]

    assert read(NOW) == ["admitted"]
    service.execute("stop", source, work_id=wid, request_key="stop")
    assert read(NOW + timedelta(seconds=2)) == ["admitted", "stopped"]
    assert read(NOW + timedelta(days=366)) == []
    from eva.bootstrap.dashboard_learning import conversation_history
    assert "traces" not in initiative_history(runtime)["learning"]
    assert conversation_history(runtime)["traces"] == []


@pytest.mark.parametrize("report", ["eva.operations.aide2_decisions", "eva.operations.mcp_plugins.skill_maintenance"])
def test_history_rechecks_binding_after_reading_reports(context_engine, monkeypatch, report):
    from importlib import import_module

    runtime, service, _, _ = prepared(context_engine, "report-" + report.split(".")[-1], monkeypatch)
    reader = import_module(report)
    original = reader.owner_report
    calls = []

    def revoke_during_read(*args, **kwargs):
        result = original(*args, **kwargs)
        with context_engine.begin() as conn:
            changed = conn.execute(principal_bindings.update().where(
                principal_bindings.c.principal_binding_id == service.principal_binding_id
            ).values(status="revoked"))
            assert changed.rowcount == 1
        calls.append(True)
        return result

    monkeypatch.setattr(reader, "owner_report", revoke_during_read)
    with pytest.raises(RuntimeError, match="workboard owner binding is not current"):
        initiative_history(runtime)
    assert calls == [True]


def test_changed_private_alias_during_last_report_withholds_entire_history(context_engine, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from eva.adapters.api.dashboard_access import DashboardAccess
    from eva.adapters.api.dashboard_initiatives import install_dashboard_initiatives
    from eva.operations.mcp_plugins import skill_maintenance

    runtime, service, _, _ = prepared(context_engine, "report-alias", monkeypatch)
    app = FastAPI()
    install_dashboard_initiatives(app, access=DashboardAccess("t" * 32), runtime=runtime)
    client = TestClient(app)
    path = "/internal/v1/dashboard/initiatives/history"
    headers = {"authorization": "Bearer " + "t" * 32}
    first = client.get(path, headers=headers)
    assert first.status_code == 200 and "Owned derived style" in first.text

    def change_alias(directory):
        monkeypatch.setattr(service, "_private_bridge_principal_loader", lambda: "different-alias")
        return {"source": "synthetic-private-report"}

    monkeypatch.setattr(skill_maintenance, "owner_report", change_alias)
    response = client.get(path, headers=headers)
    assert response.status_code == 503
    assert response.json() == {"detail": "initiative history unavailable"}


def test_missing_style_measurements_cannot_prove_later_use(context_engine, monkeypatch):
    r, service, _, owner = prepared(context_engine, "missing-style", monkeypatch)
    principal = str(service.owner_principal_id)
    for index, digest in enumerate((None, "", "incomplete", "a" * 64)):
        event(owner, f"reflection-{index}", "MEMORY_REFLECTION_COMPLETED", {
            "principal_sha256": hashlib.sha256(principal.encode()).hexdigest(),
            "before_content_sha256": "b" * 64, "after_content_sha256": digest,
        })
        event(owner, f"context-{index}", "CONVERSATION_MODEL_MEMORY_CONTEXT", {
            "principal_id": principal, "style_mirror_sha256": digest,
        }, 1)
    event(owner, "newer-reflection", "MEMORY_REFLECTION_COMPLETED", {
        "principal_sha256": hashlib.sha256(principal.encode()).hexdigest(),
        "after_content_sha256": "a" * 64,
    }, 2)
    records = {row["id"]: row for row in initiative_history(r)["learning"]["reflections"]}
    assert records["newer-reflection"]["later_context_at"] is None
    assert records["reflection-3"]["later_context_at"]
    for index in range(3):
        data = records[f"reflection-{index}"]
        assert data["later_context_at"] is None
        assert data["content_sha256"] is None and not data["changed"]


@pytest.mark.parametrize("view", ["conversation_history", "initiative_history"])
def test_history_withheld_when_dashboard_grant_changes_on_final_alias_read(context_engine, monkeypatch, view):
    from uuid import uuid4
    from eva.bootstrap import dashboard_learning

    runtime, service, _, _ = prepared(context_engine, "grant-" + view, monkeypatch)
    reads = 0
    change_at = None

    def current_alias():
        nonlocal reads
        reads += 1
        if reads == change_at:
            monkeypatch.setattr(runtime, "_dashboard_principal_binding_id", uuid4())
        return None

    monkeypatch.setattr(service, "_private_bridge_principal_loader", current_alias)
    getattr(dashboard_learning, view)(runtime)
    assert reads >= 2
    change_at, reads = reads, 0
    with pytest.raises(RuntimeError, match="owner work unavailable"):
        getattr(dashboard_learning, view)(runtime)
    assert runtime._dashboard_principal_binding_id != service.principal_binding_id


@pytest.mark.parametrize("view", ["conversation_history", "initiative_history"])
def test_history_rejects_replaced_initiative_binding_before_read(context_engine, monkeypatch, view):
    from uuid import uuid4
    from eva.bootstrap import dashboard_learning

    runtime, _, _, owner = prepared(context_engine, "different-" + view, monkeypatch)
    monkeypatch.setattr(owner, "_binding", uuid4())
    with pytest.raises(ValueError, match="private history authority differs"):
        getattr(dashboard_learning, view)(runtime)


@pytest.mark.parametrize("view", ["conversation_history", "initiative_history"])
def test_history_withheld_if_alias_changes_during_authority_check(context_engine, monkeypatch, view):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from eva.adapters.api.dashboard_access import DashboardAccess
    from eva.adapters.api.dashboard_initiatives import install_dashboard_initiatives
    from eva.adapters.api.dashboard_work import install_dashboard_work
    from tests.api.test_dashboard_work import FIXTURE_TOKEN, owner_work_headers

    runtime, service, _, _ = prepared(context_engine, "alias-" + view, monkeypatch)
    app = FastAPI()
    access = DashboardAccess(FIXTURE_TOKEN)
    install_dashboard_work(app, access=access, runtime=runtime)
    install_dashboard_initiatives(app, access=access, runtime=runtime)
    client = TestClient(app, client=("127.0.0.1", 51000))
    traces = view == "conversation_history"
    path = "/internal/v1/dashboard/" + ("work/traces" if traces else "initiatives/history")

    def read():
        if traces:
            return client.post(path, headers=owner_work_headers("POST", path), json={})
        return client.get(path, headers={"Authorization": f"Bearer {FIXTURE_TOKEN}"})

    validate = type(service).validate_authority
    checks = 0
    change_at = None

    def validate_then_change(self, turn):
        nonlocal checks
        validate(self, turn)
        checks += 1
        if checks == change_at:
            monkeypatch.setattr(service, "_private_bridge_principal_loader", lambda: "different-alias")

    monkeypatch.setattr(type(service), "validate_authority", validate_then_change)
    assert read().status_code == 200 and checks >= 2
    change_at, checks = checks, 0
    response = read()
    assert checks == change_at
    assert response.status_code == 503
    assert response.json() == {"detail": "private history unavailable" if traces else "initiative history unavailable"}


@pytest.mark.parametrize("view", ["conversation_history", "initiative_history"])
def test_history_holds_binding_until_final_alias_check(context_engine, monkeypatch, view):
    from eva.bootstrap import dashboard_learning

    runtime, service, _, _ = prepared(context_engine, "locked-" + view, monkeypatch)
    binding = principal_bindings.c.principal_binding_id == service.principal_binding_id
    reads = 0
    check_at = None

    def current_alias():
        nonlocal reads
        reads += 1
        if reads == check_at:
            with pytest.raises(OperationalError) as error, context_engine.begin() as other:
                other.execute(sa.select(principal_bindings.c.principal_id).where(binding).with_for_update(nowait=True))
            assert getattr(error.value.orig, "sqlstate", None) == "55P03"
        return None

    monkeypatch.setattr(service, "_private_bridge_principal_loader", current_alias)
    getattr(dashboard_learning, view)(runtime)
    assert reads >= 2
    check_at, reads = reads, 0
    getattr(dashboard_learning, view)(runtime)
    assert reads == check_at
    with context_engine.begin() as conn:
        conn.exec_driver_sql("SET LOCAL lock_timeout='1s'")
        assert conn.execute(principal_bindings.update().where(binding).values(status="revoked")).rowcount == 1
    with pytest.raises(RuntimeError, match="owner binding is not current"):
        getattr(dashboard_learning, view)(runtime)
