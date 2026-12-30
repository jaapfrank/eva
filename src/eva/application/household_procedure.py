"""Give an isolated extension's proposal to the existing household decision.

An extension supplies task data, never a decision or delivery authority.
"""
from eva.application.task_runtime import engine
from datetime import UTC, datetime

from eva.application.free_will import FreeWillDecision as FreeWillDecision, HouseholdProcedureLineage


class HouseholdProcedureContext(dict):
    """Ordinary model context with separately retained host-only provenance."""
    def __init__(self, context, lineage):
        super().__init__(context)
        if not isinstance(lineage, HouseholdProcedureLineage):
            raise ValueError('household procedure context requires host lineage')
        self.lineage = lineage


class HouseholdProvisionInactive(RuntimeError):
    """Known lifecycle denial before dispatch, not an uncertain external effect."""


class HouseholdProcedureModel:
    def __init__(self, model, proposal, *, authorize, clock=None):
        self.model, self.proposal, self.authorize = model, proposal, authorize
        self.clock = clock or (lambda: datetime.now(UTC).replace(microsecond=0))

    def __getattr__(self, name):
        return getattr(self.model, name)

    def evaluate_sensory_event(self, event, *args, **kwargs):
        return engine().procedure_evaluate(globals(), self, event, args, kwargs)
