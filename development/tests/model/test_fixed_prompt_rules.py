"""First-phase host instructions only. No provider, model or live household."""
from types import SimpleNamespace

import pytest

from eva.adapters.local_tokenizer import native_text
from eva.adapters.model.tool_namespaces import phase_catalog
from eva.application import conversation_guidance as cues
from eva.application import skill_guidance as skills
from eva.application.independent_work import DIGITAL_WORK_GUIDANCE


@pytest.mark.parametrize("rule", [skills.DEVELOPMENT_GUIDANCE, skills.SKILL_GUIDANCE, skills.REUSE_GUIDANCE])
def test_hidden_builder_defers_instructions_without_losing_hints_or_grants(rule):
    builder = "build_and_run_capability"
    names = ("discover_tools", builder, "stop_related_work", "gateway_tool")
    turn = SimpleNamespace(text="Waarom drijft kurk?", reply_context=None, media_context=None, project_id=None)
    hint = skills.SkillInputHint("Geteste berekening met twee kolommen")
    state = ("Eigen afspraak", hint, rule + " Mijn actuele taak", skills.SkillSummary(rule))

    def phase(preferred=frozenset(), receipts=()):
        return phase_catalog(names, frozenset({"gateway_tool"}), receipts, preferred, False, (rule, *state), turn)

    offered, guide, kept = phase()
    assert builder not in offered and builder in guide
    assert "stop_related_work" in offered and "discover_tools" in offered
    assert kept == state and kept[1] is hint and kept[-1] is state[-1]
    direct, _, visible = phase(frozenset({builder}))
    assert builder in direct and visible == (rule, *state)
    discovery = SimpleNamespace(call=SimpleNamespace(name="discover_tools"), result=[])
    assert phase(receipts=(discovery,)) == (names, "", (rule, *state))


def test_only_host_instructions_are_shortened_and_deduplicated():
    rules = (cues.PUBLIC, cues.CONTACT, cues.FRESH, DIGITAL_WORK_GUIDANCE,
             skills.PUBLIC_CONNECTION_GUIDANCE, skills.PRIVATE_LOGIN_GUIDANCE)
    actions = ("start_digital_work", "discover_tools", "use_vault_service", "request_owner_connection",
               "send_telegram_message", "search_public_info")
    recorded = "Actueel werk: wacht op ontvangstbevestiging"
    context = (*rules, *rules, recorded, recorded, cues.CONTACT + " Correctie", skills.SkillSummary(cues.PUBLIC))
    render = native_text().prompt_context
    compact, _, work = render(context, actions, True, True, actions)
    assert compact == render(context, actions, True, False, actions)[0]
    assert compact.count(recorded) == 2 and compact.count(cues.PUBLIC) == 1
    assert cues.CONTACT + " Correctie" in compact
    assert compact.count("Use search_public_info") == 1
    for term in ("owner_mail", "after_work_id", "revoke_website_permission", "secure form", "private data"):
        assert term in work
    full = render(context, actions, False, True, actions)[0]
    assert full == "\n".join("- " + line for line in context)
    assert len(compact) < len(full)
