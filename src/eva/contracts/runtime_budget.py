"""Closed runtime resource budget derived from the local installer authority."""

from __future__ import annotations

from dataclasses import dataclass
import hmac
import re
from types import MappingProxyType

from eva.contracts.base import JsonValue
from eva.contracts.canonical_json import canonical_json_bytes, canonical_sha256, require_canonical_bytes


_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_UNKNOWN_COST_POLICY = "block_autonomous_spend"
_INSTALLER_CONTRACT = "EvaInstallerBudget/v2"
_RUNTIME_CONTRACT = "EvaRuntimeResourceBudget/v2"


class RuntimeResourceBudgetError(ValueError):
    """The runtime budget artifact is incomplete, stale or outside safe bounds."""


def _scope(value: object, *, label: str) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > 240
        or any(ord(character) < 32 for character in value)
    ):
        raise RuntimeResourceBudgetError(f"runtime budget {label} is invalid")
    return value


@dataclass(frozen=True, slots=True)
class _Limit:
    label: str
    minimum: int
    maximum: int

    def contains(self, value: int) -> bool:
        return self.minimum <= value <= self.maximum

    def require_integer(self, value: object) -> None:
        if not isinstance(value, int) or isinstance(value, bool) or not self.contains(value):
            raise RuntimeResourceBudgetError(f"runtime budget {self.label} is outside the safe range")

    def __str__(self) -> str:
        return f"{self.minimum}..{self.maximum}"


RECALL_TOKEN_RANGE = _Limit("recall context", 2_000, 4_000)
RECALL_NODE_RANGE = _Limit("retrieval nodes", 20, 100)

# This order determines the first diagnostic when more than one limit is invalid.
_LIMITS = MappingProxyType({
    "recall_context_tokens": RECALL_TOKEN_RANGE,
    "retrieval_nodes": RECALL_NODE_RANGE,
    "max_input_tokens": _Limit("input tokens", 4_000, 65_536),
    "max_output_tokens": _Limit("output tokens", 100, 1_200),
    "profile_context_tokens": _Limit("profile context", 100, 1_000),
    "memory_records_per_person": _Limit("memory records", 100, 10_000),
    "memory_bytes_per_person": _Limit("memory bytes", 1_048_576, 104_857_600),
    "memory_records_per_group": _Limit("group memory records", 0, 100_000),
    "memory_bytes_per_group": _Limit("group memory bytes", 0, 1_073_741_824),
    "memory_records_per_project": _Limit("project memory records", 0, 100_000),
    "memory_bytes_per_project": _Limit("project memory bytes", 0, 1_073_741_824),
    "memory_records_per_installation": _Limit("installation memory records", 100, 1_000_000),
    "memory_bytes_per_installation": _Limit("installation memory bytes", 1_048_576, 10_737_418_240),
    "retention_days": _Limit("retention days", 7, 3_650),
    "background_reflections_per_person_day": _Limit("person reflection count", 0, 100),
    "background_reflections_per_installation_day": _Limit("installation reflection count", 0, 1_000),
    "external_monthly_spend_cap_eur_cents": _Limit("external spend cap", 0, 1_000_000),
})
_BUDGET_KEYS = frozenset((*_LIMITS, "contract", "unknown_cost_policy"))


def _installer_payload(limits: dict[str, int], policy: str) -> dict[str, JsonValue]:
    return {"contract": _INSTALLER_CONTRACT, **limits, "unknown_cost_policy": policy}


