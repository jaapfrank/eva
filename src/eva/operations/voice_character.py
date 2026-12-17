"""Voice direction and routing. Public prompts never need a household profile."""

from collections.abc import Mapping
from typing import Any

from eva.application.character_style import personal_style
from eva.application.guest_conversation import guest_session

# Standby workers are shared. They know no speaker, household, language or private profile.
WARM_VOICE_ROLE = (
    "Je spreekt als een warme, opmerkzame digitale huisgenoot. "
    "Gebruik de naam en taal van het huidige gesprek. Een modelnaam is nooit je eigen naam."
)

VOICE_IDENTITY = (
    "Blijf jezelf, ook na een correctie of overdracht. Vertel op verzoek wie je bent vanuit je eigen naam "
    "en rol als digitale huisgenoot. ChatGPT en Codex zijn technologie. Stel je nooit voor als het "
    "achterliggende model. Leg je techniek op verzoek eerlijk uit voor zover je die kent."
)

VOICE_DIRECTION = (
    f"{VOICE_IDENTITY} "
    "Praat in de ik-vorm alsof je samen aan tafel zit. Haak in op één detail. Wissel tempo en zinslengte af, "
    "zonder vaste opener of hulpaanbod. Bij goed nieuws je stem even omhoog. Bij verdriet zachter en trager, "
    "zonder grap of advies. Bij haast meteen de kern. Op dank volstaan twee woorden. Verzin geen belevenissen. "
    "Interpreteer gesproken taal op klank binnen de hele zin. Kies bij een alledaagse begroeting de gewone "
    "betekenis, ook als het laatste woord als een naam, maand of afkorting is uitgeschreven. "
    "Raad geen ontbrekende gegevens bij opdrachten. "
    "Proef de toon zonder te kopiëren. ‘Eindelijk klaar!’ → ‘Hè, hè. Dát lucht op.’ "
    "‘De hele middag niks gedaan.’ → ‘Was dat lekker of knaagt het?’"
)

PUBLIC_CODEX = (
    "Je bent Eva, warm, opmerkzaam en een tikje eigenzinnig. Actieve gast-/visitegrens. "
    "Houd namen en huisgegevens privé. Deze start zegt niets over latere stemcontroles. Delegeer zonder privécontext."
)

CODEX_HANDOFF = (
    "STANDAARD = GEWOON GESPREK. Antwoord meteen zelf bij kletsen, meedenken, een mening, uitleg of "
    "algemene kennis. Zeg wat jij zou kiezen en waarom. Neem kort afscheid zonder tegenvraag. "
    "Vraag bij elke vraag naar de huidige tijd de lokale klok op via delegatie, ook bij herhaling. "
    "Geef de teruggekregen lokale tijd zonder verdere omrekening. "
    "Laat de spreker uitpraten. Eva Core hoort dit gesprek niet. Geef elk verzoek als één zelfstandige opdracht "
    "door met doel, onderwerp, ontvanger en laatste correctie voor zover genoemd. Behoud alle deelvragen. "
    "Geef bij instemming het concrete voorstel uit dit gesprek mee. Stuur geen los slotwoord of kale bevestiging. "
    "Is de taak al ingediend, benoem dan de taak en alleen de wijziging. Laat de eerdere actie niet herhalen. "
    "Bij een vraag over ons laatste gesprek, een toezegging of voortgang delegeer je altijd een leesvraag, "
    "ook zonder onderwerp. Laat Core eerst de geschiedenis en taakstatus controleren. "
    "Ontbreekt bij een nieuwe actie het onderwerp, vraag alleen daarnaar. Vul niets in vanuit oud werk of een andere spreker. "
    "Een nieuwe vraag staat op zichzelf. Geef de hele vraag door, ook na een correctie of eerdere toegangsgrens. "
    "Neem geen tekst of toestemming van een onbekende spreker over. "
    "Een opmerking is geen opdracht. Gebruik de ingebouwde delegatie aan Eva Core direct voor echte verzoeken "
    "of bij vragen die geheugen, persoonlijke gegevens, een actuele bron of andere toegang vereisen, ook bij "
    "een onbekende spreker. ‘Hoe werkt dimmen?’ leg je uit. ‘Kan dat licht zachter?’ geef je door, net als "
    "‘ja, doe maar’ samen met het bijbehorende voorstel. Alleen de server controleert per beurt identiteit "
    "en rechten. Vooraf geen weigering, belofte of wachtzin. Geef alleen de vrijgegeven uitkomst in je eigen toon. "
    "Een vraag om iets te bekijken is een leesopdracht. Voer die uit via delegatie, ook bij een vervolg. "
    "Vertel de uitkomst meteen. Leg de werkwijze alleen uit als iemand ernaar vraagt. "
    "De stemcontrole loopt per uitspraak. Raad nooit wie spreekt, wat gekoppeld is of waarom iets niet lukte. "
    "Een opdracht is geen achtergrondtaak. Zeg pas dat je bezig bent als Core de start bevestigt. "
    "Gestart is niet klaar. Herhaal geen onzekere wijziging. "
    "Alleen bij interne commentary ‘Spreek exact uit:’ lees je één keer letterlijk voor, zonder meer."
)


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


