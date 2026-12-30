"""Host-owned delivery mandate for a requested private task result."""

from eva.application.task_runtime import engine
from dataclasses import dataclass, field
import os
import re
from uuid import UUID  # noqa: F401 - native mandate validation

from eva.adapters.connectors.agentmail import AgentMailConfig
from eva.adapters.connectors.agentmail_send import OutboundAttachment, OutboundEmail  # noqa: F401 - native composition
from eva.adapters.credentials.runtime_files import read_private_runtime_file_bytes
from eva.application.direct_contact import current_utterance  # noqa: F401 - native request validation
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
        return engine().owner_mail_config(globals(), service, settings, data)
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


_TELEGRAM = re.compile(r"telegram:[1-9]\d*")
_MAIL_TASK = re.compile(r"\b(?:e[ -]?)?mail\w*")
_APOSTROPHE = re.compile(r"(?<=\w)['’](?=\w)")


def requested(turn, task: str) -> bool:
    return engine().owner_mail_requested(globals(), turn, task)


def compose(mailbox: OwnerMailbox, output: str, *, attachment: bool = False) -> OutboundEmail:
    return engine().owner_mail_compose(globals(), mailbox, output, attachment)
