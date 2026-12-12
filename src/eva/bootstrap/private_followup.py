"""One private, evidence-backed review on the existing idle worker."""

from datetime import UTC, datetime
import math
import os
from zoneinfo import ZoneInfo

from eva.adapters.postgres.initiative_execution import InitiativeMandateDenied
from eva.application.calm_escalation import default_attention_policy
from eva.application.free_will import SensoryDecisionWorker
from eva.application.resident_attention import _inside_quiet_hours
from eva.bootstrap.calm_escalation_runtime import is_guest_mode_active
from eva.bootstrap.native_initiative_work import admit_initiative_review
from eva.bootstrap.private_continuity import (
    private_initiative_day_context,
    private_initiative_day_context_current,
)
from eva.data_paths import core_model_provider_dir


def _clock():
    return datetime.now(UTC).replace(microsecond=0)


def private_window_open(now: datetime) -> bool:
    """Check at first startup, before dispatch, and again before delivery."""
    timezone = os.environ.get("EVA_TIMEZONE") or os.environ.get("TZ") or "Europe/Amsterdam"
    try:
        policy = default_attention_policy(timezone)
        local = now.astimezone(ZoneInfo(timezone)).time()
        if _inside_quiet_hours(local, policy.quiet_start, policy.quiet_end):
            return False
        directory = core_model_provider_dir()
        return not is_guest_mode_active(directory, directory.parent.parent)
    except (OSError, ValueError, KeyError):
        return False


def build_private_followup(*, tick, runtime, store, settings, model, memory, identity, budget,
                           clock=_clock):
    """No new timer. The heartbeat wakes a single consumer on the idle path."""
    if (store is None or budget is None or not settings.background_work_enabled
            or not settings.background_principal_id or not store.private_followups_only):
        return lambda: "idle"

    def ready():
        return not runtime()._cold_path.foreground_active and private_window_open(clock())

    def authority():
        return runtime()._initiative_authority()

    def outcomes(now, work_id=None):
        return runtime()._initiative_source_outcomes(now=now, work_id=work_id)

    worker = SensoryDecisionWorker(
        store, model, memory, identity,
        tenant_id=settings.background_tenant_id,
        installation_id=settings.background_installation_id,
        principal_id=settings.background_principal_id,
        admission_blocker=model.autonomous_admission_blocker,
        context_review_budget=budget,
        context_review_authorizer=lambda: authority().policy(),
        context_review_admission=lambda claim, now: admit_initiative_review(
            authority(), model, budget, claim, now=now),
        source_outcome_reader=outcomes,
        private_day_context_reader=lambda now: private_initiative_day_context(runtime(), now=now),
        private_day_context_revalidator=lambda context, now: private_initiative_day_context_current(
            runtime(), context, now=now),
        dispatch_ready=ready, clock=clock,
    )
    last_decision = None

    def consider():
        nonlocal last_decision
        if not tick.is_set():
            return "idle"
        tick.clear()
        now = clock()
        interval = float(os.environ.get("EVA_WILL_MIN_INTERVAL_SECONDS", "2700"))
        if (not math.isfinite(interval) or interval < 0
                or last_decision is not None and (now - last_decision).total_seconds() < interval
                or not ready() or model.autonomous_admission_blocker() is not None
                or model.credential_status().ready is not True):
            return "idle"
        # Verify the current owner, revision and revocation before reading even
        # retained work. Rechecked by the scheduler, worker and delivery guard.
        try:
            authority().policy()
        except InitiativeMandateDenied:
            return "idle"
        result = store.schedule_context_review(now=now, source_outcomes=outcomes(now))
        if result == "mandate_unavailable" or not ready():
            return "idle"
        # 'idle' can mean a previously deferred claim still owns this source.
        result = worker.run_once(now=clock())
        if result not in {"idle", "deferred", "cancelled", "waiting_for_model_access"}:
            last_decision = clock()
        return result

    return consider
