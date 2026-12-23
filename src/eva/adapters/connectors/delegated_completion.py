"""Adapter-owned completion evidence for the existing participating tool routes.

Stored receipts and wire formats stay unchanged. The generic worker consumes this
result; it does not interpret provider resources, protocol payloads or readbacks.
"""
import json
from eva.application.tool_discovery import archive_receipt, catalog_receipt
from eva.application.skill_evidence import skill_gap
from eva.application.read_alternative import failed_inventory_target, failed_state_target, state_read_target
from eva.adapters.connectors.home_assistant_completion import rest_change_verified
from eva.adapters.postgres.component_improvement_actions import DRAFT, EVALUATE, PREPARE, COMPARE, REPAIR
from eva.adapters.postgres.programming_actions import (
    programming_tool_name, LIST as PROGRAMMING_LIST, CALL as PROGRAMMING_CALL,
    WRITE as PROGRAMMING_WRITE, START as PROGRAMMING_START,
)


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
    """A tool catalog cannot replace a failed source read.

    A task that only requests an inventory still has its ordinary completion
    rules. A fresh substantive operation also keeps its own evidence checks.
    """
    catalog = False
    for index in reversed(range(len(receipts))):
        receipt = receipts[index]
        # For the final notice only, an unsuccessful alternative still leaves
        # the catalog without a verified answer. Never shorten the retry path.
        if include_failed_alternatives and not catalog and recoverable_read_error(receipt):
            continue
        if receipt.output.get("status") != "verified" or failed_state_target(receipt):
            return catalog and recoverable_completion_context(receipt)
        name = receipt.call.name
        if name in {"save_work_progress", "get_delegated_work"}:
            continue
        if archive_receipt(receipt) or catalog_receipt(receipt, receipts[:index]):
            catalog = True
            continue
        return False
    return False


def failed_catalog_read_notice(receipts):
    """Report a failed search for an alternative without repeating unverified model text."""
    if not catalog_after_failed_read(receipts, include_failed_alternatives=True):
        return None
    if any(receipt.output.get("status") == "verified"
           and not catalog_receipt(receipt, receipts[:index])
           and not archive_receipt(receipt)
           and completed_tool_evidence([receipt])
           for index, receipt in enumerate(receipts)):
        return ("Ik kon de gevraagde informatie niet uitlezen. "
                "De eerder gecontroleerde deelresultaten zijn bewaard.")
    return ("Ik kon de gevraagde informatie niet uitlezen. Ik heb de beschikbare "
            "hulpmiddelen bekeken, maar het antwoord nog niet kunnen controleren.")


def unresolved_state_read(receipts):
    """A fresh result must contain the specific state, not just an accepted inventory request."""
    missing = set()
    for receipt in receipts:
        failed = failed_state_target(receipt) or failed_inventory_target(receipt)
        if failed:
            missing.add(failed)
            continue
        if not missing or receipt.output.get("status") != "verified":
            continue
        args = receipt.call.arguments
        if receipt.call.name == "read_home_assistant_inventory" and not args.get("snapshot_sha256"):
            page = receipt.output.get("inventory")
            if not isinstance(page, dict) or page.get("section") != "entities":
                continue
            rows = page.get("items")
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, dict) and isinstance(row.get("entity_id"), str) and _state_known(row.get("state")):
                        missing.discard(row["entity_id"])
        elif receipt.call.name == "read_home_assistant_state":
            state = receipt.output.get("state")
            target = args.get("target")
            if (isinstance(state, dict) and isinstance(target, str) and state.get("entity_id") == target
                    and state.get("source") == "home_assistant_state" and _state_known(state.get("state"))):
                missing.discard(target)
        elif receipt.call.name == "home_assistant_request" and args.get("method") == "GET":
            result = receipt.output.get("result")
            if not isinstance(result, dict) or result.get("success") is not True:
                continue
            target = state_read_target(receipt)
            if target not in missing:
                continue
            try:
                value = json.loads(result.get("response_json", ""))
            except (TypeError, ValueError):
                continue
            if (args.get("response_pointer") == "/state" and _state_known(value)
                    or isinstance(value, dict) and value.get("entity_id") == target and _state_known(value.get("state"))):
                missing.discard(target)
    return bool(missing)


def _state_known(value):
    return isinstance(value, str) and value.strip().casefold() not in {"", "unknown", "unavailable"}


