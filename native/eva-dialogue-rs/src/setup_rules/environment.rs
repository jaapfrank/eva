//! Derive only installer-owned runtime settings. Never discard unknown keys or
//! put a service credential in runtime.env. Values refer to private files.
use super::*;
use pyo3::types::PyBytes;
use std::collections::{BTreeSet, HashMap};

fn remove(env: &Map<'_>, keys: &[&str]) -> PyResult<()> {
    for key in keys {
        if env.contains(*key)? {
            env.del_item(*key)?;
        }
    }
    Ok(())
}
fn enabled(mods: &Map<'_>, key: &str) -> PyResult<bool> {
    get(&section(mods, key)?, "enabled")?.is_truthy()
}

#[pyfunction]
fn setup_environment<'p>(env: &Map<'p>, state: &Map<'p>, root: &Obj<'p>, paths: &Map<'p>) -> PyResult<()> {
    let ids = section(state, "ids")?;
    let profile = section(state, "profile")?;
    let model = section(state, "model")?;
    let codex = raw(&model, "mode", "codex")? == "codex";
    let name = text(&model, "conversation_model", "")?;
    let model_id = match name.as_str() {
        "" | "gpt-6-astra" | "gpt-6.2-astra" if codex => "gpt-6.3-astra",
        "" | "gpt-6-astra" => "gpt-6.2-astra",
        value => value,
    };
    let mut effort = raw(&model, "reasoning_effort", "low")?;
    if codex && model_id == "gpt-6.3-astra" && !matches!(effort.as_str(), "high" | "xhigh" | "max") {
        effort = "high".into();
    }
    let timezone = raw(&profile, "time_zone", "Europe/Amsterdam")?;
    env.set_item("TZ", &timezone)?;
    env.set_item("EVA_CONVERSATION_TIMEZONE", timezone)?;
    env.set_item("EVA_CONVERSATION_MODEL", model_id)?;
    env.set_item("EVA_CONVERSATION_REASONING_EFFORT", effort)?;
    env.set_item("EVA_CONVERSATION_CONTACT_MODEL", model_id)?;
    env.set_item("EVA_CONVERSATION_CONTACT_REASONING_EFFORT", "low")?;
    for (field, key) in [
        ("RUNTIME_TENANT_ID", "tenant_id"),
        ("DASHBOARD_TENANT_ID", "tenant_id"),
        ("RUNTIME_INSTALLATION_ID", "installation_id"),
        ("DASHBOARD_INSTALLATION_ID", "installation_id"),
        ("RUNTIME_PRINCIPAL_ID", "principal_id"),
        ("DASHBOARD_PRINCIPAL_BINDING_ID", "binding_id"),
    ] {
        env.set_item(format!("EVA_{field}"), ids.as_any().get_item(key)?)?;
    }
    if !env.contains("EVA_HINDSIGHT_BANK_NAMESPACE")? {
        env.set_item("EVA_HINDSIGHT_BANK_NAMESPACE", "eva2_local")?;
    }
    for (key, path) in [
        ("EVA_CONVERSATION_AUTH_FILE", "model-lease/auth.json"),
        ("EVA_RUNTIME_RESOURCE_BUDGET_FILE", "private/runtime-budget.json"),
        ("EVA_PORTABLE_RESTORE_AUTHORITY_FILE", "private/restore-authority/current.json"),
        ("EVA_MODEL_PROVIDER_DIRECTORY", "work/model-providers"),
        ("EVA_SUBSCRIPTION_LLM_STATE_FILE", "work/model-providers/subscription-llm-state.json"),
        ("EVA_FILE_BATCH_ROOT", "work"),
        ("EVA_IDENTITY_PACK_FILE", "identity/current.json"),
        ("EVA_IDENTITY_PACK_TRUST_FILE", "identity/trust.json"),
    ] {
        if key == "EVA_CONVERSATION_AUTH_FILE" && env.contains(key)? {
            continue;
        }
        env.set_item(key, root.call_method1("joinpath", (path,))?.str()?)?;
    }
    for key in [
        "DATABASE_DSN_FILE",
        "DASHBOARD_ACCESS_TOKEN_FILE",
        "HINDSIGHT_URL",
        "LIVING_CORE_URL",
        "IDENTITY_NAME",
        "IDENTITY_DESCRIPTION",
    ] {
        env.set_item(format!("EVA_{key}"), paths.as_any().get_item(key)?.str()?)?;
    }
    let holo = section(&section(state, "modules")?, "holostage")?;
    let on = holo.get_item("enabled")?.map_or(Ok(true), |v| v.is_truthy())?;
    env.set_item("EVA_HOLOSTAGE_LAN_ENABLED", if on { "true" } else { "false" })?;
    Ok(())
}

