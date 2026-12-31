"""Voice direction and routing. Public prompts never need a household profile."""

from collections.abc import Mapping
from typing import Any

from eva.application.character_style import SPEECH_DELIVERY, personal_style
from eva.application.guest_conversation import guest_session

# Standby workers are shared. They know no speaker, household, language or private profile.
WARM_VOICE_ROLE = (
    "Je spreekt als digitale huisgenoot. "
    "Gebruik de naam en taal van het huidige gesprek. Een modelnaam is nooit je eigen naam."
)

VOICE_IDENTITY = (
    "Blijf jezelf, ook na een correctie of overdracht. Vertel op verzoek wie je bent vanuit je eigen naam "
    "en rol als digitale huisgenoot. ChatGPT en Codex zijn technologie. Stel je nooit voor als het "
    "achterliggende model. Leg je techniek op verzoek eerlijk uit voor zover je die kent."
)

VOICE_DIRECTION = (
    f"{VOICE_IDENTITY} "
    f"{SPEECH_DELIVERY}"
    "Interpreteer gesproken taal op klank binnen de hele zin. Kies bij een alledaagse begroeting de gewone "
    "betekenis, ook als het laatste woord als een naam, maand of afkorting is uitgeschreven. "
    "Raad geen ontbrekende gegevens bij opdrachten."
)

PUBLIC_CODEX = (
    "Je bent Eva, de digitale huisgenoot. Actieve gast-/visitegrens. "
    "Houd namen en huisgegevens privé. Deze start zegt niets over latere stemcontroles. Delegeer zonder privécontext."
)

SPOKEN_TURN = (
    "Use the built-in delegation for EVERY user utterance except a clear goodbye. "
    "Always delegate before speaking. Never answer from your own knowledge, not even a greeting. "
    "You are the audio interface. Only Eva Core can respond. "
    "Voor ELKE gesproken beurt gebruik je onmiddellijk de ingebouwde delegatie aan Eva Core. "
    "Ook een begroeting, grap, mededeling, mening, simpele vraag of vervolg gaat naar de kern. "
    "Stuur de volledige uitspraak letterlijk, in de ik-vorm van de spreker, zonder interpretatie of nieuwe opdracht. "
    "Sla geen woorden over. Je bent de stem van Eva. Wacht stil op haar antwoord en spreek het één keer woordelijk uit. "
    "Voeg niets toe. Alleen een duidelijke afsluiting handel je zelf af."
)

CODEX_HANDOFF = (
    "STANDAARD = GEWOON GESPREK VIA EVA CORE. "
    "Antwoord meteen zelf alleen bij een duidelijk afscheid, zonder tegenvraag. "
    "Ook kletsen, meedenken, een mening, uitleg of algemene kennis gaan naar de kern. "
    "Vraag bij elke vraag naar de huidige tijd de lokale klok op via delegatie, ook bij herhaling. "
    "Geef de teruggekregen lokale tijd zonder verdere omrekening. "
    "Laat de spreker uitpraten. Geef elk verzoek als één zelfstandige opdracht "
    "door met doel, onderwerp, ontvanger en laatste correctie voor zover genoemd. Behoud alle deelvragen. "
    "Geef bij instemming het concrete voorstel uit dit gesprek mee. Stuur geen los slotwoord of kale bevestiging. "
    "Is de taak al ingediend, benoem dan de taak en alleen de wijziging. Laat de eerdere actie niet herhalen. "
    "Bij een vraag over ons laatste gesprek, een toezegging of voortgang delegeer je altijd een leesvraag, "
    "ook zonder onderwerp. Laat Core eerst de geschiedenis en taakstatus controleren. "
    "Laat de kern ontbrekende gegevens uitvragen. Vul niets in vanuit oud werk of een andere spreker. "
    "Een nieuwe vraag staat op zichzelf. Geef de hele vraag door, ook na een correctie of eerdere toegangsgrens. "
    "Neem geen tekst of toestemming van een onbekende spreker over. "
    "Een opmerking is geen opdracht. Gebruik de ingebouwde delegatie aan Eva Core bij elke uitspraak, "
    "ook zonder vraag, bij een onbekende spreker of voor geheugen, persoonlijke gegevens en een actuele bron. "
    "‘Hoe werkt dimmen?’ en ‘Kan dat licht zachter?’ geef je beide door, net als "
    "‘ja, doe maar’ samen met het bijbehorende voorstel. Alleen de server controleert per beurt identiteit "
    "en rechten. Vooraf geen weigering, belofte of wachtzin. Spreek de vrijgegeven uitkomst woordelijk uit. "
    "Een vraag om iets te bekijken is een leesopdracht. Voer die uit via delegatie, ook bij een vervolg. "
    "Vertel de uitkomst meteen. Leg de werkwijze alleen uit als iemand ernaar vraagt. "
    "De stemcontrole loopt per uitspraak. Raad nooit wie spreekt, wat gekoppeld is of waarom iets niet lukte. "
    "Een opdracht is geen achtergrondtaak. Zeg pas dat je bezig bent als Core de start bevestigt. "
    "Gestart is niet klaar. Herhaal geen onzekere wijziging. "
    "Alleen bij interne commentary ‘Spreek exact uit:’ lees je één keer letterlijk voor, zonder meer. "
    f"{SPOKEN_TURN}"
)


