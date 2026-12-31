"""Small talk that can safely omit the work catalog for one contact turn."""
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from eva.application.conversation import ConversationTurn


# This prefix is presentation metadata, never a source of authority.
UNBOUND_TURN = "[Vorige zin niet gekoppeld aan deze spreker] "
_SPEAKER = re.compile(r"^\[Stemherkenning: geverifieerde spreker is [^\[\]\n]{1,120} \(\d{1,3}% stemmatch\)\]\s*")
_DEVICE = re.compile(r"^\[Apparaat voor dit gesprek\. [^\[\]\r\n]{1,1024}\] ")


def split_device(text: str) -> tuple[str, str]:
    """Separate one presentation prefix. Never use it to authorize actions."""
    device = _DEVICE.match(text)
    return (device[0], text[device.end():]) if device else ("", text)


def screen_utterance(text: str) -> tuple[str, bool] | None:
    """Parse presentation only. A speaker label never establishes identity."""
    from eva.application.screen_presentation import selection_words

    device, rest = split_device(text.strip())
    speaker = _SPEAKER.match(rest)
    if not speaker:
        return None
    words = rest[speaker.end():]
    return selection_words(device, words.removeprefix(UNBOUND_TURN)), words.startswith(UNBOUND_TURN)


def screen_question(current: str, previous: str) -> str | None:
    """Reject inconsistent labels after journal scoping. Labels confer no authority."""
    _, current = split_device(current.strip())
    _, previous = split_device(previous.strip())
    left, right = _SPEAKER.match(current), _SPEAKER.match(previous)
    if not left or not right or left[0].rsplit(" (", 1)[0] != right[0].rsplit(" (", 1)[0]:
        return None
    words = current_utterance(previous)
    if not words or words.startswith("[") or "\n" in words:
        return None
    return words


def mark_unbound_turn(prompt: str, heard: str) -> str:
    """Keep the break before optional display instructions and outside the spoken words."""
    device, rest = split_device(prompt[:-len(heard)])
    speaker = _SPEAKER.match(rest)
    end = speaker.end() if speaker else 0
    return device + rest[:end] + UNBOUND_TURN + rest[end:] + heard


def current_utterance(text: str) -> str:
    return _SPEAKER.sub("", text.split("\n[Eerder in dit lopende spraakgesprek:", 1)[0].strip()).removeprefix(UNBOUND_TURN)


def after_unbound_turn(text: str) -> bool:
    """A negative hint about continuity only. Never an identity or permission."""
    _, rest = split_device(text.strip())
    return _SPEAKER.sub("", rest).startswith(UNBOUND_TURN)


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
