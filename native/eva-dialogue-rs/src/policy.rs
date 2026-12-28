// =========================================================================
// 1. Formally Verified Policy Mirror (`EvaPolicy.lean` — 100% equivalent)
// =========================================================================

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PrincipalRole {
    Owner,
    Family,
    ExternalFamily,
    KnownContact,
    Guest,
}

impl PrincipalRole {
    pub fn from_code(code: u8) -> Option<Self> {
        match code {
            0 => Some(Self::Owner),
            1 => Some(Self::Family),
            2 => Some(Self::ExternalFamily),
            3 => Some(Self::KnownContact),
            4 => Some(Self::Guest),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ResourceKind {
    PublicStage,
    HouseholdData,
    SmartHomeControl,
    PersonMemory(u64),
    VaultSecret,
    SystemExec,
    SudoAction,
}

impl ResourceKind {
    pub fn from_code(code: u8, target_person_id: u64) -> Option<Self> {
        match code {
            0 => Some(Self::PublicStage),
            1 => Some(Self::HouseholdData),
            2 => Some(Self::SmartHomeControl),
            3 => Some(Self::PersonMemory(target_person_id)),
            4 => Some(Self::VaultSecret),
            5 => Some(Self::SystemExec),
            6 => Some(Self::SudoAction),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Decision {
    Allow,
    Deny,
}

impl Decision {
    pub fn to_c_i32(self) -> i32 {
        match self {
            Self::Allow => 1,
            Self::Deny => 0,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct AccessContext {
    pub role: PrincipalRole,
    pub person_id: u64,
    pub guest_shield: bool,
    pub mandate_valid: bool,
}

pub fn decide_access(ctx: AccessContext, res: ResourceKind) -> Decision {
    match res {
        ResourceKind::PublicStage => Decision::Allow,
        ResourceKind::HouseholdData | ResourceKind::SmartHomeControl => {
            if ctx.guest_shield {
                Decision::Deny
            } else {
                match ctx.role {
                    PrincipalRole::Owner | PrincipalRole::Family => Decision::Allow,
                    PrincipalRole::ExternalFamily
                    | PrincipalRole::KnownContact
                    | PrincipalRole::Guest => Decision::Deny,
                }
            }
        }
        ResourceKind::PersonMemory(target_id) => {
            if ctx.guest_shield {
                Decision::Deny
            } else {
                match ctx.role {
                    PrincipalRole::KnownContact | PrincipalRole::Guest => Decision::Deny,
                    PrincipalRole::Owner
                    | PrincipalRole::Family
                    | PrincipalRole::ExternalFamily => {
                        if ctx.person_id == target_id {
                            Decision::Allow
                        } else {
                            Decision::Deny
                        }
                    }
                }
            }
        }
        ResourceKind::VaultSecret | ResourceKind::SystemExec | ResourceKind::SudoAction => {
            if ctx.guest_shield {
                Decision::Deny
            } else {
                match ctx.role {
                    PrincipalRole::Owner if ctx.mandate_valid => Decision::Allow,
                    _ => Decision::Deny,
                }
            }
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct BudgetConfig {
    pub max_tokens: u64,
    pub max_steps: u64,
    pub min_cooldown_sec: u64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct BudgetState {
    pub tokens_spent: u64,
    pub steps_taken: u64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct BudgetRequest {
    pub requested_tokens: u64,
    pub elapsed_cooldown_sec: u64,
    pub duplicate_payload: bool,
}

pub fn decide_background_budget(
    cfg: BudgetConfig,
    st: BudgetState,
    req: BudgetRequest,
) -> Decision {
    if req.duplicate_payload {
        return Decision::Deny;
    }
    let within_tokens = st
        .tokens_spent
        .checked_add(req.requested_tokens)
        .map(|sum| sum <= cfg.max_tokens)
        .unwrap_or(false);
    if within_tokens
        && st.steps_taken < cfg.max_steps
        && cfg.min_cooldown_sec <= req.elapsed_cooldown_sec
    {
        Decision::Allow
    } else {
        Decision::Deny
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SecFetchSite {
    Empty,
    NoneSite,
    SameOrigin,
    SameSite,
    CrossSite,
    Invalid,
}

impl SecFetchSite {
    pub fn parse(raw: &str) -> Self {
        match raw.trim().to_ascii_lowercase().as_str() {
            "" => Self::Empty,
            "none" => Self::NoneSite,
            "same-origin" => Self::SameOrigin,
            "same-site" => Self::SameSite,
            "cross-site" => Self::CrossSite,
            _ => Self::Invalid,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct OwnerEdgeRequest {
    pub is_loopback: bool,
    pub valid_host_and_path: bool,
    pub has_origin: bool,
    pub origin_matches_expected: bool,
    pub is_voice_route_invalid: bool,
    pub is_voice_post: bool,
    pub is_package_callback: bool,
    pub is_embedded_dest: bool,
    pub is_dashboard_path: bool,
    pub is_shell_nav_path: bool,
    pub is_top_level_get_doc: bool,
    pub sec_fetch_site: SecFetchSite,
}

pub fn decide_owner_edge(req: OwnerEdgeRequest) -> Decision {
    if !req.is_loopback || !req.valid_host_and_path || req.is_voice_route_invalid {
        return Decision::Deny;
    }
    if req.is_voice_post && (!req.has_origin || !req.origin_matches_expected) {
        return Decision::Deny;
    }
    if req.has_origin && !req.origin_matches_expected && !req.is_package_callback {
        return Decision::Deny;
    }
    if req.is_embedded_dest
        && req.sec_fetch_site != SecFetchSite::Empty
        && req.sec_fetch_site != SecFetchSite::SameOrigin
    {
        return Decision::Deny;
    }
    let site_ok = match req.sec_fetch_site {
        SecFetchSite::Empty | SecFetchSite::NoneSite | SecFetchSite::SameOrigin => true,
        SecFetchSite::CrossSite => {
            req.is_package_callback || (req.is_top_level_get_doc && req.is_shell_nav_path)
        }
        SecFetchSite::SameSite => {
            req.is_package_callback || (req.is_top_level_get_doc && req.is_dashboard_path)
        }
        SecFetchSite::Invalid => false,
    };
    if site_ok && req.is_dashboard_path {
        Decision::Allow
    } else {
        Decision::Deny
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum HaDomainClass {
    SafeHome,
    SecurityCritical,
    PrivilegedExec,
}

impl HaDomainClass {
    pub fn from_code(code: u8) -> Option<Self> {
        match code {
            0 => Some(Self::SafeHome),
            1 => Some(Self::SecurityCritical),
            2 => Some(Self::PrivilegedExec),
            _ => None,
        }
    }

    pub fn to_code(self) -> i32 {
        match self {
            Self::SafeHome => 0,
            Self::SecurityCritical => 1,
            Self::PrivilegedExec => 2,
        }
    }
}

/// Classify a Home Assistant domain, handler, or `domain.object_id` entity.
/// Fail-closed: empty, >256-byte, multi-dot, path-traversal, or malformed identifiers are `PrivilegedExec`.
pub fn classify_ha_domain(raw: &str) -> HaDomainClass {
    if raw.is_empty() || raw.len() > 256 {
        return HaDomainClass::PrivilegedExec;
    }
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return HaDomainClass::PrivilegedExec;
    }
    let is_ident = |part: &str| -> bool {
        !part.is_empty() && part.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
    };
    let domain = match trimmed.split_once('.') {
        None => {
            if !is_ident(trimmed) {
                return HaDomainClass::PrivilegedExec;
            }
            trimmed
        }
        Some((dom, obj)) => {
            if !is_ident(dom) || !is_ident(obj) {
                return HaDomainClass::PrivilegedExec;
            }
            dom
        }
    };
    match domain.to_ascii_lowercase().as_str() {
        "lock" | "alarm_control_panel" => HaDomainClass::SecurityCritical,
        "backup"
        | "command_line"
        | "folder_watcher"
        | "hassio"
        | "homeassistant_hardware"
        | "python_script"
        | "script"
        | "shell_command"
        | "ssh" => HaDomainClass::PrivilegedExec,
        _ => HaDomainClass::SafeHome,
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SmartHomeRequest {
    pub role: PrincipalRole,
    pub guest_shield: bool,
    pub guest_mode: bool,
    pub domain_class: HaDomainClass,
    pub is_mutation: bool,
}

pub fn decide_smart_home_action(req: SmartHomeRequest) -> Decision {
    if req.domain_class != HaDomainClass::SafeHome {
        return Decision::Deny;
    }
    if req.guest_shield || req.guest_mode {
        return Decision::Deny;
    }
    match req.role {
        PrincipalRole::Owner | PrincipalRole::Family => Decision::Allow,
        PrincipalRole::ExternalFamily | PrincipalRole::KnownContact | PrincipalRole::Guest => {
            Decision::Deny
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CloudFailoverRequest {
    pub auto_fallback_enabled: bool,
    pub primary_on_cooldown: bool,
    pub is_target_paid_api: bool,
    pub target_ready: bool,
    pub explicit_owner_override: bool,
}

pub fn decide_cloud_failover(req: CloudFailoverRequest) -> Decision {
    if !req.target_ready {
        return Decision::Deny;
    }
    if req.explicit_owner_override {
        return Decision::Allow;
    }
    if !req.primary_on_cooldown {
        return Decision::Deny;
    }
    if req.is_target_paid_api {
        if req.auto_fallback_enabled {
            Decision::Allow
        } else {
            Decision::Deny
        }
    } else {
        Decision::Allow
    }
}
