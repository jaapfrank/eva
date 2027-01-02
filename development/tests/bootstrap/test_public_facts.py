"""Fictional entities. No browser, external accounts or private messages."""
from types import SimpleNamespace

import pytest

from eva.application.voice_context import VoiceContext, voice_context
from eva.bootstrap import public_facts as facts
from eva.bootstrap.public_lookup import JournaledLookup, PublicLookupActions
from tests.application.test_contact_model import turn


@pytest.fixture
def provider(tmp_path, monkeypatch):
    (tmp_path / "nlwiki-places.tsv").write_text("\nproeftoren\tProeftoren\tQ42\noefenland\tOefenland\tQ44\n")
    monkeypatch.setattr(facts, "runtime_data_dir", lambda: tmp_path)
    return PublicLookupActions(None, None, SimpleNamespace(available_action_names=lambda t: ("start_background_research",)))


def test_closed_scope_and_permissions(provider):
    request = turn(text="Hoe hoog is de Proeftoren?")
    action = provider.explicit_action(request)
    assert action and action.arguments["question"] == "Wat is de hoogte van de Proeftoren? Geef de bron."
    for text in ("Hoe hoog is ons huis?", "Hoe hoog is de Onbekende?", "Hoe hoog was de Proeftoren?",
                 "Hoe hoog is de Proeftoren zonder spits?", "Hoe hoog is de Proeftoren? Mail het.",
                 "Wat is de hoofdstad van Oefenland? Toon een kaart."):
        assert not provider.explicit_action(turn(text=text))
    with voice_context(VoiceContext((), (), lambda _: None, lambda _: None)):
        assert provider.explicit_action(request) is None
    provider.delegated_actions.available_action_names = lambda t: ()
    assert not provider.explicit_action(request)


def test_official_evidence_needs_the_requested_dimension_and_positive_qualifier():
    confirms = facts._confirms
    assert confirms("hoogte van 54 meter inclusief mast", "P2048", "54", " inclusief mast")
    for fragment in ("hoogte van 54 meter zonder mast", "hoogte van 54 meter. met mast",
                     "lengte van 54 meter inclusief mast", "hoogte van 154 meter inclusief mast",
                     "hoogte van 54 meter inclusief spits", "geen hoogte van 54 meter inclusief mast"):
        assert not confirms(fragment, "P2048", "54", " inclusief mast")


def test_only_unique_current_claims():
    current = {"rank": "preferred", "mainsnak": {"property": "P2048"}}
    expired = dict(current, qualifiers={"P582": [{}]})
    assert facts._statement({"P2048": [current, expired]}, "P2048") == current
    future = {"P580": [{"datavalue": {"value": {"time": "+2999-12-01T00:00:00Z"}}}]}
    for rows in ([current, current], [expired], [dict(current, qualifiers=future)],
                 [dict(current, qualifiers={"P585": [{}]})], [dict(current, rank="deprecated")]):
        with pytest.raises(ValueError):
            facts._statement({"P2048": rows}, "P2048")


def test_uses_live_measurement_or_falls_back_to_original_search(provider, monkeypatch):
    from unittest.mock import Mock
    t = turn(text="Hoe hoog is de Proeftoren?")
    call = provider.explicit_action(t)
    args = dict(question=call.arguments["question"], title="Public lookup", research_mode="topic",
                researched_at="2026-03-01T00:00:00Z")
    model = Mock()
    lookup = JournaledLookup(model, t, Mock(), lambda _: None, local_query=t.text)
    value = {"amount": "+14.5", "unit": "http://www.wikidata.org/entity/Q11573"}

    async def entity(client, item):
        assert item == "Q42"
        return {"labels": {"nl": {"value": "Proeftoren"}}, "claims": {
            "P31": [{"mainsnak": {"datavalue": {"value": {"id": "Q98"}}}}],
            "P2048": [{"rank": "normal", "mainsnak": {"property": "P2048", "datavalue": {"value": value}}}]}}

    monkeypatch.setattr(facts, "_entity", entity)
    result = lookup.research_current_options(**args)
    assert result.content == "De Proeftoren is 14,5 meter hoog."
    assert result.sources[0].url == "https://www.wikidata.org/wiki/Q42"
    assert result.usage.model_attempts == 0
    value["amount"] = "+15"
    assert "15 meter" in lookup.research_current_options(**args).content
    assert not model.research_current_options.called
    value["unit"] = "unrecognized"
    lookup.research_current_options(**args)
    model.research_current_options.assert_called_once_with(**args)


def test_spoken_question_and_room_metadata_stay_local(provider):
    from dataclasses import replace
    text = "Hé Eva, hoe hoog is de Proeftoren?"
    speaker = "[Stemherkenning: geverifieerde spreker is Tester (93% stemmatch)] "
    room = replace(turn(text=speaker + text), conversation_id="dashboard:fixture")
    call = provider.explicit_action(room)
    assert call and call.arguments["question"] == "Wat is de hoogte van de Proeftoren? Geef de bron."
    with voice_context(VoiceContext((), (), lambda _: None, lambda _: None, literal_speech=True)):
        ordinary = replace(room, conversation_id="voice:fixture", text=text)
        assert provider.explicit_action(ordinary).arguments == call.arguments
        assert provider.explicit_action(replace(ordinary, text=text + " Laat ook een kaart zien.")) is None
        assert provider.explicit_action(replace(ordinary, conversation_id="household:guest:fixture")) is None
        assert provider.explicit_action(replace(turn(text=text, principal="guest-room-visitor"), conversation_id="voice:fixture")) is None