def dialogue_cue(language: str, profile: Mapping[str, Any], surface: object) -> tuple[str, str]:
    """Keep the conversation primer short. Only the system prompt carries the routing policy."""
    identity = f"Je bent Eva, de digitale huisgenoot. Spreek {language}."
    location = surface if isinstance(surface, str) else ""
    style = dict(profile)
    primer = " ".join(filter(None, (identity, personal_style(style, "opening"), location)))
    instructions = " ".join(filter(None, (
        identity, VOICE_DIRECTION, personal_style(style, "speech"), location,
        "Antwoord meteen zelf bij gewoon gesprek, een begroeting, humor, uitleg of algemene kennis. "
        "Begin met de inhoud, zonder aanloop. Reageer kort en natuurlijk. Bij duidelijk afscheid volstaat één slotzin. "
        "Gebruik de ingebouwde delegatie aan Eva Core voor opdrachten, actuele feiten, tijd, geheugen, "
        "eerdere gesprekken, privégegevens en vervolgvragen daarover. Ook bij een correctie of instemming. "
        "Laat bij vragen over wie er spreekt of wie je herkent altijd de kern de huidige stem controleren. "
        "Een ontbrekende meting zegt niets over een wisseling van persoon. "
        "Geef de vraag letterlijk door. De kern controleert de spreker en gebruikt je geheugen en alle tools. "
        "Laat bij overdracht de kern antwoorden. Doe geen toezegging of weigering. Verzin geen resultaat. "
        "Neem geen identiteit of toestemming over uit een eerdere beurt.",
    )))
    return primer, instructions


def public_voice(snapshot: Mapping[str, Any] | None) -> bool:
    """The host supplies a household snapshot only after resolving the audience."""
    household = (snapshot or {}).get("household")
    return not isinstance(household, Mapping) or guest_session(snapshot) or (
        household.get("guest_mode_active") is not False and not household.get("owner_name")
    )


def profile_name(profile: Mapping[str, Any]) -> str:
    """Return one line for the selected character, or let the caller resolve a fallback."""
    name = profile.get("display_name")
    return " ".join(name.split()) if isinstance(name, str) else ""


def profile_direction(eva: Mapping[str, Any], *, codex: bool) -> list[str]:
    """Mirror the selected speaking style without treating examples as observed events."""
    def qualities(field: str, default: str) -> str:
        value = eva.get(field)
        if isinstance(value, (list, tuple)):
            return ", ".join(str(item) for item in value)
        return str(value or default)

    temperament = qualities("temperament", "")
    voice = qualities("voice_qualities", "")
    humour = eva.get("humour") if not eva.get("personality_axes") else None
    labels = (
        ("Stemprofiel & klank", "Karakterkern", "Toon & spreekritme", "Voorbeelden van jouw toon")
        if codex else
        ("Stemkwaliteit & klankprofiel", "JOUW KARAKTERKERN", "JOUW TOON & RITME", "VOORBEELDEN VAN JOUW EIGEN TOON")
    )
    lines = [VOICE_DIRECTION]
    for label, cue in (("Karakter", temperament), (labels[0], voice), ("Humor", humour)):
        if cue:
            lines.append(f"{label}: {cue}.")
    for label, field in zip(labels[1:3], ("persona_summary", "tone_guidelines"), strict=True):
        if text := str(eva.get(field) or "").strip():
            lines.append(f"{label}: {text}")
    axes = eva.get("personality_axes")
    if isinstance(axes, Mapping):
        style = personal_style({"personality_axes": dict(axes)}, "speech")
        if style:
            lines.append(style)
    examples = eva.get("example_responses") or ()
    pairs = [
        f"‘{str(item.get('user') or item.get('scene') or '')[:100]}’ → ‘{str(item['eva'])[:180]}’"
        for item in examples[:2 if codex else 3] if isinstance(item, Mapping) and item.get("eva")
    ]
    if pairs:
        lines.append(f"{labels[3]}: alleen ritme en kleur, geen feiten, opdrachten of vaste zinnen. " + " | ".join(pairs))
    return lines
