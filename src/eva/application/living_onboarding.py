"""Conversational Dutch onboarding & living preference/boundary parser for Eva's immersive stage.

Allows household members to shape Eva's name, family roster, character tone, household rules,
and guest/visitor privacy mode naturally in spoken or typed Dutch — without settings forms.
"""

from __future__ import annotations

import re
from typing import Any, Literal

LivingIntentKind = Literal[
    "none",
    "guest_mode_on",
    "guest_mode_off",
    "tone_preference",
    "household_rule",
    "conjure_card",
]

_STOP_NAMES = frozenset(
    {
        "eva",
        "goed",
        "prima",
        "klaar",
        "thuis",
        "hier",
        "blij",
        "benieuwd",
        "even",
        "echt",
        "ook",
        "nu",
        "wel",
        "niet",
        "gekoppeld",
        "wakker",
        "alleen",
    }
)

# Match introductions, not quoted names or people mentioned in a story.
_GREETING = r"(?i:(?:(?:hoi|hallo|hey|hé|goedemorgen|goedemiddag|goedenavond)[ ,!]+)?(?:eva[,! ]+)?)"
_NAME = r"[A-ZÀ-ÖØ-Ý][a-zà-öø-ÿ]{1,24}\b"
_OWNER_INTRO_RE = re.compile(
    _GREETING + r"(?i:ik ben|ik heet(?: voortaan)?|mijn naam is|noem mij(?: maar| voortaan)?) "
    + rf"({_NAME})(?=$|[,!.;]|(?i: en (?:ik )?(?:woon|noem|mijn)\b))"
)
_EVA_RENAME_RE = re.compile(
    _GREETING + r"(?i:noem jezelf(?: voortaan)?|jij heet(?: voortaan)?|ik noem je(?: voortaan)?|jouw naam wordt) "
    + rf"({_NAME})[.!]*"
)
_RELATION = r"(?i:mijn (?:dochter|zoon|partner|vrouw|man|vriendin|vriend|kind|kinderen) )"
_MEMBER = rf"(?:{_RELATION})?{_NAME}"
_FAMILY_WITH_RE = re.compile(
    _GREETING + r"(?i:(?:ik )?woon(?: hier)?(?: samen)? met |(?:dit is |dit zijn )(?=mijn ))"
    + rf"({_MEMBER}(?:(?:, | en | & ){_MEMBER})*)[.!]*"
)
_NAME_TOKEN_RE = re.compile(rf"\b({_NAME})")

_GUEST_ON_RE = re.compile(
    r"\b(?:we\s+krijgen\s+(?:zo\s+)?visite|er\s+(?:is|zijn|komen|komt)\s+(?:zo\s+)?(?:visite|gasten|vrienden|bezoek)|"
    r"vrienden\s+(?:over\s+de\s+vloer|op\s+bezoek)|(?:gast(?:vrouw|vrije)?\s*modus|borrelmodus|visitemodus|priv[eé]schild)\s+aan|"
    r"zet\s+(?:de\s+)?(?:gast(?:vrouw|vrije)?\s*modus|borrelmodus|visitemodus|priv[eé]schild)\s+aan|er\s+zijn\s+mensen\s+over\s+de\s+vloer)\b",
    re.IGNORECASE,
)
_GUEST_OFF_RE = re.compile(
    r"\b(?:(?:de\s+)?(?:visite|gasten|vrienden|het\s+bezoek)\s+(?:is|zijn)\s+(?:weer\s+)?weg|"
    r"we\s+zijn\s+weer\s+(?:alleen|onder\s+ons)|(?:gast(?:vrouw|vrije)?\s*modus|borrelmodus|visitemodus|priv[eé]schild)\s+uit|"
    r"zet\s+(?:de\s+)?(?:gast(?:vrouw|vrije)?\s*modus|borrelmodus|visitemodus|priv[eé]schild)\s+uit)\b",
    re.IGNORECASE,
)
_GUEST_META_NEGATION_RE = re.compile(
    r"\b(?:geen\s+(?:gast|visite|priv[eé])|niet\s+aan(?:\s+te\s+zetten)?|hoefde(?:\s+niet)?|hoeft\s+niet|waarom\s+heb\s+je)\b",
    re.IGNORECASE,
)

_CONJURE_RULES_RE = re.compile(
    r"\b(?:laat|toon|welke)\b[\w\s,'-]{0,36}\b(?:huisafspraken|huisregels|onze\s+afspraken|voorkeuren)\b",
    re.IGNORECASE,
)
_CONJURE_DEVICES_RE = re.compile(
    r"\b(?:wat\s+heb\s+je|welke\s+apparaten|laat|toon)\b[\w\s,'-]{0,40}\b(?:netwerk|apparaten\s+in\s+huis|gevonden)\b",
    re.IGNORECASE,
)
_CONJURE_FAMILY_RE = re.compile(
    r"\b(?:qr(?:-code)?\s+voor|koppel\s+(?:mijn\s+)?telefoon|welkomstkaart(?:je)?\s+voor|uitnodiging\s+voor)\b",
    re.IGNORECASE,
)

