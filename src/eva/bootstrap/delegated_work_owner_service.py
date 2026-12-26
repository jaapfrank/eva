"""One private owner service shared by chat tools and legacy Telegram commands."""
from __future__ import annotations

from eva.adapters.postgres.work_source_retention import WorkSourceUnavailable

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, UUID, uuid5
from typing import TYPE_CHECKING, TypedDict

if TYPE_CHECKING:
    from eva.application.delegated_work_delivery import PrivateWorkDestination

from eva.application.work_result_presentation import work_failure_description
from eva.application.work_failure_notice import checked_explanation

from eva.adapters.postgres.delegated_work import (
    DelegatedWorkConflict, DelegatedWorkNotFound, DelegatedWorkNotResumable,
    PostgresDelegatedWorkStore,
    StoredDelegatedWork,
)
from eva.adapters.postgres.operational_timeline import TimelineScope, external_timeline_scope
from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.application.conversation import ConversationTurn, ConversationActionInputRejected
from eva.bootstrap.delegated_work_provider import build_unadmitted_delegated_work_spec
from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.delegated_work import DelegatedResearchSpec, PublicResearchRequest
from eva.contracts.delegated_digital_work import DelegatedDigitalWorkSpec, DelegatedInitiativeDigitalWorkSpec
from eva.adapters.postgres.owner_result_mail import mail_options, mail_status
from eva.contracts.timestamps import parse_utc_timestamp


class _OwnerBinding(TypedDict):
    owner_principal_id: UUID
    principal_binding_id: UUID


