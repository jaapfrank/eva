"""Explain a rejected step without exposing prompts or inventing an outcome."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from eva.application.conversation import ConversationActionCall, ConversationActionReceipt

# The existing delegated worker recognizes this marker to block false completion.
# The foreground response must never include it.
_BACKGROUND_REJECTION = (
    "Die stap is nog niet gestart omdat mijn eigen zoek- of toolopdracht intern niet goed was opgebouwd."
)
_HOME = "control_or_read_smart_home"
_RESEARCH = {"search_public_info", "research_current_options", "start_background_research"}


def human_rejection(
    call: ConversationActionCall,
    fields: object,
    prompt: str,
    receipts: Sequence[ConversationActionReceipt],
) -> str:
    """Use only the host's structured failure, never raw values from a rejected call."""
    from eva.application.background_execution import has_background_execution

    if has_background_execution():
        return _BACKGROUND_REJECTION
    invalid = {f for f in fields if isinstance(f, str)} if isinstance(fields, (list, tuple)) else set()
    detail = _explain(call, invalid, prompt, receipts)
    return _work_status(receipts) + detail


def _work_status(receipts):
    """Preserve proven task reads when the next step cannot start.

    Never recite job text, search previews or a connector's free-form claim.
    A recorded result, confirmed delivery and the current external state are
    distinct facts. Deduplicate by the requested ID, not by the model call.
    """
    found = {}
    for item in receipts:
        if item.call.name != "get_delegated_work":
            continue
        op = item.output.get("operation_result")
        key = item.call.arguments.get("work_id")
        if not isinstance(key, str) or not key:
            continue
        found.pop(key, None)
        if item.output.get("status") != "verified" or not isinstance(op, dict) or op.get("operation") != "get":
            continue
        work = op.get("work")
        if not isinstance(work, dict) or work.get("work_id") != key:
            continue
        result = work.get("result")
        if (work.get("state") not in ("succeeded", "verified") or work.get("result_available") is not True
                or not isinstance(result, dict) or not isinstance(result.get("output"), str)
                or not result["output"].strip()):
            continue
        delivery = work.get("delivery")
        found[key] = isinstance(delivery, dict) and delivery.get("state") == "delivery_acknowledged"
    if not found:
        return ""
    if len(found) == 1:
        return ("Ik vond het eerdere resultaat en de bevestiging van bezorging. " if all(found.values())
                else "Ik vond het opgeslagen resultaat van een eerdere opdracht. ")
    delivery_note = " De bezorging van alle resultaten is bevestigd." if all(found.values()) else ""
    return f"Ik vond de resultaten van {len(found)} eerdere opdrachten.{delivery_note} "


def _explain(call, invalid, prompt, receipts):
    prior = receipts[-1] if receipts else None
    if call.name in _RESEARCH:
        if "privécontext" in prompt:
            reason = "Er staan mogelijk privégegevens in de openbare zoekvraag."
        elif "kloktijden" in prompt:
            reason = "Ik kreeg de zoekvraag niet vrij van persoonlijke details of tijdsaanduidingen."
        elif invalid == {"options"}:
            reason = "De opgegeven bronnen zijn niet duidelijk genoeg."
        else:
            reason = "Ik kreeg de zoekvraag niet goed geformuleerd."
        if any(item.call.name in _RESEARCH for item in receipts):
            return "De vervolgvraag is nog niet verstuurd. " + reason
        return "Dit onderzoek is nog niet gestart. " + reason
    if call.name == "search_delegated_work":
        if any(item.call.name == call.name for item in receipts):
            return "Ik kreeg de volgende zoekopdracht niet goed verwerkt. Welke eerdere taak zoek je?"
        return "De zoekopdracht is nog niet gestart. Welke eerdere taak zoek je?"
    if call.name in {_HOME, "read_home_assistant_inventory", "home_assistant_request"}:
        if call.name == _HOME and call.arguments.get("operation") == "read_calendars":
            if invalid == {"target"}:
                return "Ik kan dit per agenda nakijken. Welke agenda bedoel je?"
            if invalid == {"calendar_query"}:
                return "Op welke woorden uit de titel van de afspraak kan ik zoeken?"
            if invalid == {"calendar_date"}:
                return "Ik kon die periode niet uitlezen. Ik kan tot 31 dagen terug en vijf jaar vooruit kijken."
        if prior is not None and prior.call.name == _HOME:
            status = prior.output.get("status")
            if status == "effect_unconfirmed":
                return "De eerdere wijziging is nog niet bevestigd."
            if status in ("target_not_found", "ambiguous_target"):
                if prior.call.arguments.get("operation") == "control_lights":
                    if status == "ambiguous_target":
                        return "Er passen meerdere lampen bij die naam. Welke bedoel je?"
                    return "Ik vind die lamp niet. Welke lamp of kamer bedoel je precies?"
                return "Welk apparaat of welke kamer bedoel je precies?"
        if "brightness_pct" in invalid:
            return "Hoe helder wil je het licht hebben, van 1 tot 100 procent?"
        if "color_temp_kelvin" in invalid or "rgb_color" in invalid:
            return "Ik kreeg de kleurinstelling niet goed door. Welke lichtkleur wil je?"
        if "temperature_c" in invalid:
            return "Op hoeveel graden wil je de temperatuur instellen?"
        if "volume_pct" in invalid:
            return "Hoe hard wil je het geluid hebben, van 0 tot 100 procent?"
        if "calendar_date" in invalid:
            return "Voor welke datum wil je de agenda bekijken?"
        if "target" in invalid or "target_query" in invalid:
            if call.arguments.get("operation") == "control_lights":
                return "Welke lamp of kamer bedoel je precies?"
            return "Welk apparaat of welke kamer bedoel je precies?"
        if call.arguments.get("operation") == "control_lights":
            return "Ik kreeg de lichtinstelling niet goed door. Welke stand wil je?"
        return "De instellingen voor deze stap kloppen niet."
    if call.name == "send_camera_photo":
        if "person_name" in invalid:
            return "Welke naam hoort bij deze persoon?"
        if "source_mode" in invalid:
            return "Wil je een livebeeld of een eerdere opname?"
        return "Wat wil je dat ik met de camerabeelden doe?"
    if "contact_ref" in invalid:
        return "Voor dit bericht is de ontvanger of de tekst nog onduidelijk."
    if "local_date" in invalid:
        return "Welke datum bedoel je precies?"
    if "path" in invalid or "resource_path" in invalid:
        return "Ik kon de opgegeven bestandslocatie niet gebruiken."
    if prior is not None:
        return "De gegevens voor de volgende stap kloppen niet."
    return "Deze stap is nog niet gestart. Ik kreeg de gegevens niet goed verwerkt."