@dataclass(frozen=True, slots=True)
class RuntimeResourceBudget:
    """One installation-scoped copy of the owner's confirmed resource limits."""

    tenant_id: str
    installation_id: str
    source_budget_sha256: str
    recall_context_tokens: int
    retrieval_nodes: int
    max_input_tokens: int
    max_output_tokens: int
    profile_context_tokens: int
    memory_records_per_person: int
    memory_bytes_per_person: int
    memory_records_per_group: int
    memory_bytes_per_group: int
    memory_records_per_project: int
    memory_bytes_per_project: int
    memory_records_per_installation: int
    memory_bytes_per_installation: int
    retention_days: int
    background_reflections_per_person_day: int
    background_reflections_per_installation_day: int
    external_monthly_spend_cap_eur_cents: int
    unknown_cost_policy: str = _UNKNOWN_COST_POLICY

    def __post_init__(self) -> None:
        _scope(self.tenant_id, label="tenant")
        _scope(self.installation_id, label="installation")
        if not _SHA256_RE.fullmatch(self.source_budget_sha256):
            raise RuntimeResourceBudgetError("runtime budget source hash is invalid")
        if self.unknown_cost_policy != _UNKNOWN_COST_POLICY:
            raise RuntimeResourceBudgetError("runtime budget cost policy differs")
        for name, limit in _LIMITS.items():
            limit.require_integer(getattr(self, name))
        for scope in ("group", "project"):
            records = getattr(self, f"memory_records_per_{scope}")
            size = getattr(self, f"memory_bytes_per_{scope}")
            if (records == 0) != (size == 0):
                raise RuntimeResourceBudgetError(
                    f"runtime {scope} memory records and bytes must both be zero or non-zero"
                )
        for field, unit in (("memory_records_per", "record"), ("memory_bytes_per", "byte")):
            total = getattr(self, f"{field}_installation")
            if any(total < getattr(self, f"{field}_{scope}") for scope in ("person", "group", "project")):
                raise RuntimeResourceBudgetError(
                    f"runtime installation memory {unit} budget is smaller than a scope budget"
                )
        if self.background_reflections_per_installation_day < self.background_reflections_per_person_day:
            raise RuntimeResourceBudgetError(
                "runtime installation reflection budget is smaller than person budget"
            )
        if not hmac.compare_digest(self.source_budget_sha256, canonical_sha256(self.budget_payload())):
            raise RuntimeResourceBudgetError("runtime budget source hash differs")

    @classmethod
    def from_limits(
        cls, *, tenant_id: str, installation_id: str, **limits: int
    ) -> "RuntimeResourceBudget":
        """Seal the installer's complete set of limits. Stored budgets must supply their own hash."""
        if limits.keys() != _LIMITS.keys():
            raise RuntimeResourceBudgetError("runtime budget values are invalid")
        return cls(
            tenant_id=tenant_id,
            installation_id=installation_id,
            source_budget_sha256=canonical_sha256(_installer_payload(limits, _UNKNOWN_COST_POLICY)),
            unknown_cost_policy=_UNKNOWN_COST_POLICY,
            **limits,
        )

    def budget_payload(self) -> dict[str, JsonValue]:
        return _installer_payload({name: getattr(self, name) for name in _LIMITS}, self.unknown_cost_policy)

    def to_payload(self) -> dict[str, JsonValue]:
        return {
            "budget": self.budget_payload(),
            "contract": _RUNTIME_CONTRACT,
            "installation_id": self.installation_id,
            "source_budget_sha256": self.source_budget_sha256,
            "tenant_id": self.tenant_id,
        }

    def to_bytes(self) -> bytes:
        return canonical_json_bytes(self.to_payload())

    @classmethod
    def from_bytes(
        cls,
        raw: bytes,
        *,
        expected_tenant_id: str,
        expected_installation_id: str,
    ) -> "RuntimeResourceBudget":
        try:
            payload = require_canonical_bytes(raw)
        except ValueError as error:
            raise RuntimeResourceBudgetError("runtime budget artifact is invalid") from error
        if set(payload) != {
            "budget",
            "contract",
            "installation_id",
            "source_budget_sha256",
            "tenant_id",
        } or payload.get("contract") != _RUNTIME_CONTRACT:
            raise RuntimeResourceBudgetError("runtime budget artifact is invalid")
        budget = payload.get("budget")
        if (not isinstance(budget, dict) or budget.keys() != _BUDGET_KEYS
                or budget.get("contract") != _INSTALLER_CONTRACT):
            raise RuntimeResourceBudgetError("runtime budget values are invalid")
        tenant_id = _scope(payload.get("tenant_id"), label="tenant")
        installation_id = _scope(
            payload.get("installation_id"), label="installation"
        )
        if tenant_id != expected_tenant_id or installation_id != expected_installation_id:
            raise RuntimeResourceBudgetError("runtime budget scope differs")
        source_hash = payload.get("source_budget_sha256")
        if not isinstance(source_hash, str):
            raise RuntimeResourceBudgetError("runtime budget source hash is invalid")
        return cls(
            tenant_id=tenant_id,
            installation_id=installation_id,
            source_budget_sha256=source_hash,
            unknown_cost_policy=budget["unknown_cost_policy"],
            **{name: budget[name] for name in _LIMITS},
        )


__all__ = ["RECALL_NODE_RANGE", "RECALL_TOKEN_RANGE", "RuntimeResourceBudget", "RuntimeResourceBudgetError"]
