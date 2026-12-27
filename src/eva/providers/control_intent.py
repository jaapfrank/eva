"""One complete Dutch control request. The caller must bind the entire label
to a unique verified device and check the new operation and value again.
"""
from __future__ import annotations

import re
import unicodedata

from eva.providers.reading_intent import measurement_label


_ADDRESS = re.compile(r"^(?:(?:h[eé]|hey|hoi|hallo) )?eva(?:, *| )")
_MODAL = re.compile(r"^(?:wil|wilt|kun|kunt|kan|zou) (?:je|jij|u) ")
_VERBS = {"zetten": "zet", "doen": "doe", "schakelen": "schakel",
          "dimmen": "dim", "pauzeren": "pauzeer"}
_POLITE = r"(?:even|eens|graag|alsjeblieft|alstublieft|voor me|voor mij)"
_TARGET = re.compile(r"[a-zà-öø-ÿ][a-zà-öø-ÿ0-9]*(?:[ -][a-zà-öø-ÿ][a-zà-öø-ÿ0-9]*){0,3}(?: [0-9]{1,2})?")
# Never make a modifier, another action or a reference part of an alias.
_EXCLUDE = frozenset("""
niet nee geen nooit nergens niets nimmer zonder behalve tenzij liever maar alleen alles alle allemaal overal beide allebei beiden
en of plus evenals alsook samen noch als wanneer zodra indien voordat totdat nadat anders ook weer nog meer minder terug
eerst dan daarvoor daarna tegelijk vervolgens in plaats herhaal vorige volgende zelfde hetzelfde
de het een ander andere anderen dit dat die deze dezezelfde hem haar ze er daar hier mij mijn je jij jou jouw u uw ik we wij hij zij
voor vanaf om na over per elke iedere keer nu zo later straks direct meteen vandaag morgen overmorgen
vanavond vannacht vanmiddag vanochtend vanmorgen dadelijk zometeen binnenkort tijdelijk altijd dagelijks pas
maandag dinsdag woensdag donderdag vrijdag zaterdag zondag weekend uur uren minuut minuten min seconde seconden
timer wekker tijd tot hoe wie wat waar waarom hoeveel kan kun wil zou mag vraag zeg vertel kijk check
aan uit op naar aanzetten uitzetten aandoen uitdoen inschakelen uitschakelen zet doe schakel dim pauzeer
zetten doen schakelen pauzeren dimmen pauze stop start even graag eens alsjeblieft alstublieft
willen kunnen kijken nagaan controleren vertellen vragen volgens voorbeeld bij toch misschien aub ergens
volume helderheid lichtsterkte temperatuur graden procent omhoog omlaag diezelfde daarginds bovenstaand
""".split())
_LEVEL = re.compile(r"(.+) (op|naar|tot) (0|[1-9][0-9]?|100) *(%|procent|graden(?: celsius)?|° ?c)")


def _result(kind: str, target: str, value: int | None = None) -> tuple[str, str, int | None] | None:
    target = re.sub(rf" (?:{_POLITE})$", "", target)
    target = re.sub(r"^(?:de|het) ", "", target)
    # Accents may emphasize a negation ("níet"). Never fold the device label.
    plain = unicodedata.normalize("NFD", target).encode("ascii", "ignore").decode()
    if not _TARGET.fullmatch(target) or _EXCLUDE.intersection(plain.replace("-", " ").split()):
        return None
    return kind, target, value


