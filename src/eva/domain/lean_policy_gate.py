"""Typed inputs for the shared Rust policy checked against the Lean vectors."""
from __future__ import annotations

from dataclasses import dataclass
from importlib import import_module
from typing import Literal

PrincipalRole = Literal["owner", "family", "external_family", "known_contact", "guest"]
Decision = Literal["allow", "deny"]
ResourceKindName = Literal[
    "public_stage",
    "household_data",
    "smart_home_control",
    "person_memory",
    "vault_secret",
    "system_exec",
    "sudo_action",
]
HaDomainClassName = Literal["safe_home", "security_critical", "privileged_exec"]

_ROLE_ALIASES: dict[str, PrincipalRole] = {
    "owner": "owner",
    "gezinshoofd": "owner",
    "family": "family",
    "gezin": "family",
    "household": "family",
    "huisgenoot": "family",
    "kerngezin": "family",
    "external_family": "external_family",
    "familie_extern": "external_family",
    "remote_family": "external_family",
    "known_contact": "known_contact",
    "bekende": "known_contact",
    "guest": "guest",
    "gast": "guest",
}


def normalize_principal_role(raw: str | None) -> PrincipalRole:
    """Normalize Dutch/English role names to canonical Lean 4 `PrincipalRole` (fail-closed -> `guest`)."""
    return _ROLE_ALIASES.get(str(raw or "").strip().lower(), "guest")


@dataclass(frozen=True, slots=True)
class AccessContext:
    role: PrincipalRole
    person_id: int
    guest_shield: bool
    mandate_valid: bool


@dataclass(frozen=True, slots=True)
class ResourceTarget:
    kind: ResourceKindName
    target_person_id: int = 0


def decide_access(ctx: AccessContext, res: ResourceTarget) -> Decision:
    return import_module("eva_dialogue_rs").policy_access(ctx, res)


@dataclass(frozen=True, slots=True)
class BudgetConfig:
    max_tokens: int
    max_steps: int
    min_cooldown_sec: int


@dataclass(frozen=True, slots=True)
class BudgetState:
    tokens_spent: int
    steps_taken: int


@dataclass(frozen=True, slots=True)
class BudgetRequest:
    requested_tokens: int
    elapsed_cooldown_sec: int
    duplicate_payload: bool


def decide_background_budget(
    cfg: BudgetConfig, st: BudgetState, req: BudgetRequest
) -> Decision:
    return import_module("eva_dialogue_rs").policy_budget(cfg, st, req)


@dataclass(frozen=True, slots=True)
class OwnerEdgeRequest:
    is_loopback: bool
    valid_host_and_path: bool
    has_origin: bool
    origin_matches_expected: bool
    is_voice_route_invalid: bool
    is_voice_post: bool
    is_package_callback: bool
    is_embedded_dest: bool
    is_dashboard_path: bool
    is_shell_nav_path: bool
    is_top_level_get_doc: bool
    sec_fetch_site: str


def decide_owner_edge(req: OwnerEdgeRequest) -> Decision:
    return import_module("eva_dialogue_rs").policy_owner_edge(req)


def classify_ha_domain(raw_domain: str) -> HaDomainClassName:
    return import_module("eva_dialogue_rs").policy_domain(raw_domain)


def is_forbidden_ha_domain(raw_domain: str) -> bool:
    """Return True iff the domain/handler/entity is forbidden by the Lean 4 smart-home safety gate."""
    return classify_ha_domain(raw_domain) != "safe_home"


@dataclass(frozen=True, slots=True)
class SmartHomeRequest:
    role: PrincipalRole
    guest_shield: bool
    guest_mode: bool
    domain_class: HaDomainClassName
    is_mutation: bool = True


def decide_smart_home_action(req: SmartHomeRequest) -> Decision:
    return import_module("eva_dialogue_rs").policy_home(req)


@dataclass(frozen=True, slots=True)
class CloudFailoverRequest:
    auto_fallback_enabled: bool
    primary_on_cooldown: bool
    is_target_paid_api: bool
    target_ready: bool
    explicit_owner_override: bool = False


def decide_cloud_failover(req: CloudFailoverRequest) -> Decision:
    return import_module("eva_dialogue_rs").policy_cloud(req)
