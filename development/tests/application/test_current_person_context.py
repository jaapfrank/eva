"""Current person context reaches contact and initiative without another model/store."""
from dataclasses import replace
from datetime import UTC, datetime
import json
import pytest

from eva.adapters.projection.hindsight import HindsightMemoryEngine, HindsightProjectionConfig
from eva.adapters.model.pydantic_conversation import PydanticConversationModel
from eva.application.conversation import ConversationActionCall, ConversationModelUsage, LivingConversation
from eva.application.human_understanding import (build_human_understanding_document,
    parse_human_understanding_record, current_person_context)
from eva.application.memory import RecallCurrentFacts
from eva.application.memory_audience import MemoryAudience
from eva.application.sensory import SensoryEvent
from eva.contracts.canonical_json import canonical_json_bytes
from tests.application.test_contact_model import Model, turn, IDENTITY

NOW = "2026-10-20T12:00:00Z"


def query():
    return RecallCurrentFacts(recall_id="synthetic:current-context", tenant_id="tenant", installation_id="installation",
        principal_id="jaap", audience=MemoryAudience.private_person(principal_id="jaap"),
        conversation_id="conversation", project_id=None, query_purpose="private_conversation",
        requested_valid_at=NOW, scope={"kind":"private"}, subject_ids=("jaap",), query_text="Hello", maximum_facts=8)


def source(name, stamp, *, previous=None, outcome="open", text="Tentative preference", kind="person_hypothesis"):
    t = replace(turn(name, "Synthetic actual-source counterinformation"), occurred_at=stamp)
    doc = build_human_understanding_document(t, {"kind":kind,"interpretation":text,
        "uncertainty_reason":"Limited evidence, do not turn this into a trait.",
        "review_at":"2026-10-20T11:00:00Z" if kind=="expectation" and outcome=="open" else None,
        "outcome":outcome,"previous_source_ref":previous["source_ref"] if previous else None,
        "previous_evidence_ref":previous["evidence_ref"] if previous else None})
    head = {"source_ref":doc.source_ref,"evidence_ref":doc.evidence_ref,
            "record":parse_human_understanding_record(doc.content,evidence_ref=doc.evidence_ref)}
    return {"principal_id":doc.principal_id,"source_ref":doc.source_ref,"evidence_ref":doc.evidence_ref,
        "project_id":None,"occurred_at":stamp,"text":t.text,"truncated":False,
        "learning_context":{"contract":"EvaHumanUnderstandingContext/v1",
            "records":[head]+(previous["learning_context"]["records"] if previous else [])}}


def engine(current):
    memory = HindsightMemoryEngine(HindsightProjectionConfig("http://127.0.0.1:1"),
        private_source_resolver=lambda q, refs: tuple(current))
    # Isolate native GET latency; the actual source resolver still runs each turn.
    memory.read_style_context = lambda q: None
    return memory


def test_contact_sees_fresh_refutation_before_dream_and_forget_removes_it():
    old = source("before", "2026-10-20T10:00:00Z",text="Obsolete guess")
    new = source("correction", "2026-10-20T10:01:00Z",previous=old,outcome="refuted",text="Revised uncertain interpretation")
    current=[old]; memory=engine(current)
    memory.recall_for_presence = lambda q: pytest.fail("contact must not run semantic history recall")
    contact=Model(lambda t,k:"Hello")
    conversation=LivingConversation(memory,contact,IDENTITY,contact_model=contact)
    conversation.respond(turn("one"))
    current[:]=[new]
    conversation.respond(turn("two"))
    initial, revised=(current_person_context(c[0][2]) for c in contact.calls)
    assert initial["entries"][0]["text"]=="Obsolete guess"
    assert revised["entries"][0]["text"]=="Revised uncertain interpretation"
    assert revised["entries"][0]["outcome"]=="refuted"
    assert revised["entries"][0]["supersedes"]["evidence_ref"]==old["evidence_ref"]
    assert revised["history_deferred"] is True
    instructions=object.__new__(PydanticConversationModel)._instructions(IDENTITY,contact.calls[-1][0][2],())
    assert instructions.count("Revised uncertain interpretation")==1 and "Obsolete guess" not in instructions
    assert "search_personal_memory" in instructions and "geen volledig profiel" in instructions
    current.clear()  # Same outcome as source resolver blocking a pending/erased head.
    conversation.respond(turn("three"))
    assert current_person_context(contact.calls[-1][0][2])["entries"]==[]
    assert len(contact.calls)==3  # One ordinary decision per turn; no portrait model.


