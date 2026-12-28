//! Installer and browser admission. Cookie secrets, filesystem I/O and locking
//! remain with the host. This module never retains a session or request.
use super::Obj;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyInt, PyList, PySet, PyString};
use std::cmp::Reverse;
use std::collections::HashSet;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("APPLIANCE_VERSION", 1)?;
    m.add("STAGE_PROJECTION_VERSION", 1)?;
    m.add("WALL_PROJECTION_VERSION", 1)?;
    m.add_function(wrap_pyfunction!(wall_entities, m)?)?;
    m.add_function(wrap_pyfunction!(stage_providers, m)?)?;
    m.add_function(wrap_pyfunction!(stage_tasks, m)?)?;
    m.add_function(wrap_pyfunction!(stage_welcomes, m)?)?;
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

// Both the installer and the paired screen share this allowlist. A spoken
// reply needs only readiness, so never project endpoints or labels there.
#[pyfunction]
fn stage_providers<'p>(
    settings: &Dict<'p>,
    logged_in: bool,
    reply_only: bool,
) -> PyResult<(bool, Bound<'p, PyList>)> {
    let py = settings.py();
    let out = PyList::empty(py);
    let mut ready = logged_in;
    if reply_only && ready {
        return Ok((ready, out));
    }
    let Some(rows) = dict_field(settings, "connections")? else {
        return Ok((ready, out));
    };
    let selected = settings.get_item("selected_id")?;
    let fields = [
        pyo3::intern!(py, "kind"),
        pyo3::intern!(py, "label"),
        pyo3::intern!(py, "model"),
        pyo3::intern!(py, "endpoint"),
    ];
    for (id, value) in rows.iter() {
        let Ok(row) = value.cast::<PyDict>() else {
            continue;
        };
        let Some(enabled) = row.get_item(pyo3::intern!(py, "enabled"))? else {
            continue;
        };
        if !enabled.is_truthy()? {
            continue;
        }
        let state = row.get_item(pyo3::intern!(py, "check_state"))?;
        if let Some(ref s) = state {
            ready |= s.eq(pyo3::intern!(py, "ready"))?;
        }
        if reply_only {
            if ready {
                break;
            }
            continue;
        }
        let item = PyDict::new(py);
        item.set_item(pyo3::intern!(py, "id"), &id)?;
        for key in fields {
            item.set_item(key, row.get_item(key)?)?;
        }
        item.set_item(pyo3::intern!(py, "check_state"), state)?;
        item.set_item(
            pyo3::intern!(py, "selected"),
            match &selected {
                Some(key) => key.eq(&id)?,
                None => id.is_none(),
            },
        )?;
        out.append(item)?;
    }
    Ok((ready, out))
}

fn text_or<'p>(
    row: &Dict<'p>,
    key: &Bound<'p, PyString>,
    default: &Bound<'p, PyString>,
) -> PyResult<Bound<'p, PyString>> {
    if let Some(value) = row.get_item(key)? {
        if value.is_truthy()? {
            return value.str();
        }
    }
    Ok(default.clone())
}

#[pyfunction]
fn stage_welcomes<'p>(records: &Obj<'p>, now: i64) -> PyResult<Bound<'p, PyList>> {
    let py = records.py();
    let out = PyList::empty(py);
    let empty = pyo3::intern!(py, "");
    let pending = pyo3::intern!(py, "pending");
    let status = pyo3::intern!(py, "status");
    let completed = pyo3::intern!(py, "completed_at");
    let keys = [
        (pyo3::intern!(py, "welcome_id"), empty),
        (pyo3::intern!(py, "member_name"), empty),
        (pyo3::intern!(py, "role"), pyo3::intern!(py, "gezin")),
    ];
    for value in records.try_iter()? {
        let value = value?;
        let Ok(row) = value.cast::<PyDict>() else {
            continue;
        };
        let expired = match row.get_item(pyo3::intern!(py, "expires_epoch"))? {
            None => now >= 0,
            Some(epoch) if epoch.is_instance_of::<PyInt>() => epoch.le(now)?,
            Some(epoch) => py.get_type::<PyInt>().call1((epoch,))?.le(now)?,
        };
        let item = PyDict::new(py);
        for (key, default) in keys {
            item.set_item(key, text_or(row, key, default)?)?;
        }
        let expired_pending = expired
            && match row.get_item(status)? {
                Some(s) => s.eq(pending)?,
                None => false,
            };
        item.set_item(
            status,
            if expired_pending {
                pyo3::intern!(py, "expired").clone()
            } else {
                text_or(row, status, pending)?
            },
        )?;
        let created = pyo3::intern!(py, "created_at");
        item.set_item(created, text_or(row, created, empty)?)?;
        item.set_item(completed, row.get_item(completed)?)?;
        out.append(item)?;
        if out.len() == 16 {
            break;
        }
    }
    Ok(out)
}

