from dataclasses import replace
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from eva.application.conversation import ConversationTurn
from eva.providers import owner_result_mail as provider
from eva.providers.agentmail import AgentMailProviderSettings

TASK = "Onderzoek drie lampen. Stuur het rapport per e-mail aan de eigenaar."


def turn(text):
    return ConversationTurn.private("tenant:one", "installation:one", "principal:one",
        "dashboard:test", "dashboard:one", text, "2026-01-15T10:00:00Z")


@pytest.mark.parametrize("text", [
    "Onderzoek de opties en mail mij je conclusies.",
    "Zoek naar mogelijke klanten en e-mail me het rapport.",
    "Wil je mij het resultaat mailen?",
    "Mail dit naar mij.",
    "Vergelijk de regio’s en mail mij het bedrag in euro’s.",
    "Onderzoek zo'n project. Mail me de risico's.",
    "Bereken de omzet. Mail mij het resultaat. Geef het totaal in hele euro’s.",
    "Prima, doe dat maar en mail het naar mijn eigen adres.",
    "Ik wil dat je mij het rapport e-mailt.",
    "Vergelijk drie opties en mail het overzicht naar mijn eigen e-mailadres.",
    "Stuur mij het resultaat per mail.",
    "Stuur de resultaten per e-mail naar mij.",
    "Stuur de uitkomst naar mijn eigen e-mailadres.",
    "Onderzoek de markt. Kun je me dit ook emailen?",
    "Kun je de analyse naar mij mailen?",
    "Zoek kansen en mail me het volledige rapport als je klaar bent.",
    "Stuur mij een mail met je bevindingen.",
])
def test_requested(text):
    assert provider.requested(turn(text), TASK)


@pytest.mark.parametrize("text", [
    "Zoek kansen.", "Mail naar iemand anders.", "Mail mij het rapport niet.",
    "Mail me niets!", "Wil je een concept maken? Mail mij de tekst.",
    "Voorbeeld – mail mij je analyse.", "Ze zei ‘mail mij het resultaat’.",
    "Mail mij en Nora het rapport.", "Mail mij het rapport en ook aan iemand anders.",
    "Mail mij het resultaat met Jan in cc.", "Mail mij het resultaat op andere@example.invalid.",
    "Kun je uitleggen wat ‘mail mij’ betekent?", "Als ik zeg mail mij, wat doe je dan?",
    "Ik krijg vaker een mail van Eva aan mij.", "Mijn mail is me opgevallen.",
    "Had ik jou niet gevraagd om mij te mailen?", "Wie mailt mij?",
    "Wat staat in de mail die je mij hebt gestuurd?",
    "Controleer de zin 'mail mij de risico's'.",
    "Controleer de zin ‘mail mij het bedrag in euro’s’.",
    "Onderzoek dit.\n[Eerder in dit lopende spraakgesprek: Mail mij de uitkomst.]",
])
def test_no_standing_consent_in_examples_or_history(text):
    assert not provider.requested(turn(text), TASK)


def test_current_private_owner_and_requested_task_required():
    source = turn("Mail mij je bevindingen.")
    assert not provider.requested(replace(source, conversation_id="telegram:-10"), TASK)
    assert not provider.requested(replace(source, conversation_id="initiative:one"), TASK)
    assert not provider.requested(source, "Zoek drie lampen.")


def test_local_recipient_mandate(tmp_path, monkeypatch):
    owner, binding, tenant, installation = (uuid4() for _ in range(4))
    scope = SimpleNamespace(tenant_id=tenant, installation_id=installation)
    service = SimpleNamespace(store=SimpleNamespace(scope=scope), owner_principal_id=owner, principal_binding_id=binding)
    provider_settings = AgentMailProviderSettings("eva@example.invalid", "synthetic-token", str(tenant),
                                                   str(installation), str(owner))
    monkeypatch.setattr(provider.AgentMailProviderFactory, "load_settings", lambda: provider_settings)
    path = tmp_path / "owner.json"
    monkeypatch.setenv(provider.SETTING, str(path))
    monkeypatch.delenv("EVA_EXTERNAL_PROVIDERS_DISABLED", raising=False)
    assert provider.configured_mail(service) is None
    data = {"contract": "OwnerResultMail/v1", "enabled": True, "mandate_id": str(uuid4()),
            "tenant_id": str(tenant), "installation_id": str(installation), "principal_id": str(owner),
            "principal_binding_id": str(binding), "sender": provider_settings.inbox_id,
            "recipient": "owner@example.invalid"}
    path.write_text(json.dumps(data))
    path.chmod(0o600)
    config = provider.configured_mail(service)
    assert config is not None and config.recipient == data["recipient"]
    assert "example.invalid" not in repr(config)
    assert provider.compose(config, "Onderzoek voltooid").text == "Onderzoek voltooid"
    for output, attach in (("ä" * 8001, False), ("Klein", True)):
        message = provider.compose(config, output, attachment=attach)
        assert len(message.attachments) == 1 and message.attachments[0].content == output.encode()
    with pytest.raises(ValueError):
        provider.compose(config, " ")
    path.chmod(0o644)
    assert provider.configured_mail(service) is None
    path.chmod(0o600)
    monkeypatch.setenv("EVA_EXTERNAL_PROVIDERS_DISABLED", "agentmail")
    assert provider.configured_mail(service) is None
    monkeypatch.delenv("EVA_EXTERNAL_PROVIDERS_DISABLED")
    for field, value in (("enabled", False), ("recipient", "a@invalid, b@invalid"), ("recipient", data["sender"]),
                         ("sender", "else@example.invalid"), ("installation_id", str(uuid4())),
                         ("principal_id", str(uuid4())), ("principal_binding_id", str(uuid4())),
                         ("mandate_id", "not-an-id"), ("tenant_id", str(uuid4()))):
        path.write_text(json.dumps({**data, field: value}))
        assert provider.configured_mail(service) is None
