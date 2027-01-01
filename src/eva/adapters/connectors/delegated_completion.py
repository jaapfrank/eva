"""Adapter-owned completion evidence for the existing participating tool routes.

Stored receipts and wire formats stay unchanged. The generic worker consumes this
result; it does not interpret provider resources, protocol payloads or readbacks.
"""
from eva.application.skill_evidence import skill_gap
from eva.application.read_alternative import failed_state_target
from eva.adapters.connectors.home_assistant_completion import rest_change_verified
from eva.application.task_runtime import engine


def undispatched_native_status_refusal(receipt):
    """A host-proved refused lookup is context, never a successful operation."""
    proof = receipt.output.get("proof")
    evidence = proof.get("evidence") if isinstance(proof, dict) else None
    return (receipt.call.name == "manage_connected_services"
            and receipt.call.arguments == {"action": "status"}
            and receipt.output.get("status") == "failed"
            and receipt.output.get("recoverable_pre_dispatch_refusal") is True
            and isinstance(evidence, dict)
            and evidence.get("source") == "native_connector_status_pre_dispatch_refusal"
            and evidence.get("operation_kind") == "read"
            and evidence.get("provider_execution") == "not_started"
            and isinstance(evidence.get("resume_binding"), dict)
            and bool(evidence["resume_binding"]))


def recoverable_read_error(receipt):
    if failed_state_target(receipt):
        return True
    proof = receipt.output.get("proof")
    evidence = proof.get("evidence") if isinstance(proof, dict) else None
    if isinstance(evidence, dict) and evidence.get("source") == "public_research_source_read_error":
        return (receipt.call.name == "research_current_options"
                and receipt.output.get("status") == "failed"
                and receipt.output.get("recoverable_read_error") is True
                and evidence.get("operation_kind") == "read"
                and evidence.get("provider_completed") is True)
    if isinstance(evidence, dict) and evidence.get("source") == "native_research_explicit_owner_resume":
        return (receipt.call.name == "research_current_options"
                and receipt.output.get("status") == "failed"
                and receipt.output.get("recoverable_read_error") is True
                and evidence.get("operation_kind") == "read"
                and isinstance(evidence.get("resume_binding"), dict))
    return ((receipt.output.get("status") == "failed"
             or (receipt.output.get("status") == "timed_out"
                 and isinstance(evidence, dict)
                 and evidence.get("source") == "home_assistant_api_read_error"))
            and receipt.output.get("recoverable_read_error") is True
            and isinstance(evidence, dict)
            and evidence.get("source") in {"mcp_gateway_read_error", "home_assistant_inventory_read_error", "home_assistant_api_read_error"}
            and evidence.get("operation_kind") == "read")



def recoverable_completion_context(receipt):
    if undispatched_native_status_refusal(receipt):
        return True
    proof = receipt.output.get("proof")
    evidence = proof.get("evidence") if isinstance(proof, dict) else None
    if (receipt.call.name == "research_current_options" and receipt.output.get("status") == "failed"
            and receipt.output.get("recoverable_pre_dispatch_refusal") is True
            and isinstance(evidence, dict)
            and evidence.get("source") == "native_research_certified_pre_dispatch_refusal"
            and evidence.get("certificate_sha256") == "f9707883bf69747df06f1b42fd24fdf4d07e16b87f103108f7e054a75f3256b1"
            and evidence.get("provider_execution") == "not_started"):
        return True
    if recoverable_read_error(receipt):
        return True
    from eva.adapters.postgres.connector_results import READER_PREFIX
    return (receipt.call.name == "use_connector_tool"
            and isinstance(receipt.call.arguments.get("tool_id"), str)
            and receipt.call.arguments["tool_id"].startswith(READER_PREFIX)
            and receipt.output.get("source") == "stored_connector_result"
            and receipt.output.get("status") == "selection_invalid"
            and receipt.output.get("external_state_verified") is False)


def completion_capacity(remaining, receipts, response_headroom):
    """Expose the real cost of finishing before the last optional lookup."""
    if response_headroom is None:
        return {}, ""
    # No private step names, raw results or tool arguments go into this snapshot.
    progress = next((r.call.arguments.get("steps") for r in reversed(receipts)
                     if r.call.name == "save_work_progress" and r.output.get("status") == "verified"), None)
    states = [s.get("state") for s in progress or ()]
    open_steps = sum(s in ("working", "pending", "blocked") for s in states)
    # A final response always consumes a model run. During work with an open
    # plan, allow for a source check plus the separate progress update.
    tools = remaining["tool_calls"]
    usable = max(0, min(remaining["model_runs"] - 1, response_headroom - 1, tools))
    reserve = 1 + int(bool(open_steps))
    capacity = {"action_turns_before_reply": usable, "open_steps": open_steps,
                "blocked_steps": states.count("blocked"), "progress_update_needed": bool(open_steps),
                "spare_turns_after_check_and_progress": max(0, usable - reserve)}
    guidance = ""
    if not usable:
        guidance = ("Er is geen ruimte meer voor een actie én een antwoord. Geef nu het gecontroleerde "
                    "resultaat en benoem precies wat nog onbevestigd is. ")
    elif usable <= reserve + max(2, open_steps):
        guidance = ("Rond nu gericht af. Gebruik de bewaarde resultaten en besteed de beschikbare acties "
                    "aan ontbrekend bewijs of een andere bruikbare bron. Laat extra detailonderzoek achterwege. "
                    "Herhaal geen mislukte bron of onzekere wijziging. ")
        if open_steps:
            guidance += ("Reserveer één actie voor het actualiseren van de bestaande stappen na controle, "
                         "vóór je slotantwoord. Een open of geblokkeerde stap is geen voltooiing. ")
    return {"completion": capacity}, guidance


def catalog_after_failed_read(receipts, *, include_failed_alternatives=False):
    """A tool catalog cannot replace a failed source read."""
    return engine().catalog_after_failed_read(receipts, include_failed_alternatives=include_failed_alternatives)


def failed_catalog_read_notice(receipts):
    """Report a failed search for an alternative without repeating unverified model text."""
    return engine().failed_catalog_read_notice(receipts)


def unresolved_state_read(receipts):
    """Only newer evidence of the exact entity can resolve a failed state read."""
    return engine().unresolved_state_read(receipts)


def completed_tool_evidence(receipts):
    """Discovery after a read failure is context, not a recovered task result."""
    if (catalog_after_failed_read(receipts) or unresolved_state_read(receipts)
            or rest_change_verified(receipts) is False or skill_gap(receipts) is not None):
        return False
    return engine().completed_tool_evidence(receipts)


def interrupted_program_notice(receipts):
    """Report only what the host proved about this step, never a global absence of effects."""
    return engine().interrupted_program_notice(receipts)
