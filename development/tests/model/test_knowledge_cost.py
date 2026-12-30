from dataclasses import replace

import pytest
from tests.model.test_pydantic_conversation_model import _memory, _runtime_budget, _turn
from tests.model.test_tool_relevance import descriptor
from tests.support.scripted_pydantic_conversation import ScriptedPydanticConversation

from eva.adapters.model import pydantic_conversation as adapter
from eva.adapters.objects.identity_verifier import load_current_identity_pack
from eva.adapters.postgres.delegated_work_actions import (
    PostgresDelegatedWorkActions as Work,
)
from eva.application.appliance_setup import CHARACTER_PRESETS
from eva.application.conversation import ConversationToolDescriptor
from eva.application.task_runtime import engine
from eva.bootstrap.private_conversation_resources import (
    build_private_conversation_resources,
)
from eva.bootstrap.public_lookup import PUBLIC_LOOKUP
from eva.bootstrap.runtime_settings import RuntimeSettings
from eva.contracts.canonical_json import canonical_json_bytes
from eva.operations.mcp_plugins.catalog import BUILTIN_TOOL_DEFINITIONS


def test_nine_knowledge_tools_budget_and_authority(tmp_path, monkeypatch):
    """Stop before dispatch. Include real public, control and private recall schemas."""
    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    monkeypatch.delenv("EVA_MAXIMUM_REPLY_WORDS", raising=False)
    desc = engine().install_identity(
        {"owner_name": "Fictief", "family_members": ["A", "B"]},
        {"preset_id": CHARACTER_PRESETS[0].preset_id},
        CHARACTER_PRESETS,
    )
    settings = RuntimeSettings(
        database_dsn="unused",
        hindsight_url="http://127.0.0.1:1",
        identity_description=desc,
    )
    _, identity = build_private_conversation_resources(
        settings,
        None,
        group_consent=None,
        household_voice=None,
        identity_pack=load_current_identity_pack(),
        refresh_on_start=False,
    )
    tools = [
        ConversationToolDescriptor(d["name"], d["description"], d["input_schema"])
        for d in BUILTIN_TOOL_DEFINITIONS
        if d["name"] == "discover_tools"
    ]
    tools.extend(Work.conversation_tools(include_digital=True, include_research=True))
    tools.append(PUBLIC_LOOKUP)
    # Fixed #610 fixture. Only the names of deferred tools affect the envelope.
    other = [
        "schedule_digital_work",
        "cronjob_manage",
        "prepare_eva_email",
        "list_email_messages",
        "read_email_message",
        "create_home_assistant_advanced_state_automation",
        "beheer_dagelijkse_automatiseringen",
        "beheer_gezins_kennisbank",
        "beheer_gezinsbord",
        "maak_en_publiceer_creatie",
        "register_own_contribution",
        "manage_holostage",
        "send_camera_photo",
        "improve_isolated_repository",
        "read_recent_activity",
        "search_delegated_work",
        "list_delegated_work",
        "get_delegated_work",
        "resume_delegated_work",
        "save_workspace_document",
        "read_workspace_document",
        "list_workspace_directory",
        "find_workspace_files",
        "inspect_workspace_file",
        "checkpoint_document_task",
        "convert_text_batch_to_markdown",
        "edit_text_file_with_focused_validation",
        "start_document_project",
        "get_document_project",
        "list_document_projects",
        "start_prepared_document_project",
        "get_prepared_document_project",
        "workspace_create_document_project_1",
        "workspace_create_document_project_2",
        "workspace_create_document_project_dynamic",
        "get_related_work",
        "revise_digital_work",
        "schedule_work_resume",
        "list_scheduled_work",
        "list_own_initiatives",
        "get_own_initiative_result",
        "give_initiative_feedback",
        "adopt_personal_interest",
        "record_human_understanding",
        "connect_service",
        "use_connector_tool",
        "manage_connected_services",
        "discover_connector_tools",
        "request_owner_connection",
        "use_vault_service",
        "control_or_read_smart_home",
        "start_background_research",
        "start_delegated_work",
        "start_digital_work",
        "read_personal_source",
        "create_bounded_durable_goal",
        "build_and_run_capability",
    ]
    names = {d.name for d in tools}
    tools.extend(descriptor(n, "Fictief") for n in other if n not in names)
    tools.append(descriptor("test_meter", "Fictief"))
    from tests.support.scripted_pydantic_conversation import ScriptedPhase

    script = ScriptedPydanticConversation((ScriptedPhase.text("Fictief"),))
    names = tuple(d.name for d in tools)
    tools = [
        d
        for d in tools
        if d.name
        not in (
            adapter._registry()["_ACTION_TOOLS"].keys()
            | adapter._GOAL_TOOLS.keys()
            | {adapter.MEMORY_SEARCH_ACTION}
        )
    ]
    model = adapter.PydanticConversationModel(
        auth_file=tmp_path / "unused.json",
        model_backend=script.model,
        resource_budget=_runtime_budget(),
        conversation_tools=tuple(tools),
        discoverable_action_names=("test_meter",),
    )

    class Stop(BaseException):
        pass

    bodies = []
    original = model._conversation_tools.copy()
    admit = adapter.PydanticConversationModel._admit_request

    def capture(self, body, *, autonomous):
        admit(self, body, autonomous=autonomous)
        bodies.append(body)
        with pytest.raises(adapter.ConversationModelError, match="catalog is invalid"):
            altered = [
                dict(t, description="changed")
                if t.get("name") == "stop_related_work"
                else t
                for t in body["tools"]
            ]
            admit(self, dict(body, tools=altered), autonomous=autonomous)
        raise Stop

    monkeypatch.setattr(adapter.PydanticConversationModel, "_admit_request", capture)
    turn = replace(
        _turn(),
        text="Wat is de hoofdstad van Finland? Geef alleen de plaatsnaam.",
        conversation_id="dashboard:fixture",
    )
    with pytest.raises(Stop):
        model.generate(turn, identity, _memory(), (), available_actions=names)
    assert not script.captures and model._conversation_tools == original
    (body,) = bodies
    assert (
        "discover_tools" in body["instructions"]
        and "Also revealed on discovery" not in body["instructions"]
    )
    assert all(p in body["instructions"] for p in identity.principles)
    assert body["tools"][0] == {"type": "tool_search", "execution": "server"}
    offered = {t["name"]: t for t in body["tools"][1:]}
    controls = {
        "stop_related_work",
        "cancel_work_chain",
        "stop_own_initiative",
        "cancel_scheduled_work",
        "stop_delegated_work",
        "revoke_website_permission",
    }
    assert set(offered) == controls | {
        "discover_tools",
        "search_public_info",
        "search_personal_memory",
    }
    for name in controls | {"search_public_info"}:
        assert (
            dict(
                original[name],
                description=offered[name]["description"],
                defer_loading=offered[name]["defer_loading"],
            )
            == offered[name]
        )
    tokens = adapter._input_tokenizer().encode_ordinary
    total = len(tokens(canonical_json_bytes(body).decode()))
    print("synthetic 9 tools, #610 vs current", 2153, total)
    assert (
        total < 1550
    )  # #610 had 2153 o200k tokens on this same synthetic admission envelope.