def test_generic_field_learns_only_verified_route_then_reads_again(provider, tmp_path, monkeypatch):
    from dataclasses import replace
    import asyncio
    import hashlib
    import json
    from eva.application.research import ResearchSource
    from eva.providers import learned_controls

    monkeypatch.setenv("EVA_MODEL_PROVIDER_DIRECTORY", str(tmp_path))
    (tmp_path / "nlwiki-properties.tsv").write_text("\nvoorbeeldmaker\tP4242\n")
    raw = "Wie is de voorbeeldmaker van de Proeftoren?"
    t = replace(turn(text=raw), conversation_id="dashboard:fixture")
    fact = facts.public_fact(raw)
    assert fact and fact.prop == "P4242" and provider.explicit_action(t)
    assert facts.public_fact("Wat is het privégeheim van de Proeftoren?") is None
    data = {"reference": "Alpha", "article": "Alpha"}
    seen = []

    async def reference(f):
        seen.append("reference")
        await asyncio.sleep(.01)
        return facts._named_answer(f, data["reference"]), [ResearchSource(f.name, "https://www.wikidata.org/wiki/Q42")]

    async def article(f):
        seen.append("article")
        return facts._named_answer(f, data["article"]), [ResearchSource(f.name, "https://nl.wikipedia.org/wiki/Proeftoren")]

    monkeypatch.setattr(facts, "_read", reference)
    monkeypatch.setattr(facts, "_article", article)
    now = [100]
    monkeypatch.setattr(learned_controls, "time", lambda: now[0])
    answer, links = asyncio.run(facts._ranked(fact, t))
    assert set(seen) == set(data) and "nl.wikipedia.org" in links[0].url
    receipt = SimpleNamespace(output={"result": {"provider": "wikidata+nlwiki", "question": fact.question,
        "content_sha256": hashlib.sha256(answer.encode()).hexdigest()}})
    facts.remember_source(t, raw, receipt, tuple(s.url for s in links))
    path = tmp_path / "verified-controls-v1.json"
    assert len(json.loads(path.read_text())) == 1
    assert all(word not in path.read_text() for word in ("Alpha", "Proeftoren", "voorbeeldmaker", t.principal_id))
    assert facts._binding(turn(text=raw, principal="other"), fact) is None
    seen.clear()
    assert asyncio.run(facts._ranked(fact, replace(t, conversation_id="voice:fixture")))[0] == answer
    assert seen == ["article"]
    now[0] += 3601
    assert facts._binding(t, fact) is None
    facts.remember_source(t, raw, receipt, tuple(s.url for s in links))
    seen.clear()
    data["article"] = "Beta"
    with pytest.raises(ValueError):
        asyncio.run(facts._ranked(fact, t))
    assert seen == ["article", "reference"]
    assert facts._binding(t, fact) is None
    data["reference"] = "Beta"
    assert "Beta" in asyncio.run(facts._ranked(fact, t))[0]


def test_one_fresh_witness_cannot_change_a_previously_verified_answer():
    from hashlib import sha256

    select = facts.native().public_fact_witnesses
    old = ("Oefenstad", ["article"], 0.1)
    new = ("Andere stad", ["data"], 0.2)
    hint = {"proof": sha256(old[0].encode()).hexdigest()}
    assert select("P36", hint, new, None) is None
    assert select("P36", hint, None, old) == old[:2]
    assert select("P36", hint, new, old) is None
    assert select("P36", None, new, None) == new[:2]
    assert select("P4242", None, new, None) is None


def test_infobox_does_not_accept_ambiguous_values_or_page_prose():
    row = "<tr><th>Label</th><td><a>Test</a></td></tr>"
    frame = '<table class="infobox"><tbody>{}</tbody></table>'
    assert facts._cell(frame.format(row), "label") == "Test"
    for other in (frame.format(row * 2), row, frame.format(row.replace("Label", "Other"))):
        with pytest.raises(ValueError):
            facts._cell(other, "label")


def test_targeted_source_checks_identity_and_ignores_unrelated_fields(provider, monkeypatch):
    import asyncio
    fact = facts.public_fact("Wat is de hoofdstad van Oefenland?")
    assert fact is not None
    ids = {"P31": "Q98", "P36": "Q42"}
    subject = ["q44"]
    labels = {"Q44": "Oefenland", "Q42": "Oefenstad"}
    calls = []

    async def get(client, url, params):
        calls.append(params)
        if params["action"] == "wbgetclaims":
            prop = params["property"]
            row = {"id": subject[0] + "$x", "rank": "normal",
                   "mainsnak": {"property": prop, "datavalue": {"value": {"id": ids[prop]}}}}
            return {"claims": {prop: [row]}}
        assert params["props"] == "labels" and params["ids"] == "Q44|Q42"
        return {"entities": {key: {"id": key, "labels": {"nl": {"value": name}}} for key, name in labels.items()}}

    monkeypatch.setattr(facts, "_json", get)
    assert asyncio.run(facts._read(fact))[0] == "De hoofdstad van Oefenland is Oefenstad."
    assert len(calls) == 3 and {p["property"] for p in calls[:2]} == {"P31", "P36"}
    subject[0] = "Q440"
    with pytest.raises(ValueError):
        asyncio.run(facts._read(fact))
    subject[0] = "Q44"
    ids["P31"] = "Q5"
    with pytest.raises(ValueError):
        asyncio.run(facts._read(fact))
    ids["P31"] = "Q98"
    labels["Q44"] = "Anders"
    with pytest.raises(ValueError):
        asyncio.run(facts._read(fact))
