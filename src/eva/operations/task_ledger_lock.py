"""Private cross-process transaction boundary for the legacy task ledger."""
from __future__ import annotations

from contextlib import AbstractContextManager
from pathlib import Path

from eva.operations.installer_safety import owner_only_lock


def task_ledger_mutation(path: Path) -> AbstractContextManager[None]:
    """Serialize ledger transactions across the Wizard, Core, and worker."""
    return owner_only_lock(
        path.with_name(f".{path.name}.transaction.lock"), error=RuntimeError,
        unavailable_message="Task ledger is unavailable for editing",
    )
