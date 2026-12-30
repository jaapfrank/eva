"""Adapter-owned completion evidence for the existing participating tool routes.

Stored receipts and wire formats stay unchanged. The generic worker consumes this
result; it does not interpret provider resources, protocol payloads or readbacks.
"""
from eva.application.tool_discovery import archive_receipt, catalog_receipt
from eva.application.task_runtime import engine


def undispatched_native_status_refusal(receipt):
    return engine().completion_status_refusal(receipt)


def recoverable_read_error(receipt):
    return engine().completion_read_error(receipt)


def recoverable_completion_context(receipt):
    return engine().completion_recoverable(receipt)


def completion_capacity(remaining, receipts, response_headroom):
    return engine().completion_capacity(remaining, receipts, response_headroom)


def catalog_after_failed_read(receipts, *, include_failed_alternatives=False):
    return engine().completion_catalog(receipts, include_failed_alternatives)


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
    return engine().completion_unresolved(receipts)


def completed_tool_evidence(receipts):
    return engine().completed_tool_evidence(receipts)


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

