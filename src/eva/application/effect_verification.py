"""Declarative, connector-neutral projection for independent effect proof."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from eva.application.task_runtime import engine
from eva.contracts.base import JsonValue
from eva.contracts.canonical_json import canonical_sha256


class EffectVerificationError(ValueError):
    """A verification projection or the selected state is invalid."""


@dataclass(frozen=True, slots=True)
class EffectVerificationField:
    """Map one host-owned expected value to one provider-state value."""

    name: str
    expected_source: Literal["arguments", "resource"]
    expected_pointer: str
    observed_pointer: str

    def __post_init__(self) -> None:
        engine().verification_field(self)

    def authority_payload(self) -> dict[str, JsonValue]:
        return {
            "expectedPointer": self.expected_pointer,
            "expectedSource": self.expected_source,
            "name": self.name,
            "observedPointer": self.observed_pointer,
        }


@dataclass(frozen=True, slots=True)
class EffectVerificationProjection:
    """Select the exact comparable proof fields without executable code."""

    fields: tuple[EffectVerificationField, ...]

    def __post_init__(self) -> None:
        engine().verification_fields(self.fields)

    def authority_payload(self) -> dict[str, JsonValue]:
        return {
            "contract": "EffectVerificationProjection/v1",
            "fields": [field.authority_payload() for field in self.fields],
        }

    def project_expected(
        self, resource: str, arguments: dict[str, JsonValue]
    ) -> dict[str, JsonValue]:
        return engine().verification_project(self.fields, arguments, resource, True)

    def project_observed(self, state: JsonValue) -> dict[str, JsonValue]:
        return engine().verification_project(self.fields, state, None, False)

    def matches(
        self,
        *,
        resource: str,
        arguments: dict[str, JsonValue],
        observed_state: JsonValue,
    ) -> bool:
        """Compare canonical JSON, so booleans never equal numeric lookalikes."""

        return canonical_sha256(self.project_expected(resource, arguments)) == (
            canonical_sha256(self.project_observed(observed_state))
        )

    @classmethod
    def from_authority_payload(
        cls, payload: object
    ) -> "EffectVerificationProjection":
        return engine().verification_from_authority(cls, payload)


__all__ = [
    "EffectVerificationError",
    "EffectVerificationField",
    "EffectVerificationProjection",
]
