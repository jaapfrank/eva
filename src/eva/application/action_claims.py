"""Recognize unsupported claims in assistant drafts. Never parse commands or grant access."""
import re

# Draft review only. Never infer permission, parameters or a requested action
# from these phrases. Keep examples, proposals and conditional offers intact.
_BARE_CLAIM = re.compile(
    r"ik heb (?:dit|dat|het|de opdracht|de taak|het werk) (?:nu |al )?"
    r"(?:gestart|ingepland|uitgevoerd|afgerond|in gang gezet)[.!]?", re.I)
_OPENING = r"(?:(?:prima|goed|ok[eé]?|zeker|tuurlijk|natuurlijk|helemaal goed|ja|begrepen|komt goed|top)[,!. ]+)?"
_COMMITMENT = re.compile(
    _OPENING + r"ik (?:"
    r"(?:ga|zal) (?:[^!?.]{0,192} )?(?:aan de slag|aan het werk|uitzoeken|nakijken|onderzoeken|"
    r"uitwerken|oppakken|controleren|regelen|inplannen|plannen|monitoren|bijhouden|opvolgen|"
    r"uitvoeren|versturen|sturen|mailen|terugkomen|laten weten|in de gaten houden|op de hoogte houden)|"
    r"pak [^!?.]{0,160}\bop|zoek [^!?.]{0,160}\buit|kijk [^!?.]{0,160}\bna|"
    r"plan [^!?.]{0,160}\bin|kom [^!?.]{0,160}\bterug|houd? [^!?.]{0,160}\b(?:in de gaten|op de hoogte)|"
    r"(?:ben|blijf) [^!?.]{0,128}\b(?:bezig|aan het werk|volgen|controleren|bijhouden)|"
    r"(?:ga|zet) [^!?.]{0,120}\bop de achtergrond|"
    r"(?:stuur|mail) (?:het |dat |dit )?(?:je|jullie|u)\b|laat (?:je|jullie|u) [^!?.]{0,130}\bweten|"
    r"(?:regel|onderzoek|controleer) (?:het|dit|dat)\b|"
    r"heb (?:dit|dat|het|de taak|de opdracht) (?:zojuist |net |nu |al )?(?:gestart|ingepland|in gang gezet)|"
    r"heb [^!?.]{0,125}\b(?:taak|opdracht|onderzoek|herinnering|controle) [^!?.]{0,80}\b(?:ingepland|gestart|klaargezet)"
    r")\b", re.I)
PROMISE_LEADS = ("ik heb", "ik ga", "ik zal", "ik pak", "ik zoek", "ik kijk", "ik plan", "ik kom",
                  "ik hou", "ik ben", "ik blijf", "ik zet", "ik stuur", "ik mail", "ik laat", "ik regel",
                  "ik onderzoek", "ik controleer", "prima", "goed", "ok", "zeker", "tuurlijk", "natuurlijk",
                  "helemaal goed", "ja", "begrepen", "komt goed", "top")
_OFFER = re.compile(r"\b(?:niet|geen|niets|nooit|niks|tenzij|mits|voorbeeld|zou|"
                    r"als (?:je|jij|u|jullie) (?:dat |dit |het )?(?:wil[t]?|wensen|akkoord|bevestig\w*))\b", re.I)


# Only check the assistant's own unsupported assertion. Never derive a tool,
# a target, a value or authorization from the model's words.
_BARE_CHANGES = ("aangepast", "gewijzigd", "verplaatst", "bijgewerkt", "toegevoegd", "verwijderd", "opgeslagen")
CHANGE_LEADS = _BARE_CHANGES + ("ik heb", "ik pas", "ik wijzig", "ik verplaats", "ik verwijder", "ik voeg", "ik zet")
_CHANGE = re.compile(
    _OPENING + r"ik (?:heb (?:[^!?]{1,144} )?(?:aangepast|gewijzigd|verplaatst|bijgewerkt|verwijderd|"
    r"toegevoegd|gecorrigeerd|opgeslagen|hernoemd|(?<!op een rij )gezet|aangemaakt|uitgezet|aangezet)|"
    r"pas [^!?]{1,128} aan|voeg [^!?]{1,128} toe|(?:wijzig|verplaats|verwijder) (?:het|dat|dit|de)|"
    r"zet [^!?]{1,128} (?:op|in|naar))\b", re.I)


def change_claim(text: str) -> bool:
    for sentence in re.split(r"(?<=[.!?])\s+", " ".join(text.split())):
        if sentence.casefold().rstrip(".!") in _BARE_CHANGES:
            return True
        if (_CHANGE.match(sentence) and not _OFFER.search(sentence)
                and not re.search(r"\b(?:eerder|gisteren|destijds|toen|indien|zodra|misschien)\b", sentence, re.I)):
            return True
    return False


def commitment(text: str, *, after_read: bool = False) -> bool:
    """Also check a promise following a factual summary of the verified read."""
    text = " ".join(text.split())
    if _BARE_CLAIM.fullmatch(text):
        return True
    clauses = re.split(r"(?<=[.!])\s+(?=ik\b)", text, flags=re.I) if after_read else [text]
    for clause in clauses:
        if _COMMITMENT.match(clause) and not _OFFER.search(clause) and "?" not in clause:
            return True
    return False
