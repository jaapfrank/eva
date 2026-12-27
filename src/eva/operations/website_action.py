"""Checks for one owner-requested edit and eligibility to use prior local consent."""
from __future__ import annotations

import json
import re
import unicodedata
from urllib.parse import unquote, urlsplit

_ERROR = "Controleer het webadres, de veldnaam en de nieuwe waarde in de opdracht."

# Apply to the target, including the actual web form metadata, not to the
# content of an ordinary note. Browser confirmation and readback are separate.
_RESTRICTED = frozenset("""
    account accounts wachtwoord password passwords passcode passwd pincode pin otp totp
    mfa 2fa credentials credential token tokens geheim secret key sleutel login signout
    logout gebruikersnaam username email mail veiligheid beveiliging security sessie
    toegang access role roles rol rollen machtiging machtigingen toestemming permissions
    permission rechten beheerder admin eigendom owner overdracht transfer invite uitnodigen
    pay payout paypal payment payments prijs price bank iban bic cvv cvc card creditcard
    betaal betalen betaling betalingen bestelling bestellen order purchase checkout factuur
    invoice subscription abonnement charge billing buy koop kopen refund doneren donate
    publicatie publiceren publiceer publiceerbaar public publish published broadcast
    verstuur verzenden verzend versturen send deliver share delen deel berichten message
    indienen opzeggen cancel annuleren remove revoke reset verwijderen verwijder delete
    erase destroy disable deactiveer stopzetten uitschrijven uitschakelen wis wissen
    sluiten close blokkeren archive archiveren trash empty leegmaken
""".split())
_COMPOUNDS = (
    "password", "wachtwoord", "authenticat", "toegangscode", "gebruikersnaam", "apikey",
    "secretkey", "accesstoken", "securitycode", "herstelcode", "tweestaps", "inlog",
    "emailadres", "bankrekening", "rekeningnummer", "betaal", "betaling", "factuur",
    "payment", "creditcard", "debitcard", "checkout", "bestelling", "abonnement",
    "publiceer", "publicatie", "publish", "verzend", "verstuur", "verwijder",
    "delete", "removeall", "sendmail", "opzeg", "uitschrijv", "annuleer", "vernietig",
)


def risky_target(value: str) -> bool:
    """Match common high-impact operations in labels, HTML identifiers and paths."""
    if not isinstance(value, str) or len(value) > 2048:
        return True
    decoded = unicodedata.normalize("NFKD", unquote(unquote(value)))
    clean = "".join(c for c in decoded if not unicodedata.combining(c) and c.isprintable())
    words = re.findall(r"[^\W_]+", re.sub(r"(?<=[a-z])(?=[A-Z])", " ", clean).casefold())
    compact = "".join(words)
    return bool(_RESTRICTED.intersection(words)) or any(part in compact for part in _COMPOUNDS)


def _require(condition):
    if not condition:
        raise ValueError(_ERROR)


def mentions_url(text, url) -> bool:
    # A query parameter or prefix of another URL does not identify this form.
    target = r"""(?:^|[\s<(\["'‘“])""" + re.escape(url) + r"""(?=$|[\s>)\]"'’”]|[.,;:!?](?:\s|$))"""
    return isinstance(text, str) and re.search(target, text) is not None


def _owner_request(text, url, field, value):
    _require(mentions_url(text, url))
    body = re.sub(r"https?://\S+", " ", text, flags=re.IGNORECASE)
    _assignment(body, field, value)


def _assignment(body, field, value):
    name = re.search(r"(?<!\w)" + re.escape(field) + r"(?!\w)", body, flags=re.IGNORECASE)
    if name is None:
        raise ValueError(_ERROR)
    # A word in the label cannot supply the new value.
    body = body[: name.start()] + " " + body[name.end() :]
    if value in ("true", "false"):
        yes = re.search(r"\b(true|ja|aan|aanzetten|aanvinken|aangevinkt|inschakelen|ingeschakeld|on|enable)\b",
                        body, re.IGNORECASE)
        no = re.search(r"\b(false|nee|uit|uitzetten|uitvinken|uitgevinkt|uitschakelen|uitgeschakeld|off|disable)\b",
                       body, re.IGNORECASE)
        _require(bool(yes) != bool(no) and bool(yes) == (value == "true"))
    else:
        literal = re.search(r"(?<!\w)(?<!\d[.,])" + re.escape(value) + r"(?!\w|[.,]\d)", body)
        if literal is None:
            raise ValueError(_ERROR)
        body = body[: literal.start()] + " " + body[literal.end() :]
    _writable(body)