_TONE_CUES: tuple[tuple[re.Pattern[str], str, str | None], ...] = (
    (
        re.compile(r"\b(?:droge(?:re)?\s+humor|lekker\s+droog|nuchter(?:der)?|lekker\s+direct)\b", re.IGNORECASE),
        "Gebruik droge, gevatte Nederlandse humor en kom direct tot de kern.",
        "nuchter_direct",
    ),
    (
        re.compile(r"\b(?:kort(?:er)?\s+van\s+stof|lekker\s+kort(?:af)?|bondig(?:er)?|geen\s+lange\s+verhalen)\b", re.IGNORECASE),
        "Houd antwoorden lekker kort, bondig en to-the-point zonder omhaal.",
        None,
    ),
    (
        re.compile(r"\b(?:iets\s+warmer|gezellig(?:er)?|warm\s+en\s+attent|zorgzamer)\b", re.IGNORECASE),
        "Spreek warm, huiselijk en attent, met oprechte aandacht voor het gezin.",
        "warm_huisgenoot",
    ),
    (
        re.compile(r"\b(?:speels(?:er)?|brutaler|eigenwijzer|creatiever|verras\s+ons)\b", re.IGNORECASE),
        "Wees speels, nieuwsgierig en af en toe licht eigenwijs met creatieve invalshoeken.",
        "creatief_nieuwsgierig",
    ),
    (
        re.compile(r"\b(?:rustig\s+op\s+de\s+achtergrond|minder\s+vaak\s+storen|alleen\s+als\s+ik\s+iets\s+vraag)\b", re.IGNORECASE),
        "Blijf rustig op de achtergrond en onderbreek alleen wanneer het echt nodig is.",
        "kalm_zorgvuldig",
    ),
)

# Casual remarks such as "Het was gezellig" must not rewrite a persistent profile.
_TONE_REQUEST = re.compile(
    r"(?:voortaan |graag )?(?:praat|spreek|antwoord|reageer|wees|doe|gebruik|klink|word|blijf|mag je|je mag|ik wil dat je) "
    r"(?:(?:maar|wel|eens|graag|voortaan|wat|een beetje|iets|veel|meer) )*",
    re.IGNORECASE,
)
_TONE_POLITE = re.compile(
    r"(?:(?:wil|kun|kan|zou) je |ik wil dat je )(?:voortaan |graag )?(?:wat |meer )?",
    re.IGNORECASE,
)


def _tone_requested(sample: str, pattern: re.Pattern[str]) -> bool:
    if sample.endswith("?") and "voortaan" not in sample.casefold():
        return False
    text = re.sub(r"^eva[,! ]+", "", sample.strip(" .!?"), flags=re.IGNORECASE)
    cue = pattern.search(text)
    if not cue:
        return False
    prefix, suffix = text[:cue.start()], text[cue.end():]
    if _TONE_POLITE.fullmatch(prefix) and suffix.casefold() in {
        " praten", " spreken", " antwoorden", " reageren", " zijn", " gebruiken", " klinken",
    }:
        return True
    if suffix:
        return False
    if cue.group().casefold() == "iets warmer" and prefix.casefold() in {"", "doe ", "graag "}:
        return False  # Could be a thermostat instruction.
    if _TONE_REQUEST.fullmatch(prefix) or _TONE_POLITE.fullmatch(prefix):
        return True
    if prefix.casefold() in {"graag ", "voortaan ", "graag voortaan ", "voortaan graag "}:
        return True
    return not prefix and cue.group().casefold() in {
        "minder vaak storen", "rustig op de achtergrond", "alleen als ik iets vraag",
        "geen lange verhalen", "korter van stof", "bondiger",
    }


# A time or the word "voortaan" alone does not make an observation a house rule.
_RULE_TRIGGERS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(?:eva[,:\s]+)?(?:nieuwe )?(?:huisafspraak\b|huisregel\b|afspraak(?=[:\-]))\s*[:\-]?\s*(.+)$", re.IGNORECASE),
    re.compile(
        r"^(?:eva[,:\s]+)?(?:onthoud als (?:huisregel|afspraak) dat|ik wil (?:graag )?dat je voortaan|graag voortaan|"
        r"(?:wil|kun|kan|zou) je voortaan) (.+)$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?:eva[,:\s]+)?((?:(?:(?:na|vóór|voor) (?:\d{1,2}(?::\d{2})?(?: ?uur)?|negenen|tienen|achten|zevenen)"
        r"|doordeweeks|in het weekend|'s ochtends|'s avonds|op (?:maan|dins|woens|donder|vrij|zater|zon)dag|voortaan) )?"
        r"(?:niet (?:meer )?storen|alleen storen als|geen (?:muziek|meldingen|geluid)|direct met \w+ (?:afstemmen|overleggen|regelen))\b.*)$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?:eva[,:\s]+)?((?:zet|doe|maak|gebruik|geef|laat|stuur|vraag|meld|houd|hou|zeg|bel|stoor|"
        r"antwoord|spreek|praat|reageer) (?:me |mij |ons )?voortaan .+)$",
        re.IGNORECASE,
    ),
)