class DelegatedWorkOwnerService:
    def __init__(self, store: PostgresDelegatedWorkStore, *, owner_principal_id: UUID,
                 principal_binding_id: UUID, clock: Callable[[], datetime] | None = None,
                 conversation_scope: TimelineScope | None = None,
                 private_bridge_principal_loader: Callable[[], str | None] | None = None,
                 delivery_destination_loader: Callable[[ConversationTurn], PrivateWorkDestination | None] | None = None,
                 delivery_status_loader: Callable[[str], str] | None = None,
                 research_profile=None, digital_profile=None):
        self.store = store
        self.research_profile = research_profile
        self.digital_profile = digital_profile
        self.watch_source: object | None = None
        # Runtime binds the conversation namespace separately from storage authority.
        self.conversation_scope = conversation_scope or store.scope
        self.owner_principal_id = owner_principal_id
        self.principal_binding_id = principal_binding_id
        self._private_bridge_principal_loader = private_bridge_principal_loader
        self._delivery_destination_loader = delivery_destination_loader
        self._delivery_status_loader = delivery_status_loader
        self._clock = clock or (lambda: datetime.now(UTC).replace(microsecond=0))
        store.validate_admission_authority(owner_principal_id=owner_principal_id,
                                           principal_binding_id=principal_binding_id)

    def available_for(self, turn: ConversationTurn) -> bool:
        """Structural owner gate; each store operation revalidates current authority."""
        if (turn.audience.kind != "private_person"
                or turn.audience.principal_id != turn.principal_id):
            return False
        if turn.principal_id != str(self.owner_principal_id):
            # Keep the original Telegram conversation/memory identity. Only the
            # current trusted binding can associate it with this durable owner.
            if self._private_bridge_principal_loader is None:
                return False
            try:
                alias = self._private_bridge_principal_loader()
            except (OSError, ValueError, RuntimeError):
                return False
            if alias is None or turn.principal_id != alias:
                return False
        return external_timeline_scope(turn.tenant_id, turn.installation_id,
                                       "delegated owner scope is required") == self.conversation_scope

    def validate_authority(self, turn: ConversationTurn) -> None:
        """Recheck the current binding before returning even a saved action receipt."""
        if not self.available_for(turn):
            raise DelegatedWorkConflict("delegated work requires its private owner scope")
        self.store.validate_admission_authority(**self._owner)

    def admission_identity(self, turn: ConversationTurn, request_key: str) -> UUID:
        # Legacy chat keys already contain exact scope/owner/ingress identity.
        # General action keys gain those same boundaries before deriving an ID.
        legacy_key = self.command_key(turn)
        key = legacy_key if request_key == legacy_key else canonical_sha256({
            "tenant": turn.tenant_id, "installation": turn.installation_id,
            "owner": turn.principal_id, "conversation": turn.conversation_id,
            "message": turn.message_id, "request": request_key,
        })
        return uuid5(NAMESPACE_URL, key)

    def now(self) -> datetime:
        value = self._clock()
        if value.tzinfo is None or value.utcoffset() is None or value.microsecond:
            raise RuntimeError("delegated owner clock must use aware whole seconds")
        return value.astimezone(UTC)

    @property
    def _owner(self) -> _OwnerBinding:
        return {"owner_principal_id": self.owner_principal_id,
                "principal_binding_id": self.principal_binding_id}

    def execute(self, operation: str, turn: ConversationTurn, *, task: str | None = None,
                work_id: str | None = None, request_key: str, research: dict | None = None,
                intent_id: str | None = None, feedback: str | None = None,
                schedule: dict | None = None, schedule_id: str | None = None,
                search: dict | None = None, revision: dict | None = None, prior_work_id: str | None = None) -> dict:
        try:
            return self._execute(operation, turn, task=task, work_id=work_id, request_key=request_key, research=research, intent_id=intent_id, feedback=feedback, schedule=schedule, schedule_id=schedule_id, search=search, revision=revision, prior_work_id=prior_work_id)
        except WorkSourceUnavailable:
            return {"contract": "EvaDelegatedWorkOwnerResult/v1", "operation": operation,
                    "status": "source_unavailable", "source_unavailable": True, "created": False,
                    "work": None, "guidance": "De oorspronkelijke bron van deze oude taak is niet meer beschikbaar. "
                    "Er is geen nieuwe poging gestart. De bewaarde taakgegevens blijven ongewijzigd; "
                    "voor verder werk is een nieuwe expliciete opdracht nodig."}
        except DelegatedWorkNotFound:
            return {"contract": "EvaDelegatedWorkOwnerResult/v1", "operation": operation,
                    "status": "not_found", "work": None,
                    "guidance": "Deze taak is niet gevonden binnen jouw eigen werkoverzicht."}
        except DelegatedWorkNotResumable as error:
            return {"contract": "EvaDelegatedWorkOwnerResult/v1", "operation": operation,
                    "status": "not_resumable", "work": self._view(error.work, turn=turn),
                    "guidance": "De taak is nog actief of al geslaagd. Er is geen nieuwe poging ingepland."}

    def _execute(self, operation: str, turn: ConversationTurn, *, task: str | None,
                 work_id: str | None, request_key: str, research: dict | None = None,
                 intent_id: str | None = None, feedback: str | None = None,
                 schedule: dict | None = None, schedule_id: str | None = None,
                 admission_time: datetime | None = None, search: dict | None = None,
                 revision: dict | None = None, prior_work_id: str | None = None,
                 corrected_stop_resume: bool = False, recurring: bool = False) -> dict:
        isolated_digital = operation == "independent_digital"
        codex = operation == "bound_codex"
        if isolated_digital or codex:
            operation = "digital"
        if not self.available_for(turn):
            raise DelegatedWorkConflict("delegated work requires its private owner scope")
        prior_research = None
        if prior_work_id is not None:
            if operation not in {"research", "digital"} or not isinstance(prior_work_id, str) or not 1 <= len(prior_work_id) <= 240:
                raise ValueError("invalid prior work")
            self.validate_authority(turn)
            predecessor = self.store.load(prior_work_id, **self._owner)
            if operation == "research":
                prior_research = predecessor
                if (not isinstance(predecessor.spec, DelegatedResearchSpec)
                        or (predecessor.state in {"admitted", "call_started"}
                            and predecessor.stop_requested_at is None)
                        or predecessor.retention_until <= self.now()):
                    raise ValueError("research follow-up requires a finished attempt or a recorded stop")
            elif (type(predecessor.spec) is not DelegatedDigitalWorkSpec
                    or predecessor.state not in {"failed", "ambiguous", "succeeded"}
                    or predecessor.stop_requested_at is not None
                    or predecessor.retention_until <= self.now()
                    or any(getattr(predecessor.spec.source, key) != getattr(turn, key)
                           for key in ("tenant_id", "installation_id", "principal_id", "conversation_id"))):
                raise ValueError("package follow-up requires retained work in the same private conversation")
        from eva.adapters.postgres.scheduled_work import ScheduledOwnerWork
        from eva.contracts.delegated_digital_work import CODEX_SESSION
        if operation in {"revise_digital", "schedule_resume"}:
            payload = revision if operation == "revise_digital" else schedule
            if isinstance(payload, dict) and isinstance(payload.get("work_id"), str):
                self.validate_authority(turn)
                target = self.store.load(payload["work_id"], **self._owner)
                if CODEX_SESSION in target.spec.grant.capability_ids:
                    return {"status": "not_resumable", "work": self._view(target, turn=turn),
                            "guidance": "Vraag me privé in welk Codex-gesprek ik verder moet werken."}
        if operation == "revise_digital":
            if (any(value is not None for value in (task, work_id, research, intent_id, feedback, schedule, schedule_id, search))
                    or not isinstance(revision, dict) or set(revision) != {"work_id", "instruction"}
                    or not isinstance(revision["instruction"], str)
                    or not 1 <= len(revision["instruction"].strip()) <= 2000):
                raise ValueError("digital correction requires a work ID and instruction")
            self.validate_authority(turn)
            previous = self.store.load(revision["work_id"], **self._owner)
            if not isinstance(previous.spec, DelegatedDigitalWorkSpec):
                return {"status": "not_digital", "guidance": "Deze bijsturing geldt voor digitale opdrachten. Stop ander werk gericht en neem de gewijzigde opdracht opnieuw aan via de passende route."}
            from eva.bootstrap.household_work_corrections import revise_digital_work
            return revise_digital_work(self.store, previous,
                instruction=revision["instruction"], request_key=request_key, clock=self.now,
                load_work=lambda identifier: self.store.load(identifier, **self._owner),
                stop_work=lambda identifier, now: self.store.request_stop(
                    identifier, **self._owner, now=now),
                schedule_resume=lambda work, recorded: ScheduledOwnerWork(self).schedule(
                    turn, request_key=request_key,
                    request={"work_id": work.spec.work_id,
                             "run_at": recorded.isoformat().replace("+00:00", "Z")},
                    resume=True, wait_for_stop=True))
        if revision is not None:
            raise ValueError("correction arguments require their own operation")
        if operation in {"schedule_digital", "schedule_resume", "schedule_list", "schedule_cancel", "schedule_cancel_chain"}:
            if any(value is not None for value in (task, work_id, research, intent_id, feedback, search)):
                raise ValueError("schedule operation has unrelated arguments")
            self.validate_authority(turn)
            scheduler = ScheduledOwnerWork(self)
            if operation in {"schedule_digital", "schedule_resume"}:
                if schedule_id is not None:
                    raise ValueError("new schedule cannot have an existing ID")
                return scheduler.schedule(turn, request_key=request_key, request=schedule,
                                          resume=operation == "schedule_resume")
            if schedule is not None:
                raise ValueError("schedule control does not accept a new task")
            if operation == "schedule_cancel_chain":
                return scheduler.cancel_chain(schedule_id)
            if operation == "schedule_cancel":
                return scheduler.cancel(schedule_id)
            if schedule_id is not None:
                raise ValueError("schedule list does not accept an ID")
            return scheduler.list()
        if schedule is not None or schedule_id is not None:
            raise ValueError("schedule arguments require a schedule operation")
        if search is not None and operation != "search":
            raise ValueError("search arguments require their own operation")
        if operation not in {"stop_related", "related", "start", "research", "digital", "list", "search", "get", "result", "stop", "resume",
                             "initiative_list", "initiative_result", "initiative_stop", "initiative_feedback"}:
            raise ValueError("delegated work operation is invalid")
        if not isinstance(request_key, str) or not 1 <= len(request_key) <= 2048:
            raise ValueError("delegated work request key is required")
        if operation in {"initiative_list", "initiative_result", "initiative_stop", "initiative_feedback"}:
            if task is not None or work_id is not None or research is not None:
                raise ValueError("initiative operations do not accept task arguments")
            self.validate_authority(turn)
            initiatives = self._initiative_store(turn)
            if operation != "initiative_feedback" and feedback is not None:
                raise ValueError("feedback requires its explicit operation")
            if operation == "initiative_list":
                if intent_id is not None:
                    raise ValueError("initiative listing does not accept an intent id")
                return initiatives.page(now=self.now(), limit=8)
            if not isinstance(intent_id, str) or not intent_id:
                raise ValueError("initiative result requires an intent id")
            if operation in {"initiative_stop", "initiative_feedback"}:
                try:
                    return (initiatives.stop(intent_id, now=self.now())
                            if operation == "initiative_stop" else
                            initiatives.feedback(intent_id, feedback, now=self.now(),
                                                 request_key=request_key))
                except LookupError:
                    return {"status": "unavailable", "intent_id": intent_id,
                            "guidance": "Dit initiatief is niet beschikbaar; er is niets gewijzigd."}
            try:
                artifact = initiatives.artifact(intent_id, now=self.now())
            except LookupError:
                return {"contract": "EvaOwnerInitiativeResult/v1", "intent_id": intent_id,
                        "status": "unavailable", "artifact": None,
                        "guidance": "Geen opgeslagen resultaat beschikbaar voor dit initiatief."}
            self.validate_authority(turn)
            return {"contract": "EvaOwnerInitiativeResult/v1", "intent_id": intent_id,
                    "status": "stored", "artifact": artifact,
                    "independently_verified": False}
        if intent_id is not None or feedback is not None:
            raise ValueError("initiative arguments require an initiative operation")
        if operation == "research":
            if self.research_profile is None or task is not None or work_id is not None:
                raise DelegatedWorkConflict("public background research is not composed")
            public = PublicResearchRequest.model_validate(research)
            task = public.question
        elif research is not None:
            raise ValueError("research arguments require their explicit operation")
        if operation == "digital" and self.digital_profile is None:
            raise DelegatedWorkConflict("digital background work is not composed")
        response = {"contract": "EvaDelegatedWorkOwnerResult/v1", "operation": operation}
        if operation == "search":
            if (task is not None or work_id is not None or not isinstance(search, dict)
                    or not {"query"} <= set(search) <= {"query", "before_work_id"}):
                raise ValueError("work search fields differ")
            # Reject malformed search values before calling storage. The conversation
            # can repair input once without replaying an admitted side effect.
            query = search["query"]
            cursor = search.get("before_work_id")
            invalid = []
            if not isinstance(query, str) or not 1 <= len(query.strip()) <= 200:
                invalid.append("search.query")
            if cursor is not None and (
                    not isinstance(cursor, str) or not 1 <= len(cursor) <= 240):
                invalid.append("search.before_work_id")
            if invalid:
                raise ConversationActionInputRejected(tuple(invalid), prompt=
                    "De zoekinvoer is ongeldig. Gebruik een zoekterm van 1 tot 200 tekens "
                    "en laat before_work_id weg bij de eerste zoekpagina.")
            try:
                rows = self.store.list_owned(**self._owner, limit=21, query=query,
                                             before_work_id=cursor)
            except ValueError as error:
                # Only the documented missing-cursor rejection is recoverable here.
                # Never mask authority, storage integrity or unexpected failures.
                if cursor is None or str(error) != "work search cursor is unavailable for this owner":
                    raise
                raise ConversationActionInputRejected(("search.before_work_id",), prompt=
                    "De zoekcursor is niet beschikbaar. Zoek opnieuw zonder before_work_id; "
                    "gebruik voor volgende pagina's alleen de teruggegeven next_before_work_id.") from None
            return {**response, "query": search["query"].strip(),
                    "jobs": [self._view(row, include_result=False, turn=turn) for row in rows[:20]],
                    "truncated": len(rows) > 20,
                    "next_before_work_id": rows[19].spec.work_id if len(rows) > 20 else None,
                    "planning": ScheduledOwnerWork(self).list(),
                    "search_scope": "stored_private_titles_tasks_results"}
        if operation == "stop_related":
            if task is not None or research is not None or not isinstance(work_id, str) or not work_id:
                raise ValueError("related stop requires one work ID")
            self.validate_authority(turn)
            from eva.application.related_work import stop_related_work
            result = stop_related_work(work_id,
                inspect=lambda identifier: self.execute("related", turn,
                    work_id=identifier, request_key=request_key),
                stop=lambda identifier: self.execute("stop", turn,
                    work_id=identifier, request_key=request_key),
                cancel_schedule=ScheduledOwnerWork(self).cancel_chain)
            return {**response, **result, "operation": operation}
        if operation == "related":
            if task is not None or not isinstance(work_id, str) or not work_id:
                raise ValueError("related work requires one work ID")
            self.validate_authority(turn)
            from eva.application.related_work import related_work
            scheduled = ScheduledOwnerWork(self)
            planning_limited = False
            def connected(parents):
                nonlocal planning_limited
                rows = {row.spec.work_id: row for row in
                        self.store.list_owned(**self._owner, parent_ids=parents, limit=65)}
                planning = scheduled.related(parents)
                planning_limited = planning_limited or planning["truncated"]
                for identifier in planning["linked_work_ids"]:
                    if identifier in parents or identifier in rows:
                        continue
                    if len(rows) >= 65:
                        planning_limited = True
                        break
                    try:
                        rows[identifier] = self.store.load(identifier, **self._owner)
                    except DelegatedWorkNotFound:
                        planning_limited = True
                return tuple(rows.values())
            result = related_work(work_id,
                load=lambda identifier: self.store.load(identifier, **self._owner),
                children=connected,
                render=lambda row: self._view(row, include_result=False, turn=turn),
                missing=DelegatedWorkNotFound)
            planning = scheduled.related(tuple(job["work_id"] for job in result["jobs"]))
            planning.pop("linked_work_ids")
            result["truncated"] = result["truncated"] or planning_limited or planning["truncated"]
            return {**response, **result, "planning": planning}
        if operation == "list":
            if task is not None or work_id is not None:
                raise ValueError("list does not accept task or work id")
            rows = self.store.list_owned(**self._owner, limit=21, active_first=True)
            return {**response, "jobs": [self._view(row, include_result=False, turn=turn) for row in rows[:20]],
                    "truncated": len(rows) > 20,
                    "planning": ScheduledOwnerWork(self).list()}
        if operation in {"start", "research", "digital"}:
            if work_id is not None or not isinstance(task, str) or not task.strip():
                raise ValueError("start requires one task")
            task = task.strip()
            if len(task.encode("utf-8")) > 16384:
                raise ValueError("delegated task exceeds its existing contract bound")
            identity = self.admission_identity(turn, request_key)
            from eva.bootstrap.scheduled_admission import scheduled_creation_time
            created = scheduled_creation_time(admission_time, turn.occurred_at, self.now,
                lambda: self.store.load("work:eva-chat:" + str(identity), **self._owner))
            builder = (self.digital_profile.build_spec if operation == "digital" else
                       build_unadmitted_delegated_work_spec if operation == "start"
                       else self.research_profile.build_spec)
            digital_source = ({"source": {
                "tenant_id": turn.tenant_id, "installation_id": turn.installation_id,
                "principal_id": turn.principal_id, "conversation_id": turn.conversation_id,
                "message_id": turn.message_id,
                "audience": {"kind": "private_person", "principal_id": turn.principal_id}},
                "source_ingress_sha256": canonical_sha256(PostgresConversationJournal._ingress_data(turn))}
                if operation == "digital" else {})
            if codex:
                if (self.digital_profile is None or prior_work_id is not None
                        or CODEX_SESSION not in self.digital_profile.capability_ids):
                    raise ValueError("Codex handoff is not configured")
                digital_source["grant"] = self.digital_profile.grant().model_copy(
                    update={"capability_ids": [CODEX_SESSION]})
            if isolated_digital:
                from eva.application.independent_work import ISOLATED
                if self.digital_profile is None or prior_work_id is not None:
                    raise ValueError("independent work requires an active profile and no predecessor")
                grant = self.digital_profile.grant()
                digital_source["grant"] = grant.model_copy(update={
                    "capability_ids": [name for name in grant.capability_ids if name in ISOLATED]})
            spec = builder(
                **({"research": public.to_payload()} if operation == "research" else {}),
                **digital_source,
                work_id="work:eva-chat:" + str(identity),
                episode_id=str(uuid5(NAMESPACE_URL, ":".join((
                    "delegated-private-context-v1", turn.tenant_id, turn.installation_id,
                    turn.principal_id, turn.conversation_id)))),
                generation=1, parent_task_id=prior_work_id or "chat:" + str(identity),
                owner_principal_id=str(self.owner_principal_id),
                principal_binding_id=str(self.principal_binding_id), task=task,
                created_at=created, deadline=created + timedelta(
                    seconds=self.digital_profile.timeout_seconds if operation == "digital" else 300),
            )
            title = " ".join((public.title if operation == "research" else task).split())[:120]
            if codex:
                title = task.splitlines()[0][:120]
            try:
                previous = self.store.load(spec.work_id, **self._owner)
            except DelegatedWorkNotFound:
                pass
            else:
                # Preserve immutable presentation metadata on legacy replay.
                # Admission still checks the full incoming specification.
                title = previous.title
            from contextlib import nullcontext
            from eva.adapters.postgres.work_source_retention import retained_source_guard
            with (retained_source_guard(self, spec, supplied_turn=turn) if operation == "digital" else nullcontext()):
                admission = self.store.admit(
                    spec=spec, title=title,
                    summary=("Eva voert de digitale opdracht uit met de toegestane hulpmiddelen."
                             if operation == "digital" else "Een afgeschermde onderzoeker werkt aan de gegeven opdracht."),
                    worker_role="Digitale taak" if operation == "digital" else "Onderzoek",
                    retention_policy_id="retention:delegated-work:v1",
                    retention_until=created + timedelta(days=7), occurred_at=created,
                    **self._delivery_arguments(turn), **({} if recurring else mail_options(self, spec, turn)),
                )
            return {**response, "created": admission.disposition == "inserted", "work": self._view(admission.work, turn=turn)}
        if task is not None or not isinstance(work_id, str) or not work_id:
            raise ValueError("delegated work operation requires its work id")
        if operation == "stop":
            work = self.store.request_stop(work_id, **self._owner, now=self.now())
            return {**response, "work": self._view(work, turn=turn)}
        previous = self.store.load(work_id, **self._owner)
        if operation in {"get", "result"}:
            return {**response, "work": self._view(previous, turn=turn)}
        if CODEX_SESSION in previous.spec.grant.capability_ids:
            return {**response, "status": "not_resumable", "work": self._view(previous, turn=turn),
                    "guidance": "Vraag me privé in welk Codex-gesprek ik verder moet werken."}
        next_id = "work:eva-resume:" + str(uuid5(
            self.store.scope.installation_id,
            f"{previous.spec.work_id}:{previous.spec.generation + 1}",
        ))
        reconciliation = None
        corrected_stop = False
        if (corrected_stop_resume and operation == "resume"
                and type(previous.spec) is DelegatedDigitalWorkSpec
                and previous.state == "stopped" and previous.stop_requested_at is not None
                and previous.lease_owner is None and previous.lease_expires_at is None):
            from eva.adapters.postgres.work_corrections import work_corrections
            corrected_stop = any(item.get("work_id") == previous.spec.work_id
                                 for item in work_corrections(self.store._engine, previous.spec))
        # A private digital call can have external effects even when model usage
        # was measured. Preserve uncertainty and report any existing generation.
        # Native initiative and household continuations retain their own contracts.
        if (type(previous.spec) is DelegatedDigitalWorkSpec
                and not corrected_stop
                and (previous.state in {"call_started", "ambiguous"}
                     or (previous.state == "stopped" and previous.call_id is not None))):
            try:
                existing = self.store.load(next_id, **self._owner)
            except DelegatedWorkNotFound:
                existing = None
            from eva.adapters.postgres.work_corrections import is_legacy_model_refusal
            if existing is None and is_legacy_model_refusal(previous):
                from eva.adapters.postgres.work_corrections import reconcile_legacy_model_refusal
                from eva.adapters.connectors.programming_workspace import configured_programming_workspace
                from eva.adapters.postgres.work_source_retention import retained_source_guard
                with retained_source_guard(self, previous.spec) as original:
                    pass
                programming = configured_programming_workspace()
                reconciliation = reconcile_legacy_model_refusal(self.store._engine, previous,
                    original, now=self.now(), close_session=(programming.close if programming else lambda key: None))
                self.validate_authority(turn)
                if self.store.load(work_id, **self._owner) != previous:
                    raise DelegatedWorkConflict("work changed during model refusal reconciliation")
            from eva.adapters.postgres.work_corrections import is_local_host_rejection, reconcile_local_host_rejection
            if existing is None and is_local_host_rejection(previous):
                from eva.adapters.connectors.component_evaluation import configured_component_evaluator
                from eva.adapters.connectors.programming_workspace import configured_programming_workspace
                from eva.adapters.postgres.work_source_retention import retained_source_guard
                with retained_source_guard(self, previous.spec) as original:
                    pass
                evaluator, programming = configured_component_evaluator(), configured_programming_workspace()
                if callable(getattr(evaluator, 'owned_package_no_dispatch', None)) and programming is not None:
                    reconciliation = reconcile_local_host_rejection(self.store._engine, previous, original,
                        now=self.now(), close_session=programming.close,
                        read_host_proof=evaluator.owned_package_no_dispatch, queue_scope=self.store.scope)
                    self.validate_authority(turn)
                    if self.store.load(work_id, **self._owner) != previous:
                        raise DelegatedWorkConflict('work changed during host rejection reconciliation')
            if (operation == "resume" and previous.state == "stopped"
                    and admission_time is None and not corrected_stop_resume):
                from eva.bootstrap.verified_read_resume import reconcile_stopped_reads
                reconciliation = reconcile_stopped_reads(self, previous)
                if reconciliation is not None:
                    self.validate_authority(turn)
                    if self.store.load(work_id, **self._owner) != previous:
                        raise DelegatedWorkConflict("work changed during read verification")
            if reconciliation is None:
                return {**response, "status": "not_resumable", "created": False,
                        "prior_outcome_unknown": True, "previous": self._view(previous, turn=turn),
                        "work": None if existing is None else self._view(existing, turn=turn),
                        "guidance": ("Er is al een hervatting. Bekijk de voortgang van die opdracht. "
                            "De eerdere uitvoering heeft een onzekere uitkomst. Er is geen extra poging gestart." if existing is not None else
                            "De eerdere uitvoering heeft een onzekere uitkomst. Controleer "
                            "eerst wat werkelijk is gebeurd; dit verzoek start geen nieuwe poging.")}
        from eva.bootstrap.scheduled_admission import scheduled_creation_time
        created = scheduled_creation_time(admission_time, turn.occurred_at, self.now,
            lambda: self.store.load(next_id, **self._owner))
        if isinstance(previous.spec, DelegatedInitiativeDigitalWorkSpec):
            self.validate_authority(turn)
            from eva.bootstrap.native_initiative_work import resume_native_initiative
            admission = resume_native_initiative(self, previous, created=created,
                recovery_conversation_id=turn.conversation_id, recovery_message_id=turn.message_id,
                recovery_ingress_sha256=canonical_sha256(PostgresConversationJournal._ingress_data(turn)))
            return {**response, "created": admission.disposition == "inserted",
                "previous": self._view(previous, turn=turn), "work": self._view(admission.work, turn=turn),
                "prior_outcome_unknown": False,
                "recovery": {"kind": "explicit_private_owner_native_resume",
                    "original_intent_id": previous.spec.origin.intent_id,
                    "original_work_id": previous.spec.execution_id,
                    "spontaneous_admission": False},
                "guidance": "Hervat op uitdrukkelijk eigenaar- of operatorverzoek; het oorspronkelijke initiatief blijft van Eva. Eerdere mislukking en verbruik blijven bewaard."}
        is_research = isinstance(previous.spec, DelegatedResearchSpec)
        is_digital = isinstance(previous.spec, DelegatedDigitalWorkSpec)
        if is_research and self.research_profile is None:
            raise DelegatedWorkConflict("research resume requires its configured profile")
        if is_digital and self.digital_profile is None:
            raise DelegatedWorkConflict("digital work resume requires its configured profile")
        builder = (self.digital_profile.build_spec if is_digital else
                   self.research_profile.build_spec if is_research else build_unadmitted_delegated_work_spec)
        spec = builder(
            **({"research": previous.spec.research.to_payload()} if is_research else {}),
            **({"source": previous.spec.source.model_dump(mode="json"),
                "source_ingress_sha256": previous.spec.source_ingress_sha256,
                "execution_id": previous.spec.execution_id,
                "grant": previous.spec.grant} if is_digital else {}),
            work_id=next_id, episode_id=previous.spec.episode_id,
            generation=previous.spec.generation + 1, parent_task_id=previous.spec.work_id,
            owner_principal_id=str(self.owner_principal_id),
            principal_binding_id=str(self.principal_binding_id), task=previous.spec.task,
            created_at=created, deadline=created + timedelta(
                seconds=self.digital_profile.timeout_seconds if is_digital else 300),
        )
        from contextlib import nullcontext
        from eva.adapters.postgres.work_source_retention import retained_source_guard
        with (retained_source_guard(self, spec) if type(spec) is DelegatedDigitalWorkSpec else nullcontext()):
            admission = self.store.admit(
                spec=spec, title=previous.title, summary=previous.summary,
                worker_role=previous.worker_role, retention_policy_id=previous.retention_policy_id,
                retention_until=max(previous.retention_until, created + timedelta(days=7)),
                occurred_at=created, resumes_work_id=previous.spec.work_id,
                **self._delivery_arguments(turn),
            )
        return {**response, "created": admission.disposition == "inserted",
                "previous": self._view(previous, turn=turn), "work": self._view(admission.work, turn=turn),
                **({"recovery": reconciliation} if reconciliation is not None else {}),
                "prior_outcome_unknown": (reconciliation is None and (previous.state in {"call_started", "ambiguous"}
                    or (previous.state == "stopped" and previous.call_id is not None
                        and (corrected_stop or previous.usage is None or previous.usage.measurement != "measured"
                             or previous.usage.completed_model_responses != 1)))),
                "guidance": ("Gebruik de voortgang van de bestaande hervatting. Er is geen extra poging gestart."
                             if admission.disposition == "already_present" else
                             "Ga verder met de gecontroleerde leesresultaten van vóór de stop. Controleer of ze nog actueel zijn."
                             if reconciliation and reconciliation.get("kind") == "verified_reads_before_stop" else
                             "Een nieuwe begrensde poging. De eerdere uitvoering en het verbruik blijven bewaard.")}

    def _initiative_store(self, turn: ConversationTurn):
        from eva.adapters.postgres.owner_initiatives import PostgresOwnerInitiatives
        return PostgresOwnerInitiatives(self.store._engine,
            tenant_id=turn.tenant_id, installation_id=turn.installation_id,
            owner=self.owner_principal_id, binding=self.principal_binding_id,
            authority_scope=self.store.scope)

    def own_initiative_metadata(self, turn: ConversationTurn) -> dict:
        """Reuse the current private owner binding for bounded conversational self-state."""
        self.validate_authority(turn)
        initiatives = self._initiative_store(turn)
        page = initiatives.page(now=self.now(), limit=3, include_result_preview=True)
        selected = []
        for card in page["cards"]:
            item = {key: card[key] for key in (
                "intent_id", "status", "phase", "updated_at", "has_artifact")}
            item["title"] = card["title"][:160]
            item["motivation"] = card["motivation"][:240]
            feedback = card["feedback"]
            item["feedback"] = feedback[:320] if isinstance(feedback, str) else None
            if card["has_artifact"]:
                item["result_preview"] = card["result_preview"]
                item["result_truncated"] = card["result_truncated"]
            selected.append(item)
        # The alias file or owner binding may have changed during retrieval.
        self.validate_authority(turn)
        contacts = initiatives.recent_private_contacts(now=min(self.now(), parse_utc_timestamp(turn.occurred_at)))
        self.validate_authority(turn)
        return {"initiatives": selected, "limited": page["truncated"],
                "recent_private_contacts": contacts, "as_of": self.now().isoformat()}

    def private_initiative_work_context(self, *, now: datetime) -> dict:
        """Host-only current private work metadata; historical requests grant no action."""
        if now.tzinfo is None or now.utcoffset() != timedelta(0) or now.microsecond:
            raise ValueError("initiative work context requires whole-second UTC")
        self.store.validate_admission_authority(**self._owner)
        alias = (None if self._private_bridge_principal_loader is None
                 else self._private_bridge_principal_loader())
        owner, dashboard = str(self.owner_principal_id), f"dashboard:{self.principal_binding_id}"
        rows = self.store.list_owned(**self._owner, limit=65, active_first=True)
        selected = []
        for work in rows:
            source = getattr(work.spec, "source", None)
            if (source is None or getattr(work.spec, "origin", None) is not None
                    or source.audience.kind != "private_person"
                    or source.audience.principal_id != source.principal_id
                    or external_timeline_scope(source.tenant_id, source.installation_id,
                        "initiative work source scope required") != self.conversation_scope):
                continue
            if not ((source.principal_id == owner and (source.conversation_id == dashboard
                    or source.conversation_id.startswith("voice:"))) or
                    (alias is not None and source.principal_id in {owner, alias} and source.conversation_id == alias)):
                continue
            if (parse_utc_timestamp(work.spec.created_at) <= now and work.updated_at <= now
                    and work.retention_until > now):
                selected.append(work)
        # Sibling tasks share an ingress. Only resumes share an execution.
        # Older work without an execution id keeps its original ingress grouping.
        def lineage(work):
            return work.spec.source_ingress_sha256, getattr(work.spec, "execution_id", None)

        grouped = {}
        for work in selected:
            grouped.setdefault(lineage(work), []).append(work)
        selected = [max(group, key=lambda w: (getattr(w.spec, "generation", 1),
                                             w.spec.created_at, w.updated_at, w.spec.work_id))
                    for group in grouped.values()]
        # Keep old unresolved/uncertain work, but do not turn an old completed
        # request into a standing demand at every hourly initiative review.
        selected = [w for w in selected if w.state not in {"succeeded", "verified", "stopped"}
                    or w.updated_at >= now - timedelta(hours=24)
                    or any(previous is not w and previous.state in {"call_started", "ambiguous"}
                           for previous in grouped[lineage(w)])]
        selected.sort(key=lambda w: (w.state in {"admitted", "call_started"} and w.stop_requested_at is None,
                                    alias is not None and w.spec.source.conversation_id == alias,
                                    w.spec.created_at, w.updated_at), reverse=True)
        from eva.application.work_context import work_context_metadata
        context = work_context_metadata(selected[:3], now)
        for item, work in zip(context["jobs"], selected):
            item.update(title=item["title"][:160], spec_sha256=work.spec.sha256,
                source_ingress_sha256=work.spec.source_ingress_sha256,
                source_conversation_kind=work.spec.source.conversation_id.split(":", 1)[0],
                earlier_attempts=len(grouped[lineage(work)]) - 1,
                earlier_uncertain_attempts=sum(1 for previous in grouped[lineage(work)]
                    if previous is not work and previous.state in {"call_started", "ambiguous"}))
        self.store.validate_admission_authority(**self._owner)
        if self._private_bridge_principal_loader is not None and self._private_bridge_principal_loader() != alias:
            raise DelegatedWorkConflict("initiative work alias changed during retrieval")
        return {**context, "available": True, "as_of": now.isoformat(),
                "truncated": len(selected) > 3 or len(rows) == 65,
                "source": "current_private_owner_work_store", "is_execution_permission": False,
                "coverage": "Retained private sources: unresolved work and outcomes updated within 24h; older terminal history retained separately."}

    def active_work_metadata(self, turn: ConversationTurn) -> dict:
        """Project authorized task metadata without per-task delivery lookups."""
        if not self.available_for(turn):
            raise DelegatedWorkConflict("delegated work requires its private owner scope")
        # As with the normal list operation, the store revalidates the current
        # owner binding and restricts results to private work in this scope.
        rows = self.store.list_owned(**self._owner, limit=21, active_first=True)
        from eva.application.work_context import work_context_metadata
        now = self.now()
        retained = tuple(row for row in rows if row.retention_until > now)
        context = work_context_metadata(retained, now)
        context["truncated"] = len(rows) > 20
        if turn.reply_context is not None:
            referenced = self.replied_work(turn)
            if len(referenced) == 1:
                context["reply_work_id"] = referenced[0].spec.work_id
        return context

    def private_return(self, turn, operation, **kwargs):
        from eva.adapters.postgres.private_work_return import PrivateWorkReturnStore
        return PrivateWorkReturnStore(self).execute(turn, operation, **kwargs)

    def _delivery_arguments(self, turn: ConversationTurn) -> dict:
        if self._delivery_destination_loader is None:
            return {}
        # Admission stores this alongside the task in one transaction. A failed
        # authority lookup must not silently admit work without its return route.
        self.validate_authority(turn)
        return {"delivery_destination": self._delivery_destination_loader(turn)}

    def replied_work(self, turn: ConversationTurn) -> tuple:
        from eva.adapters.postgres.work_reply import replied_work
        return replied_work(self, turn)

    def list_research(self, turn: ConversationTurn) -> tuple[dict, ...]:
        self.validate_authority(turn)
        rows = self.store.list_owned(**self._owner, research_only=True, retained_at=self.now(), limit=20)
        return tuple(self._view(row, include_result=False, turn=turn) for row in rows)

    def research_id(self, turn: ConversationTurn) -> str | None:
        """Filter before limiting so an intervening digital task cannot hide research."""
        self.validate_authority(turn)
        if turn.reply_context is not None:
            rows = self.replied_work(turn)
            if len(rows) != 1 or rows[0].spec.contract not in {"DelegatedWork/v1", "DelegatedResearchWork/v2"}:
                return None
        else:
            rows = self.store.list_owned(**self._owner, research_only=True, retained_at=self.now(), limit=1)
        return rows[0].spec.work_id if rows else None

    def latest_work_id(self, turn: ConversationTurn, *, stoppable=False) -> str | None:
        if not self.available_for(turn):
            raise DelegatedWorkConflict("delegated work requires its private owner scope")
        if stoppable:
            return self.store.latest_stoppable_work_id(
                **self._owner, request_key=self.command_key(turn), now=self.now(),
            )
        rows = self.store.list_owned(**self._owner, limit=1)
        return rows[0].spec.work_id if rows else None

    def board(self, turn: ConversationTurn):
        if not self.available_for(turn):
            raise DelegatedWorkConflict("delegated work requires its private owner scope")
        return self.store.workboard(**self._owner, now=self.now())

    @staticmethod
    def command_key(turn: ConversationTurn) -> str:
        return ":".join((turn.tenant_id, turn.installation_id, turn.principal_id,
                         turn.conversation_id, turn.message_id))

    def _delivery_view(self, work_id: str) -> dict:
        descriptions = {
            "unbound": "Geen automatische Telegram-terugmelding gekoppeld.",
            "awaiting_result": "Automatische terugmelding wacht op een afgerond resultaat.",
            "ready": "Automatische terugmelding staat klaar; bezorging is nog niet bevestigd.",
            "delivery_claimed": "Automatische terugmelding is gestart; bezorging is nog niet bevestigd.",
            "delivery_acknowledged": "Automatische terugmelding is afgeleverd in je gekoppelde privéchat.",
            "delivery_ambiguous": "Bezorging van de automatische terugmelding is onzeker; ik stuur niet automatisch opnieuw. Je kunt het resultaat hier opvragen.",
            "unknown": "De status van de automatische terugmelding is onbekend.",
            "blocked": "Automatische terugmelding is niet beschikbaar of niet te verifiëren. Je kunt een beschikbaar resultaat hier opvragen.",
        }
        state = "unknown"
        if self._delivery_status_loader is not None:
            try:
                candidate = self._delivery_status_loader(work_id)
                if isinstance(candidate, str) and candidate in descriptions:
                    state = candidate
            except Exception:
                # Delivery authority failure must not hide a separately admitted
                # owner result or reveal destination/credential exception details.
                state = "blocked"
        return {"state": state, "description": descriptions[state]}

    def _private_delivery_view(self, work, turn):
        delivery = self._delivery_view(work.spec.work_id)
        if turn is None or (self._delivery_status_loader is not None and delivery["state"] != "unbound"):
            return delivery
        from eva.adapters.postgres.private_work_return import private_episode
        if (self.available_for(turn)
                and turn.conversation_id == "dashboard:" + str(self.principal_binding_id)
                and work.spec.audience == "private"
                and work.spec.owner_principal_id == str(self.owner_principal_id)
                and work.spec.principal_binding_id == str(self.principal_binding_id)
                and work.spec.episode_id == private_episode(turn)
                and work.retention_until > self.now()
                and work.stop_requested_at is None
                and work.state in {"admitted", "call_started", "succeeded", "verified"}):
            return {"state": "private_route_available", "description":
                    "Deze opdracht hoort bij de terugmeldroute van deze website. "
                    "Een afgerond resultaat kan hier worden opgehaald zolang de pagina open is. "
                    "Dit bevestigt geen aflevering."}
        return delivery

    def _view(self, work: StoredDelegatedWork, *, include_result=True, turn=None) -> dict:
        result = None
        if work.result is not None and work.state in {"succeeded", "verified"}:
            result = {"output": work.result.output, "output_sha256": work.result.output_sha256,
                      "completed_at": work.result.completed_at, "verified": work.state == "verified"}
        corrections = progress = None
        if include_result and isinstance(work.spec, DelegatedDigitalWorkSpec):
            from eva.adapters.postgres.work_corrections import work_corrections
            from eva.adapters.postgres.background_work_progress import load_work_progress
            corrections = work_corrections(self.store._engine, work.spec)
            progress = load_work_progress(self.store._engine, work.spec)
        delivery = self._private_delivery_view(work, turn)
        if turn is not None and include_result and result is not None and delivery["state"] == "private_route_available":
            from eva.adapters.postgres.private_work_return import PrivateWorkReturnStore
            try:
                delivery["website_transfer"] = PrivateWorkReturnStore(self).website_transfer(turn, work)
            except Exception:
                delivery["website_transfer"] = "unknown"
            self.validate_authority(turn)
        return {"work_id": work.spec.work_id, "generation": work.spec.generation,
                "parent_work_id": work.spec.parent_task_id if work.spec.parent_task_id.startswith("work:") else None,
                "state": work.state, "title": work.title,
                **({"task": work.spec.task} if include_result else {"task_preview": work.spec.task[:240]}),
                "created_at": work.spec.created_at, "deadline": work.spec.deadline,
                "call_id": work.call_id, "stop_requested": work.stop_requested_at is not None,
                "usage": None if work.usage is None else work.usage.to_payload(),
                "error_code": work.error_code, "error_fingerprint": work.error_fingerprint,
                "failure_description": checked_explanation(work) or work_failure_description(work.error_code,
                    getattr(work, "failure_report", None) if include_result else None),
                "failure_report_available": getattr(work, "failure_report", None) is not None,
                "result_available": result is not None,
                "delivery": delivery, **mail_status(self, work),
                **({"result": result, "progress": progress, "corrections": corrections} if include_result else {}),
                "scope": ("private_digital_worker" if isinstance(work.spec, DelegatedDigitalWorkSpec) else
                          "private_public_research_worker" if isinstance(work.spec, DelegatedResearchSpec)
                          else "private_tool_free_worker"), "new_model_run_on_resume": True}


__all__ = ["DelegatedWorkOwnerService"]
