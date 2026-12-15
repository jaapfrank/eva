"""Private background hints use only synthetic skills and an in-memory connector grant."""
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


def save(root, cid, **overrides):
    path = root / "custom-capabilities" / f"{cid}.json"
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
    assert not any(word in line for word in ("tampered", "unverified", "external", "irrelevant",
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
