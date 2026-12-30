//! A satellite identifier has the same constraints at discovery and renewal.
//! Signing, time, token generation and atomic private-file writes stay on host.
use super::*;
use pyo3::types::PyBytes;
use std::collections::HashSet;

fn satellite(id: &str) -> bool {
    id.strip_prefix("assist_satellite.").is_some_and(|s| {
        (1..=183).contains(&s.len())
            && s.bytes().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'_')
    })
}
fn device(id: &str) -> bool {
    id.len() == 32 && id.bytes().all(|c| c.is_ascii_digit() || matches!(c, b'a'..=b'f'))
}

#[pyfunction]
fn setup_satellites<'p>(rows: &Obj<'p>, states: bool, digest: &Obj<'p>) -> PyResult<Bound<'p, PyList>> {
    let py = rows.py();
    let out = PyList::empty(py);
    let mut seen = HashSet::new();
    let mut count = 0;
    let Ok(items) = rows.cast::<PyList>() else { return Ok(out) };
    for item in items.iter() {
        let Ok(d) = item.cast::<PyDict>() else { continue };
        let raw_id = text(d, if states { "entity_id" } else { "satellite_id" }, "")?;
        if states && !raw_id.starts_with("assist_satellite.") {
            continue;
        }
        count += 1;
        if count > 64 {
            break;
        }
        let id = raw_id.trim().to_lowercase();
        if !satellite(&id) {
            continue;
        }
        let mut dev = if states {
            String::new()
        } else {
            text(d, "device_id", "")?.trim().to_lowercase().replace('-', "")
        };
        if !device(&dev) || seen.contains(&dev) {
            let fallback = format!("eva-sat:{id}");
            dev = digest
                .call1((PyBytes::new(py, fallback.as_bytes()),))?
                .call_method0("hexdigest")?
                .extract()?;
        }
        let name = if states {
            if let Ok(attrs) = section(d, "attributes") {
                text(&attrs, "friendly_name", &raw_id)?
            } else {
                raw_id
            }
        } else {
            text(d, "name", &id)?
        };
        seen.insert(dev.clone());
        out.append(row!(py,"satellite_id"=>id,"device_id"=>dev,"name"=>name.trim(),"state"=>text(d,"state","idle")?.trim()))?;
    }
    Ok(out)
}

fn devices<'p>(
    state: &Map<'p>,
    rows: &Obj<'p>,
    old: Option<&Map<'p>>,
    placeholder: &str,
) -> PyResult<Map<'p>> {
    let out = PyDict::new(state.py());
    let mut seen = HashSet::new();
    let mut insert = |key: String, value: String| -> PyResult<()> {
        let id = key.trim().to_lowercase();
        let dev = value.trim().to_lowercase();
        if out.len() < 64 && satellite(&id) && device(&dev) && seen.insert(dev.clone()) {
            out.set_item(id, dev)?;
        }
        Ok(())
    };
    if rows.is_truthy()? {
        for item in rows.try_iter()? {
            let row = item?.cast_into::<PyDict>()?;
            insert(text(&row, "satellite_id", "")?, text(&row, "device_id", "")?)?;
        }
    }
    let voice = section(state, "modules").and_then(|d| section(&d, "voice")).ok();
    for source in [voice.as_ref(), old].into_iter().flatten() {
        if !out.is_empty() {
            break;
        }
        if let Ok(map) = section(source, "devices") {
            for (key, value) in map.iter() {
                insert(key.str()?.extract()?, value.str()?.extract()?)?;
            }
        }
    }
    if out.is_empty() {
        out.set_item("assist_satellite.eva_huiskamer", placeholder)?;
    }
    Ok(out)
}

