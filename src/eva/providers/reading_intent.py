"""Conservative keys for model-selected current readings, never for effects."""
from __future__ import annotations

import re
import unicodedata

from eva.application.direct_contact import current_utterance


_INTRO = re.compile(
    r"^(?:(?:hoi|hey|hé|hallo) )?(?:eva,? )?"
    r"(?:(?:(?:kun|kunt|kan|wil|wilt|zou) (?:je|jij|u) (?:me |mij )?(?:even )?(?:willen )?"
    r"(?:zeggen|vertellen|nakijken|kijken)|weet (?:je|jij)),? )?"
)
# Decline context, comparisons, other time frames and multiple requests. A
# miss leaves the whole question with the model, including its original words.
_CONTEXT = frozenset("""
niet geen nooit niks niets zonder behalve maar en of ook plus evenals beide alle tegelijk als dan zodra tenzij indien totdat
tot om na voor over vanaf vooraf eerder eerst daarna vervolgens weer nog ooit toen net vorige laatste pas sinds steeds
die dit dat deze daar hier hem haar mijn jouw ik mij wij we je jij u ons ze hij zij er andere zelfde hetzelfde
gisteren gisteravond eergisteren vandaag morgen overmorgen vannacht vanmorgen vanochtend vanmiddag vanavond destijds
historie geschiedenis voorspelling verwacht verwachte straks later binnenkort afgelopen volgende altijd soms per elke
maandag dinsdag woensdag donderdag vrijdag zaterdag zondag weekend uur uren minuut minuten dag dagen week maand jaar
was waren had heeft hebben gaat ging werd wordt zal zou kan kun moet mag wil
advies beste beter goed normaal nodig ideaal ideale gewenste ingestelde gemiddeld gemiddelde meer minder
hoger lager warmer kouder verschil vergeleken waarom wanneer lang laat vaak
zet doe schakel open sluit start stop verander verhoog verlaag dim stuur maak geef aanzetten uitzetten
""".split())
_TEMPERATURE = re.compile(
    r"^(?:(?:hoe (?:warm|koud)|hoeveel graden) (?:is |het )|"
    r"(?:wat (?:is )?|hoe hoog is )(?:de )?(?:actuele |huidige )?temperatuur )"
    r"(?:het |is )?(?:(?:in|op|van|bij) )?"
)
_OBSERVATION = re.compile(
    r"\b(?:is|zijn|meet|toont|geeft|zegt|meldt|registreert|leest|staat|bedraagt|"
    r"verbruikt|gebruikt|levert|produceert|trekt|draait|loopt)\b"
)


def reading_intent(text: str) -> str | None:
    """Return a stable question key. The provider must still verify the source."""
    raw = unicodedata.normalize("NFC", current_utterance(text)).lower()
    question = _INTRO.sub("", " ".join(raw.split()))
    question = re.sub(r"(?:,? (?:alsjeblieft|alstublieft|graag))?[.?!]?$", "", question)
    if not 6 <= len(question) <= 144 or not re.fullmatch(r"[\w -]+", question):
        return None
    # Accents can emphasize a refusal. Retain them in the source identity.
    plain = unicodedata.normalize("NFD", question).encode("ascii", "ignore").decode()
    tokens = re.findall("[a-z0-9]+", plain)
    if _CONTEXT.intersection(tokens) or {"wat", "hoe", "hoeveel", "welke"}.intersection(tokens[1:]):
        return None
    question = " ".join(w for w in question.split() if w not in {"nu", "momenteel", "precies"})
    if (match := _TEMPERATURE.match(question)) and question.split().count("is") == 1:
        subject = question[match.end():].removesuffix(" is")
        prefix, suffix = "temperatuur ", ""
    elif match := re.fullmatch(r"(?:staat|is) (.+) (aan|uit)|brandt (.+)", question):
        subject = match[1] or match[3]
        prefix, suffix = "staat ", " " + (match[2] or "aan")
    elif (question.startswith(("wat ", "hoe ", "hoeveel ", "welke "))
          and len(_OBSERVATION.findall(question)) == 1):
        subject = question
        prefix = suffix = ""
    else:
        return None
    words = [w for w in subject.split() if w not in {"de", "het", "een"}]
    source = words if prefix else words[1:]
    if not any(w[0].isalpha() and w not in {"in", "op", "bij", "van", "temperatuur", "graden"}
               and not _OBSERVATION.fullmatch(w)
               for w in source):
        return None
    return prefix + " ".join(words) + suffix


def mentions_source(intent: str, label: str) -> bool:
    """All significant label words must occur as whole tokens, in any order."""
    def words(value: str) -> set[str]:
        return set(re.findall(r"[^\W_]+", unicodedata.normalize("NFC", value).lower()))

    required = words(label) - {"de", "het", "een", "in", "van", "op", "bij"}
    return bool(required) and required <= words(intent)


def localized_label(row: dict[str, object], label: str, words: set[str]) -> str | None:
    """Only substitute a declared quantity suffix. Keep the complete device name."""
    attrs = row.get("attributes")
    kind = attrs.get("device_class") if isinstance(attrs, dict) else None
    local = row.get("measurement_name")
    if not isinstance(kind, str) or not isinstance(local, str) or not local.strip():
        return None
    for suffix in (kind.replace("_", " "), local):
        if not label.lower().endswith(" " + suffix.lower()):
            continue
        device = label[:-len(suffix)].strip()
        if "sensor" not in words:
            device = re.sub(r"(?i)\s+sensor$", "", device)
        projected = f"{device} {local}"
        if device and set(re.findall(r"[^\W_]+", projected.lower())) == words:
            return projected
    return None


def reading_subject(intent: str) -> set[str]:
    # Preserve the measured quantity, source and polarity. Question framing
    # and word order are immaterial only for these read-only bindings.
    return set(intent.split()) - {"wat", "hoe", "welke", "hoeveel", "hoog", "bedraagt", "meet",
                                  "is", "staat", "geeft", "meldt", "toont", "registreert", "leest",
                                  "bij", "van", "in", "op", "actuele", "huidige"}


def measurement_label(label: str, kind: object, unit: object) -> str:
    # HA often supplies an English class suffix on an otherwise local label.
    # Require the declared quantity AND unit; never infer a quantity from a name.
    if kind == "temperature" and str(unit).lower() == "°c":
        return re.sub(r"(?i)\btemperature\b", "temperatuur", label)
    return label


def sensor_terms(words: set[str]) -> set[str]:
    # The device type can be absent in speech. Keep all discriminating words.
    if "temperatuur" in words and words - {"temperatuur", "sensor"}:
        return words - {"sensor"}
    return words
