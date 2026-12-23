"""Synthetic requests shared by the capped and offline contact checks."""
from eva.adapters.objects.identity_verifier import load_current_identity_pack
from eva.application.conversation import ConversationTurn, IdentityProfile, ConversationModelResult, LivingConversation, RecentConversationMessage, ConversationActionCall, ConversationActionReceipt
from eva.application.memory import PresenceMemory, RecallCurrentFacts
from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.memory import MemoryRecall, RecalledFact
from eva.contracts.planning import ConfirmedFact
NOW = "2026-09-24T12:00:00Z"
class _Memory:
    def __init__(self) -> None:
        self.query: RecallCurrentFacts | None = None

    def recall_for_presence(self, query: RecallCurrentFacts) -> PresenceMemory:
        self.query = query
        fact = ConfirmedFact(
            fact_id="hindsight:memory-1",
            subject=query.principal_id,
            predicate="memory.observation",
            value={"text": "Jaap wil korte, directe antwoorden."},
            source_ref="telegram:history",
            evidence_ref="hindsight:memory-1",
            observed_at=NOW,
            trust="host_policy",
        )
        recall = MemoryRecall(
            schema_version=1,
            contract="MemoryRecall/v1",
            recall_id=query.recall_id,
            query_purpose=query.query_purpose,
            tenant_id=query.tenant_id,
            principal_id=query.principal_id,
            conversation_id=query.conversation_id,
            project_id=query.project_id,
            requested_valid_at=query.requested_valid_at,
            admitted_fact_ids_sha256=canonical_sha256([fact.fact_id]),
            selected=[
                RecalledFact(
                    rank=1,
                    fact_id=fact.fact_id,
                    source_event_ids=[fact.source_ref],
                    trust="model_inference_unconfirmed",
                    ranking_reason="hindsight_temporal_semantic_match",
                ).model_dump(mode="json")
            ],
            excluded_reasons={},
            projection_version="hindsight-0.9.1-v1",
            scope_sha256=canonical_sha256(query.scope),
            created_at=NOW,
        )
        return PresenceMemory(recall, (fact,))

class Capture:
    def generate(self, *args, **kwargs):
        self.args, self.kwargs = args, kwargs
        return ConversationModelResult("Captured", "fixture")

def cases_for_comparison():
    identity=IdentityProfile("Eva", "Een warme, betrokken digitale huisgenoot.", (
     "Zeg eerlijk wat je wel en niet weet.", "Reageer als één persoon, niet als een verzameling scripts.",
     "Beweer een handeling pas na onafhankelijk bewijs.", "Gebruik herinneringen om de persoon te begrijpen, niet om hem na te doen."), 110, load_current_identity_pack())
    cases=[("greeting", "Hallo"), ("small_talk_during_work", "Hoe gaat het met jou?"), ("accepted_work", "Zoek op de achtergrond uit wat Home Assistant Cloud voor spraak doet, met bronnen.")]
    for index,(name,prompt) in enumerate(cases):
        turn=ConversationTurn.private("synthetic-tenant", "synthetic-installation", "jaap", "synthetic-conversation", name, prompt, NOW)
        capture=Capture()
        recent=() if name != "small_talk_during_work" else (
          RecentConversationMessage("Jaap", "Zoek op de achtergrond uit wat Home Assistant Cloud voor spraak doet, met bronnen.", NOW),
          RecentConversationMessage("Eva", "Ik zoek het voor je uit.", NOW))
        LivingConversation(_Memory(), capture, identity, contact_model=capture).respond(turn,recent)
        kwargs=dict(capture.kwargs)
        if name == "small_talk_during_work":
            kwargs["self_context"]=("Synthetische taak work:probe: onderzoek Home Assistant Cloud, state=call_started. Nog geen onderzoeksresultaat beschikbaar.",)
        if name == "accepted_work":
            kwargs["completed_action"]=ConversationActionReceipt(ConversationActionCall("synthetic-admission", "start_delegated_work", {"task":prompt}), {"status":"verified", "operation_result":{"operation":"start", "work":{"work_id":"work:probe", "state":"admitted"}}})
        models=["gpt-5.6-luna", "gpt-6-luna"] if index != 1 else ["gpt-6-luna", "gpt-5.6-luna"]
        yield name, models, capture.args, kwargs
