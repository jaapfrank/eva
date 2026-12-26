"""Small talk that can safely omit the work catalog for one contact turn."""
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from eva.application.conversation import ConversationTurn


# This prefix is presentation metadata, never a source of authority.
UNBOUND_TURN = "[Vorige zin niet gekoppeld aan deze spreker] "
_SPEAKER = re.compile(r"^\[Stemherkenning: geverifieerde spreker is [^\[\]\n]{1,120} \(\d{1,3}% stemmatch\)\]\s*")


def current_utterance(text: str) -> str:
    return _SPEAKER.sub("", text.split("\n[Eerder in dit lopende spraakgesprek:", 1)[0].strip()).removeprefix(UNBOUND_TURN)


def after_unbound_turn(text: str) -> bool:
    """A negative hint about continuity only. Never an identity or permission."""
    return _SPEAKER.sub("", text.strip()).startswith(UNBOUND_TURN)


# A full utterance only. Assent, corrections, status and references to prior
# work need the ordinary catalog, however short the utterance.
_HELLO = r"(?:hoi+|hallo|hey|h[eé]+|hai|goedemorgen|goeiemorgen|goedemiddag|goedenavond|goedenacht)"
_NAME = r"(?:,? eva)?"
_SOCIAL = re.compile(
    rf"{_HELLO}{_NAME}[.!?,…]*"
    rf"|(?:(?:{_HELLO}{_NAME}|eva)[,.!?]* )?(?:"
    r"bedankt|dank(?: je(?: wel)?|jewel| jullie wel)|hartelijk dank|"
    r"doei+|doeg|tot (?:ziens|straks|later|morgen)|welterusten|slaap lekker|"
    r"(?:(?:welterusten|trusten|truste)(?: eva)?[,.!]? )?(?:ik ga|we gaan|wij gaan) (?:nu )?(?:naar bed|slapen)|"
    r"hoe (?:gaat (?:het|[’']t)|is (?:het|[’']t))(?: ermee| met (?:je|jou))?|alles goed(?: met (?:je|jou))?|"
    r"ik wil (?:gewoon )?(?:even )?(?:(?:mijn|m[’']?n) verhaal kwijt|mopperen|praten)|"
    r"(?:ik wil )?(?:alleen )?even (?:kletsen|praten)|"
    r"ik ben (?:echt |zo |best |heel )?(?:blij|trots|verdrietig|moe|gesloopt|teleurgesteld)|"
    r"ik ben (?:(?:echt|zo|heel) )?(?:trots op|blij met) (?:je|jou)|"
    rf"wat een (?:dag|opluchting|ellende)){_NAME}[.!?,…]*"
)
# A question about completion still needs its receipts.
_PERSONAL_NEWS = re.compile(
    r"(?:het is me (?:eindelijk |toch )?gelukt|eindelijk gelukt|ik ben geslaagd|ik heb gewonnen)[.!,…]*"
)


def contact_text(text: str) -> str:
    return " ".join(current_utterance(text).casefold().split()).rstrip(" 😊🙂😄🥳😅😔😢")


def plain_greeting(text: str) -> bool:
    """Match only the greeting alternative of a previously checked social turn."""
    return re.fullmatch(rf"{_HELLO}{_NAME}[.!?,…]*", contact_text(text)) is not None


def plain_social_contact(turn: "ConversationTurn") -> bool:
    if turn.audience.kind != "private_person" or any(value is not None for value in (
        turn.media_context, turn.reply_context, turn.project_id, turn.observation_binding,
    )):
        return False
    text = contact_text(turn.text)
    return bool(_SOCIAL.fullmatch(text) or _PERSONAL_NEWS.fullmatch(text))
