"""Host-owned delivery mandate for a requested private task result."""

from dataclasses import dataclass, field
import os
import re
from uuid import UUID

from eva.adapters.connectors.agentmail import AgentMailConfig
from eva.adapters.connectors.agentmail_send import OutboundAttachment, OutboundEmail
from eva.adapters.credentials.runtime_files import read_private_runtime_file_bytes
from eva.application.direct_contact import current_utterance
from eva.contracts.canonical_json import canonical_sha256, decode_json_bytes
from eva.providers.agentmail import AgentMailProviderFactory
from eva.providers.agentmail_drafts import sender_binding

SETTING = "EVA_OWNER_RESULT_MAIL_FILE"


@dataclass(frozen=True)
class OwnerMailbox:
    config: AgentMailConfig = field(repr=False)
    recipient: str = field(repr=False)
    mandate_id: str = field(repr=False)

    @property
    def fingerprint(self) -> str:
        return canonical_sha256({"sender": sender_binding(self.config), "recipient": self.recipient,
                                 "mandate_id": self.mandate_id})


def configured_mail(service) -> OwnerMailbox | None:
    path = os.environ.get(SETTING)
    disabled = os.environ.get("EVA_EXTERNAL_PROVIDERS_DISABLED", "").replace(",", " ").split()
    if not path or "agentmail" in disabled:
        return None
    try:
        settings = AgentMailProviderFactory.load_settings()
        if not settings or str(service.owner_principal_id) != settings.principal_id:
            return None
        raw = read_private_runtime_file_bytes(path, setting_name=SETTING)
        data = decode_json_bytes(raw, maximum_bytes=4096)
        if not isinstance(data, dict) or data.get("enabled") is not True:
            return None
        mandate = str(UUID(str(data.get("mandate_id"))))
        recipient = data.get("recipient")
        if not isinstance(recipient, str) or recipient.casefold() == settings.inbox_id.casefold():
            return None
        scope = service.store.scope
        if (str(scope.tenant_id) != settings.tenant_id or str(scope.installation_id) != settings.installation_id
                or data != {"contract": "OwnerResultMail/v1", "enabled": True, "mandate_id": mandate,
                            "tenant_id": settings.tenant_id, "installation_id": settings.installation_id,
                            "principal_id": settings.principal_id, "principal_binding_id": str(service.principal_binding_id),
                            "sender": settings.inbox_id, "recipient": recipient}):
            return None
        OutboundEmail(recipient, "Eva", "Resultaat")
        return OwnerMailbox(AgentMailConfig(settings.inbox_id, settings.credential), recipient, mandate)
    except (ValueError, TypeError, RuntimeError, OSError):
        return None


# A generated task can select which work to deliver, but can never confer authority.
# Match the owner's current request only, excluding quotes, drafts, multiple destinations
# and reports of an earlier instruction. Uncertain requests stay in the review flow.
_MAIL = r"(?:e[ -]?)?mail"
_ADDRESS = rf"(?:mij|mijn (?:eigen )?(?:{_MAIL})?adres)"
_TO_ME = rf"(?:mij|me|(?:naar|aan) {_ADDRESS})"
_SEND = r"(?:stuur|sturen|verstuur|versturen|zend|bezorg)"
_BETWEEN = r"(?:[^.!?;\n]{1,100}? )?"
_REQUEST = re.compile(
    rf"(?:^|[,.!?;]\s*|\b(?:en|dan|graag|eva|daarna|vervolgens) )"
    rf"{_MAIL} (?:{_TO_ME}|{_BETWEEN}(?:aan|naar) {_ADDRESS})\b|"
    rf"\b{_TO_ME} {_BETWEEN}{_MAIL}(?:en|t)\b|"
    rf"\b{_SEND} {_BETWEEN}{_TO_ME} {_BETWEEN}(?:(?:via|per|op) (?:de |een |mijn )?|een ){_MAIL}\b|"
    rf"\b{_SEND} {_BETWEEN}(?:via|per) (?:de |een )?{_MAIL} {_BETWEEN}{_TO_ME}\b|"
    rf"\b{_SEND} {_BETWEEN}naar mijn (?:eigen )?{_MAIL}adres\b"
)
_UNSAFE = re.compile(
    r"""["“”‘’<>@«»'`]|(?:^|\s)'|'\s|\b(?:niet|niets|nooit|geen|stop|annuleer|zonder|wacht|"""
    r"concept\w*|voorbeeld\w*|citaat|bevestig\w*|toestemming|testzin|cc|bcc|doorsturen|als(?! je klaar bent)|indien|"
    r"zei|vroeg|schreef|gevraagd|bedoelde|betekent|vertel|waarom|hoe werkt|zou ik|stel dat|uitgelegd|eerder|destijds|hoe kan ik|mag ik|moet ik|letterlijk|toen)\b|"
    r"\b(?:mij|me) (?:en (?!mail\b)|of |maar ook )|\b(?:ook |en )(?:aan|naar) (?!mij\b|mijn\b|me\b)\w+"
)


def requested(turn, task: str) -> bool:
    if (turn.audience.kind != "private_person" or turn.audience.principal_id != turn.principal_id
            or not (turn.conversation_id.startswith(("dashboard:", "voice:"))
                    or re.fullmatch(r"telegram:[1-9]\d*", turn.conversation_id))):
        return False
    text = " ".join(current_utterance(turn.text).casefold().split())
    # Dutch possessives, plurals and contractions can contain an apostrophe.
    # Preserve opening and closing quotation marks around quoted requests.
    text = re.sub(r"(?<=\w)['’](?=\w)", "", text)
    return bool(re.search(r"\b(?:e[ -]?)?mail\w*", task.casefold()) and not _UNSAFE.search(text)
                and _REQUEST.search(text))


def compose(mailbox: OwnerMailbox, output: str, *, attachment: bool = False) -> OutboundEmail:
    content = output.encode("utf-8")
    if not output.strip():
        raise ValueError("Missing task result")
    subject = "Eva – het resultaat van je opdracht"
    if attachment or len(content) > 16_000:
        return OutboundEmail(mailbox.recipient, subject, "Je volledige resultaat staat in de bijlage.",
                             attachments=(OutboundAttachment("resultaat.txt", "text/plain", content),))
    return OutboundEmail(mailbox.recipient, subject, output)
