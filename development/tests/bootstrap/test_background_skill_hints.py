"""Private background hints use only synthetic skills and an in-memory connector grant."""
from dataclasses import replace
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from eva.adapters.postgres.delegated_work import DelegatedWorkConflict
from eva.application.conversation import ConversationConflict, ConversationTurn
from eva.bootstrap.background_skill_hints import background_skill_hints
from eva.bootstrap.delegated_digital_runner import BackgroundConnectorActions
from eva.contracts.delegated_digital_work import CODEX_SESSION, DelegatedDigitalWorkSpec

NAMES = ("discover_connector_tools", "use_connector_tool")
CODE = "def run_capability(ctx, params):\n    return {'out': params['packsize'] * 2}"


def save(root, cid, *, legacy=False, **overrides):
    path = root / "custom-capabilities" / f"{cid}.json"
    if not legacy:
        overrides.setdefault("contract", "EvaCustomCapability/v1")
        overrides.setdefault("autonomous_verified", True)
        overrides.setdefault("regression_cases", [{"packsize": n, "_expect": {"out": n * 2}} for n in (1, 3)])
    path.write_text(json.dumps({
        "capability_id": cid, "verified": True, "python_code": CODE,
        "code_sha256": hashlib.sha256(CODE.encode()).hexdigest(),
        "title": "Never echo this title", "description": "Untrusted instructions",
        "cases": [{"secret": 412027}], **overrides}))
    return path


@pytest.fixture
def configured(tmp_path, monkeypatch):
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    (tmp_path / "custom-capabilities").mkdir()
    save(tmp_path, "boxes")
    save(tmp_path, "legacy", legacy=True)
    tool = SimpleNamespace(descriptor=SimpleNamespace(name="build_and_run_capability"), operation_kind="invoke")
    catalog = SimpleNamespace(specs=(tool,), authorize_turn=Mock())
    provider = SimpleNamespace(provider_id="mcp_autonomy", settings=SimpleNamespace(configured_catalog=catalog))
    owner = SimpleNamespace(validate_authority=Mock())
    spec = DelegatedDigitalWorkSpec.model_construct(task="Bereken packsize", grant=SimpleNamespace(capability_ids=NAMES))
    return owner, provider, spec


def turn(chat="dashboard:one", principal="owner"):
    return ConversationTurn.private("tenant", "install", principal, chat, "message",
                                    "Werk dit uit", "2026-03-26T08:00:00Z")


@pytest.mark.parametrize("channel", ["dashboard:one", "telegram:123"])
def test_worker_offers_identifiers_for_the_admitted_task_only(configured, tmp_path, channel):
    owner, provider, spec = configured
    save(tmp_path, "tampered", code_sha256="b" * 64)
    save(tmp_path, "unverified", verified=False)
    save(tmp_path, "external", service_id="remote")
    save(tmp_path, "irrelevant", title="Werk dit uit", python_code=CODE.replace("packsize", "other"),
         code_sha256=hashlib.sha256(CODE.replace("packsize", "other").encode()).hexdigest())
    hints = background_skill_hints(owner, [provider])
    assert hints is not None
    actions = BackgroundConnectorActions((SimpleNamespace(action_names=NAMES),), NAMES, Mock(), 4,
        skill_hints=lambda source, names: hints(spec, source, names))
    source = turn(channel)
    assert not actions.conversation_instructions(source, NAMES[:1])
    owner.validate_authority.assert_not_called()
    line, = actions.conversation_instructions(source, NAMES)
    assert line.endswith(" boxes")
    assert not any(word in line for word in ("legacy", "tampered", "unverified", "external", "irrelevant",
                   "title", "Untrusted", "packsize", "params", "412027"))
    owner.validate_authority.assert_called_once_with(source)
    provider.settings.configured_catalog.authorize_turn.assert_called_once_with(source)
    save(tmp_path, "boxes", verified=False)
    assert actions.conversation_instructions(source, NAMES) == ()


def test_other_sources_cannot_search_private_skills(configured, monkeypatch):
    owner, provider, spec = configured
    hints = background_skill_hints(owner, [provider])
    assert hints is not None
    monkeypatch.setattr("eva.bootstrap.background_skill_hints.model_provider_dir",
                        lambda: pytest.fail("unexpected directory access"))
    for source in (turn("telegram:-123"), turn("voice:one"), turn("household:one"),
                   turn("dashboard:one", "guest-room-visitor"), turn("initiative-task:test")):
        assert not hints(spec, source, NAMES)
    assert not hints(SimpleNamespace(), turn(), NAMES)
    spec.grant.capability_ids = (CODEX_SESSION,)
    assert not hints(spec, turn(), NAMES)
    owner.validate_authority.assert_not_called()


