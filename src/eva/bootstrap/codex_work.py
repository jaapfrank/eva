"""An owner can hand an exact, private request to previously paired Codex threads."""
from __future__ import annotations

from eva.application.conversation import GroundedReply
from eva.bootstrap.codex_projects import selection, task_for
from eva.bootstrap.family_life import _member, _preferences
from eva.bootstrap.private_followup import guest_present
from eva.contracts.delegated_digital_work import CODEX_SESSION


def _selected(runtime, service, turn):
    if (service is None or service.digital_profile is None
            or CODEX_SESSION not in service.digital_profile.capability_ids
            or not service.available_for(turn) or guest_present()):
        return ()
    service.validate_authority(turn)
    member = _member(runtime, turn.principal_id, service.now(), turn)
    if not member or (member[1], member[4]) != (str(service.owner_principal_id), str(service.principal_binding_id)):
        return ()
    if turn.conversation_id.startswith("telegram:") and turn.conversation_id != member[3]:
        return ()
    return selection(turn, _preferences(member))


def codex_command(runtime, journal, turn):
    """Only original text can authorize this path. Never match model or tool output."""
    if not turn.text.lstrip().casefold().startswith("/codex"):
        return None
    service = getattr(runtime, "_delegated_work_owner_service", None)
    selected = _selected(runtime, service, turn)
    accepted = []
    for project, instruction in selected:
        # Recheck between sibling admissions. A replay uses the same durable work id.
        if service is None or selected != _selected(runtime, service, turn):
            break
        result = service.execute("bound_codex", turn, request_key="codex:" + project.project_id,
                                 task=task_for(project, instruction))
        if not result.get("work"):
            break
        accepted.append(project.name)
    if not selected:
        message = ("Ik heb geen Codex-taak gestart. Geef als eigenaar in een privéchat "
                   "een concrete opdracht met /codex <project-id> <opdracht> of /codex alle <opdracht>.")
    elif len(accepted) == len(selected):
        message = ("Ingepland voor " + ", ".join(accepted) + ". "
                   "Elke sessie krijgt een eigen taak in Mijn opdrachten. Je kunt ondertussen doorpraten.")
    else:
        message = f"Ik heb {len(accepted)} van de {len(selected)} taken kunnen bevestigen. Kijk in Mijn opdrachten."
    return journal.commit_reply(turn, GroundedReply(conversation_id=turn.conversation_id,
        message_id=turn.message_id, text=message, evidence_memory_ids=(), generated_at=turn.occurred_at,
        provider="runtime:codex-projects"))
