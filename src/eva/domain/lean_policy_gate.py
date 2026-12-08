"""Deterministic Python & native Rust C-ABI gate for Eva2's Lean 4 Policy Kernel (`EvaPolicy.lean`, #14, #281).

Verified in CI against `native/eva-policy-lean/golden_vectors.json` generated directly
from the machine-checked Lean 4 specification (0 `sorry`, 0 custom `axiom`). When
`libeva_native_rs.so` is loaded on Linux/WSL, decisions execute in compiled Rust via
zero-allocation C-ABI; when absent (e.g. Windows host dev), an identical pure-Python
mirror enforces the exact same semantics.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from eva.operations.native_rust_bridge import (
    native_policy_classify_ha_domain,
    native_policy_decide_access,
    native_policy_decide_background_budget,
    native_policy_decide_cloud_failover,
    native_policy_decide_smart_home,
)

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

_ROLE_TO_CODE: dict[str, int] = {
    "owner": 0,
    "family": 1,
    "external_family": 2,
    "known_contact": 3,
    "guest": 4,
}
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
_RESOURCE_TO_CODE: dict[str, int] = {
    "public_stage": 0,
    "household_data": 1,
    "smart_home_control": 2,
    "person_memory": 3,
    "vault_secret": 4,
    "system_exec": 5,
    "sudo_action": 6,
}
_DOMAIN_CLASS_TO_CODE: dict[str, int] = {
    "safe_home": 0,
    "security_critical": 1,
    "privileged_exec": 2,
}
_CODE_TO_DOMAIN_CLASS: dict[int, HaDomainClassName] = {
    0: "safe_home",
    1: "security_critical",
    2: "privileged_exec",
}
_SECURITY_CRITICAL_HA_DOMAINS = frozenset({"lock", "alarm_control_panel"})
_PRIVILEGED_EXEC_HA_DOMAINS = frozenset(
    {
        "backup",
        "command_line",
        "folder_watcher",
        "hassio",
        "homeassistant_hardware",
        "python_script",
        "script",
        "shell_command",
        "ssh",
    }
)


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
    if (
        ctx.role not in _ROLE_TO_CODE
        or res.kind not in _RESOURCE_TO_CODE
        or ctx.person_id < 0
        or res.target_person_id < 0
    ):
        return "deny"
    role_code = _ROLE_TO_CODE[ctx.role]
    res_code = _RESOURCE_TO_CODE[res.kind]
    native = native_policy_decide_access(
        role_code=role_code,
        person_id=ctx.person_id,
        guest_shield=ctx.guest_shield,
        mandate_valid=ctx.mandate_valid,
        res_code=res_code,
        target_person_id=res.target_person_id,
    )
    if native is not None:
        return "allow" if native == 1 else "deny"
    if res.kind == "public_stage":
        return "allow"
    if res.kind in ("household_data", "smart_home_control"):
        if ctx.guest_shield:
            return "deny"
        return "allow" if ctx.role in ("owner", "family") else "deny"
    if res.kind == "person_memory":
        if ctx.guest_shield or ctx.role in ("known_contact", "guest"):
            return "deny"
        if ctx.role in ("owner", "family", "external_family"):
            return "allow" if ctx.person_id == res.target_person_id else "deny"
        return "deny"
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
    if (
        cfg.max_tokens < 0
        or cfg.max_steps < 0
        or cfg.min_cooldown_sec < 0
        or st.tokens_spent < 0
        or st.steps_taken < 0
        or req.requested_tokens < 0
        or req.elapsed_cooldown_sec < 0
    ):
        return "deny"
    native = native_policy_decide_background_budget(
        max_tokens=cfg.max_tokens,
        max_steps=cfg.max_steps,
        min_cooldown_sec=cfg.min_cooldown_sec,
        tokens_spent=st.tokens_spent,
        steps_taken=st.steps_taken,
        requested_tokens=req.requested_tokens,
        elapsed_cooldown_sec=req.elapsed_cooldown_sec,
        duplicate_payload=req.duplicate_payload,
    )
    if native is not None:
        return "allow" if native == 1 else "deny"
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


def classify_ha_domain(raw_domain: str) -> HaDomainClassName:
    """Classify a Home Assistant domain, handler, or `domain.object_id` entity (fail-closed)."""
    if not isinstance(raw_domain, str) or "\x00" in raw_domain:
        return "privileged_exec"
    try:
        raw_bytes = raw_domain.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        return "privileged_exec"
    if not raw_bytes or len(raw_bytes) > 256:
        return "privileged_exec"
    native = native_policy_classify_ha_domain(raw_domain)
    if native is not None:
        return _CODE_TO_DOMAIN_CLASS.get(native, "privileged_exec")
    trimmed = raw_domain.strip()
    if not trimmed:
        return "privileged_exec"
    parts = trimmed.split(".")
    if len(parts) > 2 or any(not p or not all(ch.isascii() and (ch.isalnum() or ch == "_") for ch in p) for p in parts):
        return "privileged_exec"
    low = parts[0].lower()
    if low in _SECURITY_CRITICAL_HA_DOMAINS:
        return "security_critical"
    if low in _PRIVILEGED_EXEC_HA_DOMAINS:
        return "privileged_exec"
    return "safe_home"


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
    role_code = _ROLE_TO_CODE.get(req.role, 255)
    domain_code = _DOMAIN_CLASS_TO_CODE.get(req.domain_class, 255)
    native = native_policy_decide_smart_home(
        role_code=role_code,
        guest_shield=req.guest_shield,
        guest_mode=req.guest_mode,
        domain_class_code=domain_code,
        is_mutation=req.is_mutation,
    )
    if native is not None:
        return "allow" if native == 1 else "deny"
    if req.domain_class != "safe_home":
        return "deny"
    if req.guest_shield or req.guest_mode:
        return "deny"
    return "allow" if req.role in ("owner", "family") else "deny"


@dataclass(frozen=True, slots=True)
class CloudFailoverRequest:
    auto_fallback_enabled: bool
    primary_on_cooldown: bool
    is_target_paid_api: bool
    target_ready: bool
    explicit_owner_override: bool = False


def decide_cloud_failover(req: CloudFailoverRequest) -> Decision:
    native = native_policy_decide_cloud_failover(
        auto_fallback_enabled=req.auto_fallback_enabled,
        primary_on_cooldown=req.primary_on_cooldown,
        is_target_paid_api=req.is_target_paid_api,
        target_ready=req.target_ready,
        explicit_owner_override=req.explicit_owner_override,
    )
    if native is not None:
        return "allow" if native == 1 else "deny"
    if not req.target_ready:
        return "deny"
    if req.explicit_owner_override:
        return "allow"
    if not req.primary_on_cooldown:
        return "deny"
    if req.is_target_paid_api:
        return "allow" if req.auto_fallback_enabled else "deny"
    return "allow"