def _normalize_sentence(raw: str, max_len: int = 220) -> str:
    cleaned = re.sub(r"\s+", " ", raw).strip(" \t\r\n.,;:-")
    if not cleaned:
        return ""
    cleaned = cleaned[0].upper() + cleaned[1:]
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 1].rstrip() + "…"
    return cleaned


def parse_awakening_utterance(
    text: str,
    *,
    current_owner: str = "Jaap",
    current_eva_name: str = "Eva",
) -> dict[str, Any]:
    """Extract owner name, household members, Eva's name, and style wishes from natural speech."""
    sample = re.sub(r"\s+", " ", (text or "").strip())
    result: dict[str, Any] = {
        "owner_name": None,
        "family_members": [],
        "eva_name": None,
        "preset_hint": None,
        "tone_guideline": None,
    }
    if not sample:
        return result

    if not sample.endswith("?"):
        intro = sample.rstrip(".!")
        m_owner = _OWNER_INTRO_RE.match(intro)
        if m_owner:
            cand_owner = m_owner.group(1)
            if cand_owner.lower() not in _STOP_NAMES and cand_owner.lower() != current_eva_name.lower():
                result["owner_name"] = cand_owner
            intro = re.sub(r"^(?:[,.!;] *)?(?:en )?", "", intro[m_owner.end():].strip(), flags=re.IGNORECASE)
        m_eva = _EVA_RENAME_RE.fullmatch(intro)
        if m_eva and m_eva.group(1).lower() not in _STOP_NAMES:
            result["eva_name"] = m_eva.group(1)
    else:
        intro = ""

    eff_owner = (result["owner_name"] or current_owner).lower()
    eff_eva = (result["eva_name"] or current_eva_name).lower()

    fam_found: list[str] = []
    m_fam = _FAMILY_WITH_RE.fullmatch(intro)
    if m_fam:
        tail = m_fam.group(1)
        for tok in _NAME_TOKEN_RE.findall(tail):
            low = tok.lower()
            if (
                low not in _STOP_NAMES
                and low not in {"mijn", "onze", "dochter", "zoon", "partner", "vrouw", "man", "kind", "samen"}
                and low != eff_owner
                and low != eff_eva
                and tok not in fam_found
            ):
                fam_found.append(tok)
    result["family_members"] = fam_found[:8]

    for pattern, tone_line, preset_id in _TONE_CUES:
        if _tone_requested(sample, pattern):
            result["tone_guideline"] = tone_line
            if preset_id:
                result["preset_hint"] = preset_id
            break

    return result


def detect_living_intent(text: str) -> dict[str, Any]:
    """Detect immediate actionable living intents (guest mode, rules, tone shifts, or card conjuring)."""
    sample = re.sub(r"\s+", " ", (text or "").strip())
    if not sample:
        return {"kind": "none"}

    if not _GUEST_META_NEGATION_RE.search(sample):
        if _GUEST_OFF_RE.search(sample):
            return {
                "kind": "guest_mode_off",
                "title": "Privé Gezinsmodus hersteld",
                "summary": "Visite-modus is uitgeschakeld; privékaarten van het gezin zijn weer zichtbaar.",
            }

        if _GUEST_ON_RE.search(sample):
            return {
                "kind": "guest_mode_on",
                "title": "Gastvrije Modus & Privéschild actief",
                "summary": "Privégegevens van het gezin zijn direct afgeschermd; Eva doet gezellig mee als gastvrouw.",
            }

    if _CONJURE_RULES_RE.search(sample):
        return {"kind": "conjure_card", "card": "rules"}
    if _CONJURE_DEVICES_RE.search(sample):
        return {"kind": "conjure_card", "card": "devices"}
    if _CONJURE_FAMILY_RE.search(sample):
        return {"kind": "conjure_card", "card": "family"}

    # Avoid treating pure questions ("Kun je ...?") as permanent household rules unless "voortaan" is present
    is_question = sample.endswith("?") and "voortaan" not in sample.lower()
    if not is_question:
        for pattern, tone_line, preset_id in _TONE_CUES:
            if _tone_requested(sample, pattern):
                return {
                    "kind": "tone_preference",
                    "tone_guideline": tone_line,
                    "preset_hint": preset_id,
                    "title": "Spreekstijl & karakter bijgesteld",
                    "summary": tone_line,
                }

        for pat in _RULE_TRIGGERS:
            m = pat.match(sample)
            if m:
                rule_txt = _normalize_sentence(m.group(1))
                if len(rule_txt) >= 8:
                    return {
                        "kind": "household_rule",
                        "rule_text": rule_txt,
                        "title": "Nieuwe huisafspraak vastgelegd",
                        "summary": rule_txt,
                    }

    return {"kind": "none"}


__all__ = [
    "LivingIntentKind",
    "detect_living_intent",
    "parse_awakening_utterance",
]
