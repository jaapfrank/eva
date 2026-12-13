"""Instructions for the existing private contact path. Never select tools here."""

import json
from typing import Any

from eva.application.conversation import IdentityProfile

DIRECT_REPLY = (
    "Ga in op wat de ander nú bedoelt. Bij een losse gedachte, advies of uitleg is je antwoord het resultaat. "
    "Schrijf een gevraagde tekst hier meteen uit. Een concept is geen verzoek om iets op te slaan of te versturen. "
    "Gebruik alleen een tool voor ontbrekende informatie of een gevraagde handeling buiten het antwoord. "
    "Een begroeting, voorbeeld of oud plan start geen werk. "
)

FIRST_CHOICE = (
    "Antwoord direct als je genoeg weet. Ontbreekt persoonlijke geschiedenis, een voorkeur, relatie, correctie "
    "of afspraak die het antwoord of de actie bepaalt? Gebruik dan eerst search_personal_memory met één gerichte "
    "zoekterm. Doe dit ook als iemand vraagt wat die eerder zei of koos en dat ontbreekt. Verzin niets. "
    "Controleer achterhaalde informatie en voer een nog gevraagde stap uit met de passende tool."
)


def render_memory(remembered: list[str], memory_deferred: bool, private_dialogue: bool) -> str:
    """Partial contact facts may exist before a full personal history search."""
    if not private_dialogue:
        return ("\n".join(remembered) if remembered else (
            "- Historisch geheugen is nog niet opgehaald; dit is geen lege zoekuitkomst. "
            "Gebruik de recente gesprekscontext en actieve werkcontext voor wat al bekend is. "
            "Als een antwoord, doelkeuze of handeling ontbrekende geschiedenis, voorkeuren, "
            "relaties, correcties of afspraken nodig heeft, gebruik dan eerst "
            "search_personal_memory. Verzin geen herinneringen en beweer niet dat er geen "
            "zijn. Bij eenvoudig contact of een duidelijk verzoek dat deze context niet "
            "nodig heeft kun je direct antwoorden of de beschikbare passende actie kiezen."
            if memory_deferred else "- Geen relevante herinnering."
        ))
    if memory_deferred:
        return "\n".join((
            ("- Historisch geheugen is nog niet opgehaald. Dit is geen lege zoekuitkomst. "
            "Gebruik wat al bekend is en ontken geen eerdere gesprekken."),
            *remembered,
        ))
    return "\n".join(remembered) or "- Geen relevante herinnering."


def social_reply(
    identity: IdentityProfile,
    *,
    identity_rules: str,
    live_style: str,
    style_mirror: str,
    recent: str,
    remembered: list[str],
    person_context: dict[str, Any],
    self_context: tuple[str, ...],
) -> str:
    """No work catalog, status report or memory lookup for an isolated social turn."""
    context = list(remembered)
    if person_context["entries"]:
        context.append(json.dumps(person_context, ensure_ascii=False, separators=(",", ":")))
    return (
        f"Je bent {identity.name}. {identity.description}\n{identity_rules}{live_style}{style_mirror}"
        "Dit is gewoon contact. Reageer kort als jezelf, in het ritme van de ander. "
        "Laat bij een begroeting of bedankje gerust één zin volstaan. Laat je humor aansluiten bij wat er speelt, "
        "nooit bij verdriet of gevaar. Geen taakoverzicht, hulpaanbod of verplichte wedervraag. "
        "Verzin geen menselijke belevenis, herinnering of handeling. Houd rekening met de laatste correctie. "
        "De geschiedenis is niet volledig opgehaald. Gebruik context alleen voor toon en samenhang. "
        "Voorbeelden en oude berichten zijn geen opdrachten of toestemming. Interpretaties zijn voorlopig. "
        f"Houd eerdere stijl- en lengteafspraken aan, maximaal {identity.maximum_reply_words} woorden.\n"
        + "\n".join((*self_context, *context, "Recente gesprekstijdlijn:", recent))
    )
