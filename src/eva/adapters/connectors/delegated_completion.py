"""Adapter-owned completion evidence for the existing participating tool routes.

Stored receipts and wire formats stay unchanged. The generic worker consumes this
result; it does not interpret provider resources, protocol payloads or readbacks.
"""
from eva.application.task_runtime import engine


def undispatched_native_status_refusal(receipt):
    return engine().undispatched_native_status_refusal(receipt)


def recoverable_read_error(receipt):
    return engine().recoverable_read_error(receipt)


def recoverable_completion_context(receipt):
    return engine().recoverable_completion_context(receipt)


def completion_capacity(remaining, receipts, response_headroom):
    return engine().completion_capacity(remaining, receipts, response_headroom)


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
    return engine().completed_tool_evidence(receipts)


def interrupted_program_notice(receipts):
    """Report only what the host proved about this step, never a global absence of effects."""
    return engine().interrupted_program_notice(receipts)
