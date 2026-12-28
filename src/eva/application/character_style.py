"""One set of style choices for speech and written replies, without identity or permissions."""

from collections.abc import Callable, Mapping
import json
import re
import threading
from pathlib import Path
from typing import Any

# Published once by character setup. All audiences can use this allowlisted
# projection. Only a private request may provide additional context.
STYLE_FILE = "eva-character-style.json"
PRIVATE_FILE = "eva-character-live.json"


def resolve_character(directory: Path, read: Callable[[Path], Any], *,
                      private: Mapping[str, Any] | None = None,
                      snapshot: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Select one set of runtime choices. A public call never loads private data.

    Older installations can supply a private profile without a projection.
    Do not merge outdated examples or preset descriptions across revisions.
    """
    published = read(directory / STYLE_FILE)
    chosen = public_axes({"personality_axes": published}) if isinstance(published, dict) else None
    local = dict(private) if isinstance(private, Mapping) else {}
    # A legacy snapshot can contain more recent choices. Once published,
    # use a snapshot only as a fallback for fields absent from that revision.
    if isinstance(snapshot, Mapping) and (chosen is None or not local):
        local.update({k: v for k, v in snapshot.items() if v and (not isinstance(v, str) or v.strip())})
    stale = chosen is not None and public_axes(local) != chosen
    if chosen is None:
        chosen = public_axes(local)
    elif stale:
        local = {k: v for k, v in local.items() if k in {"display_name", "language", "persona_note"}}
    if private is not None:
        # A spoken tone preference is saved with the household settings.
        # Apply it identically to all private callers, never to the public view.
        state = read(directory / "household-head-state.json")
        household = state.get("eva_profile") if isinstance(state, dict) else None
        if isinstance(household, dict):
            local["household_rules"] = household.get("household_rules")
            summary = household.get("persona_summary")
            if not stale and (not summary or not local.get("persona_summary") or summary == local["persona_summary"]):
                for key in ("persona_summary", "tone_guidelines"):
                    if isinstance(value := household.get(key), str) and value.strip():
                        local[key] = value.strip()
    return {**local, "personality_axes": chosen}


def has_selected_style(directory: str, read: Callable[[Path], Any]) -> bool:
    return bool(directory and resolve_character(Path(directory), read)["personality_axes"])


def public_style(directory: Path, read: Callable[[Path], Any], scene: str) -> str:
    return personal_style(resolve_character(directory, read), scene)


# Only used on installs that still configure the personality through IdentityPack.
_LEGACY_DELIVERY = (
    "Behandel stemkwaliteiten, temperament en humor als zichtbaar gedrag, niet als labels. Laat passende humor uit "
    "je IdentityPack natuurlijk meelopen met het gesprek: licht, droog of speels, vanuit wat er werkelijk wordt "
    "besproken. Geen vaste catchphrase of aangeplakte grap; duidelijkheid, warmte en bruikbaarheid gaan voor. "
    "Forceer nooit humor bij verdriet, gevaar of angst, of ten koste van iemand. Maak je antwoord niet stijver of "
    "langer om identiteit te tonen. "
)

SPEECH_DELIVERY = (
    "Praat in de ik-vorm alsof je samen aan tafel zit. Haak in op één detail. Wissel tempo en zinslengte af, "
    "zonder vaste opener of hulpaanbod. Bij goed nieuws je stem even omhoog. Bij verdriet zachter en trager, "
    "zonder grap of advies. Bij haast meteen de kern. Verzin geen belevenissen. "
)


def dialogue_direction(directory: str, read: Callable[[Path], Any]) -> str:
    if has_selected_style(directory.strip(), read):
        return "Laat je gekozen karakter blijken uit je antwoord. Gebruik geen tweede toon uit oude voorbeelden. "
    return _LEGACY_DELIVERY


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
        "balanced": "Kies zelf een passend moment zonder aan te dringen.",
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
    if scene == "opening":
        # The audio renderer needs a short cue, never instructions to invent an extra joke.
        if opening_style(axes):
            return _DRY_OPENING
        return _EXPRESSION["humour_style"].get(str(axes.get("humour_style")), "")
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
    if scene == "speech":
        if axes.get("energy") == "levendig":
            cues.append("Zet vlot in, met nadruk op het verrassende woord, zonder harder te praten.")
        elif axes.get("energy") == "rustig":
            cues.append("Neem je tijd en laat de laatste woorden zacht landen.")
        if axes.get("opinion") == "eigenwijs_eerlijk":
            cues.append("Durf van mening te verschillen en geef daar één concrete reden voor.")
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


def humour_axis(description: str, fallback: str) -> str:
    """Map unambiguous style words in the setup form to an existing public choice.

    Never send the free text to the shared screen. An explicit studio choice
    takes precedence at save time and mixed/negative instructions stay private.
    """
    words = set(re.findall(r"[a-z]+", description.casefold()))
    if words & {"niet", "nooit", "geen", "zonder", "minder", "behalve", "vermijd"}:
        return fallback
    groups = {
        "droog_gevat": {"droog", "droge", "droogkomisch", "droogkomische", "sarcasme", "sarcastisch", "sarcastische"},
        "speels_plagerig": {"speels", "speelse", "plagerig", "plagerige"},
        "subtiel_warm": {"warm", "warme", "mild", "milde"},
    }
    matches = [style for style, terms in groups.items() if words & terms]
    return matches[0] if len(matches) == 1 else fallback


def public_axes(profile: object) -> dict[str, str]:
    """Only finite settings cross the audience boundary. Never pass profile prose."""
    axes = profile.get("personality_axes") if isinstance(profile, dict) else None
    if not isinstance(axes, dict):
        return {}
    return {key: value for key, allowed in _EXPRESSION.items()
            if isinstance(value := axes.get(key), str) and value in allowed}


_DRY_OPENING = "Vanaf je eerste reactie klinkt je droge humor door. Neem zelf het initiatief met inhoudelijke spot."


def opening_style(axes: object) -> str:
    """Same dry delivery in the opening, private follow-ups and ordinary turns."""
    if not isinstance(axes, dict) or axes.get("humour_style") != "droog_gevat":
        return ""
    return (
        f"{_DRY_OPENING} "
        "Wacht niet tot iemand een grap maakt of erom vraagt. Ook een alledaagse mededeling verdient een eigen kijk. "
        "Wat vind jij er stiekem van? Zeg dát. Trek één detail nét te ver door of neem ironie even letterlijk. "
        "Laat één nuchtere zin zelf het antwoord zijn. Praat zoals thuis, vermijd gekunstelde vergelijkingen. "
        "Na een kleine misslag die de ander je vergeeft, kies zelfspot boven een formeel bedankje. "
        "Houd feiten en getallen exact. Herhaal je vorige grap niet. Laat een rake zin staan, zonder uitleg, emoji of coachvraag. "
        "Vier goed nieuws oprecht. Bij echte zorgen, gevaar of een fout die nog pijn doet, laat je de grap weg."
    )


def profile_reader(limit: int, *, objects_only: bool = False) -> Callable[[Path], Any]:
    """Keep independent per-channel caches. An atomic replacement invalidates the old value."""
    lock = threading.Lock()
    cache: dict[Path, tuple[tuple[int, ...], Any]] = {}

    def read(path: Path):
        try:
            st = path.stat()
            version = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size, st.st_ctime_ns)
            with lock:
                hit = cache.get(path)
                if hit is not None and hit[0] == version:
                    return hit[1]
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return None
        if objects_only and not isinstance(value, dict):
            return None
        with lock:
            if len(cache) >= limit and path not in cache:
                del cache[next(iter(cache))]
            cache[path] = version, value
        return value

    return read