def control_intent(text: str) -> tuple[str, str, int | None] | None:
    """Parse only the fresh utterance. No inference from history or device names."""
    if not text or len(text) > 160 or "\n" in text or "\r" in text:
        return None
    words = " ".join(text.lower().split())
    question = words.endswith("?")
    words = words[:-1] if question else words.rstrip(".!")
    words = _ADDRESS.sub("", words.strip())
    words = re.sub(r"^(?:graag|alsjeblieft|alstublieft),? ", "", words)
    words = re.sub(rf",? {_POLITE}$", "", words)
    if _MODAL.match(words):
        body = _MODAL.sub("", words)
        body = re.sub(r" (?:willen|kunnen) (?=(?:(?:aan|uit|in) ?)?(?:zetten|doen|schakelen|dimmen|pauzeren)$)", " ", body)
        body = re.sub(r"\bin ?schakelen$", "aan schakelen", body)
        body = re.sub(r"\b(aan|uit)(zetten|doen|schakelen)$", r"\1 \2", body)
        body, _, infinitive = body.rpartition(" ")
        verb = _VERBS.get(infinitive)
    elif question:
        return None
    else:
        verb, _, body = words.partition(" ")
    body = re.sub(rf"^(?:{_POLITE} ){{1,2}}", "", body)
    if verb == "schakel" and body.endswith(" in"):
        return _result("on", body.removesuffix(" in"))
    if verb == "pauzeer":
        return _result("pause", body)
    if verb in {"zet", "doe", "schakel"}:
        power = re.fullmatch(r"(.+) (aan|uit)", body)
        if power:
            return _result("on" if power[2] == "aan" else "off", power[1])
    if verb == "zet" and body.endswith(" op pauze"):
        return _result("pause", body.removesuffix(" op pauze"))
    level = _LEVEL.fullmatch(body)
    if not level or verb not in {"zet", "dim"}:
        return None
    target, prep, raw, unit = level.groups()
    value = int(raw)
    if unit not in {"%", "procent"}:
        if verb != "zet" or prep == "tot" or not 10 <= value <= 26:
            return None
        return _result("temperature", re.sub(r"^(?:de )?temperatuur van ", "", target), value)
    if verb == "dim":
        return _result("dim", target, value) if value else None
    if prep == "tot":
        return None
    volume = re.fullmatch(r"(?:het )?volume van (.+)", target)
    if volume:
        return _result("volume", volume[1], value)
    brightness = re.fullmatch(r"(?:de )?(?:helderheid|lichtsterkte) van (.+)", target)
    if brightness:
        return _result("dim", brightness[1], value) if value else None
    return _result("percent", target, value)


def device_label(label, target):
    if not label or label.casefold() == target.casefold():
        label = target.partition(".")[2].replace("_", " ")
    return " ".join(label.split())


def verified_device_reply(args, row):
    name = device_label(str(row.get("name") or ""), args["target"])
    if not re.fullmatch(r"[\w .()-]{1,80}", name):
        return None
    if args["operation"] == "read_climate":
        if args["target"].startswith("sensor.") and str(row.get("unit", "")).lower() != "°c":
            return None
        value = row.get("current_temperature_c") if args["target"].startswith("climate.") else row.get("state")
        if re.fullmatch(r"-?\d{1,2}(?:\.\d+)?", str(value)):
            name = measurement_label(name, row.get("device_class"), row.get("unit"))
            name = re.sub(r"(?i)\s+(?:sensor )?temperatuur$", "", name)
            return f"Bij {name} is het {str(value).replace('.', ',')} graden."
        return None
    if args["operation"] == "read_status" and args["target"].startswith("sensor."):
        value, unit = str(row.get("state")), row.get("unit")
        if (re.fullmatch(r"-?\d{1,12}(?:\.\d{1,8})?", value) and isinstance(unit, str)
                and re.fullmatch(r"[\w°%µ²³/·€-]{1,16}", unit)):
            return f"{name} is {value.replace('.', ',')} {unit}."
        return None
    if "temperature_c" in args:
        return f"{name} staat op {args['temperature_c']} graden."
    if args.get("media_action") == "pause":
        return f"{name} staat op pauze."
    for k in ("brightness_pct", "volume_pct"):
        if k in args:
            return f"{name} staat op {args[k]} procent."
    state = {"off": "uit", "on": "aan"}.get(row.get("state"))
    return f"{name} staat {state}." if state else None