// The host must request the stage-only ledger first. Preserve stable ordering
// on exact ties, count all unique running IDs, copy only displayed rows.
#[pyfunction]
fn stage_tasks<'p>(rows: &Bound<'p, PyList>) -> PyResult<Dict<'p>> {
    let py = rows.py();
    let mut order = Vec::with_capacity(rows.len());
    for row in rows.iter() {
        let row = row.cast_into::<PyDict>()?;
        let running = match row.get_item(pyo3::intern!(py, "status"))? {
            Some(s) => s.eq(pyo3::intern!(py, "running"))?,
            None => false,
        };
        let started: i64 = match row.get_item(pyo3::intern!(py, "started_epoch_ms"))? {
            Some(n) if n.is_truthy()? => {
                if n.is_instance_of::<PyInt>() {
                    n.extract()?
                } else {
                    py.get_type::<PyInt>().call1((n,))?.extract()?
                }
            }
            _ => 0,
        };
        order.push((!running, Reverse(started), row));
    }
    order.sort_by_key(|(done, time, _)| (*done, *time));
    let seen = PySet::empty(py)?;
    let mut active = 0;
    let items = PyList::empty(py);
    for (done, _, row) in order {
        let id = text_or(&row, pyo3::intern!(py, "task_id"), pyo3::intern!(py, ""))?;
        if !id.is_truthy()? || seen.contains(&id)? {
            continue;
        }
        seen.add(id)?;
        if !done {
            active += 1;
        }
        if items.len() < 18 {
            items.append(row.copy()?)?;
        }
    }
    let result = PyDict::new(py);
    result.set_item("active_count", active)?;
    result.set_item("items", items)?;
    Ok(result)
}

type WallList<'p> = Bound<'p, PyList>;
type WallText<'p> = Bound<'p, PyString>;

// Only resolve friendly names for entities actually shown on the wall.
fn wall_item<'p>(id: &WallText<'p>, attrs: &Dict<'p>, label_key: &str) -> PyResult<Dict<'p>> {
    let py = id.py();
    let item = PyDict::new(py);
    let name = attrs.call_method1(
        pyo3::intern!(py, "get"),
        (pyo3::intern!(py, "friendly_name"),),
    )?;
    item.set_item(pyo3::intern!(py, "entity_id"), id)?;
    item.set_item(
        label_key,
        if name.is_truthy()? {
            name.str()?
        } else {
            id.clone()
        },
    )?;
    Ok(item)
}

fn wall_switch<'p>(
    id: &WallText<'p>,
    attrs: &Dict<'p>,
    state: &WallText<'p>,
    domain: &str,
    pinned: bool,
) -> PyResult<Dict<'p>> {
    let item = wall_item(id, attrs, "label")?;
    item.set_item("domain", domain)?;
    item.set_item("state", state)?;
    item.set_item("pinned", pinned)?;
    Ok(item)
}

type WallProjection<'p> = (
    Dict<'p>,
    WallList<'p>,
    WallList<'p>,
    WallList<'p>,
    WallList<'p>,
    WallList<'p>,
);

