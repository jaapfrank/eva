//! All policy decisions use the same Rust types as the loopback server.
//! Keep identity validation separate from the live database binding check.
use super::{policy::*, Obj};
use pyo3::prelude::*;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("POLICY_VERSION", 1)?;
    m.add_function(wrap_pyfunction!(policy_access, m)?)?;
    m.add_function(wrap_pyfunction!(policy_budget, m)?)?;
    m.add_function(wrap_pyfunction!(policy_owner_edge, m)?)?;
    m.add_function(wrap_pyfunction!(policy_home, m)?)?;
    m.add_function(wrap_pyfunction!(policy_domain, m)?)?;
    m.add_function(wrap_pyfunction!(policy_cloud, m)?)?;
    m.add_function(wrap_pyfunction!(private_text, m)?)?;
    m.add_function(wrap_pyfunction!(return_route, m)?)?;
    m.add_function(wrap_pyfunction!(guest_turn, m)?)?;
    m.add_function(wrap_pyfunction!(whatsapp, m)?)?;
    Ok(())
}

fn verdict(d: Decision) -> &'static str {
    match d {
        Decision::Allow => "allow",
        Decision::Deny => "deny",
    }
}

fn role(name: &str) -> Option<PrincipalRole> {
    use PrincipalRole::*;
    Some(match name {
        "owner" => Owner,
        "family" => Family,
        "external_family" => ExternalFamily,
        "known_contact" => KnownContact,
        "guest" => Guest,
        _ => return None,
    })
}

#[pyfunction]
fn policy_access(ctx: &Obj<'_>, res: &Obj<'_>) -> PyResult<&'static str> {
    let Some(role) = role(&ctx.getattr("role")?.extract::<String>()?) else {
        return Ok("deny");
    };
    let (Ok(person_id), Ok(target)) = (
        ctx.getattr("person_id")?.extract::<u64>(),
        res.getattr("target_person_id")?.extract::<u64>(),
    ) else {
        return Ok("deny");
    };
    use ResourceKind::*;
    let kind = match res.getattr("kind")?.extract::<String>()?.as_str() {
        "public_stage" => PublicStage,
        "household_data" => HouseholdData,
        "smart_home_control" => SmartHomeControl,
        "person_memory" => PersonMemory(target),
        "vault_secret" => VaultSecret,
        "system_exec" => SystemExec,
        "sudo_action" => SudoAction,
        _ => return Ok("deny"),
    };
    Ok(verdict(decide_access(
        AccessContext {
            role,
            person_id,
            guest_shield: ctx.getattr("guest_shield")?.extract()?,
            mandate_valid: ctx.getattr("mandate_valid")?.extract()?,
        },
        kind,
    )))
}