def _writable(body):
    # An explicit read-only restriction also applies when the user has mentioned
    # a proposed value. Never treat a completed form or page as user approval.
    _require(not re.search(
        r"\b(?:alleen\s+(?:lezen|controleren|bekijken)|(?:niet|niets|niks|zonder)\s+(?:te\s+)?"
        r"(?:wijzigen|opslaan|veranderen|aanpassen|bewaren|aanvinken|uitvinken)|"
        r"(?:verander|wijzig|bewaar|pas)\s+(?:niets|niks|geen|niet)|sla\s+(?:het\s+)?(?:nog\s+)?niet\s+op|"
        r"read[ -]only|(?:do not|don't)\s+(?:change|edit|save|update))\b", body, re.IGNORECASE))


def requests_revocation(text, url):
    """A question about permissions is not itself a revocation request."""
    if not mentions_url(text, url) or len(re.findall(r"https?://", text, re.I)) != 1:
        return False
    body = text.replace(url, " ").casefold()
    if re.search(r"\b(?:hoe|wanneer|waarom|niet|geen|voorbeeld|als|how|why|not|example)\b", body):
        return False
    return bool(re.search(r"\b(?:toestemming|machtiging|automatisch|permission|consent)\b", body)
                and re.search(r"\b(?:trek\b.*\bin|intrekken|herroep|verwijder|stop|schakel\b.*\buit|"
                              r"vraag\b.*\bweer|revoke|withdraw|disable)\b", body))


def _fields_in_text(body, steps):
    """Match disjoint labelled clauses. A value from another control cannot authorize this one."""
    names = {step["field"].casefold(): step for step in steps}
    pattern = "|".join(re.escape(s["field"]) for s in sorted(steps, key=lambda x: -len(x["field"])))
    found = list(re.finditer(r"(?<!\w)(?:" + pattern + r")(?!\w)", body, flags=re.I))
    _require(len(found) == len(steps) and {m[0].casefold() for m in found} == set(names))
    for i, match in enumerate(found):
        end = found[i + 1].start() if i + 1 < len(found) else len(body)
        yield match, body[match.end():end], names[match[0].casefold()]["value"]


def _group_request(text, url, steps):
    _require(mentions_url(text, url) and len(re.findall(r"https?://", text, re.I)) == 1)
    body = text.replace(url, " ")
    for match, clause, value in _fields_in_text(body, steps):
        _assignment(match[0] + clause, match[0], value)
    _writable(body)


def _unambiguous_group(body, steps):
    # Reuse needs an explicit assignment for each label. Keep extra prose, alternatives
    # or partial matches out of automatic saves, even when every literal occurs.
    for _, clause, value in _fields_in_text(body, steps):
        if value == "true":
            literal = r"true|ja|aan|aanzetten|aanvinken|aangevinkt|inschakelen|ingeschakeld|on|enable"
        elif value == "false":
            literal = r"false|nee|uit|uitzetten|uitvinken|uitgevinkt|uitschakelen|uitgeschakeld|off|disable"
        else:
            literal = re.escape(value)
        if not re.fullmatch(
            r"""\s*(?:(?:nu\s+)?(?:op|in|naar|tot|voor|is|wordt|to|=|:)\s*)?['"‘“]?(?:"""
            + literal + r""")['"’”]?\s*"""
            r"(?:(?:,|;|en|and|&|\+)\s*)?(?:(?:en|and)\s+)?"
            r"(?:(?:zet|wijzig|kies|vink|verander|maak|stel)\s+)?(?:(?:de|het|bij)\s*)?"
            r"(?:(?:sla(?:\s+(?:dit|het|alles|ze))?\s+op|bewaar|opslaan|save))?\s*[.!?]?\s*",
            clause, re.I,
        ):
            return False
    return True


def _field(step):
    _require(isinstance(step, dict) and set(step) == {"field", "value"})
    for key, limit in (("field", 100), ("value", 400)):
        item = step[key]
        _require(isinstance(item, str) and 0 < len(item) <= limit and item.strip() == item and item.isprintable())
    _require(not risky_target(step["field"]))


def _without_waypoints(text, url, labels):
    # A model may name a destination the owner mentioned. It cannot source a
    # waypoint from the URL, or spend the same literal again as a field/value.
    _require(mentions_url(text, url) and len(re.findall(r"https?://", text, re.I)) == 1)
    _writable(text)
    masked = text.replace(url, " " * len(url))
    offset = 0
    for label in labels:
        match = re.compile(r"(?<!\w)" + re.escape(label) + r"(?!\w)", re.I).search(masked, offset)
        if match is None:
            raise ValueError(_ERROR)
        offset = match.end()
        text = text[:match.start()] + " " * len(match[0]) + text[offset:]
    return text