def completed_tool_evidence(receipts):
    """Discovery after a read failure is context, not a recovered task result."""
    if (catalog_after_failed_read(receipts) or unresolved_state_read(receipts)
            or rest_change_verified(receipts) is False or skill_gap(receipts) is not None):
        return False
    component_positions = [index for index, receipt in enumerate(receipts)
                           if receipt.call.name in {DRAFT, EVALUATE, PREPARE, COMPARE}]
    if component_positions:
        index = component_positions[-1]
        component = receipts[index]
        expected = component.output.get("operation_result")
        if component.call.name == COMPARE and (
                component.output.get("status") != "verified"
                or not isinstance(expected, dict)
                or expected.get("contract") != "EvaComponentDevelopmentSelection/v1"
                or expected.get("state") not in {"candidate_selected", "baseline_retained"}):
            return False
        saved = False
        for receipt in receipts[index + 1:]:
            if (receipt.call.name != "save_workspace_document"
                    or receipt.output.get("status") != "verified"):
                continue
            arguments = {key: value for key, value in receipt.call.arguments.items()
                         if key not in {"content", "component_step"} or value is not None}
            if "component_step" in arguments and "content" not in arguments:
                step = arguments["component_step"]
                saved = (type(step) is int and step >= 0
                         and step == component.output.get("component_step"))
            elif "content" in arguments and "component_step" not in arguments:
                try:
                    saved = isinstance(expected, dict) and json.loads(arguments["content"]) == expected
                except (TypeError, ValueError):
                    pass
            if saved:
                break
        if not saved:
            return False
    from eva.application.outcome_learning import only_discovery, receipt_failures
    failed_service = False
    missing_program = False
    completed = False
    last_home_assistant_success = None
    last_procedure_success = None
    for index, receipt in enumerate(receipts):
        if undispatched_native_status_refusal(receipt):
            # Preserve earlier verified work; this refused lookup proves nothing new.
            continue
        if recoverable_completion_context(receipt):
            # A recoverable read failure is context, not completed work. A later
            # verified result in the same admitted execution may resolve it.
            completed = False
            continue
        output = receipt.output
        if receipt.call.name == REPAIR:
            result = output.get('operation_result', {})
            if output.get('status') != 'verified':
                return False
            if receipt.call.arguments == {'action':'submit'}:
                if result.get('accepted') is not True or result.get('installed') is not False:
                    return False
                completed = True  # Handoff completes this phase, not the repair incident.
            elif (
                receipt.call.arguments in ({'action': 'describe'}, {'action': 'status'})
                and result.get('contract') == 'EvaRuntimeRepairSuperseded/v1'
                and result.get('state') == 'superseded_by_installed_release'
                and result.get('repairable') is False
                and result.get('accepted') is False
                and result.get('installed') is False
            ):
                completed = True
            elif (
                receipt.call.arguments == {'action': 'status'}
                and result.get('accepted') is True
                and type(result.get('installed')) is bool
            ):
                completed = True
            continue
        if receipt.call.name in {"save_work_progress", "get_delegated_work", PROGRAMMING_LIST}:
            # Planning and reading a predecessor are context, not new completed work.
            continue
        if receipt.call.name == "save_private_draft":
            from eva.adapters.postgres.private_work_draft import draft_output
            if draft_output(receipt) is None:
                return False
            completed = True
            continue
        if receipt.call.name == "run_tool_program":
            # Pure output is never service success; each actual subreceipt is
            # rehydrated by the action adapter and judged normally above/below.
            result = output.get("program_result", {})
            if (output.get("status") != "verified"
                    or result.get("contract") != "EvaTaskToolProgram/v1"):
                return False
            if result.get("state") in {"input_not_transferable", "execution_failed"}:
                # A catalog or retained reader after a failed program cannot
                # stand in for the missing operation.
                missing_program = True
                completed = False
            elif result.get("state") != "completed":
                return False
            continue
        if receipt.call.name == "read_home_assistant_inventory":
            if output.get("status") != "verified":
                return False
            completed = True
        elif receipt.call.name == "home_assistant_request":
            if output.get("status") != "verified":
                return False
            result = output.get("result")
            if not isinstance(result, dict) or type(result.get("success")) is not bool:
                return False
            last_home_assistant_success = result["success"]
            if last_home_assistant_success:
                failed_service = False
            completed = completed or last_home_assistant_success
        elif receipt.call.name in {"list_reusable_procedures", "resolve_reusable_procedure", "designate_reusable_procedure", "run_reusable_procedure"}:
            if output.get("status") != "verified":
                return False
            output = output.get("operation_result", {})
            if output.get("contract") != "ProcedureReferenceAction/v1":
                return False
            status = output.get("status")
            if receipt.call.name == "list_reusable_procedures":
                if status != "candidates":
                    return False
            elif receipt.call.name == "designate_reusable_procedure":
                if status != "designated" or not output.get("reference"):
                    return False
                completed = True
            elif receipt.call.name == "run_reusable_procedure":
                if status not in {"execution_completed", "execution_failed"}:
                    return False
                last_procedure_success = status == "execution_completed"
                completed = completed or last_procedure_success
            elif status == "resolved":
                if not output.get("references"):
                    return False
                completed = True
            elif status != "unavailable":
                return False
        elif receipt.call.name in {PROGRAMMING_CALL, PROGRAMMING_WRITE, PROGRAMMING_START}:
            result = output.get("programming_result", {})
            if output.get("status") != "verified" or result.get("isError") is not False:
                return False
            if programming_tool_name(receipt.call) not in {
                    "start_process", "interact_with_process", "list_sessions", "list_processes"}:
                completed = True
        elif output.get("status") == "verified":
            if receipt_failures(receipt):
                failed_service = True
                completed = False
            elif archive_receipt(receipt):
                # A local page can clarify an existing receipt, never prove a new effect.
                continue
            elif not ((failed_service or missing_program) and (
                    only_discovery(receipt)
                    or catalog_receipt(receipt, receipts[:index]))):
                completed = True
                failed_service = False
        else:
            return False
    return (completed and not failed_service and last_home_assistant_success is not False
            and last_procedure_success is not False)


def interrupted_program_notice(receipts):
    """Report only what the host proved about this step, never a global absence of effects."""
    for receipt in reversed(receipts):
        if receipt.call.name != "run_tool_program":
            continue
        result = receipt.output.get("program_result", {})
        if (result.get("state") == "execution_failed" and result.get("subcalls") == 0
                and result.get("error", {}).get("code") in {"unusable_local_report", "tool_not_admitted"}
                and not completed_tool_evidence(receipts)):
            if result["error"]["code"] == "tool_not_admitted":
                return ("De gekozen route stopte vóór de eerste aanroep van een dienst. "
                        "Ik heb nog geen gecontroleerd eindresultaat voor je.")
            return ("Mijn lokale hulpmiddel viel uit vóór het een dienst aanriep. "
                    "Ik heb nog geen gecontroleerd eindresultaat voor je.")
        break
    return None