#[pyfunction]
fn policy_budget(config: &Obj<'_>, state: &Obj<'_>, request: &Obj<'_>) -> PyResult<&'static str> {
    macro_rules! counter {
        ($object:ident, $name:literal) => {
            match $object.getattr($name)?.extract::<u64>() {
                Ok(n) => n,
                Err(_) => return Ok("deny"),
            }
        };
    }
    Ok(verdict(decide_background_budget(
        BudgetConfig {
            max_tokens: counter!(config, "max_tokens"),
            max_steps: counter!(config, "max_steps"),
            min_cooldown_sec: counter!(config, "min_cooldown_sec"),
        },
        BudgetState {
            tokens_spent: counter!(state, "tokens_spent"),
            steps_taken: counter!(state, "steps_taken"),
        },
        BudgetRequest {
            requested_tokens: counter!(request, "requested_tokens"),
            elapsed_cooldown_sec: counter!(request, "elapsed_cooldown_sec"),
            duplicate_payload: request.getattr("duplicate_payload")?.extract()?,
        },
    )))
}

#[pyfunction]
fn policy_owner_edge(req: &Obj<'_>) -> PyResult<&'static str> {
    Ok(verdict(decide_owner_edge(OwnerEdgeRequest {
        is_loopback: req.getattr("is_loopback")?.extract()?,
        valid_host_and_path: req.getattr("valid_host_and_path")?.extract()?,
        has_origin: req.getattr("has_origin")?.extract()?,
        origin_matches_expected: req.getattr("origin_matches_expected")?.extract()?,
        is_voice_route_invalid: req.getattr("is_voice_route_invalid")?.extract()?,
        is_voice_post: req.getattr("is_voice_post")?.extract()?,
        is_package_callback: req.getattr("is_package_callback")?.extract()?,
        is_embedded_dest: req.getattr("is_embedded_dest")?.extract()?,
        is_dashboard_path: req.getattr("is_dashboard_path")?.extract()?,
        is_shell_nav_path: req.getattr("is_shell_nav_path")?.extract()?,
        is_top_level_get_doc: req.getattr("is_top_level_get_doc")?.extract()?,
        sec_fetch_site: SecFetchSite::parse(&req.getattr("sec_fetch_site")?.extract::<String>()?),
    })))
}

#[pyfunction]
fn policy_domain(raw: &Obj<'_>) -> &'static str {
    let Ok(value) = raw.extract::<String>() else {
        return "privileged_exec";
    };
    match classify_ha_domain(&value) {
        HaDomainClass::SafeHome => "safe_home",
        HaDomainClass::SecurityCritical => "security_critical",
        HaDomainClass::PrivilegedExec => "privileged_exec",
    }
}

#[pyfunction]
fn policy_home(req: &Obj<'_>) -> PyResult<&'static str> {
    let Some(role) = role(&req.getattr("role")?.extract::<String>()?) else {
        return Ok("deny");
    };
    let domain_class = match req.getattr("domain_class")?.extract::<String>()?.as_str() {
        "safe_home" => HaDomainClass::SafeHome,
        "security_critical" => HaDomainClass::SecurityCritical,
        "privileged_exec" => HaDomainClass::PrivilegedExec,
        _ => return Ok("deny"),
    };
    Ok(verdict(decide_smart_home_action(SmartHomeRequest {
        role,
        domain_class,
        guest_shield: req.getattr("guest_shield")?.extract()?,
        guest_mode: req.getattr("guest_mode")?.extract()?,
        is_mutation: req.getattr("is_mutation")?.extract()?,
    })))
}

#[pyfunction]
fn policy_cloud(req: &Obj<'_>) -> PyResult<&'static str> {
    Ok(verdict(decide_cloud_failover(CloudFailoverRequest {
        auto_fallback_enabled: req.getattr("auto_fallback_enabled")?.extract()?,
        primary_on_cooldown: req.getattr("primary_on_cooldown")?.extract()?,
        is_target_paid_api: req.getattr("is_target_paid_api")?.extract()?,
        target_ready: req.getattr("target_ready")?.extract()?,
        explicit_owner_override: req.getattr("explicit_owner_override")?.extract()?,
    })))
}

#[pyfunction]
pub(super) fn guest_turn(turn: &Obj<'_>) -> PyResult<bool> {
    if let Some(person) = turn.getattr_opt("principal_id")? {
        if person.eq("guest-room-visitor")? {
            return Ok(true);
        }
    }
    if let Some(id) = turn.getattr_opt("conversation_id")? {
        return Ok(id.str()?.to_str()?.starts_with("household:guest:"));
    }
    Ok(false)
}

fn positive_number(s: &str) -> bool {
    !s.is_empty() && !s.starts_with('0') && s.bytes().all(|c| c.is_ascii_digit())
}

#[pyfunction]
pub(crate) fn private_text(turn: &Obj<'_>) -> PyResult<bool> {
    let audience = turn.getattr("audience")?;
    if !audience.getattr("kind")?.eq("private_person")?
        || !audience
            .getattr("principal_id")?
            .eq(turn.getattr("principal_id")?)?
        || turn
            .py()
            .import("eva.application.guest_conversation")?
            .call_method1("guest_turn", (turn,))?
            .is_truthy()?
    {
        return Ok(false);
    }
    for field in [
        "project_id",
        "observation_binding",
        "media_context",
        "media_context_sha256",
    ] {
        if !turn.getattr(field)?.is_none() {
            return Ok(false);
        }
    }
    let id = turn.getattr("conversation_id")?.extract::<String>()?;
    let allowed = match id.split_once(':') {
        Some(("dashboard", s)) => !s.is_empty(),
        Some(("telegram", s)) => positive_number(s),
        _ => false,
    };
    Ok(allowed
        && turn
            .py()
            .import("eva.application.voice_context")?
            .call_method0("current_voice_context")?
            .is_none())
}

#[pyfunction]
fn whatsapp(id: &str) -> bool {
    id.strip_prefix("whatsapp:")
        .is_some_and(|s| (7..=15).contains(&s.len()) && positive_number(s))
}

#[pyfunction]
fn return_route(id: &str, binding: &str) -> Option<&'static str> {
    if id.starts_with("voice:") {
        Some("voice")
    } else if id.strip_prefix("dashboard:") == Some(binding) {
        Some("dashboard")
    } else if whatsapp(id) {
        Some("whatsapp")
    } else {
        None
    }
}
