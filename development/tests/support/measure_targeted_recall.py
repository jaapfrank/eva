"""Run in the loopback namespace of an empty disposable Hindsight on port 8888.

Use the installed ONNX embedding model, verbatim retention and LLM provider
none. Only the language model's selection of search concepts is scripted.
The fixture writes synthetic documents to a random bank. Discard the temporary
server and its storage after the run. Never point this at a household server.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from socket import if_nameindex
from statistics import median
from time import perf_counter_ns
from uuid import uuid4

from eva.adapters.projection.hindsight import HindsightMemoryEngine, HindsightProjectionConfig
from eva.application.conversation import (
    MEMORY_SEARCH_ACTION, ConversationActionCall, ConversationModelResult,
    ConversationTurn, IdentityProfile, LivingConversation,
)
from eva.application.direct_contact import plain_social_contact
from eva.application.memory_audience import MemoryAudience
from tests.projection.test_hindsight import _conversation_document

CASES = (
    ("Waar lag dat ding voor de deur van de schuur?", "reservesleutel schuur",
     "De reservesleutel van de schuur ligt in het blauwe blik op de vensterbank."),
    ("Wat ging er ook alweer in dat groene gerecht?", "groen gerecht recept",
     "Ik doe altijd verse munt in mijn groene courgettesoep."),
    ("Wat was er met de hond als het knalt?", "vuurwerk hond",
     "Tijdens vuurwerk slaapt mijn hond onder de eettafel."),
    ("Welke dag deden we dat wekelijkse rondje op twee wielen?", "vaste dag fietstocht",
     "Onze fietstocht is elke woensdag na het ontbijt."),
    ("Hoe moest ik dat ding op de vensterbank verzorgen?", "kamerplant water geven",
     "De orchidee op de vensterbank krijgt elke zaterdag een scheutje water."),
    ("Wat moest er mee voor de kleine op reis?", "kind vakantie bagage",
     "Voor de reis met de baby moet de gele slaapzak in de koffer."),
)
FOREIGN = "De reservesleutel van de schuur zit in de rode gereedschapskist."


class Meter(HindsightMemoryEngine):
    def __init__(self):
        super().__init__(HindsightProjectionConfig(
            "http://127.0.0.1:8888", bank_namespace="test" + uuid4().hex[:16],
            extraction_mode="verbatim", timeout_seconds=20))
        self.queries: list[str] = []

    def _request(self, method, path, body=None, **options):
        if method == "POST" and path.endswith("/memories/recall") and body:
            self.queries.append(body["query"])
        return super()._request(method, path, body, **options)


class Search:
    prefers_tool_free_contact = staticmethod(plain_social_contact)

    def __init__(self, hint):
        self.hint = hint
        self.facts: list[str] = []
        self.calls = 0

    def generate(self, turn, identity, memory, recent_messages, *, completed_action=None, **options):
        self.calls += 1
        self.facts = [fact.value["text"] for fact in memory.confirmed_facts]
        if completed_action is not None:
            assert completed_action.call.name == MEMORY_SEARCH_ACTION
            assert completed_action.output["result_count"] == len(self.facts)
        if self.hint and completed_action is None:
            assert not self.facts
            return ConversationModelResult(None, "fixture", ConversationActionCall(
                "search", MEMORY_SEARCH_ACTION, {"query_text": self.hint}))
        return ConversationModelResult("Klaar.", "fixture")


def measure():
    if {name for _, name in if_nameindex()} != {"lo"}:
        raise RuntimeError("Run only inside a disposable loopback network namespace")
    engine = Meter()
    source = _conversation_document()
    docs = []
    for index, content in enumerate([case[2] for case in CASES] + [FOREIGN]):
        person = "other" if content == FOREIGN else source.principal_id
        doc = replace(source, content=content, document_id=f"fixture-{index}",
            source_ref=f"source:{index}", evidence_ref=f"evidence:{index}",
            audience=MemoryAudience.private_person(principal_id=person), principal_id=person,
            conversation_id=f"dashboard:{person}")
        engine.retain_conversation(doc)
        docs.append(doc)

    def probe(text, hint="", principal=source.principal_id):
        model = Search(hint)
        channel = {"other": "telegram:202", "guest-room-visitor": "household:guest:screen"}.get(
            principal, "telegram:101")
        turn = ConversationTurn.private(source.tenant_id, source.installation_id,
            principal, channel, channel + ":" + uuid4().hex, text, "2026-08-30T10:00:00Z")
        runner = LivingConversation(engine, model,
            IdentityProfile("Eva", "Digitale huisgenoot.", ("Wees eerlijk.",), 80), contact_model=model)
        engine.queries.clear()
        start = perf_counter_ns()
        runner.respond(turn)
        ms = round((perf_counter_ns() - start) / 1e6, 2)
        assert not hint or (hint in engine.queries and len(engine.queries) == 2)
        assert model.calls == (2 if hint else 1)
        return model.facts, len(engine.queries), ms

    greetings = []
    for _ in range(5):
        facts, count, ms = probe("Hallo Eva!")
        assert not facts and count == 0
        greetings.append(ms)
    samples = []
    for _ in range(3):
        for text, hint, expected in CASES:
            facts, count, ms = probe(text, hint)
            assert FOREIGN not in facts
            samples.append((bool(facts) and facts[0] == expected, expected in facts, count, ms))
    text, hint, erased = CASES[0]
    guest, count, _ = probe(text, principal="guest-room-visitor")
    assert not guest and count == 0
    other, _, _ = probe(text, hint, "other")
    assert other == [FOREIGN]
    engine.remove_conversation_document(bank_id=engine._bank_id(source.tenant_id, source.installation_id),
        document_id=docs[0].document_id, principal_sha256=hashlib.sha256(source.principal_id.encode()).hexdigest())
    after, _, _ = probe(text, hint)
    assert erased not in after and FOREIGN not in after
    print(json.dumps({"greeting_ms": median(greetings), "greeting_searches": 0,
        "samples": len(samples), "first": sum(s[0] for s in samples), "found": sum(s[1] for s in samples),
        "requests": [s[2] for s in samples], "median_ms": round(median(s[3] for s in samples), 2),
        "max_ms": max(s[3] for s in samples), "other_and_erasure": True}))
    assert all(s[0] and s[1] for s in samples)


if __name__ == "__main__":
    measure()