#[pyfunction]
fn setup_telegram<'p>(env: &Map<'p>, files: &Map<'p>, contacts: &Obj<'p>, on: bool) -> PyResult<()> {
    let token = "EVA_TELEGRAM_BOT_TOKEN_FILE";
    let binding = "EVA_TELEGRAM_PRINCIPAL_BINDINGS_FILE";
    let pairing = "EVA_TELEGRAM_PAIRING_SECRET_FILE";
    let proactive = "EVA_TELEGRAM_PROACTIVE_CHAT_ID";
    if !on {
        return remove(env, &[token, binding, pairing, proactive]);
    }
    for (k, name) in [
        (token, "telegram-bot-token"),
        (binding, "telegram-principal-bindings.json"),
        (pairing, "telegram-pairing-secret"),
    ] {
        if let Some(path) = files.get_item(name)? {
            env.set_item(k, path.str()?)?;
        }
    }
    for c in contacts.try_iter()? {
        let c = c?.cast_into::<PyDict>()?;
        if get(&c, "role")?.eq("owner")? {
            env.set_item(proactive, c.as_any().get_item("telegram_user_id")?.str()?)?;
            break;
        }
    }
    Ok(())
}

#[pyfunction]
fn setup_providers<'p>(
    env: &Map<'p>,
    state: &Map<'p>,
    files: &Map<'p>,
    contacts: &Obj<'p>,
    calendar: &str,
) -> PyResult<bool> {
    let mods = section(state, "modules")?;
    let mut disabled = Vec::new();
    let tg = enabled(&mods, "telegram")? && files.contains("telegram-bot-token")?;
    if !tg {
        disabled.push("telegram_contacts");
    }
    setup_telegram(env, files, contacts, tg)?;
    let ha = enabled(&mods, "smart_home")? && files.contains("home-assistant-token")?;
    if ha {
        let sh = section(&mods, "smart_home")?;
        env.set_item("EVA_HOME_ASSISTANT_URL", sh.as_any().get_item("url")?)?;
        env.set_item("EVA_HOME_ASSISTANT_TOKEN_FILE", get(files, "home-assistant-token")?.str()?)?;
        env.set_item("EVA_HOME_ASSISTANT_API_ENABLED", "true")?;
        let effects = get(&sh, "allow_effects")?.is_truthy()?;
        env.set_item("EVA_HOME_ASSISTANT_EFFECTS_ENABLED", if effects { "true" } else { "false" })?;
        if !effects {
            remove(env, &["EVA_HOME_ASSISTANT_EFFECT_ALLOWLIST"])?;
        }
    } else {
        disabled.push("home_assistant");
        remove(
            env,
            &[
                calendar,
                "EVA_HOME_ASSISTANT_URL",
                "EVA_HOME_ASSISTANT_TOKEN_FILE",
                "EVA_HOME_ASSISTANT_API_ENABLED",
                "EVA_HOME_ASSISTANT_EFFECTS_ENABLED",
                "EVA_HOME_ASSISTANT_EFFECT_ALLOWLIST",
                "EVA_HOME_ASSISTANT_EFFECT_PRINCIPAL_SHA256_ALLOWLIST",
            ],
        )?;
    }
    let inbox = get(&section(&mods, "mail")?, "inbox_id")?;
    if enabled(&mods, "mail")? && inbox.is_truthy()? && files.contains("eva-agentmail-api-key")? {
        env.set_item("EVA_AGENTMAIL_INBOX_ID", inbox)?;
        env.set_item("EVA_AGENTMAIL_API_KEY_FILE", get(files, "eva-agentmail-api-key")?.str()?)?;
    } else {
        disabled.push("agentmail");
        remove(env, &["EVA_AGENTMAIL_INBOX_ID", "EVA_AGENTMAIL_API_KEY_FILE"])?;
    }
    env.set_item("EVA_EXTERNAL_PROVIDERS_DISABLED", disabled.join(","))?;
    Ok(ha)
}

