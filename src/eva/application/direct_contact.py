"""Small talk that can safely omit the work catalog for one contact turn."""
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from eva.application.conversation import ConversationTurn


# This prefix is presentation metadata, never a source of authority.
_SPEAKER = re.compile(r"^\[Stemherkenning: geverifieerde spreker is [^\[\]\n]{1,120} \(\d{1,3}% stemmatch\)\]\s*")


def current_utterance(text: str) -> str:
    return _SPEAKER.sub("", text.split("\n[Eerder in dit lopende spraakgesprek:", 1)[0].strip())


# A full utterance only. Assent, corrections, status and references to prior
# work need the ordinary catalog, however short the utterance.
_SOCIAL = re.compile(
    r"(?:hoi|hallo|hey|h[eé]|goedemorgen|goedemiddag|goedenavond|goedenacht|"
    r"bedankt|dank(?: je(?: wel)?|jewel| jullie wel)|hartelijk dank|"
    r"doei+|doeg|tot (?:ziens|straks|later|morgen)|welterusten|slaap lekker|"
    r"hoe (?:gaat het|is het)(?: met (?:je|jou))?)(?:,? eva)?[.!?,…]*"
)


def plain_social_contact(turn: "ConversationTurn") -> bool:
    if turn.audience.kind != "private_person" or any(value is not None for value in (
        turn.media_context, turn.reply_context, turn.project_id, turn.observation_binding,
    )):
        return False
    return bool(_SOCIAL.fullmatch(" ".join(current_utterance(turn.text).casefold().split())))
