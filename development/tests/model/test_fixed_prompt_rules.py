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


def test_cacheable_rules_exclude_live_facts_and_tool_hints():
    static = []
    private = "current private task"
    render = native_text().prompt_context
    variable, _, work = render((private, cues.CONTACT, skills.SkillSummary(cues.PUBLIC),
                                cues.CONTACT, cues.PUBLIC), (), True, True, (), static)
    assert len(static) == 2 and all(rule in work for rule in static)
    assert private in variable and cues.PUBLIC in variable
    assert private not in "".join(static) and all(rule not in variable for rule in static)
    ordinary = []
    assert cues.CONTACT in render((cues.CONTACT,), (), False, False, (), ordinary)[0]
    assert not ordinary


def test_only_identical_source_renderings_can_share_a_reference():
    text = "Bron met voldoende context voor twee verschillende feiten. " * 3

    def fact(index, project=None, truncated=False):
        source = dict(occurred_at="2026-01-01", text=text, project_id=project, truncated=truncated)
        return SimpleNamespace(fact_id=str(index), trust="direct_user", observed_at="2026-01-01",
                               value={"text": f"Feit {index}", "original_source": source})

    memory = SimpleNamespace(confirmed_facts=(fact(1), fact(2), fact(3, "project"), fact(4, truncated=True)),
                             preference_hint=None)
    render = native_text().prompt_memory
    lines = "\n".join(render(memory, set(), True))
    assert lines.count(text) == 3 and "als bij rang 1" in lines
    assert "overige brontekst ontbreekt" in lines and "project project" in lines
    assert all(f"Feit {i}" in lines for i in range(1, 5))
    assert "\n".join(render(memory, set(), False)).count(text) == 4