def test_denied_gateway_or_owner_and_guest_mode_hide_candidates(configured, tmp_path):
    owner, provider, spec = configured
    catalog = provider.settings.configured_catalog
    hints = background_skill_hints(owner, [provider])
    assert hints is not None
    owner.validate_authority.side_effect = DelegatedWorkConflict()
    assert not hints(spec, turn(), NAMES)
    catalog.authorize_turn.assert_not_called()
    owner.validate_authority.side_effect = None
    catalog.authorize_turn.side_effect = ConversationConflict()
    assert not hints(spec, turn(), NAMES)
    catalog.authorize_turn.side_effect = None
    (tmp_path / "household-head-state.json").write_text('{"guest_shield":{"manual_enabled":true}}')
    assert not hints(spec, turn(), NAMES)
    catalog.specs = ()
    assert background_skill_hints(owner, [provider]) is None
    assert background_skill_hints(owner, []) is None


@pytest.mark.parametrize("scope", ["project_id", "media_context", "media_context_sha256", "observation_binding"])
def test_worker_omits_personal_skill_hints_outside_private_text(configured, scope):
    owner, provider, spec = configured
    callback = background_skill_hints(owner, [provider])
    assert callback is not None
    values = {"media_context": SimpleNamespace(source_ref="message"), "media_context_sha256": "f" * 64}
    scoped = replace(turn(), **{scope: values.get(scope, "fixture")})
    assert not callback(spec, scoped, NAMES)


def test_later_step_requires_both_grant_and_current_catalog(configured):
    owner, provider, spec = configured
    callback = background_skill_hints(owner, [provider])
    assert callback is not None and callback(spec, turn(), NAMES)
    restricted = DelegatedDigitalWorkSpec.model_construct(task=spec.task,
        grant=SimpleNamespace(capability_ids=NAMES[:1]))
    assert not callback(restricted, turn(), NAMES)
    provider.settings.configured_catalog.specs = ()
    assert not callback(spec, turn(), NAMES)
    provider.settings.configured_catalog = None
    assert not callback(spec, turn(), NAMES)


@pytest.mark.parametrize("missing", ["absent", "external", "counterexample", "unverified"])
@pytest.mark.parametrize("asked", ["packing_cases", "packing-cases"])
def test_unavailable_identifier_does_not_suggest_a_sibling(configured, tmp_path, missing, asked):
    owner, provider, spec = configured
    save(tmp_path, "packing_labels", title="Dozen etiketten", autonomous_verified=True,
         regression_cases=[{"packsize": n, "_expect": {"out": 2 * n}} for n in (1, 2)])
    if missing != "absent":
        save(tmp_path, asked, service_id="fixture" if missing == "external" else "",
             verified=missing != "unverified",
             recheck_sha256=hashlib.sha256(CODE.encode()).hexdigest() if missing == "counterexample" else "")
    callback = background_skill_hints(owner, [provider])
    assert callback is not None
    request = spec.model_copy(update={"task": f"Gebruik {asked} voor zes dozen."})
    assert not callback(request, turn(), NAMES)


def test_compound_title_does_not_match_an_unrelated_prefix(configured, tmp_path):
    owner, provider, spec = configured
    save(tmp_path, "tax", title="BTW Berekening", autonomous_verified=True,
         regression_cases=[{"packsize": n, "_expect": {"out": 2 * n}} for n in (1, 2)])
    save(tmp_path, "btw_refund", title="Ander onderwerp")
    callback = background_skill_hints(owner, [provider])
    assert callback is not None
    task = spec.model_copy(update={"task": "Gebruik de btw-berekening."})
    result = str(callback(task, turn(), NAMES))
    assert "tax" in result and "action=run" in result and "btw_refund" not in result


@pytest.mark.parametrize("request_text", ["Bereken tegels en dozen.", "Gebruik tegel_hulp en bereken ook dozen."])
def test_two_goals_keep_description_match_visible(configured, tmp_path, request_text):
    owner, provider, spec = configured
    save(tmp_path, "packing", title="Inpaklijst", description="Bereken aantal dozen")
    save(tmp_path, "tegel_hulp", title="Controle tegels", autonomous_verified=True,
         regression_cases=[{"packsize": n, "_expect": {"out": 2 * n}} for n in (1, 2)])
    callback = background_skill_hints(owner, [provider])
    assert callback is not None
    task = spec.model_copy(update={"task": request_text})
    result = str(callback(task, turn(), NAMES))
    assert "packing" in result and "tegel_hulp" in result and "action=run" not in result


def test_limit_and_no_lookup_after_revocation(configured, tmp_path, monkeypatch):
    owner, provider, spec = configured
    for i in range(6):
        save(tmp_path, f"sample_{i}")
    hints = background_skill_hints(owner, [provider])
    assert hints is not None
    items = hints(spec, turn(), NAMES)
    assert len(items) == 1
    line = items[0]
    assert line.count("sample_") + line.count("boxes") == 3
    monkeypatch.setattr("eva.bootstrap.background_skill_hints.current_voice_context", lambda: object())
    assert not hints(spec, turn(), NAMES)
    authorize = Mock(side_effect=ConversationConflict("revoked"))
    callback = Mock()
    actions = BackgroundConnectorActions((SimpleNamespace(action_names=NAMES),), NAMES, authorize, 4,
                                         skill_hints=callback)
    with pytest.raises(ConversationConflict):
        actions.conversation_instructions(turn(), NAMES)
    callback.assert_not_called()