def direct_edit(text: str, url: str, action: dict) -> bool:
    """Only reuse consent for a fresh, plainly affirmative edit in this private message.

    Other requests retain the visible preview. Never let a quoted example, an
    untrusted document, or words in the value provide the imperative.
    """
    validate_action(url, action, text)
    if len(text) > 1200 or "\n" in text or len(re.findall(r"https?://", text, re.I)) != 1:
        return False
    body = text.replace(url, " ")
    if re.search(r"\b(?:niet|geen|nooit|zonder|voorbeeld|als|indien|alleen|toestemming|bevestig\w*|"
                 r"akkoord|goedkeur\w*|toestaan|zodra|wanneer|eerst|overleg|wacht\w*|mits|voordat|"
                 r"controleer|lees|zou ik|moet ik|no|not|never|example|whether|if|read|only|ask|confirm|"
                 r"once|after|when|approv\w*|permission|consent)\b",
                 body, re.I):
        return False
    if "via" in action:
        body = _without_waypoints(text, url, action["via"]).replace(url, " ")
    if "steps" in action:
        if not _unambiguous_group(body, action["steps"]):
            return False
        # The imperative must precede the first field.
        first, _, _ = next(_fields_in_text(body, action["steps"]))
        if re.search(r"\b(?:niet|geen|nooit|zonder|mits|voordat|alleen|als|indien|of|or|if|not)\b", body, re.I):
            return False
        body = body[:first.start()]
        if not re.fullmatch(
                r"\s*(?:(?:hey?|h[ée])\s+)?(?:eva[ ,]+)?(?:graag\s+|please\s+)?"
                r"(?:(?:kun|kan|wil|zou)\s+(?:je|jij)\s+)?"
                r"(?:wijzig|verander|zet|kies|pas|vul|maak|stel in|selecteer|vink|sla|update|change|set|save|select|edit)"
                r"(?:\s+(?:op|bij|in|via|nu|de|het|voor|on|at|the))*\s*[:,]?\s*", body, re.I):
            return False
    else:
        body = re.sub(r"(?<!\w)" + re.escape(action["field"]) + r"(?!\w)", " ", body, count=1, flags=re.I)
        body = re.sub(r"(?<!\w)" + re.escape(action["value"]) + r"(?!\w)", " ", body, count=1)
    body = re.sub(r"^\s*(?:hey?\s+|h[ée]\s+)?(?:eva[ ,]+)?(?:graag\s+|please\s+)?", "", body.strip(), flags=re.I)
    if re.match(r"(?:kun|kan|wil|zou)\s+(?:je|jij)\b", body, re.I):
        return bool(re.search(r"\b(?:wijzigen|veranderen|zetten|kiezen|aanpassen|invullen|opslaan|"
                              r"instellen|selecteren|aanvinken|uitvinken)\b", body, re.I))
    return bool(re.match(r"(?:wijzig|verander|zet|kies|pas|vul|maak|stel in|selecteer|"
                         r"vink|sla|update|change|set|save|select|edit)\b", body, re.I))


def validate_action(url: str, action: dict, text: str | None = None) -> dict:
    """Ground every change in the owner's words. The browser validates the network destination."""
    _require(isinstance(url, str) and url.startswith("https://") and len(url) <= 260)
    _require(not re.search(r"[?#\\@\s]", url))
    parsed = urlsplit(url)
    _require(parsed.hostname and not risky_target(parsed.path))
    _require(isinstance(action, dict))
    edit = action
    if "via" in action:
        labels = action["via"]
        _require(isinstance(labels, list) and 1 <= len(labels) <= 5)
        for label in labels:
            _require(isinstance(label, str) and 1 <= len(label) <= 80 and label.isprintable()
                     and label == " ".join(label.split()) and not risky_target(label))
        _require(len(json.dumps(action, ensure_ascii=False).encode()) <= 5800)
        if text is not None:
            text = _without_waypoints(text, url, labels)
        edit = {k: v for k, v in action.items() if k != "via"}
    if "steps" not in action:
        _field(edit)
        if text is not None:
            _owner_request(text, url, action["field"], action["value"])
        return action
    steps = action["steps"]
    _require(set(edit) == {"steps"} and isinstance(steps, list) and 2 <= len(steps) <= 8)
    for step in steps:
        _field(step)
    labels = {" ".join(unicodedata.normalize("NFKC", step["field"]).casefold().split()) for step in steps}
    _require(len(labels) == len(steps))
    # Keep the complete readback proof within the private receipt limit before committing any change.
    _require(len(json.dumps(action, ensure_ascii=False).encode()) <= 5800)
    if text is not None:
        _group_request(text, url, steps)
    return action
