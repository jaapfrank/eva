"""Deliver saved household work to its original HA speaker or automation once.

This is a host output adapter, not a new model tool or private speaker identity.
A service acknowledgement means offered, never proof of audible completion.
"""
import logging
import sqlalchemy as sa
import httpx2 as httpx
from eva.application.task_runtime import engine
from eva.adapters.postgres.operational_timeline import operational_events
from eva.bootstrap.household_work import pending_household_results
from eva.application.work_result_presentation import readable_work_result  # noqa: F401 - native presentation
from eva.application.work_failure_notice import FAILURE_STATES  # noqa: F401 - native presentation

_LOG = logging.getLogger(__name__)


class NativeWorkDelivery:
    def __init__(self, server, provider):
        self.server, self.provider = server, provider

    def _sessions(self):
        store = self.server.store
        with store._engine.begin() as c:
            store._scope(c)
            pending = pending_household_results(c, store, self.server.authority.clock()).subquery()
            data = operational_events.c.payload["data"]
            policy = self.server.authority.policy
            current = {name: getattr(policy, name) for name in (
                "tenant_id", "installation_id", "household_id", "consent_operation_id",
                "household_policy_sha256")}
            current["research_policy_sha256"] = self.server.authority.sha256
            device_bindings = [data["binding"].contains({"satellite_id": satellite,
                "device_id": device, "actor_id": "household-device:" + device})
                for satellite, device in policy.devices.items()]
            rows = c.execute(sa.select(operational_events.c.payload).where(
                operational_events.c.tenant_id == store.scope.tenant_id,
                operational_events.c.installation_id == store.scope.installation_id,
                operational_events.c.event_type == "HOUSEHOLD_WORK_SESSION_OPENED",
                operational_events.c.sequence == 1,
                data["native_conversation_key"].astext.is_not(None),
                data["binding"].contains(current), sa.or_(*device_bindings),
                sa.exists(sa.select(1).select_from(pending).where(
                    pending.c.spec_payload["origin"]["session_id"].astext
                    == data["binding"]["session_id"].astext,
                    pending.c.spec_payload["owner_principal_id"].astext == str(policy.owner_principal_id),
                    pending.c.spec_payload["principal_binding_id"].astext == str(policy.principal_binding_id))),
            ).order_by(operational_events.c.occurred_at, operational_events.c.thread_id)
                .limit(128)).all()
        for row in rows:
            yield row.payload["data"]["binding"]

    @staticmethod
    def _idle(client, satellite):
        response = client.get("/api/states/" + satellite)
        response.raise_for_status()
        state = response.json()
        return state.get("entity_id") == satellite and state.get("state") == "idle"

    def _explicit_tasks(self):
        from eva.adapters.postgres.household_work_destination import destination_exists
        store = self.server.store
        with store._engine.begin() as c:
            store._scope(c)
            pending = pending_household_results(c, store, self.server.authority.clock()).subquery()
            return c.execute(sa.select(pending.c.work_id).where(
                destination_exists(store.scope, pending.c.work_id))
                .order_by(pending.c.completed_at, pending.c.work_id).limit(128)).scalars().all()

    def _streaming_busy(self, satellite):
        from eva.adapters.postgres.operational_timeline import operational_checkpoints as checkpoints
        events = operational_events
        store = self.server.store
        with store._engine.begin() as c:
            store._scope(c)
            return bool(c.scalar(sa.select(sa.exists(sa.select(1).select_from(
                events.join(checkpoints, sa.and_(
                    events.c.tenant_id == checkpoints.c.tenant_id,
                    events.c.installation_id == checkpoints.c.installation_id,
                    events.c.thread_id == checkpoints.c.thread_id))).where(
                events.c.tenant_id == store.scope.tenant_id,
                events.c.installation_id == store.scope.installation_id,
                events.c.event_type == "HOUSEHOLD_WORK_SESSION_OPENED",
                events.c.sequence == 1,
                events.c.payload["data"]["binding"]["satellite_id"].astext == satellite,
                events.c.payload["data"]["native_conversation_key"].astext.is_(None),
                checkpoints.c.phase == "open",
                checkpoints.c.deadline > self.server.authority.clock())))))

    def _probe_speaker(self, client, satellite, idle_satellites):
        # A timeout must not be retried for every queued job on the same
        # device. A new delivery round constructs a fresh cache.
        idle_satellites[satellite] = False
        idle_satellites[satellite] = not self._streaming_busy(satellite) and self._idle(client, satellite)
        return idle_satellites[satellite]

    def _validated_satellite(self, service, work, work_id):
        from eva.adapters.postgres.household_work_destination import read_destination, validate_destination
        with service.store._engine.begin() as c:
            service.store._scope(c)
            return validate_destination(c, service.store.scope, self.server.authority, work.spec,
                read_destination(c, service.store.scope, work_id))["satellite_id"]

    def _attempt(self, target, idle, *, explicit):
        state = None
        post_started = False
        try:
            native = engine()
            state = native.speaker_begin(self, target, explicit, idle)
            if state is None:
                return False
            with httpx.Client(base_url=self.provider.endpoint_url.rstrip("/"),
                    headers={"Authorization": "Bearer " + self.provider.credential},
                    timeout=httpx.Timeout(30, connect=4), follow_redirects=False) as client:
                request = native.speaker_prepare(globals(), self, state, idle, client)
                if request is None:
                    return False
                path, body = request
                post_started = True
                client.post(path, json=body).raise_for_status()
            return native.speaker_finish(state, idle, True, post_started)
        except Exception:
            # Provider errors can contain credentials and private content.
            _LOG.warning("Explicit household result delivery unavailable" if explicit
                         else "Native household result delivery unavailable")
            if state is None or state.get("claim") is None:
                return False
            try:
                return native.speaker_finish(state, idle, False, post_started)
            except Exception:
                return True  # Leave the claimed lease for recovery.

    def _explicit_once(self, idle_satellites):
        return any(self._attempt(task, idle_satellites, explicit=True) for task in self._explicit_tasks())

    def run_once(self):
        self.server.authority.validate_current()
        idle = {}
        if not self._explicit_once(idle):
            for binding in self._sessions():
                if self._attempt(binding, idle, explicit=False):
                    return
