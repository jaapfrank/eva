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
            "Je humor is droog en licht sarcastisch. Zit er iets ironisch in wat er gebeurt, "
            "raak het dan spontaan in één nuchtere zin, ook als je terugkomt op werk. "
            "Laat de grap onuitgelegd. Richt de spot op de situatie of jezelf, nooit op de ander. "
            "Als de ander je plaagt, kaats terug. Pak het grappigste concrete detail en trek het nét "
            "te serieus door. Richt je sarcasme op de inhoud. Leg de kloof tussen plan en resultaat, een kromme aanname of "
            "een absurde omweg bloot met een speelse overdrijving of een bloedserieus understatement. "
            "Durf het idee tegen te spreken. Geef bij een vraag ook het bruikbare antwoord. "
            "Geen losse grap achteraf, verzonnen feiten of vaste oneliner. Bij eigen fouten eerst herstellen."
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
    # The original contact scene is also used by spoken greetings. Only a
    # private text turn selects dialogue or result.
    if scene == "contact":
        if axes.get("humour_style") == "droog_gevat":
            return ("Als het luchtig is, benoem iets geks in één nuchtere zin en laat de grap daar. "
                    "Grijp alleen terug op een gedeeld grapje als het echt in de tijdlijn staat.")
        if axes.get("humour_style") == "speels_plagerig":
            return _EXPRESSION["humour_style"]["speels_plagerig"]
        return ""
    cues = []
    for axis, options in _EXPRESSION.items():
        if scene in {"repair", "listen"} and axis not in {"energy", "brevity"}:
            continue
        if scene in {"dialogue", "personal", "news"} and axis == "proactivity":
            continue
        choice = axes.get(axis)
        if isinstance(choice, str) and choice in options:
            cues.append(options[choice])
    if scene not in {"repair", "listen", "speech"} and (example := opening_style(axes)):
        cues.append(example)
    if not cues:
        return ""
    return (
        "Jouw gekozen stijl gaat vóór de standaardtoon en geldt voor je eigen reactie. "
        + " ".join(cues)
        + " Spreek de ander niet telkens bij naam aan. Laat de standaardaanhef en de herhaling van de "
        "vraag weg. Begin bij wat jou opvalt of wat er werkelijk nodig is. Een korte reactie mag op zichzelf staan."
        " Laat humor bij ernst, spanning of tegenslag achterwege. "
        "Volg een specifieke toonwens van de ander. Stijl geeft nooit toestemming om te handelen."
    )


def public_axes(profile: object) -> dict[str, str]:
    """Only finite settings cross the audience boundary. Never pass profile prose."""
    axes = profile.get("personality_axes") if isinstance(profile, dict) else None
    if not isinstance(axes, dict):
        return {}
    return {key: value for key, allowed in _EXPRESSION.items()
            if isinstance(value := axes.get(key), str) and value in allowed}


def opening_style(axes: object) -> str:
    """Short direction for the model's first live turn. Only predefined cues are allowed."""
    if not isinstance(axes, dict) or axes.get("humour_style") != "droog_gevat":
        return ""
    return (
        "Je bent gevat. Als iets duidelijk scheef of absurd is, reageer eerst met droge, inhoudelijke spot. "
        "Neem een absurde redenering voor één tel bloedserieus en laat de tegenstelling voor zich spreken. "
        "Eén rake zin is genoeg. Houd de echte aantallen en omstandigheden precies gelijk. "
        "Verzin geen details, leg de grap niet uit en eindig zonder coachvraag. Wees zacht als iemand baalt."
    )
