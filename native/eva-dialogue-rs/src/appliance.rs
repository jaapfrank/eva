//! Installer and browser admission. Cookie secrets, filesystem I/O and locking
//! remain with the host. This module never retains a session or request.
use super::Obj;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyInt};
use std::cmp::Reverse;
use std::collections::HashSet;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("APPLIANCE_VERSION", 1)?;
    m.add_function(wrap_pyfunction!(client_permitted, m)?)?;
    m.add_function(wrap_pyfunction!(restore_sessions, m)?)?;
    m.add_function(wrap_pyfunction!(persist_sessions, m)?)?;
    m.add_function(wrap_pyfunction!(renew_session, m)?)?;
    m.add_function(wrap_pyfunction!(wall_health, m)?)?;
    m.add_function(wrap_pyfunction!(asset_not_modified, m)?)?;
    Ok(())
}

#[pyfunction]
fn client_permitted(py: Python<'_>, host: Option<&str>, loopback_only: bool) -> PyResult<bool> {
    let Some(raw) = host.filter(|s| !s.is_empty()) else {
        return Ok(!loopback_only);
    };
    let input = raw.trim();
    let bracketed = input
        .strip_prefix('[')
        .and_then(|s| s.split_once(']'))
        .map_or(input, |(s, _)| s);
    let ip = bracketed.split('%').next().unwrap_or_default();
    // Use the host standard library's special network registry, including
    // exceptions and updates across supported interpreter patch levels.
    let parsed = match py.import("ipaddress")?.call_method1("ip_address", (ip,)) {
        Ok(v) => v,
        Err(e) if e.is_instance_of::<PyValueError>(py) => {
            return Ok(!loopback_only && matches!(ip, "localhost" | "testclient"))
        }
        Err(e) => return Err(e),
    };
    let addr = parsed
        .getattr_opt("ipv4_mapped")?
        .filter(|x| !x.is_none())
        .unwrap_or(parsed);
    Ok(addr.getattr("is_loopback")?.is_truthy()?
        || (!loopback_only
            && (addr.getattr("is_private")?.is_truthy()?
                || addr.getattr("is_link_local")?.is_truthy()?)))
}

type Dict<'p> = Bound<'p, PyDict>;
fn dict_field<'p>(d: &Dict<'p>, name: &str) -> PyResult<Option<Dict<'p>>> {
    Ok(d.get_item(name)?
        .and_then(|obj| obj.cast_into::<PyDict>().ok()))
}
fn field(d: &Dict<'_>, name: &str) -> PyResult<Option<String>> {
    Ok(d.get_item(name)?.and_then(|x| x.extract::<String>().ok()))
}
#[pyfunction]
fn restore_sessions<'p>(
    py: Python<'p>,
    raw: &Obj<'p>,
    now: i64,
    clock: f64,
    forms: &Obj<'p>,
    device: &Obj<'p>,
) -> PyResult<(Dict<'p>, Dict<'p>, Dict<'p>)> {
    let live = PyDict::new(py);
    let wall = PyDict::new(py);
    let paired = PyDict::new(py);
    if let Ok(data) = raw.cast::<PyDict>() {
        if let Some(sessions) = dict_field(data, "sessions")? {
            for (key, value) in sessions.iter() {
                if key
                    .extract::<String>()
                    .is_ok_and(|s| s.chars().count() == 64)
                    && value.is_instance_of::<PyInt>()
                    && !value.is_instance_of::<PyBool>()
                {
                    if let Ok(exp) = value.extract::<i64>() {
                        if exp > now {
                            live.set_item(&key, clock + (exp - now) as f64)?;
                            wall.set_item(&key, exp)?;
                        }
                    }
                }
            }
        }
        let mut seen = HashSet::new();
        if let Some(devices) = dict_field(data, "paired_devices")? {
            for (key, value) in devices.iter() {
                let Ok(row) = value.cast::<PyDict>() else {
                    continue;
                };
                if !live.contains(&key)? {
                    continue;
                }
                let (Some(grant), Some(label), Some(mode)) = (
                    field(row, "grant_id")?,
                    field(row, "label")?,
                    field(row, "form_factor")?,
                ) else {
                    continue;
                };
                if grant.strip_prefix("aps_").is_some_and(|id| {
                    id.len() == 32
                        && id
                            .bytes()
                            .all(|c| c.is_ascii_digit() || matches!(c, b'a'..=b'f'))
                }) && (1..=80).contains(&label.chars().count())
                    && forms.contains(&mode)?
                    && seen.insert(grant.clone())
                {
                    paired.set_item(key, device.call1((grant, label, mode))?)?;
                }
            }
        }
    }
    Ok((live, wall, paired))
}