def test_terminal_expectation_does_not_become_due_open_work():
    old=source("expectation", "2026-10-20T10:00:00Z",kind="expectation")
    new=source("outcome", "2026-10-20T10:01:00Z",previous=old,kind="expectation",outcome="confirmed")
    assert current_person_context(engine([old]).read_contact_context(query()))["entries"][0]["review_due"] is True
    result=current_person_context(engine([new]).read_contact_context(query()))
    item=result["entries"][0]
    assert item["review_due"] is False and item["epistemic_status"]=="model_inference_unconfirmed"
    assert result["is_execution_permission"] is False


@pytest.mark.parametrize("old_first", [False, True])
def test_corrected_routine_cancels_only_its_own_due_review_across_recall_paths(old_first):
    from eva.application.human_understanding import person_context_fact_ids

    old = source("first", "2026-10-18T10:00:00Z", kind="expectation", text="Initial guess")
    next_day = source("later", "2026-10-19T10:00:00Z", kind="expectation", previous=old, text="Older guess")
    revised = source("exception", "2026-10-20T10:00:00Z", kind="expectation", previous=next_day,
                     outcome="refuted", text="Revised plan")
    unrelated = source("separate", "2026-10-19T11:00:00Z", kind="expectation", text="Other plan")
    memory = engine([old, next_day, revised, unrelated]).read_contact_context(query())
    if old_first:
        memory = replace(memory, confirmed_facts=memory.confirmed_facts[::-1])
    context = current_person_context(memory)
    assert {e["text"]: e["review_due"] for e in context["entries"]} == {"Revised plan": False, "Other plan": True}
    assert context["omitted_by_limit"] == 0 and not context["is_execution_permission"]
    instructions = object.__new__(PydanticConversationModel)._instructions(IDENTITY, memory, ())
    assert instructions.count("Revised plan") == 1 and "Initial guess" not in instructions and "Older guess" not in instructions
    # Even when no entry fits, ordinary recall must not revive obsolete guesses.
    tiny = current_person_context(memory, maximum_bytes=256)
    omitted = person_context_fact_ids(memory, tiny)
    assert {f.source_ref for f in memory.confirmed_facts if f.fact_id in omitted} == {"first", "later"}


def test_invalid_revision_with_reused_fact_id_cannot_displace_a_valid_expectation():
    old = source("before", "2026-10-19T10:00:00Z", kind="expectation")
    new = source("after", "2026-10-20T10:00:00Z", previous=old, kind="expectation", outcome="refuted")
    memory = engine([old, new]).read_contact_context(query())
    revised, original = memory.confirmed_facts
    invalid = revised.model_copy(deep=True, update={"fact_id": original.fact_id})
    data = invalid.model_dump()["value"]
    data["learning_context"]["records"][0]["record"]["interpretation"] = "Broken evidence"
    invalid = invalid.model_copy(update={"value": data})
    context = current_person_context(replace(memory, confirmed_facts=(invalid, original)))
    assert [entry["review_due"] for entry in context["entries"]] == [True]


def test_same_references_for_another_person_do_not_cancel_their_expectation():
    old = source("before", "2026-10-19T10:00:00Z", kind="expectation")
    new = source("after", "2026-10-20T10:00:00Z", previous=old, kind="expectation", outcome="refuted")
    memory = engine([old, new]).read_contact_context(query())
    first = next(f for f in memory.confirmed_facts if f.source_ref == "before")
    other = first.model_copy(update={"subject": "another", "fact_id": "different-principal"})
    context = current_person_context(replace(memory, confirmed_facts=(*memory.confirmed_facts, other)))
    assert [(e["source_refs"][0]["principal_id"], e["review_due"]) for e in context["entries"]] == [
        ("jaap", False), ("another", True)]


def test_context_budget_omits_whole_entries_without_silent_truncation_or_duplicate_heads():
    sources=[source(str(i),f"2026-10-20T10:0{i}:00Z",text="é"*1500) for i in range(8)]
    memory=engine(sources).read_contact_context(query())
    result=current_person_context(memory)
    assert len(canonical_json_bytes(result))<=8192
    assert 0<len(result["entries"])<8 and result["omitted_by_limit"]>0
    assert all(e["text"]=="é"*1500 for e in result["entries"])
    duplicated=replace(memory,confirmed_facts=memory.confirmed_facts*2)
    assert current_person_context(duplicated)==result


