"""Fallback for installations without native conversation channel support."""

from __future__ import annotations

from datetime import UTC
import re
from uuid import UUID

from eva.application.conversation import (
    ConversationConflict,
    ConversationTurn,
    GroundedReply,
)
from eva.application.memory import ConversationMemoryDocument
from eva.bootstrap import runtime as boot


def dashboard_stop_conversation(self) -> int:
    """Stop unfinished turns in the server-bound owner's dashboard chat."""
    if (
        self._runtime_tenant_id is None
        or self._runtime_installation_id is None
        or self._dashboard_owner_principal_id is None
        or self._dashboard_principal_binding_id is None
    ):
        raise RuntimeError("owner conversation stop is unavailable")
    journal = boot.PostgresConversationJournal(
        self._engine,
        boot.external_timeline_scope(
            self._runtime_tenant_id,
            self._runtime_installation_id,
            "conversation stop scope is required",
        ),
    )
    return journal.request_conversation_stop(
        principal_id=str(self._dashboard_owner_principal_id),
        conversation_id=f"dashboard:{self._dashboard_principal_binding_id}",
    )


def build_shared_room_turn(
    self,
    text: str,
    audience_mode: str = "guest",
    member_id: str | None = None,
) -> ConversationTurn:
    """Build a strict non-owner room/guest turn isolated from private owner memory & tools."""
    if self._runtime_tenant_id is None or self._runtime_installation_id is None:
        raise RuntimeError("shared room conversation is unavailable")
    if (
        not isinstance(text, str)
        or not text.strip()
        or len(text.encode("utf-8")) > 4_096
    ):
        raise ValueError("shared room conversation text is invalid")
    stamp = (
        boot.datetime.now(tz=UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    if audience_mode == "guest":
        return ConversationTurn.private(
            self._runtime_tenant_id,
            self._runtime_installation_id,
            "guest-room-visitor",
            f"household:guest:{boot.uuid4()}",
            f"guest:{boot.uuid4()}",
            text.strip(),
            stamp,
        )
    if audience_mode == "household_member":
        raw_mid = (member_id or "").strip()
        try:
            parsed_uuid = str(UUID(raw_mid)) if raw_mid else ""
        except ValueError:
            parsed_uuid = ""
        if parsed_uuid and parsed_uuid == raw_mid.lower():
            return ConversationTurn.private(
                self._runtime_tenant_id,
                self._runtime_installation_id,
                parsed_uuid,
                f"voice:room:{parsed_uuid}",
                f"room:{boot.uuid4()}",
                text.strip(),
                stamp,
            )
        safe_member = (
            re.sub(r"[^a-z0-9._-]+", "-", (raw_mid or "member").lower()).strip("._-")[
                :64
            ]
            or "member"
        )
        return ConversationTurn.private(
            self._runtime_tenant_id,
            self._runtime_installation_id,
            f"household-member:{safe_member}",
            f"household:member:{safe_member}",
            f"room:{boot.uuid4()}",
            text.strip(),
            stamp,
        )
    raise ValueError("shared room audience mode is invalid")


def shared_room_turn(
    self,
    text: str,
    audience_mode: str = "guest",
    member_id: str | None = None,
) -> tuple[ConversationTurn, GroundedReply]:
    turn = self.build_shared_room_turn(
        text, audience_mode=audience_mode, member_id=member_id
    )
    return turn, self.respond(turn)


def dashboard_turn(self, text: str) -> tuple[ConversationTurn, GroundedReply]:
    """Create one private owner turn without trusting browser-supplied scope.

    The dashboard is an owner interface, not a connector.  Its request never
    supplies a tenant, installation, person, conversation, or message ID;
    all of those are bound here to the configured runtime owner.
    """

    if (
        self._runtime_tenant_id is None
        or self._runtime_installation_id is None
        or self._dashboard_owner_principal_id is None
        or self._dashboard_principal_binding_id is None
    ):
        raise RuntimeError("owner conversation is unavailable")
    if (
        not isinstance(text, str)
        or not text.strip()
        or len(text.encode("utf-8")) > 4_096
    ):
        raise ValueError("owner conversation text is invalid")
    principal_id = str(self._dashboard_owner_principal_id)
    turn = ConversationTurn.private(
        self._runtime_tenant_id,
        self._runtime_installation_id,
        principal_id,
        f"dashboard:{self._dashboard_principal_binding_id}",
        f"dashboard:{boot.uuid4()}",
        text.strip(),
        boot.datetime.now(tz=UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    return turn, self.respond(turn)


def dashboard_erase_conversation_message(self, message_id: str) -> bool:
    """Erase one owner-dashboard exchange without accepting browser scope."""

    if (
        self._runtime_tenant_id is None
        or self._runtime_installation_id is None
        or self._dashboard_owner_principal_id is None
        or self._dashboard_principal_binding_id is None
    ):
        raise RuntimeError("owner conversation erasure is unavailable")
    prefix = "dashboard:"
    if not isinstance(message_id, str) or not message_id.startswith(prefix):
        raise ValueError("owner conversation message is invalid")
    try:
        UUID(message_id.removeprefix(prefix))
    except ValueError as error:
        raise ValueError("owner conversation message is invalid") from error
    conversation_id = f"dashboard:{self._dashboard_principal_binding_id}"
    return self._cold_path.erase_document(
        principal_id=str(self._dashboard_owner_principal_id),
        document_id=f"{conversation_id}:exchange:{message_id}",
        source_message_id=message_id,
        now=boot.datetime.now(tz=UTC).replace(microsecond=0),
    )


def request_turn_stop(
    self, turn: ConversationTurn, request_message_id: str | None = None
) -> str:
    self.admit_turn_audience(turn)
    return self._journal(turn).request_turn_stop(
        turn, request_message_id=request_message_id
    )


def respond_telegram_delegated_work(
    self,
    turn: ConversationTurn,
    telegram_user_id: int,
    chat_id: str,
) -> GroundedReply | None:
    """Handle owner work commands on Eva1's existing private bridge."""

    verification = getattr(self, "_voice_identity", None)
    if verification is not None:
        if re.fullmatch(
            r"(?:/stem|stem)\s+(ja|nee)\s+([A-F0-9]{10})", turn.text.strip(), re.I
        ):
            journal = self._journal(turn)
            journal.admit(turn)
            committed = journal.committed_reply(turn)
            if committed is not None:
                return committed
            reply = verification.confirm_message(turn, telegram_user_id, chat_id)
            return journal.commit_reply(turn, reply)
    try:
        bindings = (
            self._telegram_principal_bindings_loader()
            if self._telegram_principal_bindings_loader is not None
            else self._telegram_principal_bindings
        )
    except (OSError, ValueError, RuntimeError):
        return None
    commands = self._delegated_work_commands
    if bindings is None or commands is None or turn.audience.kind != "private_person":
        return None
    authority_principal = bindings.resolve(telegram_user_id, chat_id)
    authority_binding = bindings.resolve_binding_id(telegram_user_id, chat_id)
    if authority_principal is None or authority_binding is None:
        return None
    if not commands.matches(turn, principal_binding_id=authority_binding):
        return None
    commands.validate_authority(turn)
    journal = self._journal(turn)
    journal.admit(turn)
    committed = journal.committed_reply(turn)
    if committed is not None:
        return committed
    reply = commands.handle(turn, principal_binding_id=authority_binding)
    if reply is None:
        raise RuntimeError("delegated owner command disappeared after admission")
    return journal.commit_reply(turn, reply)


def after_response(self, turn: ConversationTurn, reply: GroundedReply) -> None:
    """Queue semantic retention only after the reply is durably committed."""

    if (
        turn.conversation_id.startswith(("initiative-task:", "household:guest:"))
        or turn.principal_id == "guest-room-visitor"
    ):
        # Native proposals, model results, and ephemeral room-visitor turns are never retained.
        return
    if turn.audience.kind == "household":
        self.admit_turn_audience(turn)

    # The durable journal already owns the complete user/assistant exchange.
    # Hindsight may learn semantic facts from direct user testimony only: an
    # assistant reply is model output and must never inherit direct_user trust.
    # Keeping that authority boundary here prevents a speculative reply from
    # becoming a self-confirming long-term memory on the following turn.
    actions = getattr(self, "_conversation_actions", None)
    completed_action = None if actions is None else actions.pending(turn)
    grounded_correction = (
        completed_action
        if completed_action is not None
        and completed_action.call.name == "record_observation_identity_correction"
        else None
    )
    if grounded_correction is None:
        document_id = f"{turn.conversation_id}:exchange:{turn.message_id}"
        content = f"Gebruiker (directe bron): {turn.text}"
        evidence_ref = (
            f"{turn.conversation_id}:evidence:{turn.message_id}"
            if turn.audience.kind in {"telegram_group", "household"}
            else f"conversation-reply:{turn.message_id}"
        )
        privacy_class = "internal"
    else:
        binding = turn.observation_binding
        if binding is None:
            raise ConversationConflict(
                "durable identity correction lacks its observation binding"
            )
        corrected_name = grounded_correction.output.get("corrected_name")
        if not isinstance(corrected_name, str) or not corrected_name:
            raise ConversationConflict(
                "durable identity correction lacks its corrected name"
            )
        document_id = f"{turn.conversation_id}:observation-identity:{turn.message_id}"
        content = (
            "Expliciete, door de gebruiker gegeven identiteitscorrectie bij "
            f"fotowaarneming {binding.observation_id}, media_sha256 "
            f"{binding.media_sha256}, subject_region_sha256 "
            f"{binding.subject_region_sha256}: de persoon in exact deze gebonden "
            f"onderwerpregio is {corrected_name}. Generaliseer dit niet naar andere "
            "foto's of onderwerpregio's."
        )
        evidence_ref = f"observation-binding:{binding.binding_sha256}"
        privacy_class = "confidential"
    document = ConversationMemoryDocument(
        tenant_id=turn.tenant_id,
        installation_id=turn.installation_id,
        principal_id=turn.principal_id,
        conversation_id=turn.conversation_id,
        document_id=document_id,
        content=content,
        occurred_at=turn.occurred_at,
        source_ref=turn.message_id,
        evidence_ref=evidence_ref,
        privacy_class=privacy_class,
        trust="direct_user",
        audience=turn.audience,
        project_id=turn.project_id,
        retention_mode=(
            "dream"
            if grounded_correction is None
            and turn.audience.kind == "private_person"
            and turn.project_id is None
            and reply.provider != "owner-memory-controls"
            else "immediate"
        ),
    )
    # ``submit`` commits the separate outbox thread before returning. The
    # queue wake-up and Hindsight call remain asynchronous, but a crash in
    # between cannot strand the source document anymore.
    admission = self._cold_path.submit(document)
    journal = self._journal(turn)
    admitted = None if admission is None else getattr(admission, "admitted", None)
    if admitted is False:
        reason = getattr(admission, "reason", None)
        if not isinstance(reason, str) or not reason:
            raise ConversationConflict(
                "memory storage budget returned an invalid refusal"
            )
        journal.memory_skipped(
            turn,
            journal.load(turn),
            operation_document_id=document_id,
            reason=reason,
        )
        return
    if admitted is not None and admitted is not True:
        raise ConversationConflict("memory storage budget decision is invalid")
    journal.memory_queued(
        turn,
        journal.load(turn),
        operation_document_id=document_id,
    )