#[pyfunction]
fn setup_principals<'p>(
    state: &Map<'p>,
    contacts: &Obj<'p>,
    members: &Obj<'p>,
    previous: &Obj<'p>,
    added: &Obj<'p>,
    sha256: &Obj<'p>,
) -> PyResult<String> {
    let py = state.py();
    let mut names = BTreeSet::new();
    names.insert(section(state, "ids")?.as_any().get_item("principal_id")?.str()?.to_string());
    for (rows, household) in [(contacts, false), (members, true)] {
        for item in rows.try_iter()? {
            let item = item?;
            let Ok(d) = item.cast::<PyDict>() else { continue };
            let role = text(d, "role", "")?;
            if household && !get(d, "status")?.eq("active")? {
                continue;
            }
            if matches!(role.as_str(), "gezinshoofd" | "gezin")
                || (!household && matches!(role.as_str(), "owner" | "household"))
            {
                let id = text(d, "principal_id", "")?;
                if !id.is_empty() {
                    names.insert(id);
                }
            }
        }
    }
    let mut devices = HashMap::new();
    let voice = section(&section(state, "modules")?, "voice")?;
    for source in [Some(&voice), previous.cast::<PyDict>().ok()].into_iter().flatten() {
        if let Ok(map) = section(source, "devices") {
            for (k, v) in map.iter() {
                if v.is_truthy()? {
                    devices.entry(k.str()?.to_string()).or_insert(v.str()?.to_string());
                }
            }
        }
    }
    for id in devices.values() {
        names.insert(format!("household-device:{id}"));
    }
    for id in added.try_iter()? {
        names.insert(format!("household-device:{}", id?.str()?));
    }
    let mut hashes = BTreeSet::new();
    for name in names {
        hashes.insert(
            sha256
                .call1((PyBytes::new(py, name.as_bytes()),))?
                .call_method0("hexdigest")?
                .extract::<String>()?,
        );
    }
    Ok(hashes.into_iter().collect::<Vec<_>>().join(","))
}

#[pyfunction]
fn setup_workers<'p>(env: &Map<'p>, lease: &Obj<'p>, config: &Obj<'p>) -> PyResult<()> {
    for k in ["EVA_DELEGATED_WORK_ENABLED", "EVA_DELEGATED_RESEARCH_ENABLED", "EVA_DELEGATED_DIGITAL_ENABLED"]
    {
        if lease.is_none() {
            remove(env, &[k])?;
        } else {
            env.set_item(k, "true")?;
        }
    }
    if lease.is_none() {
        remove(
            env,
            &["EVA_MODEL_ACCESS_LEASE_FILE", "EVA_DELEGATED_WORKER_ID", "EVA_DELEGATED_WORK_POLL_SECONDS"],
        )?;
    } else {
        env.set_item("EVA_MODEL_ACCESS_LEASE_FILE", lease.str()?)?;
        env.set_item("EVA_DELEGATED_WORKER_ID", "eva2-local-worker")?;
        env.set_item("EVA_DELEGATED_WORK_POLL_SECONDS", "0.35")?;
    }
    if config.is_none() {
        remove(env, &["EVA_HOUSEHOLD_WORK_CONFIG_FILE"])
    } else {
        env.set_item("EVA_HOUSEHOLD_WORK_CONFIG_FILE", config.str()?)
    }
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(setup_environment, m)?)?;
    m.add_function(wrap_pyfunction!(setup_telegram, m)?)?;
    m.add_function(wrap_pyfunction!(setup_providers, m)?)?;
    m.add_function(wrap_pyfunction!(setup_principals, m)?)?;
    m.add_function(wrap_pyfunction!(setup_workers, m)?)
}
