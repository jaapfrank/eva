"""Executable Living Core composition with Hindsight-owned semantic memory."""

from __future__ import annotations

from eva.operations.restore_activation import require_restore_activation

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import re
import time
from typing import TYPE_CHECKING, Callable
from uuid import UUID, uuid4

import sqlalchemy as sa
from fastapi import FastAPI
from sqlalchemy.engine import Engine

from eva.adapters.api.app import RuntimeHealth, create_app
from eva.adapters.api.browser_session import browser_session_from_environment
from eva.adapters.connectors.telegram import TelegramProactiveDelivery
from eva.adapters.connectors.fanout_http import HttpFanoutDeliverySink
from eva.adapters.connectors.local_files import LocalMarkdownBatchAdapter
from eva.adapters.connectors.validated_edits import LocalValidatedTextEditAdapter
from eva.adapters.connectors.repository_improvements import (
    LocalRepositoryImprovementAdapter,
)
from eva.adapters.connectors.stripe import (
    StripePublicationAdapter,
    StripePublicationConfig,
)
from eva.adapters.connectors.stripe_webhook import (
    StripeWebhookConfig,
    StripeWebhookVerifier,
)
from eva.adapters.postgres.conversation_actions import (
    PostgresConversationActions,
    PostgresPersonalInterestStore,
    PostgresPersonalProductReleaseStore,
    PostgresPersonalPrototypeStore,
)
from eva.adapters.postgres.connection import sqlalchemy_postgres_dsn
from eva.adapters.postgres.conversation_journal import PostgresConversationJournal
from eva.adapters.postgres.memory_outbox import PostgresMemoryOutbox
from eva.adapters.postgres.runtime_resource_usage import (
    PostgresDailyReflectionBudget,
    PostgresMemoryStorageBudget,
)
from eva.adapters.postgres.people_memory_overview import (
    PostgresPeopleMemoryOverview,
)
from eva.adapters.postgres.delegated_work import PostgresDelegatedWorkStore
from eva.adapters.postgres.delegated_work_actions import PostgresDelegatedWorkActions
from eva.bootstrap.delegated_work_owner_service import DelegatedWorkOwnerService
from eva.adapters.postgres.durable_goals import PostgresDurableGoalStore
from eva.adapters.postgres.telegram_group_consent import (
    PostgresTelegramGroupConsentStore,
)
from eva.adapters.postgres.operational_timeline import (
    TimelineScope,
    external_timeline_scope,
)
from eva.bootstrap.action_chain_effect_controls import (
    DashboardActionChainEffectController,
    DashboardActionChainEffectStop,
)
from eva.adapters.postgres.sensory_events import PostgresSensoryEventStore
from eva.adapters.postgres.commerce import (
    PostgresPaidOrderStore,
    PostgresProductPublicationStore,
)
from eva.adapters.projection.hindsight import (
    ActiveHouseholdConsentResolver,
)

if TYPE_CHECKING:
    from eva.adapters.model.pydantic_conversation import PydanticConversationModel
from eva.application.cancellation import WorkInterrupted, check_cancellation
from eva.application.conversation import (
    ConversationConflict,
    ConversationTurn,
    ConversationStopped,
    ConversationExecutionLimitReached,
    ConversationModelUsage,
    GroundedReply,
    LivingConversation,
    RecentConversationMessage,
)
from eva.providers.runtime import (
    ExternalProviderSettings,
    build_external_provider_bundle,
    load_external_provider_settings,
    build_provider_owner_media,
    build_provider_services,
)
from eva.application.memory import (
    BudgetedConversationMemoryWriter,
    ConversationMemoryDocument,
    MemoryRetentionReceipt,
    PresenceMemory,
    RecallCurrentFacts,
    SemanticMemoryProviderError,
    SemanticMemoryProviderPort,
)
from eva.application.memory_audience import MemoryAudience
from eva.application.people_memory_overview import (
    PeopleMemoryOverview,
    PeopleMemoryOverviewPort,
)
from eva.contracts.workboard import WorkBoard
from eva.contracts.runtime_budget import (
    RuntimeResourceBudget,
    RuntimeResourceBudgetError,
)
from eva.application.telegram_group_consent import TelegramGroupConsentStorePort
from eva.application.telegram_ingress import TelegramPrincipalBindings
from eva.application.durable_goals import DurableGoalSpec, DurableGoalState
from eva.application.memory_background import HindsightColdPathWorker
from eva.application.personal_interests import (
    PersonalInterestWorker,
    PersonalProductReleaseArtifact,
    PersonalProductReleaseWorker,
    PersonalPrototypeArtifact,
    PersonalPrototypeWorker,
)
from eva.application.research import ResearchArtifact
from eva.application.commerce import (
    CommerceError,
    DigitalFulfillmentDownload,
    ProductPublicationApproval,
    ProductPublicationPlan,
    ProductPublicationReceipt,
    publication_plan,
)
from eva.application.free_will import (
    ProactiveExpressionClaim,
    ProactiveExpressionWorker,
    SensoryDecisionWorker,
)
from eva.application.sensory import SensoryIngestionWorker, SensoryEventRevalidatorPort
from eva.adapters.credentials.runtime_files import (
    environment_secret,
    read_private_runtime_file_bytes,
)
from eva.bootstrap.delegated_work_commands import DelegatedWorkConversationCommands
from eva.bootstrap.telegram_ingress import load_principal_bindings
from eva.adapters.postgres.telegram_pairing import PostgresPrivateTelegramRecipient
from eva.adapters.api.dashboard_access import validate_dashboard_access_token
from eva.operations.portable_restore_authority import PrivateRestoreAuthorityStore


from eva.bootstrap.runtime_settings import RuntimeSettings


