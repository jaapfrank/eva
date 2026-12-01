"""Deterministic Python mirror of Eva2's Lean 4 Policy Kernel (`EvaPolicy.lean`, #14).

Verified in CI against `native/eva-policy-lean/golden_vectors.json` generated directly
from the machine-checked Lean 4 specification (0 `sorry`s), ensuring Lean 4, `eva-edge-rs`,
and Python Core enforce identical privacy-shield, person-boundary, owner-mandate, and
autonomous-budget decisions.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

PrincipalRole = Literal["owner", "family", "guest"]
Decision = Literal["allow", "deny"]
ResourceKindName = Literal[
    "public_stage",
    "household_data",
    "person_memory",
    "vault_secret",
    "system_exec",
    "sudo_action",
]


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
    if res.kind == "public_stage":
        return "allow"
    if res.kind == "household_data":
        if ctx.guest_shield:
            return "deny"
        return "allow" if ctx.role in ("owner", "family") else "deny"
    if res.kind == "person_memory":
        if ctx.guest_shield or ctx.role == "guest":
            return "deny"
        return "allow" if ctx.person_id == res.target_person_id else "deny"
    if res.kind in ("vault_secret", "system_exec", "sudo_action"):
        if ctx.guest_shield:
            return "deny"
        return "allow" if (ctx.role == "owner" and ctx.mandate_valid) else "deny"
    return "deny"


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
    if req.duplicate_payload:
        return "deny"
    if (
        st.tokens_spent + req.requested_tokens <= cfg.max_tokens
        and st.steps_taken < cfg.max_steps
        and cfg.min_cooldown_sec <= req.elapsed_cooldown_sec
    ):
        return "allow"
    return "deny"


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
    if not req.is_loopback or not req.valid_host_and_path or req.is_voice_route_invalid:
        return "deny"
    if req.is_voice_post and (not req.has_origin or not req.origin_matches_expected):
        return "deny"
    if req.has_origin and not req.origin_matches_expected and not req.is_package_callback:
        return "deny"
    site = req.sec_fetch_site.strip().lower()
    if req.is_embedded_dest and site not in ("", "same-origin"):
        return "deny"
    if site in ("", "none", "same-origin"):
        site_ok = True
    elif site == "cross-site":
        site_ok = req.is_package_callback or (req.is_top_level_get_doc and req.is_shell_nav_path)
    elif site == "same-site":
        site_ok = req.is_package_callback or (req.is_top_level_get_doc and req.is_dashboard_path)
    else:
        site_ok = False
    return "allow" if (site_ok and req.is_dashboard_path) else "deny"
