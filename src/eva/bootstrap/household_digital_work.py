"""Reuse durable digital work with the registered household actor and HA tools."""
from datetime import UTC, timedelta
import hashlib
from uuid import NAMESPACE_URL, uuid5

from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.delegated_work import DelegatedWorkNotFound, DelegatedWorkReleaseSelector
from eva.adapters.postgres.operational_timeline import PostgresOperationalTimeline
from eva.application.conversation import ConversationConflict, ConversationTurn
from eva.application.memory_audience import HouseholdConsentReference, MemoryAudience
from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.timestamps import parse_utc_timestamp
from eva.application.task_runtime import engine as native_engine


from eva.contracts.delegated_digital_work import HOUSEHOLD_DIGITAL_CAPABILITIES as HOUSEHOLD_CAPABILITIES


class HouseholdDigitalAuthority:
    """Add the existing HA authorization to the existing household lifecycle."""
    def __init__(self, parent, profile, settings_loader):
        self.parent, self.digital_profile = parent, profile
        self._settings_loader = settings_loader
        self.validate_current()

    def __getattr__(self, name):
        return getattr(self.parent, name)

    def _current_settings(self):
        self.parent.validate_current()
        settings = self._settings_loader()
        if settings is None or not settings.api_enabled:
            raise ValueError("household digital work requires the configured HA API")
        return settings

    def validate_current(self):
        self._current_settings()

    def validate_actor(self, actor):
        settings = self._current_settings()
        if (actor not in {"household-device:" + value for value in self.policy.devices.values()}
                or hashlib.sha256(actor.encode()).hexdigest() not in settings.effect_principal_sha256_allowlist):
            raise ValueError("household digital actor lacks HA access")

    def validate_spec(self, spec):
        return self._validate_spec(spec, require_current_release=True)

    def validate_read_spec(self, spec):
        return self._validate_spec(spec, require_current_release=False)

    def _validate_spec(self, spec, *, require_current_release):
        from eva.contracts.delegated_digital_work import DelegatedHouseholdDigitalWorkSpec
        if not isinstance(spec, DelegatedHouseholdDigitalWorkSpec):
            validator = self.parent.validate_spec if require_current_release else self.parent.validate_read_spec
            return validator(spec)
        self.validate_actor(spec.origin.actor_id)
        self.validate_device(spec.origin.satellite_id, spec.origin.device_id)
        return native_engine().household_digital_spec(
            self, spec, DelegatedWorkReleaseSelector.from_spec(spec), require_current_release, HOUSEHOLD_CAPABILITIES)


def with_household_digital(parent, profile, settings_loader=None):
    if profile is None:
        return parent
    from eva.providers.runtime import load_provider_digital_settings
    loader = settings_loader or load_provider_digital_settings
    settings = loader()
    if settings is None or not settings.api_enabled:
        return parent
    return HouseholdDigitalAuthority(parent, profile, loader)


def household_source(turn):
    return native_engine().household_source(turn)


class HouseholdDigitalSourceLoader:
    def __init__(self, engine, scope, authority, *, for_task_control=False):
        self.timeline = PostgresOperationalTimeline(engine, scope)
        self.authority = authority
        self.for_task_control = for_task_control

    def __call__(self, value):
        from eva.contracts.delegated_digital_work import HouseholdWorkSource
        source = HouseholdWorkSource.model_validate(value)
        authority, p = self.authority, self.authority.policy
        if self.for_task_control:
            # A household control request may refer to work executed under another
            # admitted device's original effect grant. It grants no new effects.
            authority.validate_current()
            if source.principal_id not in {"household-device:" + device for device in p.devices.values()}:
                raise ConversationConflict("household control actor is not admitted")
        else:
            authority.validate_actor(source.principal_id)
        if ((source.tenant_id, source.installation_id, source.audience.household_id,
                source.audience.consent_operation_id) !=
                (p.tenant_id, p.installation_id, p.household_id, p.consent_operation_id)):
            raise ConversationConflict("household source scope differs")
        thread = "conversation:" + source.message_id
        self.timeline.load(thread)
        events = self.timeline.events(thread)
        if not events or events[0].event_type != "INGRESS_COMMITTED":
            raise ConversationConflict("household source ingress is absent")
        event = events[0]
        data = event.payload.get("data", {})
        turn = ConversationTurn(source.tenant_id, source.installation_id, source.principal_id,
            source.conversation_id, source.message_id, data["text"],
            event.occurred_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            MemoryAudience.household(principal_id=source.principal_id, household_id=p.household_id,
                consent_ref=HouseholdConsentReference(source.principal_id, p.household_id, p.consent_operation_id)))
        if PostgresConversationJournal._ingress_data(turn) != data:
            raise ConversationConflict("household original ingress differs")
        return turn