class PostgresHindsightMemoryRuntime:
    """Operational PostgreSQL readiness plus Hindsight as the only memory engine."""

    def __init__(
        self,
        engine: Engine,
        memory: SemanticMemoryProviderPort,
        conversation: LivingConversation,
        cold_path: HindsightColdPathWorker,
        prototype_store: PostgresPersonalPrototypeStore,
        release_store: PostgresPersonalProductReleaseStore,
        conversation_actions: PostgresConversationActions,
        sensory_worker: SensoryIngestionWorker | None = None,
        sensory_store: PostgresSensoryEventStore | None = None,
        conversation_model: PydanticConversationModel | None = None,
        stripe_publication: StripePublicationAdapter | None = None,
        stripe_webhook: StripeWebhookVerifier | None = None,
        commerce_tenant_id: str | None = None,
        commerce_installation_id: str | None = None,
        runtime_tenant_id: str | None = None,
        runtime_installation_id: str | None = None,
        group_consent: TelegramGroupConsentStorePort | None = None,
        household_consent: ActiveHouseholdConsentResolver | None = None,
        people_memory_overview: PeopleMemoryOverviewPort | None = None,
        delegated_work_store: PostgresDelegatedWorkStore | None = None,
        telegram_principal_bindings: TelegramPrincipalBindings | None = None,
        delegated_work_commands: DelegatedWorkConversationCommands | None = None,
        delegated_work_owner_service: DelegatedWorkOwnerService | None = None,
        dashboard_effect_controller: DashboardActionChainEffectController | None = None,
        dashboard_owner_principal_id: UUID | None = None,
        dashboard_principal_binding_id: UUID | None = None,
        dashboard_authority_scope: TimelineScope | None = None,
        telegram_principal_bindings_loader: Callable[[], TelegramPrincipalBindings] | None = None,
        memory_storage_budget: PostgresMemoryStorageBudget | None = None,
        conversation_maximum_requests: int = 32,
        background_work_enabled: bool = True,
        household_provision_runtime=None,
    ) -> None:
        self._engine = engine
        self._memory = memory
        if type(conversation_maximum_requests) is not int or conversation_maximum_requests < 1:
            raise ValueError("conversation request limit must be a positive integer")
        self._conversation_maximum_requests = conversation_maximum_requests
        self._conversation = conversation
        self._cold_path = cold_path
        if type(background_work_enabled) is not bool:
            raise ValueError("background work switch must be a boolean")
        self._background_work_enabled = background_work_enabled
        self._prototype_store = prototype_store
        self._release_store = release_store
        self._conversation_actions = conversation_actions
        self._sensory_worker = sensory_worker
        self._sensory_store = sensory_store
        self._conversation_model = conversation_model
        self._stripe_publication = stripe_publication
        self._stripe_webhook = stripe_webhook
        self._commerce_tenant_id = commerce_tenant_id
        self._commerce_installation_id = commerce_installation_id
        if (runtime_tenant_id is None) != (runtime_installation_id is None):
            raise ValueError("conversation runtime scope must be complete")
        self._runtime_tenant_id = runtime_tenant_id
        self._runtime_installation_id = runtime_installation_id
        self._group_consent = group_consent
        self._household_consent = household_consent
        self._people_memory_overview = people_memory_overview
        if (delegated_work_store is None) != (dashboard_owner_principal_id is None):
            raise ValueError("delegated work dashboard owner is incomplete")
        if (delegated_work_store is None) != (dashboard_principal_binding_id is None):
            raise ValueError("delegated work dashboard binding is incomplete")
        self._delegated_work_store = delegated_work_store
        self._work_memory = None
        self._telegram_principal_bindings = telegram_principal_bindings
        self._delegated_work_commands = delegated_work_commands
        self._delegated_work_owner_service = delegated_work_owner_service
        self._dashboard_effect_controller = dashboard_effect_controller
        self._dashboard_owner_principal_id = dashboard_owner_principal_id
        self._dashboard_principal_binding_id = dashboard_principal_binding_id
        self._dashboard_authority_scope = dashboard_authority_scope
        self._telegram_principal_bindings_loader = telegram_principal_bindings_loader
        self._memory_storage_budget = memory_storage_budget
        self._household_provision_runtime = household_provision_runtime
        self._memory_writer = BudgetedConversationMemoryWriter(
            memory, memory_storage_budget
        )

    def admit_durable_goal(
        self,
        *,
        tenant_id: str,
        installation_id: str,
        goal: DurableGoalSpec,
    ) -> DurableGoalState:
        self._require_runtime_scope(tenant_id, installation_id)
        store = PostgresDurableGoalStore(
            self._engine, tenant_id=tenant_id, installation_id=installation_id
        )
        store.admit(goal)
        store.schedule_wake(goal)
        state = store.state(goal.goal_id, goal.owner_id)
        if state is None:
            raise RuntimeError("durable goal was not admitted")
        return state

    def cancel_durable_goal(
        self,
        *,
        tenant_id: str,
        installation_id: str,
        goal_id: str,
        owner_id: str,
        reason: str,
        occurred_at: datetime,
    ) -> DurableGoalState:
        self._require_runtime_scope(tenant_id, installation_id)
        store = PostgresDurableGoalStore(
            self._engine, tenant_id=tenant_id, installation_id=installation_id
        )
        store.cancel(goal_id, owner_id, reason, occurred_at)
        state = store.state(goal_id, owner_id)
        if state is None:
            raise RuntimeError("durable goal disappeared after cancellation")
        return state

    def durable_goal_state(
        self,
        *,
        tenant_id: str,
        installation_id: str,
        goal_id: str,
        owner_id: str,
    ) -> DurableGoalState | None:
        self._require_runtime_scope(tenant_id, installation_id)
        return PostgresDurableGoalStore(
            self._engine, tenant_id=tenant_id, installation_id=installation_id
        ).state(goal_id, owner_id)

    def _require_runtime_scope(self, tenant_id: str, installation_id: str) -> None:
        if self._runtime_tenant_id is not None and (
            tenant_id != self._runtime_tenant_id
            or installation_id != self._runtime_installation_id
        ):
            raise ValueError("request crossed its runtime scope")

    def start_background_work(self) -> None:
        # A staged reserve may serve readiness checks without observing the home
        # or consuming the copied outbox and autonomous work queues.
        if not self._background_work_enabled:
            return
        self._cold_path.start()
        if self._sensory_worker is not None:
            self._sensory_worker.start()

    def stop_background_work(self) -> None:
        if not self._background_work_enabled:
            return
        if self._sensory_worker is not None:
            self._sensory_worker.stop()
        self._cold_path.stop()

    def claim_proactive_expression(self) -> ProactiveExpressionClaim | None:
        if self._sensory_store is None:
            return None
        return self._sensory_store.claim_next_expression(
            now=datetime.now(tz=UTC).replace(microsecond=0)
        )

    def acknowledge_proactive_expression(
        self,
        *,
        thread_id: str,
        revision: int,
        channel: str,
        provider_message_id: str,
    ) -> None:
        if self._sensory_store is None:
            raise RuntimeError("proactive expression store is unavailable")
        self._sensory_store.acknowledge_expression_receipt(
            thread_id=thread_id,
            revision=revision,
            channel=channel,
            provider_message_id=provider_message_id,
            now=datetime.now(tz=UTC).replace(microsecond=0),
        )

    def health(self) -> RuntimeHealth:
        try:
            with self._engine.connect() as connection:
                if connection.scalar(sa.text("SELECT 1")) != 1:
                    raise RuntimeError("PostgreSQL readiness query differed")
        except Exception as error:
            return RuntimeHealth(False, "unavailable", "unknown", str(error), "unknown")
        try:
            self._memory.health()
        except SemanticMemoryProviderError as error:
            return RuntimeHealth(False, "ready", "unavailable", str(error), "unknown")
        if self._conversation_model is not None:
            model_status = self._conversation_model.credential_status()
            if not model_status.ready:
                return RuntimeHealth(
                    False,
                    "ready",
                    "ready",
                    f"conversation model credentials are {model_status.state}",
                    f"credentials_{model_status.state}",
                )
        return RuntimeHealth(True, "ready", "ready", None, "ready")

    def dashboard_people_memory(self) -> PeopleMemoryOverview:
        """Return the privacy-safe cockpit projection for this fixed runtime scope."""

        if self._people_memory_overview is None:
            raise RuntimeError("people and memory cockpit projection is unavailable")
        try:
            self._memory.health()
            hindsight_state = "ready"
        except Exception:
            hindsight_state = "attention"
        return self._people_memory_overview.snapshot(
            now=datetime.now(tz=UTC).replace(microsecond=0),
            hindsight_state=hindsight_state,
        )

    def dashboard_delegated_work(self, operation: str, work_id: str | None = None,
                                 operation_id: str | None = None, search: dict | None = None, revision: dict | None = None) -> dict:
        from eva.bootstrap.dashboard_work import dashboard_delegated_work
        return dashboard_delegated_work(
            self._delegated_work_owner_service,
            tenant_id=self._runtime_tenant_id,
            installation_id=self._runtime_installation_id,
            owner_principal_id=self._dashboard_owner_principal_id,
            principal_binding_id=self._dashboard_principal_binding_id,
            operation=operation, work_id=work_id, operation_id=operation_id, search=search, revision=revision,
        )

    def private_work_return(self, turn, operation, **kwargs):
        service = self._delegated_work_owner_service
        if service is None:
            raise ValueError("private work return unavailable")
        channel, _, session_id = turn.conversation_id.partition(":")
        if (operation not in {"poll", "authorize"} or channel != "voice"
                or turn.message_id != f"{turn.conversation_id}:{session_id}"):
            return service.private_return(turn, operation, **kwargs)
        # This server-generated control ID belongs to a speaker session
        # promoted through private confirmation. Dashboard voice uses return:<id>.
        verification = getattr(self, "_voice_identity", None)
        data = None if verification is None else verification.data(session_id)
        binding = None if data is None else data.get("session")
        if (not isinstance(binding, dict)
                or binding.get("session_id") != session_id
                or binding.get("tenant_id") != turn.tenant_id
                or binding.get("installation_id") != turn.installation_id
                or verification.principal(binding) != turn.principal_id):
            raise ValueError("Personal work return authority unavailable")
        result = service.private_return(turn, operation, **kwargs)
        if verification.principal(binding) != turn.principal_id:
            raise ValueError("Personal work return authority changed")
        return result

    def dashboard_workboard(self) -> WorkBoard:
        """Return only the board bound to this configured local operator."""

        if (
            self._delegated_work_store is None
            or self._dashboard_owner_principal_id is None
            or self._dashboard_principal_binding_id is None
        ):
            raise RuntimeError("delegated workboard projection is unavailable")
        return self._delegated_work_store.workboard(
            owner_principal_id=self._dashboard_owner_principal_id,
            principal_binding_id=self._dashboard_principal_binding_id,
            now=datetime.now(tz=UTC).replace(microsecond=0),
        )

    def _owner_memory_sources(self):
        """Reload trusted bindings for every owner memory read or command."""
        from eva.adapters.postgres.people_memory_overview import PostgresOwnerMemorySources

        if (self._runtime_tenant_id is None or self._runtime_installation_id is None
                or self._dashboard_owner_principal_id is None
                or self._dashboard_principal_binding_id is None
                or self._dashboard_authority_scope is None):
            raise RuntimeError("owner memory sources unavailable")
        bindings = (self._telegram_principal_bindings if self._telegram_principal_bindings_loader is None
                    else self._telegram_principal_bindings_loader())
        return PostgresOwnerMemorySources(
            self._engine, tenant_id=self._runtime_tenant_id,
            installation_id=self._runtime_installation_id,
            owner=self._dashboard_owner_principal_id,
            binding=self._dashboard_principal_binding_id,
            authority_scope=self._dashboard_authority_scope,
            telegram_bindings=bindings,
        )

    def dashboard_memory_sources(self, *, limit: int = 20, before: str | None = None):
        return self._owner_memory_sources().page(
            now=datetime.now(UTC).replace(microsecond=0), limit=limit, before=before)

    def dashboard_memory_source(self, source_id: str):
        from eva.application.memory_source_lifecycle import CompactedPrivateMemorySource
        doc, state = self._owner_memory_sources().document(
            source_id, now=datetime.now(UTC).replace(microsecond=0))
        return {
            "contract": "EvaOwnerMemorySource/v1", "source_id": source_id,
            "content": (None if isinstance(doc, CompactedPrivateMemorySource) else doc.content), "occurred_at": doc.occurred_at,
            "retention_state": state,
            "origin": "Telegram" if doc.conversation_id.startswith("telegram:") else "Eigen gesprek",
        }

    def dashboard_forget_memory_source(self, source_id: str):
        now = datetime.now(UTC).replace(microsecond=0)
        doc, state = self._owner_memory_sources().document(source_id, now=now)
        if state != "retained" and doc.retention_mode != "dream":
            raise ConversationConflict("Deze bron is nog niet verwerkt. Probeer wissen na verwerking opnieuw.")
        # A task experience erases its own semantic source, not the original
        # user request. The durable projection marker prevents re-creation.
        source_message_id = doc.source_ref
        if doc.document_id != f"{doc.conversation_id}:exchange:{doc.source_ref}":
            projection = getattr(self, "_work_memory", None)
            if projection is None or not projection.owns(doc):
                raise ConversationConflict("Deze bron heeft geen ondersteunde gesprekskoppeling.")
            source_message_id = None
        erased = self._cold_path.erase_document(principal_id=doc.principal_id,
            document_id=doc.document_id, source_message_id=source_message_id, now=now, document=doc)
        return {"contract": "EvaOwnerMemoryChange/v1", "source_id": source_id,
                "state": "erased" if erased else "erasure_requested"}

    def dashboard_correct_memory_source(self, source_id: str, text: str):
        from uuid import uuid4
        if not isinstance(text, str) or not text.strip() or len(text) > 12000:
            raise ValueError("memory correction is invalid")
        now = datetime.now(UTC).replace(microsecond=0)
        doc, _ = self._owner_memory_sources().document(source_id, now=now)
        # A correction is new direct owner testimony, preserving the old source
        # as history. Reuse the normal durable conversation and retention route,
        # including its erasure and recovery bindings; no second memory store.
        turn = ConversationTurn(tenant_id=doc.tenant_id, installation_id=doc.installation_id,
            principal_id=doc.principal_id, conversation_id=doc.conversation_id,
            message_id=f"dashboard-memory:{uuid4()}",
            occurred_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"), audience=doc.audience,
            project_id=doc.project_id,
            text=f"Correctie op eerdere informatie. Voortaan geldt: {text.strip()}")
        journal = self._journal(turn)
        journal.admit(turn)
        reply = GroundedReply(conversation_id=turn.conversation_id, message_id=turn.message_id,
            text="Je correctie is ontvangen voor verwerking in het geheugen.",
            generated_at=turn.occurred_at, provider="owner-memory-controls",
            evidence_memory_ids=())
        reply = journal.commit_reply(turn, reply)
        self.after_response(turn, reply)
        if journal.load(turn).phase != "memory_queued":
            raise ConversationConflict("De correctie is niet in het geheugen opgenomen; verwerking is geblokkeerd.")
        return {"contract": "EvaOwnerMemoryChange/v1", "source_id": source_id,
                "state": "correction_queued"}

    def _owner_initiatives(self):
        from eva.adapters.postgres.owner_initiatives import PostgresOwnerInitiatives
        if (self._runtime_tenant_id is None or self._runtime_installation_id is None
                or self._dashboard_owner_principal_id is None
                or self._dashboard_principal_binding_id is None
                or self._dashboard_authority_scope is None):
            raise RuntimeError("owner initiatives unavailable")
        return PostgresOwnerInitiatives(self._engine,
            tenant_id=self._runtime_tenant_id, installation_id=self._runtime_installation_id,
            owner=self._dashboard_owner_principal_id,
            binding=self._dashboard_principal_binding_id,
            authority_scope=self._dashboard_authority_scope)

    def _initiative_authority(self):
        from eva.bootstrap.native_initiative_work import configured_initiative_authority
        return configured_initiative_authority(self._owner_initiatives())

    def _initiative_source_outcomes(self, *, now, work_id=None):
        from eva.adapters.postgres.initiative_source_outcomes import read_recent_source_outcomes
        return read_recent_source_outcomes(self._initiative_authority(), now=now, work_id=work_id)

    def execute_native_initiative(self, claim):
        from eva.bootstrap.native_initiative_work import admit_native_initiative
        # The selected quiet initiative remains native work, not owner ingress.
        # Admission is pending; only the existing worker's durable result closes it.
        return admit_native_initiative(self._initiative_authority(), claim,
            self._delegated_work_owner_service)

    def dashboard_revoke_initiative_mandate(self):
        return self._initiative_authority().revoke()

    def dashboard_revise_initiative_mandate(self, expected_sha256, candidate_sha256):
        return self._initiative_authority().admit_revision(expected_sha256, candidate_sha256)

    def dashboard_initiative_feedback(self, intent_id, feedback):
        return self._owner_initiatives().feedback(intent_id, feedback, now=datetime.now(UTC).replace(microsecond=0))

    def dashboard_initiatives(self):
        return self._owner_initiatives().page(now=datetime.now(tz=UTC).replace(microsecond=0))

    def _household_provision_controls(self):
        controls = getattr(self, "_household_provision_runtime", None)
        if controls is None:
            raise RuntimeError("household provision controls unavailable")
        return controls

    def dashboard_household_provisions(self):
        return self._household_provision_controls().overview()

    def dashboard_register_household_provision(self, request_id):
        return self._household_provision_controls().register(request_id)

    def dashboard_household_provision_command(self, provision_id, action,
            expected_revision, binding_sha256, request_id):
        return self._household_provision_controls().command(provision_id, action,
            expected_revision, binding_sha256, request_id)

    def dashboard_household_provision_version_choices(self):
        return self._household_provision_controls().version_choices()

    def dashboard_household_provision_version_history(self, provision_id):
        return self._household_provision_controls().version_history(provision_id)

    def dashboard_stage_household_provision_version(self, provision_id, choice_id,
            expected_revision, binding_sha256, request_id):
        return self._household_provision_controls().stage_version_choice(provision_id, choice_id,
            expected_revision, binding_sha256, request_id)

    def dashboard_change_household_provision_version(self, provision_id, version_id,
            expected_revision, binding_sha256, request_id):
        return self._household_provision_controls().change_version(provision_id, version_id,
            expected_revision, binding_sha256, request_id)

    def dashboard_undo_household_provision_version(self, provision_id,
            expected_revision, binding_sha256, request_id):
        return self._household_provision_controls().undo_version(provision_id,
            expected_revision, binding_sha256, request_id)

    def dashboard_authorize_household_provision_trial(self, provision_id, expires_at_epoch,
            max_effects, expected_revision, binding_sha256, request_id):
        return self._household_provision_controls().authorize_trial(provision_id, expires_at_epoch,
            max_effects, expected_revision, binding_sha256, request_id)

    def dashboard_evaluate_household_provision_trial(self, provision_id, working, useful,
            feedback, expected_revision, binding_sha256, request_id):
        return self._household_provision_controls().evaluate_trial(provision_id, working, useful,
            feedback, expected_revision, binding_sha256, request_id)

    def dashboard_acknowledge_household_provision_trial_notice(self, provision_id, notice_id,
            nonce, expected_revision, binding_sha256, request_id):
        return self._household_provision_controls().acknowledge_trial_notice(provision_id,
            notice_id, nonce, expected_revision, binding_sha256, request_id)

    def dashboard_initiative_artifact(self, intent_id: str):
        return self._owner_initiatives().artifact(intent_id,
            now=datetime.now(tz=UTC).replace(microsecond=0))

    def dashboard_abandon_private_review(self, thread_id, expected_revision):
        return self._owner_initiatives().abandon_uncertain_review(
            thread_id, expected_revision, now=datetime.now(tz=UTC).replace(microsecond=0))

    def dashboard_stop_initiative(self, intent_id: str):
        return self._owner_initiatives().stop(intent_id,
            now=datetime.now(tz=UTC).replace(microsecond=0))

    def dashboard_stop_effect(
        self, effect_intent_id: UUID
    ) -> DashboardActionChainEffectStop:
        """Submit one owner-bound stop command through the durable effect ledger."""

        if self._dashboard_effect_controller is None:
            raise RuntimeError("effect stop control is unavailable")
        return self._dashboard_effect_controller.stop(effect_intent_id)

    def dashboard_stop_conversation(self) -> int:
        """Stop unfinished turns in the server-bound owner's dashboard chat."""
        if (self._runtime_tenant_id is None or self._runtime_installation_id is None
                or self._dashboard_owner_principal_id is None
                or self._dashboard_principal_binding_id is None):
            raise RuntimeError("owner conversation stop is unavailable")
        journal = PostgresConversationJournal(self._engine, external_timeline_scope(
            self._runtime_tenant_id, self._runtime_installation_id,
            "conversation stop scope is required",
        ))
        return journal.request_conversation_stop(
            principal_id=str(self._dashboard_owner_principal_id),
            conversation_id=f"dashboard:{self._dashboard_principal_binding_id}",
        )

    def build_shared_room_turn(
        self,
        text: str,
        *,
        audience_mode: str = "guest",
        member_id: str | None = None,
    ) -> ConversationTurn:
        """Build a strict non-owner room/guest turn isolated from private owner memory & tools."""
        if self._runtime_tenant_id is None or self._runtime_installation_id is None:
            raise RuntimeError("shared room conversation is unavailable")
        if (
            not isinstance(text, str)
            or not text.strip()
            or len(text.encode("utf-8")) > 4_096
        ):
            raise ValueError("shared room conversation text is invalid")
        stamp = datetime.now(tz=UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
        if audience_mode == "guest":
            return ConversationTurn.private(
                self._runtime_tenant_id,
                self._runtime_installation_id,
                "guest-room-visitor",
                f"household:guest:{uuid4()}",
                f"guest:{uuid4()}",
                text.strip(),
                stamp,
            )
        if audience_mode == "household_member":
            safe_member = re.sub(r"[^a-z0-9._-]+", "-", (member_id or "member").strip().lower()).strip("._-")[:64] or "member"
            return ConversationTurn.private(
                self._runtime_tenant_id,
                self._runtime_installation_id,
                f"household-member:{safe_member}",
                f"household:member:{safe_member}",
                f"room:{uuid4()}",
                text.strip(),
                stamp,
            )
        raise ValueError("shared room audience mode is invalid")

    def shared_room_turn(
        self,
        text: str,
        *,
        audience_mode: str = "guest",
        member_id: str | None = None,
    ) -> tuple[ConversationTurn, GroundedReply]:
        turn = self.build_shared_room_turn(
            text, audience_mode=audience_mode, member_id=member_id
        )
        return turn, self.respond(turn)

    def dashboard_turn(self, text: str) -> tuple[ConversationTurn, GroundedReply]:
        """Create one private owner turn without trusting browser-supplied scope.

        The dashboard is an owner interface, not a connector.  Its request never
        supplies a tenant, installation, person, conversation, or message ID;
        all of those are bound here to the configured runtime owner.
        """

        if (
            self._runtime_tenant_id is None
            or self._runtime_installation_id is None
            or self._dashboard_owner_principal_id is None
            or self._dashboard_principal_binding_id is None
        ):
            raise RuntimeError("owner conversation is unavailable")
        if (
            not isinstance(text, str)
            or not text.strip()
            or len(text.encode("utf-8")) > 4_096
        ):
            raise ValueError("owner conversation text is invalid")
        principal_id = str(self._dashboard_owner_principal_id)
        turn = ConversationTurn.private(
            self._runtime_tenant_id,
            self._runtime_installation_id,
            principal_id,
            f"dashboard:{self._dashboard_principal_binding_id}",
            f"dashboard:{uuid4()}",
            text.strip(),
            datetime.now(tz=UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        return turn, self.respond(turn)

    def dashboard_retain_voice_utterance(self, text: str) -> bool:
        """Queue one owner live-voice utterance for long-term memory via the existing outbox.

        Only direct owner testimony is retained (never Eva's own reply), with the same
        private-person audience, trust and dream batching as an ordinary dashboard turn.
        """

        if (
            self._runtime_tenant_id is None
            or self._runtime_installation_id is None
            or self._dashboard_owner_principal_id is None
            or self._dashboard_principal_binding_id is None
        ):
            raise RuntimeError("owner voice memory is unavailable")
        if (
            not isinstance(text, str)
            or not text.strip()
            or len(text.encode("utf-8")) > 4_096
        ):
            raise ValueError("owner voice memory text is invalid")
        turn = ConversationTurn.private(
            self._runtime_tenant_id,
            self._runtime_installation_id,
            str(self._dashboard_owner_principal_id),
            f"dashboard:{self._dashboard_principal_binding_id}",
            f"voice:{uuid4()}",
            text.strip(),
            datetime.now(tz=UTC).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        document = ConversationMemoryDocument(
            tenant_id=turn.tenant_id,
            installation_id=turn.installation_id,
            principal_id=turn.principal_id,
            conversation_id=turn.conversation_id,
            document_id=f"{turn.conversation_id}:exchange:{turn.message_id}",
            content=f"Gebruiker (directe bron, live spraak): {turn.text}",
            occurred_at=turn.occurred_at,
            source_ref=turn.message_id,
            evidence_ref=f"conversation-reply:{turn.message_id}",
            privacy_class="internal",
            trust="direct_user",
            audience=turn.audience,
            project_id=turn.project_id,
            retention_mode="dream",
        )
        admission = self._cold_path.submit(document)
        admitted = None if admission is None else getattr(admission, "admitted", None)
        return admitted is not False

    def dashboard_erase_conversation_message(self, message_id: str) -> bool:
        """Erase one owner-dashboard exchange without accepting browser scope."""

        if (
            self._runtime_tenant_id is None
            or self._runtime_installation_id is None
            or self._dashboard_owner_principal_id is None
            or self._dashboard_principal_binding_id is None
        ):
            raise RuntimeError("owner conversation erasure is unavailable")
        prefix = "dashboard:"
        if not isinstance(message_id, str) or not message_id.startswith(prefix):
            raise ValueError("owner conversation message is invalid")
        try:
            UUID(message_id.removeprefix(prefix))
        except ValueError as error:
            raise ValueError("owner conversation message is invalid") from error
        conversation_id = f"dashboard:{self._dashboard_principal_binding_id}"
        return self._cold_path.erase_document(
            principal_id=str(self._dashboard_owner_principal_id),
            document_id=f"{conversation_id}:exchange:{message_id}",
            source_message_id=message_id,
            now=datetime.now(tz=UTC).replace(microsecond=0),
        )

    def recall(self, query: RecallCurrentFacts) -> PresenceMemory:
        return self._memory.recall_for_presence(query)

    def retain(self, document: ConversationMemoryDocument) -> MemoryRetentionReceipt:
        now = datetime.now(tz=UTC).replace(microsecond=0)
        return self._memory_writer.retain_bounded(document, now=now)

    def admit_turn_audience(self, turn: ConversationTurn) -> None:
        """Revalidate a connector's group grant at the core boundary."""

        self._require_runtime_scope(turn.tenant_id, turn.installation_id)
        audience: MemoryAudience = turn.audience
        if audience.kind == "private_person":
            return
        if audience.kind == "household":
            resolver = getattr(self, "_household_consent", None)
            if resolver is None:
                raise ValueError("household turn has no mandate verifier")
            try:
                active = resolver.active_reference(
                    principal_id=turn.principal_id, household_id=audience.household_id,
                    now=datetime.now(tz=UTC).replace(microsecond=0),
                )
            except Exception as error:
                raise ValueError("household turn mandate could not be verified") from error
            if active != audience.household_consent_ref:
                raise ValueError("household turn mandate is not active and exact")
            return
        if self._group_consent is None:
            raise ValueError("Telegram group turn has no consent verifier")
        assert audience.group_chat_id is not None
        assert audience.consent_ref is not None
        try:
            active = self._group_consent.active_reference(
                principal_id=turn.principal_id,
                group_chat_id=audience.group_chat_id,
                now=datetime.now(tz=UTC).replace(microsecond=0),
            )
        except Exception as error:
            raise ValueError(
                "Telegram group turn consent could not be verified"
            ) from error
        if active != audience.consent_ref:
            raise ValueError("Telegram group turn consent is not active and exact")

    def admit_voice_turn(self, turn: ConversationTurn) -> ConversationTurn:
        """Resolve the first durable receive time for an owner voice message."""
        check_cancellation()
        self.admit_turn_audience(turn)
        return self._journal(turn).admit_voice_ingress(turn)

    def respond(
        self,
        turn: ConversationTurn,
        recent_messages: tuple[RecentConversationMessage, ...] = (),
    ) -> GroundedReply:
        from eva.adapters.model.contracts import (
            ConversationModelRateLimited, ConversationModelUnavailable,
        )
        from contextlib import nullcontext
        from eva.application.initiative_execution import current_initiative
        if current_initiative() is not None:
            return self._respond_admitted(turn, recent_messages)
        cold_path = getattr(self, "_cold_path", None)
        fg_ctx = cold_path.foreground() if cold_path is not None else nullcontext()
        with fg_ctx:
            try:
                return self._respond_admitted(turn, recent_messages)
            except (ConversationModelRateLimited, ConversationModelUnavailable):
                raise
            except Exception as error:
                from eva.adapters.projection.hindsight import HindsightProjectionUnavailable
                if isinstance(error, HindsightProjectionUnavailable):
                    raise
                from eva.bootstrap.self_repair import repair_failed_turn
                reply = repair_failed_turn(self, turn, error)
                if reply is not None:
                    return reply
                raise

    def _respond_admitted(
        self,
        turn: ConversationTurn,
        recent_messages: tuple[RecentConversationMessage, ...] = (),
    ) -> GroundedReply:
        from eva.application.initiative_execution import require_initiative_context
        require_initiative_context(turn)
        check_cancellation()
        self.admit_turn_audience(turn)
        journal = self._journal(turn)
        with journal.execution(turn):
            check_cancellation()
            journal.admit(turn)
            committed = journal.committed_reply(turn)
            if committed is not None:
                return committed
            from eva.application.voice_context import current_voice_context
            voice = current_voice_context()
            if voice is None and turn.text.strip().casefold() in {"/stop", "stop deze opdracht", "stop deze opdracht."}:
                count = journal.request_conversation_stop(
                    principal_id=turn.principal_id, conversation_id=turn.conversation_id,
                    request_message_id=turn.message_id,
                )
                if count:
                    return journal.commit_reply(turn, GroundedReply(
                        conversation_id=turn.conversation_id, message_id=turn.message_id,
                        text="Ik start geen verdere stappen voor de lopende opdracht. Een stap die al in behandeling is, kan nog afronden.",
                        evidence_memory_ids=(), generated_at=turn.occurred_at,
                        provider="runtime:conversation-stop-command",
                    ))
                # Accepted background work outlives its completed admission turn.
                # Let the shared conversation use its existing task context and
                # stop tools rather than falsely claiming there is no active work.
            durable_recent = journal.recent(turn, exclude_message_id=turn.message_id)
            recent = (voice.recent if voice is not None
                      else tuple((*recent_messages, *durable_recent)[-12:]))
            from eva.bootstrap.private_continuity import with_private_continuity
            recent = with_private_continuity(self, turn, recent)
            from eva.bootstrap.household_continuity import with_household_continuity
            recent = with_household_continuity(self, turn, recent)
            latest_usage = ConversationModelUsage.unmeasured()

            def checkpoint(current, usage):
                nonlocal latest_usage
                if isinstance(usage, ConversationModelUsage):
                    latest_usage = usage
                check_cancellation()
                require_initiative_context(current)
                self.admit_turn_audience(current)
                journal.ensure_running(current)

            try:
                candidate = self._conversation.respond(
                    turn, recent, before_step=checkpoint, model_journal=journal,
                )
                checkpoint(turn, candidate.model_usage)
            except ConversationExecutionLimitReached:
                candidate = GroundedReply(
                    conversation_id=turn.conversation_id, message_id=turn.message_id,
                    text="Deze opdracht is nog niet af. Ik heb de ingestelde uitvoergrens bereikt en start daarom geen nieuwe stappen.",
                    evidence_memory_ids=(), generated_at=turn.occurred_at,
                    provider="runtime:conversation-limit", model_usage=journal.model_usage(turn),
                )
            except (ConversationStopped, WorkInterrupted):
                durable_usage = journal.model_usage(turn)
                if durable_usage.measurement != "unmeasured":
                    latest_usage = durable_usage
                candidate = GroundedReply(
                    conversation_id=turn.conversation_id,
                    message_id=turn.message_id,
                    text="Ik start geen verdere stappen voor deze opdracht. Een stap die al in behandeling is, kan nog afronden.",
                    evidence_memory_ids=(), generated_at=turn.occurred_at,
                    provider="runtime:conversation-stop", model_usage=latest_usage,
                )
            return journal.commit_reply(turn, candidate)

    def request_turn_stop(self, turn: ConversationTurn, *, request_message_id: str | None = None) -> str:
        self.admit_turn_audience(turn)
        return self._journal(turn).request_turn_stop(turn, request_message_id=request_message_id)

    def respond_telegram_delegated_work(
        self,
        turn: ConversationTurn,
        *,
        telegram_user_id: int,
        chat_id: str,
    ) -> GroundedReply | None:
        """Handle owner work commands on Eva1's existing private bridge."""

        verification = getattr(self, '_voice_identity', None)
        if verification is not None:
            import re
            if re.fullmatch(r'(?:/stem|stem)\s+(ja|nee)\s+([A-F0-9]{10})',turn.text.strip(),re.I):
                journal=self._journal(turn)
                journal.admit(turn)
                committed=journal.committed_reply(turn)
                if committed is not None:return committed
                reply=verification.confirm_message(turn,telegram_user_id,chat_id)
                return journal.commit_reply(turn,reply)
        try:
            bindings = (self._telegram_principal_bindings_loader()
                        if self._telegram_principal_bindings_loader is not None
                        else self._telegram_principal_bindings)
        except (OSError, ValueError, RuntimeError):
            return None
        commands = self._delegated_work_commands
        if (
            bindings is None
            or commands is None
            or turn.audience.kind != "private_person"
        ):
            return None
        authority_principal = bindings.resolve(telegram_user_id, chat_id)
        authority_binding = bindings.resolve_binding_id(telegram_user_id, chat_id)
        if authority_principal is None or authority_binding is None:
            return None
        if not commands.matches(turn, principal_binding_id=authority_binding):
            return None
        commands.validate_authority(turn)
        journal = self._journal(turn)
        journal.admit(turn)
        committed = journal.committed_reply(turn)
        if committed is not None:
            return committed
        reply = commands.handle(turn, principal_binding_id=authority_binding)
        if reply is None:
            raise RuntimeError("delegated owner command disappeared after admission")
        return journal.commit_reply(turn, reply)

    def after_response(self, turn: ConversationTurn, reply: GroundedReply) -> None:
        """Queue semantic retention only after the reply is durably committed."""

        if (
            turn.conversation_id.startswith(("initiative-task:", "household:guest:"))
            or turn.principal_id == "guest-room-visitor"
        ):
            # Native proposals, model results, and ephemeral room-visitor turns are never retained.
            return
        if turn.audience.kind == "household":
            self.admit_turn_audience(turn)

        # The durable journal already owns the complete user/assistant exchange.
        # Hindsight may learn semantic facts from direct user testimony only: an
        # assistant reply is model output and must never inherit direct_user trust.
        # Keeping that authority boundary here prevents a speculative reply from
        # becoming a self-confirming long-term memory on the following turn.
        actions = getattr(self, "_conversation_actions", None)
        completed_action = None if actions is None else actions.pending(turn)
        grounded_correction = (
            completed_action
            if completed_action is not None
            and completed_action.call.name == "record_observation_identity_correction"
            else None
        )
        if grounded_correction is None:
            document_id = f"{turn.conversation_id}:exchange:{turn.message_id}"
            content = f"Gebruiker (directe bron): {turn.text}"
            evidence_ref = (
                f"{turn.conversation_id}:evidence:{turn.message_id}"
                if turn.audience.kind in {"telegram_group", "household"}
                else f"conversation-reply:{turn.message_id}"
            )
            privacy_class = "internal"
        else:
            binding = turn.observation_binding
            if binding is None:
                raise ConversationConflict(
                    "durable identity correction lacks its observation binding"
                )
            corrected_name = grounded_correction.output.get("corrected_name")
            if not isinstance(corrected_name, str) or not corrected_name:
                raise ConversationConflict(
                    "durable identity correction lacks its corrected name"
                )
            document_id = (
                f"{turn.conversation_id}:observation-identity:{turn.message_id}"
            )
            content = (
                "Expliciete, door de gebruiker gegeven identiteitscorrectie bij "
                f"fotowaarneming {binding.observation_id}, media_sha256 "
                f"{binding.media_sha256}, subject_region_sha256 "
                f"{binding.subject_region_sha256}: de persoon in exact deze gebonden "
                f"onderwerpregio is {corrected_name}. Generaliseer dit niet naar andere "
                "foto's of onderwerpregio's."
            )
            evidence_ref = f"observation-binding:{binding.binding_sha256}"
            privacy_class = "confidential"
        document = ConversationMemoryDocument(
            tenant_id=turn.tenant_id,
            installation_id=turn.installation_id,
            principal_id=turn.principal_id,
            conversation_id=turn.conversation_id,
            document_id=document_id,
            content=content,
            occurred_at=turn.occurred_at,
            source_ref=turn.message_id,
            evidence_ref=evidence_ref,
            privacy_class=privacy_class,
            trust="direct_user",
            audience=turn.audience,
            project_id=turn.project_id,
            retention_mode=(
                "dream" if grounded_correction is None
                and turn.audience.kind == "private_person" and turn.project_id is None
                and reply.provider != "owner-memory-controls" else "immediate"
            ),
        )
        # ``submit`` commits the separate outbox thread before returning. The
        # queue wake-up and Hindsight call remain asynchronous, but a crash in
        # between cannot strand the source document anymore.
        admission = self._cold_path.submit(document)
        journal = self._journal(turn)
        admitted = None if admission is None else getattr(admission, "admitted", None)
        if admitted is False:
            reason = getattr(admission, "reason", None)
            if not isinstance(reason, str) or not reason:
                raise ConversationConflict(
                    "memory storage budget returned an invalid refusal"
                )
            journal.memory_skipped(
                turn,
                journal.load(turn),
                operation_document_id=document_id,
                reason=reason,
            )
            return
        if admitted is not None and admitted is not True:
            raise ConversationConflict("memory storage budget decision is invalid")
        journal.memory_queued(
            turn,
            journal.load(turn),
            operation_document_id=document_id,
        )

    def latest_personal_prototype(
        self, tenant_id: str, installation_id: str, principal_id: str
    ) -> PersonalPrototypeArtifact | None:
        return self._prototype_store.latest(
            tenant_id=tenant_id,
            installation_id=installation_id,
            principal_id=principal_id,
            now=datetime.now(tz=UTC).replace(microsecond=0),
        )

    def latest_personal_product_release(
        self, tenant_id: str, installation_id: str, principal_id: str
    ) -> PersonalProductReleaseArtifact | None:
        return self._release_store.latest(
            tenant_id=tenant_id,
            installation_id=installation_id,
            principal_id=principal_id,
            now=datetime.now(tz=UTC).replace(microsecond=0),
        )

    def latest_current_research(
        self, tenant_id: str, installation_id: str, principal_id: str
    ) -> ResearchArtifact | None:
        return self._conversation_actions.latest_research(
            tenant_id=tenant_id,
            installation_id=installation_id,
            principal_id=principal_id,
        )

    def _product_publication_store(
        self, tenant_id: str, installation_id: str
    ) -> PostgresProductPublicationStore:
        return PostgresProductPublicationStore(
            self._engine,
            tenant_id=tenant_id,
            installation_id=installation_id,
        )

    def plan_product_publication(
        self, *, tenant_id: str, installation_id: str, principal_id: str
    ) -> dict[str, object]:
        if self._stripe_publication is None:
            raise RuntimeError("Stripe publication connector is unavailable")
        now = datetime.now(tz=UTC).replace(microsecond=0)
        artifact = self._release_store.latest(
            tenant_id=tenant_id,
            installation_id=installation_id,
            principal_id=principal_id,
            now=now,
        )
        if artifact is None:
            raise CommerceError("no release candidate exists for publication")
        plan = publication_plan(
            artifact,
            tenant_id=tenant_id,
            installation_id=installation_id,
            principal_id=principal_id,
            provider_account_id=self._stripe_publication.account_id,
            live_mode=self._stripe_publication.live_mode,
            created_at=now,
        )
        disposition = self._product_publication_store(
            tenant_id, installation_id
        ).retain_plan(plan)
        return {
            "disposition": disposition,
            "plan": plan.to_payload(),
            "plan_sha256": plan.sha256,
        }

    def approve_product_publication(
        self,
        *,
        tenant_id: str,
        installation_id: str,
        plan_sha256: str,
        approved_by: str,
    ) -> ProductPublicationApproval:
        store = self._product_publication_store(tenant_id, installation_id)
        plan = store.plan(plan_sha256)
        now = datetime.now(tz=UTC).replace(microsecond=0)
        approval = ProductPublicationApproval(
            approval_id=f"approval:publication:{plan.sha256[:48]}",
            plan_sha256=plan.sha256,
            release_sha256=plan.release_sha256,
            provider_account_id=plan.provider_account_id,
            live_mode=plan.live_mode,
            approved_by=approved_by,
            approved_at=now,
            expires_at=now + timedelta(minutes=15),
        )
        store.approve(plan, approval, now=now)
        return approval

    async def publish_approved_product(
        self,
        *,
        tenant_id: str,
        installation_id: str,
        plan_sha256: str,
        approval_sha256: str,
    ) -> dict[str, object]:
        if self._stripe_publication is None:
            raise RuntimeError("Stripe publication connector is unavailable")
        store = self._product_publication_store(tenant_id, installation_id)
        plan = store.plan(plan_sha256)
        approval = store.approval(plan_sha256)
        if approval.sha256 != approval_sha256:
            raise CommerceError("publication approval hash differs")
        now = datetime.now(tz=UTC).replace(microsecond=0)
        opened = store.open_call(
            plan_sha256=plan_sha256,
            approval_sha256=approval_sha256,
            now=now,
        )
        if opened == "already_verified":
            existing = store.receipt(plan_sha256)
            if existing is None:
                raise CommerceError("verified publication receipt is missing")
            return {"disposition": opened, "receipt": existing.to_payload()}
        try:
            receipt = await self._stripe_publication.publish(plan, approval, now=now)
        except Exception as error:
            try:
                store.record_failure(plan_sha256=plan_sha256, error=error, now=now)
            except Exception:
                pass
            raise
        disposition = store.record_verified(
            plan, approval, receipt, now=receipt.observed_at
        )
        return {"disposition": disposition, "receipt": receipt.to_payload()}

    async def reconcile_product_publication(
        self,
        *,
        tenant_id: str,
        installation_id: str,
        plan_sha256: str,
        approval_sha256: str,
        provider_resource_id: str,
    ) -> dict[str, object]:
        if self._stripe_publication is None:
            raise RuntimeError("Stripe publication connector is unavailable")
        store = self._product_publication_store(tenant_id, installation_id)
        plan: ProductPublicationPlan = store.plan(plan_sha256)
        approval = store.approval(plan_sha256)
        if approval.sha256 != approval_sha256:
            raise CommerceError("publication approval hash differs")
        now = datetime.now(tz=UTC).replace(microsecond=0)
        receipt: ProductPublicationReceipt = await self._stripe_publication.readback(
            plan, resource_id=provider_resource_id, now=now
        )
        disposition = store.record_verified(plan, approval, receipt, now=now)
        return {"disposition": disposition, "receipt": receipt.to_payload()}

    def record_stripe_webhook(
        self, *, payload: bytes, signature_header: str
    ) -> dict[str, object]:
        if (
            self._stripe_webhook is None
            or self._commerce_tenant_id is None
            or self._commerce_installation_id is None
        ):
            raise RuntimeError("Stripe paid-order webhook is unavailable")
        receipt = self._stripe_webhook.verify(
            payload,
            signature_header,
            now=datetime.now(tz=UTC).replace(microsecond=0),
        )
        publication_store = self._product_publication_store(
            self._commerce_tenant_id, self._commerce_installation_id
        )
        publication = publication_store.receipt(receipt.plan_sha256)
        if publication is None:
            raise CommerceError("paid order has no verified publication")
        order_store = PostgresPaidOrderStore(
            self._engine,
            tenant_id=self._commerce_tenant_id,
            installation_id=self._commerce_installation_id,
        )
        disposition = order_store.retain_paid(receipt, publication)
        durable = order_store.load(receipt.checkout_session_id)
        return {
            "checkout_session_id": durable.checkout_session_id,
            "disposition": disposition,
            "receipt_sha256": durable.sha256,
        }

    def paid_product_download(
        self, *, checkout_session_id: str
    ) -> DigitalFulfillmentDownload:
        if self._commerce_tenant_id is None or self._commerce_installation_id is None:
            raise RuntimeError("paid product fulfillment is unavailable")
        now = datetime.now(tz=UTC).replace(microsecond=0)
        orders = PostgresPaidOrderStore(
            self._engine,
            tenant_id=self._commerce_tenant_id,
            installation_id=self._commerce_installation_id,
        )
        paid = orders.load(checkout_session_id)
        plan = self._product_publication_store(
            self._commerce_tenant_id, self._commerce_installation_id
        ).plan(paid.plan_sha256)
        try:
            artifact = self._release_store.exact(
                tenant_id=self._commerce_tenant_id,
                installation_id=self._commerce_installation_id,
                principal_id=plan.principal_id,
                intent_id=plan.release_intent_id,
                release_sha256=paid.release_sha256,
                now=now,
            )
        except (ConversationConflict, ValueError) as error:
            raise CommerceError("paid product artifact is unavailable") from error
        release = artifact.release
        _disposition, grant = orders.grant_fulfillment(
            checkout_session_id=checkout_session_id,
            release_sha256=release.content_sha256,
            filename=release.filename,
            byte_length=len(release.content),
            now=now,
        )
        return DigitalFulfillmentDownload(release.content, grant)

    def _journal(self, turn: ConversationTurn) -> PostgresConversationJournal:
        return PostgresConversationJournal(
            self._engine,
            external_timeline_scope(
                turn.tenant_id,
                turn.installation_id,
                "conversation journal scope is required",
            ),
            maximum_model_requests=getattr(self, "_conversation_maximum_requests", 32),
        )


class _LocalStageProactiveDelivery:
    """Durable local owner-stage inbox when external Telegram bot delivery is not yet configured."""

    def __init__(self, inbox_path: Path) -> None:
        self._path = inbox_path

    def _append(self, text: str, *, urgency: int = 2) -> str:
        if not isinstance(text, str) or not text.strip() or len(text) > 4096:
            raise ValueError("stage proactive text is invalid")
        msg_id = f"stage:{uuid4()}"
        self._path.parent.mkdir(parents=True, exist_ok=True)
        existing: list[dict[str, object]] = []
        if self._path.is_file() and not self._path.is_symlink():
            try:
                parsed = json.loads(self._path.read_text(encoding="utf-8"))
                if isinstance(parsed, list):
                    existing = [row for row in parsed if isinstance(row, dict)]
            except (OSError, ValueError):
                existing = []
        existing.append(
            {
                "id": msg_id,
                "text": text.strip(),
                "urgency": int(urgency),
                "created_at": datetime.now(tz=UTC).replace(microsecond=0).isoformat(),
            }
        )
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(existing[-50:], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(self._path)
        return msg_id

    def deliver(self, claim: ProactiveExpressionClaim) -> str:
        return self._append(claim.text, urgency=claim.urgency)

    def deliver_text(
        self,
        text: str,
        *,
        expected_chat_id: str,
        reply_to_message_id: int | None = None,
    ) -> str:
        _ = (expected_chat_id, reply_to_message_id)
        return self._append(text, urgency=2)


def _build_proactive_delivery(
    settings: RuntimeSettings, engine: sa.Engine
) -> TelegramProactiveDelivery | _LocalStageProactiveDelivery | None:
    if settings.telegram_bot_token is None:
        if settings.telegram_proactive_chat_id is not None:
            raise RuntimeError("Eva proactive Telegram configuration is incomplete")
        stage_inbox = os.environ.get("EVA_STAGE_PROACTIVE_INBOX_FILE", "").strip()
        if stage_inbox and settings.dashboard_principal_binding_id is not None:
            return _LocalStageProactiveDelivery(Path(stage_inbox))
        return None
    if (settings.telegram_principal_bindings_file is None
            or settings.dashboard_tenant_id is None or settings.dashboard_installation_id is None
            or settings.dashboard_principal_binding_id is None or settings.background_principal_id is None):
        raise RuntimeError("proactive delivery requires the verified private owner binding")
    recipient = PostgresPrivateTelegramRecipient(
        engine,
        TimelineScope(UUID(settings.dashboard_tenant_id), UUID(settings.dashboard_installation_id)),
        owner=UUID(settings.background_principal_id), binding=UUID(settings.dashboard_principal_binding_id),
        bindings=lambda: load_principal_bindings(settings.telegram_principal_bindings_file),
    )
    def current_recipient() -> str:
        return recipient.current_chat_id(now=datetime.now(tz=UTC))
    expected = current_recipient()
    if settings.telegram_proactive_chat_id is not None and settings.telegram_proactive_chat_id != expected:
        raise RuntimeError("configured Telegram recipient differs from verified owner")
    return TelegramProactiveDelivery(
        bot_token=settings.telegram_bot_token, chat_id=settings.telegram_proactive_chat_id,
        recipient_resolver=current_recipient,
    )


def create_runtime_app() -> FastAPI:
    from eva.adapters.model.pydantic_conversation import PydanticConversationModel
    from eva.bootstrap.appliance_mcp_gateway_cli import (
        build_core_embedded_lifespan,
        preboot_sync_gateway_catalog_from_env,
    )
    from eva.bootstrap.household_voice import load_household_voice_authority
    from eva.bootstrap.delegated_work_delivery import (
        private_destination_loader, completion_worker, delivery_status_loader, document_completion_source,
    )

    cat_env = preboot_sync_gateway_catalog_from_env()
    settings = RuntimeSettings.from_environment()
    engine = sa.create_engine(
        sqlalchemy_postgres_dsn(settings.database_dsn),
        pool_pre_ping=True,
        connect_args={
            "prepare_threshold": None,
            "options": "-c plan_cache_mode=force_custom_plan",
        },
    )
    try:
        require_restore_activation(engine)
    except BaseException:
        engine.dispose()
        raise
    if (
        settings.background_tenant_id is None
        or settings.background_installation_id is None
    ):
        raise RuntimeError("Eva runtime tenant and installation scope are required")
    group_consent = PostgresTelegramGroupConsentStore(
        engine,
        tenant_id=settings.background_tenant_id,
        installation_id=settings.background_installation_id,
    )
    telegram_principal_bindings = (
        None
        if settings.telegram_principal_bindings_file is None
        else load_principal_bindings(settings.telegram_principal_bindings_file)
    )
    people_memory_overview = PostgresPeopleMemoryOverview(
        engine,
        tenant_id=settings.background_tenant_id,
        installation_id=settings.background_installation_id,
    )
    from eva.bootstrap.private_conversation_resources import (
        build_private_conversation_resources, load_conversation_identity_pack,
    )

    def current_identity_pack():
        return load_conversation_identity_pack(settings)

    identity_pack = current_identity_pack()
    household_voice = load_household_voice_authority(
        settings, runtime_identity=identity_pack, identity_loader=current_identity_pack,
    )
    memory, identity = build_private_conversation_resources(
        settings, engine, group_consent=group_consent,
        household_voice=household_voice, identity_pack=identity_pack,
    )
    dashboard_voice = build_provider_owner_media(
        settings.external_provider, settings, runtime_identity=identity_pack, identity_loader=current_identity_pack,
    )
    delegated_work_store = None
    delegated_work_commands = None
    delegated_work_actions = None
    delegated_work_service = None
    delegated_research_profile = None
    if settings.delegated_research_enabled:
        from eva.bootstrap.delegated_research import build_public_research_composition
        _, delegated_research_profile = build_public_research_composition(
            model_access_lease_file=Path(settings.conversation_auth_file),
            resource_budget=settings.runtime_resource_budget,
        )
    dashboard_effect_controller = None
    dashboard_owner_principal_id = None
    dashboard_principal_binding_id = None
    dashboard_authority_scope = None
    if settings.dashboard_principal_binding_id is not None:
        assert settings.dashboard_tenant_id is not None
        assert settings.dashboard_installation_id is not None
        assert settings.background_principal_id is not None
        dashboard_owner_principal_id = UUID(settings.background_principal_id)
        dashboard_principal_binding_id = UUID(settings.dashboard_principal_binding_id)
        dashboard_authority_scope = TimelineScope(
            UUID(settings.dashboard_tenant_id), UUID(settings.dashboard_installation_id),
        )
        from eva.bootstrap.native_work_assets import configured_native_work_assets
        delegated_work_store = PostgresDelegatedWorkStore(
            engine,
            TimelineScope(
                UUID(settings.dashboard_tenant_id),
                UUID(settings.dashboard_installation_id),
            ),
            native_required_assets=configured_native_work_assets(producer=True),
        )
        if settings.delegated_work_enabled:
            if telegram_principal_bindings is not None and not telegram_principal_bindings.contains_binding(
                principal_id=str(dashboard_owner_principal_id),
                principal_binding_id=dashboard_principal_binding_id,
            ):
                raise RuntimeError("delegated owner differs from trusted Telegram bindings")
            delegated_work_service = DelegatedWorkOwnerService(
                delegated_work_store,
                delivery_status_loader=(
                    None if settings.telegram_principal_bindings_file is None
                    else delivery_status_loader(
                        delegated_work_store,
                        owner_principal_id=dashboard_owner_principal_id,
                        principal_binding_id=dashboard_principal_binding_id,
                        bindings_loader=lambda: load_principal_bindings(settings.telegram_principal_bindings_file),
                    )
                ),
                delivery_destination_loader=(
                    None if not settings.delegated_result_delivery_enabled
                    else private_destination_loader(
                        owner_principal_id=dashboard_owner_principal_id,
                        principal_binding_id=dashboard_principal_binding_id,
                        bindings_loader=lambda: load_principal_bindings(settings.telegram_principal_bindings_file),
                    )
                ),
                research_profile=delegated_research_profile,
                owner_principal_id=dashboard_owner_principal_id,
                principal_binding_id=dashboard_principal_binding_id,
                conversation_scope=external_timeline_scope(
                    settings.background_tenant_id or "",
                    settings.background_installation_id or "",
                    "delegated work requires the configured conversation scope",
                ),
                private_bridge_principal_loader=(
                    None if settings.telegram_principal_bindings_file is None
                    else lambda: load_principal_bindings(
                        settings.telegram_principal_bindings_file
                    ).private_bridge_principal(
                        principal_id=str(dashboard_owner_principal_id),
                        principal_binding_id=dashboard_principal_binding_id,
                    )
                ),
            )
            delegated_work_actions = PostgresDelegatedWorkActions(engine, delegated_work_service)
            if telegram_principal_bindings is not None:
                delegated_work_commands = DelegatedWorkConversationCommands(
                    service=delegated_work_service,
                )
        dashboard_effect_controller = DashboardActionChainEffectController(
            engine,
            TimelineScope(
                UUID(settings.dashboard_tenant_id),
                UUID(settings.dashboard_installation_id),
            ),
            owner_principal_id=dashboard_owner_principal_id,
            principal_binding_id=dashboard_principal_binding_id,
        )
    if settings.delegated_work_enabled and delegated_work_actions is None:
        raise RuntimeError("delegated work requires the configured dashboard owner")
    document_results = (document_completion_source(engine)
                        if delegated_work_service is not None else None)
    if delegated_work_service is not None:
        delegated_work_service.document_completion_source = document_results
    household_work_server = None
    from eva.bootstrap.completed_contributions import with_completed_contributions
    provider_bundle = with_completed_contributions(settings, engine,
        build_external_provider_bundle(settings.external_provider, engine))
    if settings.delegated_digital_enabled:
        from eva.bootstrap.delegated_digital_composition import build_digital_profile
        if delegated_work_service is None:
            raise ValueError("digital work requires the configured private owner service")
        delegated_work_service.digital_profile = build_digital_profile(settings, provider_bundle)
    if settings.household_work_config_file is not None:
        if (not settings.household_voice_session_enabled
                or delegated_research_profile is None):
            raise ValueError("household work requires existing voice sessions and public research")
        if household_voice is not None:
            from eva.bootstrap.household_work_composition import load_household_work_authority
            from eva.bootstrap.household_work import HouseholdWorkServer
            from eva.adapters.postgres.scoped_delegated_work_actions import ScopedDelegatedWorkActions
            if delegated_work_actions is None:
                raise ValueError("household work requires the existing owner task store")
            scope = delegated_work_store.scope
            work_authority = load_household_work_authority(settings.household_work_config_file,
                scope=scope, profile=delegated_research_profile,
                model_lease_file=Path(settings.conversation_auth_file), voice_authority=household_voice,
                digital_profile=getattr(delegated_work_service, "digital_profile", None))
            if work_authority is not None:
                household_work_server = HouseholdWorkServer(engine, scope, work_authority)
                delegated_work_actions = ScopedDelegatedWorkActions(delegated_work_actions, household_work_server)
    human_understanding_actions = None
    if dashboard_owner_principal_id is not None:
        from eva.providers.human_understanding_actions import HumanUnderstandingActions
        human_understanding_actions = HumanUnderstandingActions(
            engine, source_reader=lambda: runtime._owner_memory_sources(),
            submit=lambda document: runtime._cold_path.submit(document))
    learning_tools = (() if human_understanding_actions is None
                      else human_understanding_actions.conversation_tools())
    from eva.bootstrap.public_lookup import PUBLIC_LOOKUP, build_public_lookup, public_lookup_guidance
    public_lookup = build_public_lookup(settings, engine, delegated_work_actions)
    public_lookup_tools = () if public_lookup is None else (PUBLIC_LOOKUP,)
    from eva.bootstrap.recent_activity import RecentActivityActions, RECENT_ACTIVITY
    from eva.bootstrap.private_activity import PrivateActivityHistory
    from eva.bootstrap.holostage_runtime import (
        HoloStageConversationActions,
        HoloStageSpeechBridge,
        HoloStageVisionBridge,
        MANAGE_HOLOSTAGE,
    )
    from eva.bootstrap.camera_photo_runtime import (
        CameraPhotoConversationActions,
        SEND_CAMERA_PHOTO,
    )
    activity_actions = RecentActivityActions(lambda: runtime._household_conversation_context,
        private_reader=PrivateActivityHistory(lambda: runtime))
    activity_tools = (RECENT_ACTIVITY,)
    holostage_actions = HoloStageConversationActions(lambda: runtime)
    camera_photo_actions = CameraPhotoConversationActions(lambda: runtime)
    holostage_tools = (MANAGE_HOLOSTAGE, SEND_CAMERA_PHOTO)
    delegated_tools = (() if delegated_work_actions is None else delegated_work_actions.conversation_tools(
        include_research=delegated_research_profile is not None,
        include_digital=settings.delegated_digital_enabled))
    if public_lookup is not None:
        delegated_tools = public_lookup_guidance(delegated_tools)
    model = PydanticConversationModel(
        auth_file=Path(settings.conversation_auth_file),
        model=settings.conversation_model,
        reasoning_effort=settings.conversation_reasoning_effort,  # type: ignore[arg-type]
        resource_budget=settings.runtime_resource_budget,
        conversation_tools=(
            (() if provider_bundle is None else provider_bundle.conversation_tools)
            + learning_tools + public_lookup_tools + activity_tools + holostage_tools
            + delegated_tools
        ),
    )
    stripe_publication = (
        None
        if settings.stripe_account_id is None or settings.stripe_secret_key is None
        else StripePublicationAdapter(
            StripePublicationConfig(
                account_id=settings.stripe_account_id,
                secret_key=settings.stripe_secret_key,
                fulfillment_base_url=settings.commerce_public_base_url or "",
                live_mode=settings.stripe_live_mode,
            )
        )
    )
    stripe_webhook = (
        None
        if settings.stripe_webhook_secret is None
        else StripeWebhookVerifier(
            StripeWebhookConfig(
                signing_secret=settings.stripe_webhook_secret,
                live_mode=settings.stripe_live_mode,
            )
        )
    )
    proactive_delivery = _build_proactive_delivery(settings, engine)
    file_batch = (
        None
        if settings.file_batch_root is None
        else LocalMarkdownBatchAdapter(Path(settings.file_batch_root))
    )
    validated_file_edit = (
        None
        if settings.file_batch_root is None
        else LocalValidatedTextEditAdapter(Path(settings.file_batch_root))
    )
    repository_improvement = (
        None
        if settings.file_batch_root is None
        else LocalRepositoryImprovementAdapter(Path(settings.file_batch_root))
    )
    fanout_delivery = (
        None
        if settings.fanout_recipient_endpoints is None
        else HttpFanoutDeliverySink(
            recipient_endpoints=settings.fanout_recipient_endpoints,
            allow_insecure_http=settings.fanout_allow_insecure_http,
        )
    )
    native_research = owner_research = None
    if callable(getattr(model, "research_configuration_sha256", None)):
        from eva.adapters.model.research_tools import NativeResearchTool
        from eva.adapters.postgres.external_conversation_tools import PostgresExternalConversationTools
        research_adapter = NativeResearchTool(model, PostgresConversationActions._validated_research_arguments)
        native_research = PostgresExternalConversationTools(engine, research_adapter, research_adapter)
        from eva.bootstrap.background_research import owner_research_tools
        owner_research = owner_research_tools(engine, model)
    initiative_adopter = None
    if dashboard_owner_principal_id is not None:
        from eva.adapters.postgres.initiative_adoption import PostgresOwnerConversationInitiativeAdopter
        from eva.adapters.postgres.private_owner import PostgresPrivateOwnerResolver

        def current_initiative_bindings():
            if settings.telegram_principal_bindings_file is None:
                raise ConversationConflict("private initiative bridge is not configured")
            return load_principal_bindings(settings.telegram_principal_bindings_file)

        initiative_owner = PostgresPrivateOwnerResolver(
            engine, tenant_id=settings.background_tenant_id,
            installation_id=settings.background_installation_id,
            owner=dashboard_owner_principal_id, binding=dashboard_principal_binding_id,
            authority_scope=dashboard_authority_scope,
            bindings_loader=current_initiative_bindings,
        )
        initiative_adopter = PostgresOwnerConversationInitiativeAdopter(
            lambda: runtime._initiative_authority(), initiative_owner,
        )
    conversation_actions = PostgresConversationActions(
        engine,
        initiative_adopter=initiative_adopter,
        research=model,
        native_research=native_research,
        owner_research=owner_research,
        file_batch=file_batch,
        validated_file_edit=validated_file_edit,
        repository_improvement=repository_improvement,
        repository_improvement_model=(
            None if repository_improvement is None else model
        ),
        fanout_delivery=fanout_delivery,
        durable_goal_provider=settings.durable_goal_provider,
        durable_goal_recipients=settings.durable_goal_recipients,
        external_tools=(
            (() if provider_bundle is None else provider_bundle.external_tools)
            + (() if human_understanding_actions is None else (human_understanding_actions,))
            + (() if delegated_work_actions is None else (delegated_work_actions,))
            + (() if public_lookup is None else (public_lookup,))
            + (activity_actions, holostage_actions, camera_photo_actions)
        ),
    )
    from eva.bootstrap.contact_catalog import discoverable_contact_actions

    contact_model = (None if settings.conversation_contact_model is None else
        PydanticConversationModel(
            auth_file=Path(settings.conversation_auth_file),
            model=settings.conversation_contact_model,
            discoverable_action_names=discoverable_contact_actions(settings.external_provider),
            reasoning_effort=settings.conversation_contact_reasoning_effort,
            resource_budget=settings.runtime_resource_budget,
            conversation_tools=(
                (() if provider_bundle is None else provider_bundle.conversation_tools)
                + learning_tools + public_lookup_tools + activity_tools + holostage_tools
                + delegated_tools
            ),
        ))
    from eva.bootstrap.private_continuity import search_private_history
    conversation = LivingConversation(
        memory, model, identity, conversation_actions, contact_model=contact_model,
        history_search=lambda turn, query: search_private_history(runtime, turn, query),
    )
    sensory_store = (
        None
        if settings.background_tenant_id is None
        or settings.background_installation_id is None
        else PostgresSensoryEventStore(
            engine,
            tenant_id=settings.background_tenant_id,
            installation_id=settings.background_installation_id,
            recovery_started_at=datetime.now(tz=UTC).replace(microsecond=0),
            historical_group_size=16,
            decision_lease_seconds=300,
            max_historical_batch_age_seconds=1800,
            initiative_principal_id=settings.background_principal_id,
            initiative_authorizer=lambda: runtime._initiative_authority().policy(),
        )
    )
    from eva.bootstrap.camera_observer import camera_observer_source
    sensory_source = camera_observer_source(None if provider_bundle is None else provider_bundle.event_source)
    sensory_worker = (
        None
        if provider_bundle is None
        or provider_bundle.event_source is None
        or sensory_store is None
        else SensoryIngestionWorker(
            sensory_source,
            sensory_store,
        )
    )
    idle_tasks = ()
    service_tasks = ()
    from eva.adapters.postgres.work_source_retention import WorkSourceRetention
    memory_outbox = PostgresMemoryOutbox(
        engine,
        tenant_id=settings.background_tenant_id or "",
        installation_id=settings.background_installation_id or "",
        work_source_retention=(None if delegated_work_store is None else WorkSourceRetention(delegated_work_store)),
    )
    reflection_budget = (
        None
        if settings.runtime_resource_budget is None
        else PostgresDailyReflectionBudget(
            engine,
            tenant_id=settings.background_tenant_id or "",
            installation_id=settings.background_installation_id or "",
            resource_budget=settings.runtime_resource_budget,
        )
    )
    storage_budget = (
        None
        if settings.runtime_resource_budget is None
        else PostgresMemoryStorageBudget(
            engine,
            tenant_id=settings.background_tenant_id or "",
            installation_id=settings.background_installation_id or "",
            resource_budget=settings.runtime_resource_budget,
        )
    )
    conversation_erasure = (
        None
        if settings.background_tenant_id is None
        or settings.background_installation_id is None
        else PostgresConversationJournal(
            engine,
            external_timeline_scope(
                settings.background_tenant_id,
                settings.background_installation_id,
                "conversation erasure scope is required",
            ),
        )
    )
    restore_authority_erasure = (
        None
        if settings.portable_restore_authority_file is None
        or settings.dashboard_installation_id is None
        else PrivateRestoreAuthorityStore(
            Path(settings.portable_restore_authority_file),
            source_installation_id=settings.dashboard_installation_id,
        )
    )
    memory_writer = BudgetedConversationMemoryWriter(memory, storage_budget)
    prototype_store = PostgresPersonalPrototypeStore(
        engine, lease_seconds=settings.personal_interest_lease_seconds
    )
    release_store = PostgresPersonalProductReleaseStore(
        engine, lease_seconds=settings.personal_interest_lease_seconds
    )
    if (
        settings.background_tenant_id is not None
        and settings.background_installation_id is not None
    ):
        interest_worker = PersonalInterestWorker(
            PostgresPersonalInterestStore(
                engine, lease_seconds=settings.personal_interest_lease_seconds
            ),
            model,
            memory_writer,
            execute_native=lambda claim: runtime.execute_native_initiative(claim),
        )
        prototype_worker = PersonalPrototypeWorker(
            prototype_store,
            model,
            memory_writer,
        )
        release_worker = PersonalProductReleaseWorker(
            release_store, model, memory_writer
        )
        decision_worker = (
            None
            if settings.background_principal_id is None or sensory_store is None
            else SensoryDecisionWorker(
                sensory_store,
                model,
                memory,
                identity,
                tenant_id=settings.background_tenant_id,
                installation_id=settings.background_installation_id,
                principal_id=settings.background_principal_id,
                # Background conversations retain the canonical owner. The memory
                # adapter resolves trusted aliases under the current private binding.
                admission_blocker=model.autonomous_admission_blocker,
                clock=lambda: datetime.now(tz=UTC).replace(microsecond=0),
                revalidator=(
                    provider_bundle.event_source
                    if provider_bundle is not None
                    and isinstance(provider_bundle.event_source, SensoryEventRevalidatorPort)
                    else None
                ),
            )
        )
        def private_capability_context(policy, mandate_sha, now):
            # Capture existing host declarations only. Actual discovery and work
            # still require the normal durable native admission and executor.
            from eva.application.private_capability_context import (
                build_private_capability_context,
            )

            names = set()
            if policy.get("enabled") is True:
                for capability in policy.get("capabilities", []):
                    names.add(capability["action_name"])
                    if capability.get("tool_name"):
                        names.add(capability["tool_name"])
                digital = policy.get("digital_work", {})
                if digital.get("enabled", True) is True:
                    names.update(digital.get("capability_ids", []))
            descriptors = model.private_action_descriptors(names)
            if (delegated_work_service is not None
                    and delegated_work_service.digital_profile is not None
                    and provider_bundle is not None):
                from eva.bootstrap.delegated_digital_composition import digital_tools

                digital_descriptors, _ = digital_tools(provider_bundle)
                descriptors.update({tool.name: {
                    "name": tool.name, "description": tool.description,
                    "parameters": tool.input_schema,
                } for tool in digital_descriptors if tool.name in names})
            return build_private_capability_context(
                policy, mandate_sha, observed_at=now, descriptors=descriptors,
            )

        from eva.adapters.postgres.initiative_failure_context import recorded_failure
        context_review_store = (
            None if settings.background_principal_id is None else PostgresSensoryEventStore(
                engine, tenant_id=settings.background_tenant_id,
                installation_id=settings.background_installation_id,
                initiative_principal_id=settings.background_principal_id,
                initiative_authorizer=lambda: runtime._initiative_authority().policy(),
                initiative_failure_context_reader=lambda intent_id, now: recorded_failure(
                    runtime._initiative_authority(), intent_id, now=now),
                context_reviews_only=True, decision_lease_seconds=300,
                private_review_profile=getattr(model, "private_opportunity_profile", None),
                private_capability_context_reader=(private_capability_context
                    if callable(getattr(model, "private_action_descriptors", None)) else None),
                attention_source_resolver=(None if provider_bundle is None else
                    getattr(provider_bundle.event_source, "attention_source", None)),
                private_work_context_reader=(None if delegated_work_service is None
                    else delegated_work_service.private_initiative_work_context),
            )
        )
        from eva.bootstrap.private_continuity import (
            private_initiative_day_context, private_initiative_day_context_current,
        )
        context_decision_worker = (
            None
            if settings.background_principal_id is None or context_review_store is None
            else SensoryDecisionWorker(
                context_review_store,
                model,
                memory,
                identity,
                tenant_id=settings.background_tenant_id,
                installation_id=settings.background_installation_id,
                principal_id=settings.background_principal_id,
                # Background conversations retain the canonical owner. The memory
                # adapter resolves trusted aliases under the current private binding.
                admission_blocker=model.autonomous_admission_blocker,
                context_review_budget=reflection_budget,
                context_review_authorizer=lambda: runtime._initiative_authority().policy(),
                context_review_admission=lambda claim, now: admit_initiative_review(
                    runtime._initiative_authority(), model, reflection_budget, claim, now=now),
                source_outcome_reader=lambda now, work_id=None: runtime._initiative_source_outcomes(now=now, work_id=work_id),
                private_day_context_reader=lambda now: private_initiative_day_context(runtime, now=now),
                private_day_context_revalidator=lambda context, now: private_initiative_day_context_current(runtime, context, now=now),
                dispatch_ready=lambda: not runtime._cold_path.foreground_active,
                clock=lambda: datetime.now(tz=UTC).replace(microsecond=0),

            )
        )
        if context_review_store is not None and proactive_delivery is not None:
            from eva.bootstrap.native_initiative_work import private_contact_delivery
            service_tasks = (*service_tasks,
                private_contact_delivery(context_review_store, proactive_delivery,
                    can_send=lambda: not runtime._cold_path.foreground_active))
        expression_worker = (
            None
            if sensory_store is None or proactive_delivery is None
            else ProactiveExpressionWorker(
                sensory_store,
                proactive_delivery,
                channel="telegram",
            )
        )

        def explore_one_interest() -> str:
            now = datetime.now(tz=UTC).replace(microsecond=0)
            return interest_worker.run_once(
                tenant_id=settings.background_tenant_id or "",
                installation_id=settings.background_installation_id or "",
                now=now,
            )

        def build_one_prototype() -> str:
            now = datetime.now(tz=UTC).replace(microsecond=0)
            return prototype_worker.run_once(
                tenant_id=settings.background_tenant_id or "",
                installation_id=settings.background_installation_id or "",
                now=now,
            )

        def prepare_one_release() -> str:
            now = datetime.now(tz=UTC).replace(microsecond=0)
            return release_worker.run_once(
                tenant_id=settings.background_tenant_id or "",
                installation_id=settings.background_installation_id or "",
                now=now,
            )

        _will_min_interval_s = max(
            0.0, float(os.environ.get("EVA_WILL_MIN_INTERVAL_SECONDS", "2700"))
        )
        _will_last_sensory_mono = 0.0
        _will_last_private_mono = 0.0

        def _in_will_quiet_hours() -> bool:
            if _will_min_interval_s <= 0.0:
                return False
            try:
                from zoneinfo import ZoneInfo

                local_now = datetime.now(ZoneInfo("Europe/Amsterdam"))
                hm = local_now.hour * 60 + local_now.minute
                return hm >= (22 * 60 + 30) or hm < (7 * 60 + 30)
            except Exception:
                return False

        def evaluate_one_sensory_event() -> str:
            nonlocal _will_last_sensory_mono
            if decision_worker is None:
                return "idle"
            if _in_will_quiet_hours():
                return "idle"
            now_mono = time.monotonic()
            if _will_last_sensory_mono > 0.0 and _will_min_interval_s > 0.0:
                if (now_mono - _will_last_sensory_mono) < _will_min_interval_s:
                    return "idle"
            outcome = decision_worker.run_once(
                now=datetime.now(tz=UTC).replace(microsecond=0)
            )
            if outcome != "idle":
                _will_last_sensory_mono = now_mono
            return outcome

        def deliver_one_proactive_expression() -> str:
            if expression_worker is None:
                return "idle"
            return expression_worker.run_once(
                now=datetime.now(tz=UTC).replace(microsecond=0)
            )

        def consider_one_private_opportunity() -> str:
            nonlocal _will_last_private_mono
            if context_review_store is None or context_decision_worker is None:
                return "idle"
            now_mono = time.monotonic()
            if _will_last_private_mono > 0.0 and _will_min_interval_s > 0.0:
                if (now_mono - _will_last_private_mono) < _will_min_interval_s or _in_will_quiet_hours():
                    return "idle"
            # Check current authority before private recall as well as at adoption/dispatch.
            try:
                runtime._initiative_authority().policy()
            except Exception:
                return "idle"
            if model.autonomous_admission_blocker() is not None:
                return "idle"
            now = datetime.now(tz=UTC).replace(microsecond=0)
            context_review_store.schedule_context_review(now=now,
                source_outcomes=runtime._initiative_source_outcomes(now=now))
            outcome = context_decision_worker.run_once(now=now)
            if outcome != "idle":
                _will_last_private_mono = now_mono
            return outcome

        # Adopt before executing so newly selected work does not wait another
        # full idle interval. The cold path rechecks foreground/capacity before
        # each step, including the handoff to interest execution.
        idle_tasks = (
            consider_one_private_opportunity,
            explore_one_interest,
            build_one_prototype,
            prepare_one_release,
            evaluate_one_sensory_event,
            deliver_one_proactive_expression,
        )
    if (settings.delegated_result_delivery_enabled
            and delegated_work_service is not None and proactive_delivery is not None
            and settings.telegram_principal_bindings_file is not None):
        result_delivery = completion_worker(
            delegated_work_store, proactive_delivery, document_source=document_results,
            bindings_loader=lambda: load_principal_bindings(settings.telegram_principal_bindings_file),
        )
        # Requested work must return while conversation and memory retention
        # remain active. Existing delivery claims still govern every send.
        service_tasks = (*service_tasks, result_delivery.run_once)
    if (settings.delegated_result_delivery_enabled and proactive_delivery is not None
            and dashboard_owner_principal_id is not None
            and dashboard_principal_binding_id is not None
            and dashboard_authority_scope is not None):
        from eva.adapters.postgres.owner_initiatives import PostgresOwnerInitiatives
        from eva.adapters.postgres.initiative_delivery import InitiativeCompletionDelivery
        initiative_delivery = InitiativeCompletionDelivery(
            PostgresOwnerInitiatives(engine,
                tenant_id=settings.background_tenant_id,
                installation_id=settings.background_installation_id,
                owner=dashboard_owner_principal_id, binding=dashboard_principal_binding_id,
                authority_scope=dashboard_authority_scope),
            proactive_delivery, lambda: runtime._initiative_authority().policy(),
        )
        service_tasks = (*service_tasks, initiative_delivery.run_once)
    if delegated_work_service is not None:
        from eva.adapters.postgres.scheduled_work import ScheduledOwnerWork
        scheduled_work = ScheduledOwnerWork(delegated_work_service)
        from eva.bootstrap.native_initiative_work import refresh_one_unstarted_native, resume_one_rate_limited_repair

        _native_refresh_cooldown_s = 12.0 if settings.cold_path_idle_seconds >= 5.0 else 0.0
        _next_native_refresh_mono = 0.0

        def refresh_one_native_admission():
            nonlocal _next_native_refresh_mono
            # Deterministic queue maintenance must run even while pending work
            # intentionally closes the optional model/idle capacity gate.
            if not settings.background_work_enabled:
                return "idle"
            now_mono = time.monotonic()
            if _native_refresh_cooldown_s > 0.0 and now_mono < _next_native_refresh_mono:
                return "idle"
            refreshed = refresh_one_unstarted_native(delegated_work_service)
            outcome = resume_one_rate_limited_repair(delegated_work_service) if refreshed == "idle" else refreshed
            _next_native_refresh_mono = (now_mono + _native_refresh_cooldown_s) if outcome == "idle" else 0.0
            return outcome

        service_tasks = (refresh_one_native_admission, scheduled_work.run_once, *service_tasks)
    if household_work_server is not None and getattr(household_work_server.authority, "digital_profile", None) is not None:
        from eva.bootstrap.household_work_corrections import HouseholdScheduledWork
        household_schedules = HouseholdScheduledWork(household_work_server)
        service_tasks = (*service_tasks, household_schedules.run_once)
    from eva.bootstrap.household_provision_runtime import configured_household_provision_runtime
    household_provision_runtime = configured_household_provision_runtime(engine,
        owner_loader=lambda: runtime._owner_initiatives())
    if settings.delegated_result_delivery_enabled and household_work_server is not None:
        from eva.providers.contracts import ProviderServiceContext
        provider_services = build_provider_services(settings.external_provider,
            ProviderServiceContext(
                engine=engine, work_server=household_work_server,
                shared_output=household_voice, model=model, memory=memory,
                identity=identity, budget=reflection_budget,
                principal_id=settings.background_principal_id,
                current_authority=lambda: runtime._initiative_authority().policy(),
                source_store=sensory_store,
                foreground_active=lambda: runtime._cold_path.foreground_active,
                household_provision_factory=(None if household_provision_runtime is None
                                             else household_provision_runtime.factory_for)))
        service_tasks = (*service_tasks, *provider_services.tasks)
        if provider_services.owns_sensory_decisions:
            idle_tasks = tuple(task for task in idle_tasks
                               if task is not evaluate_one_sensory_event)
    if delegated_work_service is not None:
        from eva.bootstrap.delegated_work_memory import DelegatedWorkMemory
        work_memory = DelegatedWorkMemory(
            engine, delegated_work_service, lambda document: runtime._cold_path.submit(document))
        service_tasks = (*service_tasks, work_memory.run_once)
    from eva.bootstrap.native_initiative_work import (
        admit_initiative_review, subscription_initiative_available,
    )
    from eva.bootstrap.idle_capacity import idle_capacity_available
    runtime = PostgresHindsightMemoryRuntime(
        engine,
        memory,
        conversation,
        HindsightColdPathWorker(
            memory,
            idle_seconds=settings.cold_path_idle_seconds,
            idle_tasks=idle_tasks,
            idle_capacity=lambda: idle_capacity_available(
                model=model, reflection_budget=reflection_budget,
                delegated_work_store=delegated_work_store,
                initiative_capacity=lambda: subscription_initiative_available(
                    runtime._initiative_authority(), model),
            ),
            service_tasks=service_tasks,
            outbox=memory_outbox,
            reflection_budget=reflection_budget,
            storage_budget=storage_budget,
            conversation_erasure=conversation_erasure,
            restore_authority_erasure=restore_authority_erasure,
        ),
        prototype_store,
        release_store,
        conversation_actions,
        sensory_worker,
        sensory_store,
        model,
        conversation_maximum_requests=settings.conversation_maximum_requests,
        background_work_enabled=settings.background_work_enabled,
        stripe_publication=stripe_publication,
        stripe_webhook=stripe_webhook,
        commerce_tenant_id=settings.background_tenant_id,
        commerce_installation_id=settings.background_installation_id,
        runtime_tenant_id=settings.background_tenant_id,
        runtime_installation_id=settings.background_installation_id,
        group_consent=group_consent,
        household_consent=household_voice,
        people_memory_overview=people_memory_overview,
        delegated_work_store=delegated_work_store,
        telegram_principal_bindings=telegram_principal_bindings,
        delegated_work_commands=delegated_work_commands,
        delegated_work_owner_service=delegated_work_service,
        dashboard_effect_controller=dashboard_effect_controller,
        dashboard_owner_principal_id=dashboard_owner_principal_id,
        dashboard_principal_binding_id=dashboard_principal_binding_id,
        dashboard_authority_scope=dashboard_authority_scope,
        telegram_principal_bindings_loader=(
            None if settings.telegram_principal_bindings_file is None
            else lambda: load_principal_bindings(settings.telegram_principal_bindings_file)
        ),
        memory_storage_budget=storage_budget,
        household_provision_runtime=household_provision_runtime,
    )
    if delegated_work_store is not None:
        delegated_work_store._initiative_authority_loader = runtime._initiative_authority
    runtime._work_memory = None if delegated_work_service is None else work_memory
    from eva.bootstrap.self_repair import compose_self_repair
    runtime._self_repair = compose_self_repair(runtime)
    from eva.bootstrap.component_maintenance import compose_component_maintenance
    runtime._component_maintenance = compose_component_maintenance(
        runtime, attention_store=locals().get("context_review_store"))
    from eva.adapters.postgres.household_observation_probe import PostgresHouseholdObservationProbe
    from eva.application.household_observation import HouseholdObservationLedger
    from eva.bootstrap.delegated_work_service import _provider_release
    _rel_sel = _provider_release()
    runtime._household_observation = HouseholdObservationLedger(
        release_id=f"rel-{_rel_sel.worker_program_sha256[:16]}-{_rel_sel.engine_release_sha256[:16]}",
        runtime_metrics_probe=PostgresHouseholdObservationProbe(
            engine,
            tenant_id=settings.dashboard_tenant_id,
            installation_id=settings.dashboard_installation_id,
        ),
    )
    _last_idle_obs_monotonic = [0.0]

    def _observe_zero_token_idle_tick() -> str:
        now_m = time.monotonic()
        if (
            not runtime._cold_path.foreground_active
            and (now_m - _last_idle_obs_monotonic[0]) >= 60.0
        ):
            _last_idle_obs_monotonic[0] = now_m
            try:
                runtime._household_observation.record_zero_token_idle_tick(count=1)
            except Exception:
                pass
        return "idle"

    if runtime._self_repair is not None:
        def _run_self_repair_and_observe() -> object:
            repair_state = runtime._self_repair.run_once()
            if repair_state == "completed":
                try:
                    runtime._household_observation.record_self_repair_verified(
                        resolved_critical=True
                    )
                except Exception:
                    pass
            return repair_state

        runtime._cold_path._service_tasks = (
            *runtime._cold_path._service_tasks,
            _run_self_repair_and_observe,
            _observe_zero_token_idle_tick,
        )
    else:
        runtime._cold_path._service_tasks = (
            *runtime._cold_path._service_tasks,
            _observe_zero_token_idle_tick,
        )
    from eva.bootstrap.household_continuity import HouseholdConversationContext
    runtime._household_conversation_context = (None if household_work_server is None
        else HouseholdConversationContext(household_work_server))
    runtime._holostage_speech = HoloStageSpeechBridge.from_runtime_settings(
        settings, dashboard_voice=dashboard_voice
    )
    runtime._holostage_vision = HoloStageVisionBridge.from_runtime_settings(settings)
    native_voice = (None if household_voice is None else household_voice.build_service(
        runtime=runtime, engine=engine, work_server=household_work_server,
    ))
    runtime.embedded_lifespan = build_core_embedded_lifespan(  # type: ignore[attr-defined]
        engine=engine,
        runtime=runtime,
        settings=settings,
        catalog_env=cat_env,
    )
    from eva.bootstrap.component_observations import configured_component_observer
    app = create_app(
        runtime,
        native_voice=native_voice,
        dashboard_access_token=settings.dashboard_access_token,
        dashboard_identity_loader=current_identity_pack,
        dashboard_voice=dashboard_voice,
        browser_session=browser_session_from_environment(),
        component_observer=configured_component_observer(),
    )
    if household_voice is not None and settings.household_voice_session_enabled:
        from eva.adapters.model.openai_codex_provider import warm_codex_dependencies
        warm_codex_dependencies()
        from eva.adapters.api.household_voice_session import install_household_voice_session
        if household_work_server is not None and proactive_delivery is not None:
            from eva.bootstrap.voice_identity import VoiceIdentity
            recipient = PostgresPrivateTelegramRecipient(engine, runtime._dashboard_authority_scope,
                owner=runtime._dashboard_owner_principal_id, binding=runtime._dashboard_principal_binding_id,
                bindings=runtime._telegram_principal_bindings_loader)
            runtime._voice_identity = VoiceIdentity(household_work_server, runtime, proactive_delivery,
                lambda: recipient.current_chat_id(now=datetime.now(UTC)))
        install_household_voice_session(app, runtime=runtime, authority=household_voice,
                                        work_server=household_work_server)
    return app


__all__ = [
    "PostgresHindsightMemoryRuntime",
    "RuntimeSettings",
    "create_runtime_app",
]