def test_current_projection_excludes_unbound_legacy_facts_and_requires_all_pattern_sources():
    from eva.contracts.planning import ConfirmedFact
    base=HindsightMemoryEngine._empty_presence(query())
    facts=[ConfirmedFact(fact_id="legacy",subject="jaap",predicate="memory.world",value={"text":"Legacy guess"},
        source_ref="old",evidence_ref="legacy",trust="host_policy",observed_at=NOW)]
    refs=[{"principal_id":"jaap","source_ref":"one","evidence_ref":"proof"}]
    sources=[{**refs[0],"text":None,"raw_state":"compacted","content_sha256":"ab"*32,"occurred_at":"2026-10-19T10:00:00Z"}]
    facts.append(facts[0].model_copy(update={"fact_id":"pattern","predicate":"memory.observation",
        "value":{"text":"A contextual native pattern, not a trait.","semantic_trust":"model_inference_unconfirmed",
            "observation_source_refs":refs,"observation_sources":sources}}))
    memory=replace(base,confirmed_facts=tuple(facts))
    result=current_person_context(memory)
    assert [e["fact_id"] for e in result["entries"]]==["pattern"]
    assert result["entries"][0]["source_refs"][0]["source_text_sha256"]=="ab"*32
    facts[-1]=facts[-1].model_copy(update={"value":{**facts[-1].value,"observation_sources":[]}})
    assert current_person_context(replace(base,confirmed_facts=tuple(facts)))["entries"]==[]


def test_initiative_gets_one_current_head_with_uncertainty_without_copying_full_history(monkeypatch,tmp_path):
    old=source("before", "2026-10-20T10:00:00Z",text="Obsolete guess")
    new=source("correction", "2026-10-20T10:01:00Z",previous=old,outcome="refuted",text="Revised view")
    host=engine([old, new])  # A semantic hit and an exact correction may arrive together.
    memory=host._with_private_sources(query(),replace(host.read_contact_context(query()),
        style_mirror="Obsolete absolute style preference"))
    model=PydanticConversationModel(auth_file=tmp_path/"unused")
    bodies=[]
    def request(body,*args,**kwargs):
        bodies.append(body)
        return (("",ConversationActionCall("decision","submit_sensory_decision",{
            "disposition":"silence","expression":None,"urgency":0,"reason":"Context considered","initiative":None})),
            ConversationModelUsage.measured(model_attempts=1,tool_calls=1,input_tokens=80,output_tokens=10))
    monkeypatch.setattr(model,"_request_using",request)
    event=SensoryEvent("initiative-review","synthetic:projection","private_opportunity_review",datetime(2026,10,20,12,tzinfo=UTC),{})
    model.evaluate_sensory_event(event,IDENTITY,memory)
    payload=json.loads(bodies[0]["input"][0]["content"])
    assert len(payload["current_person_context"]["entries"])==1 and payload["recalled_context"]==[]
    assert bodies[0]["input"][0]["content"].count("Revised view")==1
    assert "Obsolete guess" not in bodies[0]["input"][0]["content"]
    assert "Obsolete absolute style preference" not in bodies[0]["input"][0]["content"]
    assert "private_learning_context" not in payload
    assert "geen nieuw mandaat" in bodies[0]["instructions"] and len(bodies)==1


def test_old_style_cannot_return_after_pending_or_erased_current_source():
    current=[source("before","2026-10-20T10:00:00Z",text="Current uncertainty")]
    memory=engine(current)
    memory.read_style_context=lambda query:"Obsolete absolute style preference"
    first=memory.read_contact_context(query())
    assert first.style_mirror is None
    current.clear()
    assert memory.read_contact_context(query()).style_mirror is None
    # Full recall/cache enrichment must not restore the old mirror either.
    cached=replace(first,style_mirror="Obsolete absolute style preference")
    result=memory._with_private_sources(query(),cached)
    assert result.style_mirror is None and result.confirmed_facts==()


def test_distinct_fact_ids_of_same_current_head_do_not_duplicate_model_context():
    memory=engine([source("one","2026-10-20T10:00:00Z",text="One current interpretation")]).read_contact_context(query())
    duplicate=memory.confirmed_facts[0].model_copy(update={"fact_id":"second-semantic-representation"})
    memory=replace(memory,confirmed_facts=(*memory.confirmed_facts,duplicate))
    text=object.__new__(PydanticConversationModel)._instructions(IDENTITY,memory,())
    assert text.count("One current interpretation")==1


