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
