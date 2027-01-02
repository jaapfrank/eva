"""Host validation for bounded multi-tool plans using Eva's existing contracts."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from eva.application.task_runtime import engine
from eva.application.effect_verification import EffectVerificationProjection
from eva.contracts.base import JsonValue, validate_json_value
from eva.contracts.canonical_json import canonical_sha256
from eva.contracts.identity import PolicyPack
from eva.contracts.planning import (
    ModelDecision,
    PlanModelInput,
    ProposedAction,
    ValidatedPlan,
    ValidatedStep,
)


ToolEffectClass = Literal["read", "effect"]
RequestValidator = Callable[[str, dict[str, JsonValue]], None]


class ActionChainValidationError(ValueError):
    """A model plan differs from the host-owned capability and policy catalog."""


@dataclass(frozen=True, slots=True)
class ActionToolDescriptor:
    """Sanitized host authority for one tool that may appear in a model plan."""

    operation: str
    effect_class: ToolEffectClass
    permission_class: str
    input_schema_sha256: str
    output_schema_sha256: str
    validator_sha256: str
    policy_scope_sha256: str
    proof_floor: str
    enabled: bool
    validate_request: RequestValidator
    effect_verification: EffectVerificationProjection | None = None

    def __post_init__(self) -> None:
        engine().action_descriptor(self)

    def authority_payload(self) -> dict[str, JsonValue]:
        payload = self._manifest_payload()
        return {"capability_manifest_id": f"capability:sha256:{canonical_sha256(payload)}", **payload}

    @property
    def capability_manifest_id(self) -> str:
        """Content address that makes validator or authority drift change the plan."""

        return f"capability:sha256:{canonical_sha256(self._manifest_payload())}"

    def _manifest_payload(self) -> dict[str, JsonValue]:
        payload: dict[str, JsonValue] = {
            "effect_class": self.effect_class,
            "enabled": self.enabled,
            "input_schema_sha256": self.input_schema_sha256,
            "operation": self.operation,
            "output_schema_sha256": self.output_schema_sha256,
            "permission_class": self.permission_class,
            "policy_scope_sha256": self.policy_scope_sha256,
            "proof_floor": self.proof_floor,
            "validator_sha256": self.validator_sha256,
        }
        if self.effect_verification is not None:
            payload["effect_verification"] = (
                self.effect_verification.authority_payload()
            )
        return payload


class ActionToolCatalog:
    """Immutable per-turn allowlist; model output cannot add a capability."""

    def __init__(self, descriptors: tuple[ActionToolDescriptor, ...]) -> None:
        self._descriptors, self._by_operation = engine().action_catalog(descriptors)

    @property
    def sha256(self) -> str:
        return canonical_sha256(
            [descriptor.authority_payload() for descriptor in self._descriptors]
        )

    @property
    def enabled_operations(self) -> tuple[str, ...]:
        return tuple(
            descriptor.operation
            for descriptor in self._descriptors
            if descriptor.enabled
        )

    def authority_snapshot(self) -> dict[str, JsonValue]:
        """Return the complete sanitized authority used to validate one plan."""

        descriptors: list[JsonValue] = [descriptor.authority_payload() for descriptor in self._descriptors]
        return {"catalog_sha256": canonical_sha256(descriptors), "descriptors": descriptors}

    def require(self, operation: str) -> ActionToolDescriptor:
        return engine().action_require(self, operation)

    def plan_capability_manifest_id(self, operation: str) -> str:
        """Bind a chosen descriptor and the complete active catalog into one ID."""

        descriptor = self.require(operation)
        return _plan_manifest(self.sha256, descriptor.capability_manifest_id)


def _plan_manifest(catalog_sha256: str, descriptor_manifest_id: str) -> str:
    digest = canonical_sha256({
        "catalog_sha256": catalog_sha256,
        "descriptor_manifest_id": descriptor_manifest_id,
    })
    return f"capability:plan:{digest}"


def _validated_step(
    action: ProposedAction, descriptor: ActionToolDescriptor, catalog: ActionToolCatalog,
) -> ValidatedStep:
    return ValidatedStep(
        step_id=action.action_id, kind=descriptor.effect_class,
        operation=action.operation, resource=action.resource,
        input_schema_sha256=descriptor.input_schema_sha256,
        output_schema_sha256=descriptor.output_schema_sha256,
        depends_on=action.depends_on,
        capability_manifest_id=catalog.plan_capability_manifest_id(action.operation),
        proof_floor=descriptor.proof_floor,
    )


def validate_model_decision(
    decision: ModelDecision,
    plan_input: PlanModelInput,
    catalog: ActionToolCatalog,
    policy: PolicyPack,
    *,
    deadline: str,
) -> ValidatedPlan:
    """Turn one model proposal into a bounded host-owned ``ValidatedPlan/v1``."""

    validated_steps, effect_attempts, policy_sha256 = engine().chain_steps(
        decision, plan_input, catalog, policy,
    )
    return ValidatedPlan(
        schema_version=1,
        contract="ValidatedPlan/v1",
        episode_id=decision.episode_id,
        generation=decision.generation,
        model_decision_sha256=canonical_sha256(decision),
        policy_sha256=policy_sha256,
        steps=[step.model_dump(mode="json") for step in validated_steps],
        maximum_connector_calls=len(validated_steps),
        maximum_effect_attempts=effect_attempts,
        maximum_visible_deliveries=0,
        deadline=deadline,
    )


def action_chain_thread_id(plan: ValidatedPlan) -> str:
    digest = canonical_sha256(
        [plan.episode_id, plan.generation, canonical_sha256(plan)]
    )
    return f"action-chain:{digest[:48]}"


def action_chain_step_operation_id(plan: ValidatedPlan, step_id: str) -> str:
    if step_id not in {step.step_id for step in plan.steps}:
        raise ValueError("action chain step does not belong to the plan")
    digest = canonical_sha256(
        [plan.episode_id, plan.generation, canonical_sha256(plan), step_id]
    )
    return f"action-chain-step:{digest[:48]}"


def validate_admitted_action_chain(
    decision: ModelDecision,
    plan: ValidatedPlan,
    authority_snapshot: dict[str, JsonValue],
) -> str:
    """Revalidate the exact model decision, plan and full catalog binding."""

    return engine().chain_admitted(decision, plan, authority_snapshot)


def validate_action_chain_requests(
    decision: ModelDecision, catalog: ActionToolCatalog
) -> None:
    """Recheck exact request arguments at the durable admission boundary."""

    engine().chain_requests(decision, catalog)


def _validate_authority_snapshot(
    snapshot: dict[str, JsonValue],
) -> tuple[dict[str, dict[str, Any]], str]:
    return engine().chain_authority(snapshot)


__all__ = [
    "ActionChainValidationError",
    "ActionToolCatalog",
    "ActionToolDescriptor",
    "action_chain_step_operation_id",
    "action_chain_thread_id",
    "validate_admitted_action_chain",
    "validate_action_chain_requests",
    "validate_model_decision",
]