/// The input is the decoded HA inventory. Keep at most eight candidate lights,
/// and use them only when no available pinned control exists. The existing
/// media validator is shared with the separate artwork endpoint.
#[pyfunction]
fn wall_entities<'p>(
    states: &WallList<'p>,
    pins: &Bound<'p, PySet>,
    validate_art: &Obj<'p>,
) -> PyResult<WallProjection<'p>> {
    let py = states.py();
    let empty = pyo3::intern!(py, "");
    let missing = PyDict::new(py);
    let mut weather = PyDict::new(py);
    weather.set_item("available", false)?;
    let calendars = PyList::empty(py);
    let controls = PyList::empty(py);
    let timers = PyList::empty(py);
    let players = PyList::empty(py);
    let people = PyList::empty(py);
    let mut fallback = Vec::new();
    for row in states.iter() {
        let Ok(row) = row.cast::<PyDict>() else {
            continue;
        };
        let id = text_or(row, pyo3::intern!(py, "entity_id"), empty)?;
        // A malformed escaped string belongs to one device. Never collapse
        // the complete dashboard or invent a replacement control identifier.
        let Some((domain, _)) = id.to_str().ok().and_then(|s| s.split_once('.')) else {
            continue;
        };
        let state = text_or(row, pyo3::intern!(py, "state"), empty)?;
        let Ok(value) = state.to_str() else {
            continue;
        };
        let attrs = || -> PyResult<Dict<'p>> {
            Ok(row
                .get_item(pyo3::intern!(py, "attributes"))?
                .and_then(|v| v.cast_into::<PyDict>().ok())
                .unwrap_or_else(|| missing.clone()))
        };
        match domain {
            "light" | "switch" | "scene" if value != "unavailable" => {
                if pins.contains(&id)? {
                    controls.append(wall_switch(&id, &attrs()?, &state, domain, true)?)?;
                } else if domain == "light" && controls.is_empty() && fallback.len() < 8 {
                    fallback.push((id, state, attrs()?));
                }
            }
            "weather"
                if !weather.contains("entity_id")?
                    && !matches!(value, "unknown" | "unavailable") =>
            {
                let attrs = &attrs()?;
                weather = wall_item(&id, attrs, "label")?;
                weather.set_item("available", true)?;
                weather.set_item("condition", state)?;
                weather.set_item("temperature", attrs.get_item("temperature")?)?;
                weather.set_item(
                    "temperature_unit",
                    text_or(
                        attrs,
                        pyo3::intern!(py, "temperature_unit"),
                        pyo3::intern!(py, "°C"),
                    )?,
                )?;
                weather.set_item("humidity", attrs.get_item("humidity")?)?;
            }
            "calendar" => calendars.append(wall_item(&id, &attrs()?, "label")?)?,
            "person" => {
                let item = wall_item(&id, &attrs()?, "name")?;
                item.set_item("state", state)?;
                people.append(item)?;
            }
            "timer" if matches!(value, "active" | "paused") => {
                let attrs = &attrs()?;
                let item = wall_item(&id, attrs, "label")?;
                item.set_item("state", state)?;
                for key in [
                    pyo3::intern!(py, "remaining"),
                    pyo3::intern!(py, "finishes_at"),
                ] {
                    item.set_item(key, text_or(attrs, key, empty)?)?;
                }
                timers.append(item)?;
            }
            "media_player" if matches!(value, "playing" | "paused") => {
                let attrs = &attrs()?;
                let title = text_or(attrs, pyo3::intern!(py, "media_title"), empty)?;
                if !title.is_truthy()? {
                    continue;
                }
                let item = wall_item(&id, attrs, "label")?;
                item.set_item("state", state)?;
                for (key, field, limit) in [
                    ("title", title, 96),
                    (
                        "artist",
                        text_or(attrs, pyo3::intern!(py, "media_artist"), empty)?,
                        80,
                    ),
                    (
                        "album",
                        text_or(attrs, pyo3::intern!(py, "media_album_name"), empty)?,
                        80,
                    ),
                ] {
                    item.set_item(
                        key,
                        field.get_item(pyo3::types::PySlice::new(py, 0, limit, 1))?,
                    )?;
                }
                let picture = text_or(attrs, pyo3::intern!(py, "entity_picture"), empty)?;
                let valid = match validate_art.call1((picture, "http://127.0.0.1:8123")) {
                    Ok(path) => !path.is_none(),
                    Err(e) if e.is_instance_of::<PyValueError>(py) => false,
                    Err(e) => return Err(e),
                };
                item.set_item(
                    "art_url",
                    if valid {
                        format!(
                            "/internal/v1/appliance/wall-dashboard/media-art?entity_id={}",
                            id.to_str()?
                        )
                    } else {
                        String::new()
                    },
                )?;
                players.append(item)?;
            }
            _ => {}
        }
    }
    if controls.is_empty() {
        for (id, state, attrs) in fallback {
            controls.append(wall_switch(&id, &attrs, &state, "light", false)?)?;
        }
    }
    Ok((weather, calendars, controls, timers, players, people))
}