#[pyfunction]
fn setup_voice_policy<'p>(
    state: &Map<'p>,
    rows: &Obj<'p>,
    previous: &Obj<'p>,
    enabled: bool,
    identity: &str,
    token_hash: &str,
    placeholder: &str,
    now: &str,
    effective: &str,
    expires: &str,
    renew_after: &str,
) -> PyResult<(Map<'p>, bool)> {
    let py = state.py();
    let ids = section(state, "ids")?;
    let installation =
        ids.get_item("installation_id")?.ok_or_else(|| bad(py, "installatie ontbreekt"))?.str()?.to_string();
    let old = previous.cast::<PyDict>().ok();
    let bound = devices(state, rows, old, placeholder)?;
    let policy = row!(py,"contract"=>"HouseholdVoicePolicy/v1",
        "policy_id"=>limit(&format!("hv-policy-{installation}"),64),
        "state"=>if enabled{"enabled"}else{"revoked"},
        "installation_id"=>&installation,"identity_sha256"=>identity,"token_sha256"=>token_hash,
        "household_id"=>"huishouden-eva","consent_operation_id"=>format!("household-consent:{installation}"),"devices"=>bound);
    for (field, key) in [
        ("tenant_id", "tenant_id"),
        ("owner_principal_id", "principal_id"),
        ("principal_binding_id", "binding_id"),
    ] {
        policy.set_item(field, ids.as_any().get_item(key)?.str()?)?;
    }
    let mut version = 1;
    if let Some(prev) = old {
        let mut reuse = text(prev, "effective_at", "")?.as_str() <= now
            && text(prev, "expires_at", "")?.as_str() > renew_after;
        for (k, v) in policy.iter() {
            if !reuse || !prev.as_any().get_item(&k).is_ok_and(|val| val.eq(&v).unwrap_or(false)) {
                reuse = false;
                break;
            }
        }
        if reuse {
            return Ok((prev.copy()?, false));
        }
        let current = get(prev, "policy_version")?;
        let n = if current.is_truthy()? {
            py.get_type::<PyInt>().call1((current,))?.extract::<i64>()?
        } else {
            1
        };
        version = n.max(1).checked_add(1).ok_or_else(|| bad(py, "ongeldige beleidsversie"))?;
    }
    policy.set_item("schema_version", 1)?;
    policy.set_item("policy_version", version)?;
    policy.set_item("effective_at", effective)?;
    policy.set_item("expires_at", expires)?;
    Ok((policy, true))
}

#[pyfunction]
fn setup_research_policy<'p>(
    voice: &Map<'p>,
    installation: &str,
    digest: &str,
    provider: &str,
    budget: &str,
    previous: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let py = voice.py();
    let out = if previous.is_none() {
        row!(py,"contract"=>"HouseholdResearchPolicy/v1","schema_version"=>1,
        "policy_id"=>limit(&format!("hr-policy-{installation}"),64),"state"=>"enabled",
        "capability"=>"research.public_sources",
        "result_scope"=>"originating_household_session","provider_configuration_sha256"=>provider,
        "resource_budget_sha256"=>budget,"retained_read_spec_sha256"=>PyList::empty(py),"maximum_retention_days"=>7)
    } else {
        previous.cast::<PyDict>()?.copy()?
    };
    out.set_item("state", if get(voice, "state")?.eq("enabled")? { "enabled" } else { "revoked" })?;
    out.set_item("household_policy_id", voice.as_any().get_item("policy_id")?.str()?)?;
    out.set_item("household_policy_sha256", digest)?;
    out.set_item("devices", section(voice, "devices")?.copy()?)?;
    for k in [
        "tenant_id",
        "installation_id",
        "household_id",
        "owner_principal_id",
        "principal_binding_id",
        "consent_operation_id",
        "effective_at",
        "expires_at",
    ] {
        out.set_item(k, voice.as_any().get_item(k)?.str()?)?;
    }
    Ok(out)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(setup_satellites, m)?)?;
    m.add_function(wrap_pyfunction!(setup_voice_policy, m)?)?;
    m.add_function(wrap_pyfunction!(setup_research_policy, m)?)
}
