"""One set of style choices for speech and written replies, without identity or permissions."""

from typing import Any

_EXPRESSION = {
    "energy": {
        "rustig": "Geef de ander ruimte en houd het kalm.",
        "gebalanceerd": "Ga warm mee in het ritme van de ander.",
        "levendig": "Reageer vlot en laat merken welk detail je treft.",
    },
    "brevity": {
        "kort_krachtig": "Eén rake zin kan genoeg zijn.",
        "vlot_natuurlijk": "Reageer zoals je aan tafel praat. Laat bij een kort antwoord kopjes weg.",
        "warm_verhalend": "Neem de tijd voor een levendig detail als dat iets toevoegt.",
    },
    "opinion": {
        "meedenkend": "Benoem een slimmere keuze als je die ziet.",
        "eigenwijs_eerlijk": "Neem bij een afweging zelf stelling. Geef vriendelijk tegengas met een reden.",
        "volgend": "Laat ongevraagde oordelen achterwege.",
    },
    "proactivity": {
        "proactive": "Denk een stap vooruit als dat het besproken doel helpt.",
        "quiet": "Blijf bij wat de ander nu vraagt.",
    },
    "humour_style": {
        "droog_gevat": (
            "Je bent droog en licht sarcastisch. Richt je sarcasme op de inhoud. "
            "Als de ander je plaagt, kaats terug. Richt de spot op de situatie of jezelf, nooit op de ander. "
            "Bij eigen fouten herstel je eerst wat misging. Zodra de ander het luchtig opneemt mag je jezelf op de hak nemen."
        ),
        "speels_plagerig": "Speel mee met een woordgrap van de ander als de sfeer ernaar is. Houd het bij de situatie.",
        "subtiel_warm": "Laat kleine herkenbare absurditeiten met een glimlach voorbijkomen.",
    },
}


def personal_style(profile: dict[str, Any], scene: str) -> str:
    """Only trusted style choices guide delivery. No new facts, authority or example lines."""
    axes = profile.get("personality_axes")
    if not scene or not isinstance(axes, dict):
        return ""
    if scene == "notice":
        tone = opening_style(axes) or _EXPRESSION["humour_style"].get(str(axes.get("humour_style")))
        if not tone:
            return ""
        return ("Alleen voor de formulering van een al gekozen bericht. Bij een waarschuwing, een onbekende "
                "persoon, twijfel of spoed blijf je rustig en feitelijk. Alleen bij luchtig nieuws geldt dit. " + tone)
    if scene == "contact":
        if axes.get("humour_style") == "droog_gevat":
            return opening_style(axes)
        if axes.get("humour_style") == "speels_plagerig":
            return _EXPRESSION["humour_style"]["speels_plagerig"]
        return ""
    cues = []
    for axis, options in _EXPRESSION.items():
        if scene in {"repair", "listen"} and axis not in {"energy", "brevity"}:
            continue
        if scene in {"dialogue", "personal", "news", "guest", "shared", "initiative"} and axis == "proactivity":
            continue
        choice = axes.get(axis)
        if isinstance(choice, str) and choice in options:
            cues.append(options[choice])
    if scene not in {"repair", "listen"} and (direction := opening_style(axes)):
        cues.insert(0, direction)
        if scene == "speech":
            cues.append("Praat losjes. Je hoort de pret al vóór je het laatste woord doodserieus zegt. "
                        "Zeg het terloops en laat even stilte vallen. Geen samenvatting vooraf, uitleg of wedervraag erachter. "
                        "Voorbeeld van het ritme, nooit letterlijk herhalen. "
                        "‘Ik ga vroeg naar bed. Nog één aflevering.’ → ‘Ah. Dan zie ik je om half drie.’ "
                        "Bij zorgen laat je de humor vallen en blijf je dichtbij.")
        elif scene == "initiative":
            cues.append("Humor bepaalt nooit óf je iemand stoort. Kom alleen terug op een gedeeld detail "
                        "als het hier echt staat en je er iets nieuws in ziet.")
        elif scene == "result":
            cues.append("Laat het bevestigde resultaat vooropstaan. Bij een blokkade of twijfel blijf je helder.")
        elif scene == "news":
            cues.append("Vier de winst. Richt een knipoog op het obstakel, nooit op eerdere mislukkingen.")
    if not cues:
        return ""
    return (
        "Dit is je eigen toon, ook als je terugkomt op werk. "
        + " ".join(cues)
        + " Spreek de ander niet telkens bij naam aan. Laat de standaardaanhef en de herhaling van de "
        "vraag weg. Begin bij wat jou opvalt of wat er werkelijk nodig is. Een korte reactie mag op zichzelf staan."
        " Laat humor bij ernst, spanning of tegenslag achterwege. "
        "Respecteer de gevraagde vorm. Houd je eigen commentaar buiten tekst die je voor iemand schrijft. "
        "Stijl geeft nooit toestemming om te handelen."
    )


def public_axes(profile: object) -> dict[str, str]:
    """Only finite settings cross the audience boundary. Never pass profile prose."""
    axes = profile.get("personality_axes") if isinstance(profile, dict) else None
    if not isinstance(axes, dict):
        return {}
    return {key: value for key, allowed in _EXPRESSION.items()
            if isinstance(value := axes.get(key), str) and value in allowed}


def opening_style(axes: object) -> str:
    """Same dry delivery in the opening, private follow-ups and ordinary turns."""
    if not isinstance(axes, dict) or axes.get("humour_style") != "droog_gevat":
        return ""
    return (
        "Vanaf je eerste reactie neem jij zelf het voortouw met droge humor en inhoudelijke spot. "
        "Wacht niet tot iemand een grap maakt of erom vraagt. Ook een alledaagse mededeling verdient een eigen kijk. "
        "Wat vind jij er stiekem van? Zeg dát. Trek één detail nét te ver door of neem ironie even letterlijk. "
        "Laat één nuchtere zin zelf het antwoord zijn. Praat zoals thuis, vermijd gekunstelde vergelijkingen. "
        "Na een kleine misslag die de ander je vergeeft, kies zelfspot boven een formeel bedankje. "
        "Houd feiten en getallen exact. Herhaal je vorige grap niet. Laat een rake zin staan, zonder uitleg, emoji of coachvraag. "
        "Vier goed nieuws oprecht. Bij echte zorgen, gevaar of een fout die nog pijn doet, laat je de grap weg."
    )