def test_personal_and_continuity_questions_trigger_eager_recall_while_neutral_turns_defer(monkeypatch, tmp_path):
    from eva.application.conversation import _needs_eager_personal_memory_recall
    from eva.operations.appliance_realtime_voice import (
        build_codex_v3_eva_instructions,
        build_realtime_eva_instructions,
    )

    assert _needs_eager_personal_memory_recall("Wat weet je buiten dit gesprek over mij?") is True
    assert _needs_eager_personal_memory_recall("Waarvoor hadden we Samba ingesteld?") is True
    assert _needs_eager_personal_memory_recall("Waar waren we gisteren gebleven?") is True
    assert _needs_eager_personal_memory_recall("Synthetic conversation turn one") is False
    assert _needs_eager_personal_memory_recall("Doe de lamp in de woonkamer aan") is False

    mp_dir = tmp_path / "model-providers"
    mp_dir.mkdir(parents=True, exist_ok=True)
    (mp_dir / "owner-person-card.json").write_text(
        json.dumps(
            {
                "contract": "EvaOwnerPersonCard/v1",
                "updated_at": NOW,
                "owner_principal_sha256": "a" * 64,
                "fact_count": 2,
                "facts": [
                    "Eigenaar werkt aan een donker Home Assistant-thema via Samba.",
                    "Eigenaar houdt van korte, directe antwoorden zonder keuzemenu's.",
                ],
                "style_mirror": "Kort, direct en zonder optiemenu's.",
            }
        ),
        encoding="utf-8",
    )
    (mp_dir / "connection-goals.json").write_text(
        json.dumps(
            {
                "goals": {
                    "samba": {
                        "service_or_integration": "Samba",
                        "goal_nl": "Thema in /config/themes/ en zijbalk bijwerken",
                        "status": "open",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(mp_dir))

    rt_prompt = build_realtime_eva_instructions({"household": {"guest_mode_active": False}})
    v3_prompt = build_codex_v3_eva_instructions({"household": {"guest_mode_active": False}})
    assert "donker Home Assistant-thema via Samba" in rt_prompt
    assert "Thema in /config/themes/ en zijbalk bijwerken" in rt_prompt
    assert "donker Home Assistant-thema via Samba" in v3_prompt

    guest_prompt = build_realtime_eva_instructions({"household": {"guest_mode_active": True}})
    assert "donker Home Assistant-thema via Samba" not in guest_prompt


def test_projection_checks_each_chain_once_per_model_request(monkeypatch):
    from eva.contracts import canonical_json

    old = source("before", "2026-10-19T10:00:00Z", text="Outdated conclusion")
    new = source("after", "2026-10-20T10:00:00Z", previous=old, text="Current revision", outcome="refuted")
    memory = engine([old, new]).read_contact_context(query())
    validated = []
    digest = canonical_json.canonical_sha256

    def counted(value):
        if isinstance(value, dict) and "interpretation" in value:
            validated.append(value["interpretation"])
        return digest(value)

    # The validator hashes every record in each chain. The older record is
    # present in both chains, the newer record only in the corrected chain.
    monkeypatch.setattr(canonical_json, "canonical_sha256", counted)
    instructions = object.__new__(PydanticConversationModel)._instructions(IDENTITY, memory, ())
    assert sorted(validated) == ["Current revision", "Outdated conclusion", "Outdated conclusion"]
    assert instructions.count("Current revision") == 1 and "Outdated conclusion" not in instructions


def test_projection_byte_limit_accounts_for_commas_and_two_digit_omission_count():
    from eva.application.human_understanding import person_projection

    base = engine([source("a", NOW)]).read_contact_context(query())
    ref = {"principal_id": "jaap", "source_ref": "a", "evidence_ref": "proof"}

    def pattern(index, text):
        return base.confirmed_facts[0].model_copy(update={
            "fact_id": f"pattern:{index}", "predicate": "memory.observation",
            "value": {"text": text, "semantic_trust": "model_inference_unconfirmed",
                      "observation_source_refs": [ref],
                      "observation_sources": [{**ref, "text": "source", "occurred_at": NOW}]}})

    small = (pattern(0, "grens"), pattern(1, "één"))
    expected = current_person_context(replace(base, confirmed_facts=small))
    expected["omitted_by_limit"] = 10
    size = len(canonical_json_bytes(expected)) + 32
    facts = (small[0], *(pattern(i, "é" * 1400) for i in range(2, 12)), small[1])
    memory = replace(base, confirmed_facts=facts)
    assert person_projection(memory, maximum_bytes=size) == (expected, {"pattern:0", "pattern:1"})
    reduced, excluded = person_projection(memory, maximum_bytes=size - 1)
    assert excluded == {"pattern:0"} and reduced["omitted_by_limit"] == 11
