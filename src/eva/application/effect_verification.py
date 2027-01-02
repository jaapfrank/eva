"""Declarative, connector-neutral projection for independent effect proof."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from eva.application.task_runtime import engine
from eva.contracts.base import JsonValue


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
        engine().effect_field(self.name, self.expected_source, self.expected_pointer, self.observed_pointer)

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
        engine().effect_projection(self.fields)

    def authority_payload(self) -> dict[str, JsonValue]:
        return {
            "contract": "EffectVerificationProjection/v1",
            "fields": [field.authority_payload() for field in self.fields],
        }

    def project_expected(
        self, resource: str, arguments: dict[str, JsonValue]
    ) -> dict[str, JsonValue]:
        return engine().effect_project(self.fields, arguments, True, resource)

    def project_observed(self, state: JsonValue) -> dict[str, JsonValue]:
        return engine().effect_project(self.fields, state, False, None)

    def matches(
        self,
        *,
        resource: str,
        arguments: dict[str, JsonValue],
        observed_state: JsonValue,
    ) -> bool:
        """Compare canonical JSON, so booleans never equal numeric lookalikes."""

        return engine().effect_matches(self.fields, resource, arguments, observed_state)

    @classmethod
    def from_authority_payload(
        cls, payload: object
    ) -> "EffectVerificationProjection":
        fields = engine().effect_authority(payload)
        projection = cls(tuple(EffectVerificationField(*row) for row in fields))
        if projection.authority_payload() != payload:
            raise EffectVerificationError("verification projection is not canonical")
        return projection


def _resolve(value: JsonValue, pointer: str) -> JsonValue:
    return engine().effect_resolve(value, pointer)


def _pointer_tokens(pointer: str) -> tuple[str, ...]:
    return tuple(engine().effect_pointer(pointer))


__all__ = [
    "EffectVerificationError",
    "EffectVerificationField",
    "EffectVerificationProjection",
]