#[pyfunction]
fn persist_sessions<'p>(
    py: Python<'p>,
    wall: &Dict<'p>,
    paired: &Dict<'p>,
    now: i64,
) -> PyResult<(Dict<'p>, Dict<'p>, Dict<'p>)> {
    let mut keys: Vec<_> = wall
        .iter()
        .filter_map(|(k, v)| v.extract::<i64>().ok().filter(|n| *n > now).map(|n| (k, n)))
        .collect();
    if keys.len() > 32 {
        keys.sort_by_key(|(_, n)| Reverse(*n));
        keys.truncate(32);
    }
    let active = PyDict::new(py);
    for (key, n) in keys {
        active.set_item(key, n)?;
    }
    let devices = PyDict::new(py);
    let rows = PyDict::new(py);
    for (key, d) in paired.iter() {
        if !active.contains(&key)? {
            continue;
        }
        let row = PyDict::new(py);
        for k in ["grant_id", "label", "form_factor"] {
            row.set_item(k, d.getattr(k)?)?;
        }
        rows.set_item(&key, row)?;
        devices.set_item(key, d)?;
    }
    let body = PyDict::new(py);
    body.set_item("contract", "EvaApplianceSessions/v1")?;
    body.set_item("sessions", &active)?;
    body.set_item("paired_devices", rows)?;
    Ok((active, devices, body))
}

#[pyfunction]
fn renew_session(
    live: &Dict<'_>,
    wall: &Dict<'_>,
    paired: &Dict<'_>,
    token: &str,
    clock: f64,
    now: i64,
    ttl: i64,
) -> PyResult<(bool, bool)> {
    let mut expired = Vec::new();
    for (key, exp) in live.iter() {
        if exp.extract::<f64>()? <= clock {
            expired.push(key)
        }
    }
    for key in expired {
        for map in [live, wall, paired] {
            if map.contains(&key)? {
                map.del_item(&key)?;
            }
        }
    }
    if !live.contains(token)? {
        return Ok((false, false));
    }
    let remaining = wall
        .get_item(token)?
        .map(|v| v.extract::<i64>())
        .transpose()?
        .unwrap_or(0)
        - now;
    live.set_item(token, clock + ttl.max(remaining) as f64)?;
    let refresh = remaining < ttl - 1800;
    if refresh {
        wall.set_item(token, now + ttl)?;
    }
    Ok((true, refresh))
}

#[pyfunction]
fn asset_not_modified(headers: Vec<String>, etag: &str) -> bool {
    headers.iter().any(|line| {
        line.trim() == "*"
            || line
                .split(',')
                .map(str::trim)
                .any(|tag| tag.strip_prefix("W/").unwrap_or(tag) == etag)
    })
}

// Only allow bounded counters and protocol states into the diagnostic log.
#[pyfunction]
fn wall_health(value: &Obj<'_>) -> PyResult<String> {
    let Ok(data) = value.cast::<PyDict>() else {
        return Ok(String::new());
    };
    let reason = field(data, "reason")?.unwrap_or_default();
    if !matches!(
        reason.as_str(),
        "manual"
            | "page"
            | "disconnected"
            | "peer"
            | "channel"
            | "opening_timeout"
            | "opening_failed"
            | "delegation"
            | "dial"
            | "setup"
            | "idle"
    ) {
        return Ok(String::new());
    }
    let mut out = vec![format!("reason={reason}")];
    if let Some(peer) = field(data, "peer")? {
        if matches!(
            peer.as_str(),
            "new" | "connecting" | "connected" | "disconnected" | "failed" | "closed"
        ) {
            out.push(format!("peer={peer}"))
        }
    }
    for key in [
        "ready",
        "provider",
        "opening",
        "input",
        "waiting",
        "answer",
        "local_wake",
        "opening_sent",
        "user_turn",
        "early_reply",
    ] {
        if let Some(v) = data
            .get_item(key)?
            .filter(|x| x.is_exact_instance_of::<PyBool>())
        {
            out.push(format!("{key}={}", u8::from(v.is_truthy()?)));
        }
    }
    for key in [
        "duration_ms",
        "received",
        "sent",
        "lost",
        "up_lost",
        "concealed",
        "jitter_ms",
        "core_ms",
        "queue_ms",
        "play_ms",
        "onset_ms",
        "uplink_ms",
        "first_onset_ms",
        "first_uplink_ms",
        "pcm_blocks",
        "playback_code",
        "handoffs",
        "no_final",
        "submitted",
        "core_replies",
        "played_replies",
        "live_inputs",
        "live_starts",
        "live_finishes",
        "live_resets",
        "aec_frames",
    ] {
        if let Some(n) = data
            .get_item(key)?
            .filter(|x| x.is_exact_instance_of::<PyInt>())
            .and_then(|v| v.extract::<u32>().ok())
            .filter(|n| *n <= 120_000_000)
        {
            out.push(format!("{key}={n}"));
        }
    }
    Ok(out.join(" "))
}