def test_knowledge_rejection_and_success_reach_the_original_lease(tmp_path, monkeypatch):
    from hashlib import sha256
    from tests.model.test_pydantic_conversation_model import (
        RawUsageAttestation, _fake_provider_type, _identity,
    )
    from tests.model.test_tool_relevance import DISCOVERY, METER
    from tests.support.scripted_pydantic_conversation import ScriptedPhase
    from eva.adapters.model.tool_namespaces import admission_registry

    monkeypatch.delenv("EVA_MODEL_PROVIDER_DIRECTORY", raising=False)
    script = ScriptedPydanticConversation((
        ScriptedPhase.failure(adapter.CodexProviderError("credentials_rejected")),
        ScriptedPhase.text("Echte ", "provider ", "geeft ", "nu ", "veilig ", "streamend ", "antwoord"),
    ))
    base = _fake_provider_type(script, raw_usage=RawUsageAttestation(17, 7, 24))

    class Provider(base):
        async def __aenter__(self):
            self.access_token_sha256 = sha256(self.credential_loader()[0].encode()).hexdigest()
            return await super().__aenter__()

    monkeypatch.setattr(adapter, "OpenAICodexProvider", Provider)
    model = adapter.PydanticConversationModel(
        auth_file=tmp_path / "unused.json", conversation_tools=(DISCOVERY, METER, PUBLIC_LOOKUP),
        discoverable_action_names=(METER.name,),
    )
    monkeypatch.setattr(model, "_load_auth", lambda: ("fixture-lease", "account"))
    turn = replace(_turn(), text="Wat is de hoofdstad van Finland?")

    def ask():
        return model.generate(turn, _identity(), _memory(), (),
                              available_actions=(DISCOVERY.name, METER.name, PUBLIC_LOOKUP.name))

    with pytest.raises(adapter.ConversationModelError, match="credentials were rejected"):
        ask()
    assert model.credential_status().state == "rejected"
    assert admission_registry(model) is model._conversation_tools
    assert (ask().text or "").endswith("antwoord")
    assert model.credential_status().state == "ready"
    assert admission_registry(model) is model._conversation_tools
