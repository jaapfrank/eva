"""Small talk that can safely omit the work catalog for one contact turn."""
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from eva.application.conversation import ConversationTurn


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
    return bool(_SOCIAL.fullmatch(" ".join(turn.text.casefold().split())))