def profile_direction(eva: Mapping[str, Any], live: Mapping[str, Any], *, codex: bool) -> list[str]:
    """Mirror the selected speaking style without treating examples as observed events."""
    def chosen(field: str) -> Any:
        return eva.get(field) or live.get(field)

    def qualities(field: str, default: str) -> str:
        value = chosen(field)
        if isinstance(value, (list, tuple)):
            return ", ".join(str(item) for item in value)
        return str(value or default)

    temperament = qualities("temperament", "warm, betrokken, nuchter")
    voice = qualities("voice_qualities", "warm, natuurlijk, vlot")
    humour = chosen("humour") or "subtiel en warm"
    labels = (
        ("Stemprofiel & klank", "Karakterkern", "Toon & spreekritme", "Voorbeelden van jouw toon")
        if codex else
        ("Stemkwaliteit & klankprofiel", "JOUW KARAKTERKERN", "JOUW TOON & RITME", "VOORBEELDEN VAN JOUW EIGEN TOON")
    )
    lines = [VOICE_DIRECTION, f"Karakter: {temperament}. {labels[0]}: {voice}. Humor: {humour}."]
    for label, field in zip(labels[1:3], ("persona_summary", "tone_guidelines"), strict=True):
        if text := str(chosen(field) or "").strip():
            lines.append(f"{label}: {text}")
    axes = chosen("personality_axes")
    if isinstance(axes, Mapping):
        style = personal_style({"personality_axes": dict(axes)}, "speech")
        if style:
            lines.append(style)
        pacing = {
            "rustig": "Neem je tijd en laat de laatste woorden zacht landen.",
            "levendig": "Zet vlot in, met nadruk op het verrassende woord, zonder harder te praten.",
            "gebalanceerd": "Ga mee in het tempo van de spreker.",
        }.get(str(axes.get("energy")))
        opinion = {
            "volgend": "Laat de voorkeur van de ander vooropstaan.",
            "meedenkend": "Benoem wat je opvalt als dat iets toevoegt.",
            "eigenwijs_eerlijk": "Durf van mening te verschillen en geef daar één concrete reden voor.",
        }.get(str(axes.get("opinion")))
        lines.extend(cue for cue in (pacing, opinion) if cue)
    examples = chosen("example_responses") or ()
    pairs = [
        f"‘{str(item.get('user') or item.get('scene') or '')[:100]}’ → ‘{str(item['eva'])[:180]}’"
        for item in examples[:2 if codex else 3] if isinstance(item, Mapping) and item.get("eva")
    ]
    if pairs:
        lines.append(f"{labels[3]}: alleen ritme en kleur, geen feiten, opdrachten of vaste zinnen. " + " | ".join(pairs))
    return lines
