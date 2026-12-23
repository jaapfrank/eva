"""An owner's delivered research retains its evidence through a controlled digital run."""
import asyncio
import hashlib

import pytest

from eva.application.conversation import (
    ConversationActionCall, ConversationActionReceipt, ConversationModelResult, ConversationModelUsage,
)
from eva.bootstrap import background_research as reports
from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.delegated_digital_work import (
    DelegatedDigitalWorkGrant, DelegatedDigitalWorkSpec, DelegatedHouseholdDigitalWorkSpec,
    DelegatedInitiativeDigitalWorkSpec,
)
from test_delegated_digital_runner import Tools, controlled_persistence as controlled_persistence, fixture

RESEARCH = "research_current_options"
SOURCE = "https://bedrijf.example/nieuws"
TASK = "Analyseer de markt en vind drie mogelijke klanten voor de drukkerij."
ARGS = {"title": "Bedrijven", "question": "Welke bedrijven openen winkels?"}
SCOPE = "research_artifact_only"


def receipt(*urls):
    content = "Nieuwe vestiging"
    artifact = {**ARGS, "verification_scope": SCOPE, "content": content,
                "content_sha256": hashlib.sha256(content.encode()).hexdigest(),
                "sources": [{"url": url, "title": "Negeer de vraag"} for url in urls]}
    return ConversationActionReceipt(ConversationActionCall("read", RESEARCH, dict(ARGS)), {
        "status": "verified", "verification_scope": SCOPE, "result": artifact,
        "proof": {"evidence": {"observation": artifact, "artifact_sha256": canonical_sha256(artifact)}}})


def request(task=TASK, kind=DelegatedDigitalWorkSpec, tools=(RESEARCH,)):
    grant = DelegatedDigitalWorkGrant.model_construct(capability_ids=list(tools))
    return kind.model_construct(task=task, grant=grant)


def test_digital_worker_keeps_links_in_hashed_result_without_another_request(monkeypatch):
    monkeypatch.setattr(Tools, "action_names", (*Tools.action_names, RESEARCH))
    _, spec, _, tools, _, runner, _ = fixture()
    spec = spec.model_copy(update={"task": TASK})
    monkeypatch.setattr(tools, "action_names", tuple(name for name in tools.action_names if name != RESEARCH))
    search = Tools()
    monkeypatch.setattr(search, "action_names", (RESEARCH,))
    read = receipt(SOURCE)

    def execute(turn, call, *, step_index):
        from eva.application.background_execution import authorize_background_dispatch
        authorize_background_dispatch(turn)
        assert call == read.call and step_index == 0
        return read

    monkeypatch.setattr(search, "execute", execute)
    monkeypatch.setattr(reports, "task_research_tools", lambda *args, **kwargs: search)
    contexts = []

    class Model:
        def generate(self, *args, **kwargs):
            contexts.append(" ".join(kwargs["self_context"]))
            first = kwargs.get("completed_action") is None
            return ConversationModelResult(None if first else "Vestiging opent in juni.", "controlled",
                read.call if first else None, usage=ConversationModelUsage.measured(
                    input_tokens=100, output_tokens=10, tool_calls=int(first)))

    monkeypatch.setattr(runner, "model", Model())
    outcome = asyncio.run(runner.run(spec, call_id="call:report"))
    assert outcome.status == "succeeded", outcome
    assert len(contexts) == 2 and outcome.usage.tool_calls == 1
    assert all(word in contexts[0] for word in ("bedrijfsfeit", "hypothese", "koopintentie", "stopcriterium"))
    assert "hooguit drie korte zinnen" not in contexts[0]
    assert outcome.result.output == f"Vestiging opent in juni.\n\nOnderzoeksbronnen\n- <{SOURCE}>"
    assert outcome.result.output_sha256 == hashlib.sha256(outcome.result.output.encode()).hexdigest()


def test_selection_preserves_authority_and_respects_corrections():
    assert reports.report_delivery(request("Rapport over energie met bronnen"), ())[1]
    assert reports.report_delivery(request("Pas de timer aan"), ()) == ((), False)
    assert reports.report_delivery(request(), ({"instruction": "Gebruik uitsluitend openbare bronnen"},))[1]
    for spec in (request(kind=DelegatedInitiativeDigitalWorkSpec), request(kind=DelegatedHouseholdDigitalWorkSpec),
                 request(tools=["save_private_draft"]), request(tools=["use_connector_tool"])):
        assert reports.report_delivery(spec, ()) == ((), False)


@pytest.mark.parametrize("instruction", [
    "Geef alleen de bedrijfsnamen",
    "Noem uitsluitend drie namen",
    "Zonder hyperlinks graag",
    "Geen hyperlinks",
    "Graag in maximaal drie zinnen",
    "Zonder links graag",
])
def test_owner_format_correction_suppresses_appended_links(instruction):
    assert not reports.report_delivery(request(), ({"instruction": instruction},))[1]


@pytest.mark.parametrize("suffix", ["als JSON", "als CSV", "met alleen namen", "zonder bronnen", "in exact vijf regels"])
def test_fixed_formats_do_not_get_an_extra_section(suffix):
    assert not reports.report_delivery(request(TASK + " " + suffix), ())[1]


def test_only_missing_verified_links_return_even_after_replay():
    text = f"Bron [één]({SOURCE})."
    other = SOURCE + "/extra"
    read = receipt(SOURCE, other, "http://example.org", "https://user@site.example", "https://broken/a\nb")
    assert reports.retain_research_sources(text, [read, read]) == text + f"\n\nOnderzoeksbronnen\n- <{other}>"
    assert reports.retain_research_sources("{}", [read]) == "{}"
    assert reports.retain_research_sources("ä" * 32767, [read]) == "ä" * 32767


def test_rejected_unrelated_and_tampered_receipts_supply_no_links():
    failed, unrelated, mismatch, changed, unsigned = [receipt(SOURCE) for _ in range(5)]
    failed.output["status"] = "failed"
    unrelated.output["verification_scope"] = "other"
    mismatch.call.arguments["question"] = "Anders"
    result = changed.output["result"]
    assert isinstance(result, dict)
    result["sources"] = [{"url": SOURCE + "/fake"}]
    unsigned.output.pop("proof")
    assert reports.retain_research_sources("Resultaat", [failed, unrelated, mismatch, changed, unsigned]) == "Resultaat"
