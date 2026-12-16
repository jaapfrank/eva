"""One private, evidence-backed review on the existing idle worker."""

from datetime import UTC, datetime, timedelta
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
    private_day_exchange_reply,
    private_initiative_day_context,
    private_initiative_day_context_current,
)
from eva.contracts.canonical_json import canonical_json_bytes
from eva.contracts.timestamps import parse_utc_timestamp
from eva.data_paths import core_model_provider_dir


def _clock():
    return datetime.now(UTC).replace(microsecond=0)


def _timezone():
    return os.environ.get("EVA_TIMEZONE") or os.environ.get("TZ") or "Europe/Amsterdam"


class PrivateExchangeSource:
    """Bind one newly completed owner exchange without persisting its text."""

    def __init__(self, runtime):
        self._runtime = runtime

    @staticmethod
    def local_date(now):
        try:
            after = parse_utc_timestamp(os.environ.get("EVA_PRIVATE_FOLLOWUP_AFTER_UTC", ""))
            if now - after > timedelta(minutes=20):
                return now.astimezone(ZoneInfo(_timezone())).date().isoformat()
        except (ValueError, KeyError):
            pass
        return None

    def current(self, now):
        today = self.local_date(now)
        if today is None:
            return None
        runtime = self._runtime()
        view = private_initiative_day_context(runtime, now=now)
        if view.get("available") is not True or not view["sources"]:
            return None
        # Always inspect the newest exchange. Never fall back to an older
        # conversation while another one is active or still settling.
        item = view["sources"][0]
        try:
            stamp = parse_utc_timestamp(item["occurred_at"])
            after = parse_utc_timestamp(os.environ.get("EVA_PRIVATE_FOLLOWUP_AFTER_UTC", ""))
            if (stamp <= after or not timedelta(minutes=20) <= now - stamp <= timedelta(hours=6)
                    or stamp.astimezone(ZoneInfo(_timezone())).date().isoformat() != today
                    or not item["text"].strip()):
                return None
        except (TypeError, ValueError, KeyError):
            return None
        from eva.application.telegram_ingress import private_response_kind
        if not item.get("truncated") and private_response_kind(item["text"]):
            return None
        reply = private_day_exchange_reply(runtime, item, now=now)
        if reply is None:
            return None
        try:
            completed = parse_utc_timestamp(reply.generated_at)
        except (ValueError, TypeError):
            return None
        if not stamp <= completed <= now - timedelta(minutes=20):
            return None
        exchange = {**item, "reply_text": reply.text[:450], "reply_truncated": len(reply.text) > 450,
            "reply_classification": "unconfirmed_model_output_not_delivery_proof"}
        selected = {**view, "sources": [exchange],
                    "truncated": view["truncated"] or len(view["sources"]) > 1}
        if len(canonical_json_bytes(selected)) > 4096:
            return None
        from eva.bootstrap.family_life import exchange_hash
        binding = {"local_date": today, "source_sha256": exchange_hash(item, reply)}
        return binding, selected


def guest_present():
    directory = core_model_provider_dir()
    return is_guest_mode_active(directory, directory.parent.parent)


def private_window_open(now: datetime) -> bool:
    """Check at first startup, before dispatch, and again before delivery."""
    timezone = _timezone()
    try:
        policy = default_attention_policy(timezone)
        local = now.astimezone(ZoneInfo(timezone)).time()
        if _inside_quiet_hours(local, policy.quiet_start, policy.quiet_end):
            return False
        return not guest_present()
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
    from eva.bootstrap.company_pulse import CompanyPulse
    business = CompanyPulse()
    last_decision = None

    def consider():
        nonlocal last_decision
        if not tick.is_set():
            return "idle"
        tick.clear()
        now = clock()
        if not runtime()._cold_path.foreground_active:
            business.consider(runtime(), now, lambda: authority().policy())
        interval = float(os.environ.get("EVA_WILL_MIN_INTERVAL_SECONDS", "2700"))
        if (not math.isfinite(interval) or interval < 0
                or not ready() or model.autonomous_admission_blocker() is not None
                or model.credential_status().ready is not True):
            return "idle"
        # Verify the current owner, revision and revocation before reading even
        # retained work. Rechecked by the scheduler, worker and delivery guard.
        try:
            authority().policy()
        except InitiativeMandateDenied:
            return "idle"
        store.refresh_private_family(now)
        if not ready():
            return "idle"
        # A previous thought must not throttle an unrelated personal exchange.
        # Keep the host interval for other autonomous sources.
        personal_only = last_decision is not None and (now - last_decision).total_seconds() < interval
        result = store.schedule_context_review(now=now, source_outcomes=outcomes(now),
                                               exchanges_only=personal_only)
        if result == "mandate_unavailable" or not ready():
            return "idle"
        # 'idle' can mean a previously deferred claim still owns this source.
        result = worker.run_once(now=clock())
        if result not in {"idle", "deferred", "cancelled", "waiting_for_model_access"}:
            last_decision = clock()
        return result

    return consider