def admit_household_digital(service, turn, request_key, task, *, previous=None, admission_time=None,
                            household_continuation_execution_id=None, destination_satellite_id=None):
    """Use the same admission, resume receipts and delivery scope as research."""
    profile = service.digital_profile
    if profile is None:
        raise ValueError("household digital work is unavailable")
    service.validate_authority(turn)
    origin = service.origin(turn) if previous is None else previous.spec.origin
    service.server.authority.validate_actor(origin.actor_id)
    expiry = parse_utc_timestamp(service.server.authority.policy.expires_at)
    key = canonical_sha256(dict(origin=origin.to_payload(), request_key=request_key))
    if previous is None:
        if not isinstance(task, str) or not task.strip():
            raise ValueError("household digital task is required")
        grant = profile.grant().model_copy(update={"capability_ids": sorted(set(profile.capability_ids) & HOUSEHOLD_CAPABILITIES)})
        identity = dict(work_id="work:household-digital:"+str(uuid5(NAMESPACE_URL,key)), generation=1,
            parent_task_id="household:"+key, source=household_source(turn),
            source_ingress_sha256=canonical_sha256(PostgresConversationJournal._ingress_data(turn)), grant=grant)
    else:
        spec = previous.spec
        task = spec.task
        identity = dict(work_id="work:eva-resume:"+str(uuid5(service.store.scope.installation_id,
            f"{spec.work_id}:{spec.generation+1}")), generation=spec.generation+1,
            parent_task_id=spec.work_id, source=spec.source.model_dump(mode="json"),
            source_ingress_sha256=spec.source_ingress_sha256, execution_id=spec.execution_id,
            episode_id=spec.episode_id, grant=spec.grant)
    continuation = (service._request_access(previous, turn)
        if previous is not None and household_continuation_execution_id is None else
        {} if household_continuation_execution_id is None else
        {"household_continuation_execution_id": household_continuation_execution_id})
    from eva.bootstrap.scheduled_admission import scheduled_creation_time
    created = scheduled_creation_time(admission_time, turn.occurred_at,
        service.server.authority.clock,
        lambda: service.store.load(identity["work_id"], **service._owner,
            household_origin=origin, **continuation))
    spec = profile.build_spec(**identity, origin=origin.to_payload(),
        owner_principal_id=str(service._owner["owner_principal_id"]),
        principal_binding_id=str(service._owner["principal_binding_id"]), task=task,
        created_at=created, deadline=min(created+timedelta(seconds=min(profile.timeout_seconds,300)),expiry))
    title = previous.title if previous else " ".join(task.split())[:120]
    try:
        saved = service.store.load(spec.work_id, **service._owner, household_origin=origin, **continuation)
        title = saved.title
    except DelegatedWorkNotFound:
        pass
    from eva.adapters.postgres.household_work_destination import admit_with_destination
    admitted = admit_with_destination(service, turn, request_key=request_key,
        destination_satellite_id=destination_satellite_id, spec=spec, title=title,
        summary="Huisopdracht via de bestaande Home Assistant-API.", worker_role="Huisopdracht",
        retention_policy_id="retention:household-digital-work:v1",
        retention_until=min(created+timedelta(days=7),expiry), occurred_at=created,
        **continuation, **({} if previous is None else {"resumes_work_id":previous.spec.work_id}))
    return dict(created=admitted.disposition=="inserted", work=service.view(admitted.work),
        prior_outcome_unknown=previous is not None and previous.call_id is not None)
