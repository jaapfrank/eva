//! Bound passive events and private recall before spending a model call.
use super::{Obj, PyDict};
use pyo3::prelude::*;
use pyo3::types::{PyList, PyString};
const FREE: &str = "eva.application.free_will";

/// The full envelope is validated first. Each shorter non-full prefix is
/// monotone in encoded size: removing a fact removes at least one byte, and
/// increasing the omitted count adds at most one decimal digit.
#[pyfunction]
pub(super) fn fit_private_recall<'py>(
    py: Python<'py>,
    envelope: &Bound<'py, PyDict>,
    facts: &Bound<'py, PyList>,
    measure: &Obj<'py>,
) -> PyResult<Obj<'py>> {
    let fits = || -> PyResult<bool> {
        // TASK_RUNTIME_VERSION=1 also permits the original bytes callback.
        let measured = measure.call1((envelope,))?;
        let size = if measured.is_instance_of::<pyo3::types::PyBytes>() {
            measured.len()?
        } else {
            measured.extract::<usize>()?
        };
        Ok(size <= 8192)
    };
    if fits()? {
        return Ok(envelope.clone().into_any());
    }
    envelope.set_item("truncated", true)?;
    let total = facts.len();
    let prefix = |n: usize| -> PyResult<()> {
        envelope.set_item("recalled_context", facts.get_slice(0, n))?;
        envelope.set_item("omitted_count", total - n)?;
        Ok(())
    };
    prefix(0)?;
    let mut high = total.saturating_sub(1);
    if !fits()? {
        let hash = envelope
            .get_item("recall_sha256")?
            .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err("recall_sha256"))?;
        envelope.set_item("recall", kw!(py,"sha256"=>hash,"metadata_omitted"=>true))?;
        high = total;
    }
    let mut low = 0;
    while low < high {
        let mid = low + (high - low).div_ceil(2);
        prefix(mid)?;
        if fits()? {
            low = mid
        } else {
            high = mid - 1
        }
    }
    prefix(low)?;
    Ok(envelope.clone().into_any())
}

fn item<'py>(d: &Obj<'py>, key: &str) -> PyResult<Obj<'py>> {
    d.call_method1("get", (key,))
}
fn switch(api: &Bound<'_, PyModule>, payload: &Obj<'_>) -> PyResult<bool> {
    let id = item(payload, "entity_id")?;
    if !id.is_instance_of::<PyString>() {
        return Ok(false);
    }
    let name = id.extract::<String>()?;
    let domain = name.split('.').next().unwrap_or("");
    if matches!(domain, "light" | "switch") {
        return Ok(true);
    }
    if !name.starts_with("binary_sensor.") || !item(payload, "camera_observation")?.is_none() {
        return Ok(false);
    }
    let lower = id.call_method0("lower")?;
    if api
        .call_method1("protected_sensor", (&lower,))?
        .is_truthy()?
    {
        return Ok(false);
    }
    let class = item(payload, "device_class")?;
    let classes = api.getattr("_ROUTINE_BINARY_SENSOR_CLASSES")?;
    if class.is_instance_of::<PyString>() {
        let c = class.call_method0("strip")?;
        if c.is_truthy()? {
            return classes.contains(c.call_method0("lower")?);
        }
    }
    let name = lower.extract::<String>()?;
    for token in classes.try_iter()? {
        if name.contains(&token?.extract::<String>()?) {
            return Ok(true);
        }
    }
    let legacy = api.getattr("_LEGACY_NL_ROUTINE_BINARY_SENSOR_TOKENS")?;
    for token in name
        .split_once('.')
        .map(|(_, tail)| tail)
        .unwrap_or_default()
        .split('_')
    {
        if legacy.contains(token)? {
            return Ok(true);
        }
    }
    Ok(false)
}
const UNCHANGED: &str = "Ongewijzigde sensortoestand vraagt niet om aandacht.";
const ROUTINE: &str =
    "Gewone lamp-, schakelaar- of routinematige bewegingssensor vraagt niet om aandacht.";
fn classify(
    api: &Bound<'_, PyModule>,
    event: &Obj<'_>,
    kind: &Obj<'_>,
    payload: &Obj<'_>,
) -> PyResult<Option<&'static str>> {
    let on_off = |v: &Obj<'_>| -> PyResult<bool> {
        v.hash()?;
        Ok(v.eq("on")? || v.eq("off")?)
    };
    if kind.eq("observation_revalidated")? {
        return Ok(
            (switch(api, payload)? && on_off(&item(payload, "current_state")?)?).then_some(ROUTINE),
        );
    }
    let old = item(payload, "old_state")?;
    let new = item(payload, "new_state")?;
    if kind.eq("state_changed")?
        && old.is_instance_of::<PyString>()
        && old.is_truthy()?
        && old.eq(&new)?
    {
        return Ok(Some(UNCHANGED));
    }
    // Motion timestamps must pass the shared visitor, camera and clock checks.
    let motion = api.call_method1("routine_motion_event", (event,))?;
    Ok((motion.is_truthy()?
        || (switch(api, payload)? && (old.is_none() || on_off(&old)?) && on_off(&new)?))
    .then_some(ROUTINE))
}
#[pyfunction]
pub(super) fn routine_decision<'py>(
    py: Python<'py>,
    event: &Obj<'py>,
) -> PyResult<Option<Obj<'py>>> {
    let api = py.import(FREE)?;
    let kind = event.getattr("event_type")?;
    let data = event.getattr("payload")?;
    let reason = if kind.eq("historical_observation_batch")? {
        let entries = item(&data, "historical_observations")?;
        let Ok(rows) = entries.cast::<PyList>() else {
            return Ok(None);
        };
        let mut last = None;
        for row in rows.iter() {
            if !row.is_instance_of::<PyDict>() {
                return Ok(None);
            }
            let typ = item(&row, "event_type")?;
            let payload = item(&row, "payload")?;
            if !typ.eq("state_changed")? || !payload.is_instance_of::<PyDict>() {
                return Ok(None);
            }
            let child = api.call_method1(
                "SensoryEvent",
                (
                    event.getattr("source")?,
                    event.getattr("source_event_id")?,
                    "state_changed",
                    event.getattr("occurred_at")?,
                    &payload,
                ),
            )?;
            last = classify(&api, &child, &typ, &payload)?;
            if last.is_none() {
                return Ok(None);
            }
        }
        last
    } else {
        classify(&api, event, &kind, &data)?
    };
    reason
        .map(|r| {
            api.call_method1(
                "FreeWillDecision",
                ("silence", r, 0, "eva:bounded-prefilter"),
            )
        })
        .transpose()
}

/// Preserve the existing ASCII-escaped digest of the *last* observed state.
/// A malformed trailing row must never silently select an older observation.
#[pyfunction]
pub(super) fn state_key<'py>(
    py: Python<'py>,
    event: &Obj<'py>,
) -> PyResult<Option<(Obj<'py>, Obj<'py>)>> {
    let source = event.getattr("source")?;
    source.hash()?;
    if !(source.eq("home-assistant")? || source.eq("home_assistant")?) {
        return Ok(None);
    }
    let data = event.getattr("payload")?;
    let entity = item(&data, "entity_id")?;
    if !entity.is_instance_of::<PyString>() || !entity.call_method0("strip")?.is_truthy()? {
        return Ok(None);
    }
    let kind = event.getattr("event_type")?;
    let state = if kind.eq("observation_revalidated")? {
        item(&data, "current_state")?
    } else if kind.eq("state_changed")? {
        item(&data, "new_state")?
    } else if kind.eq("historical_observation_batch")? {
        let rows = item(&data, "historical_observations")?;
        if !rows.is_instance_of::<PyList>() || !rows.is_truthy()? {
            return Ok(None);
        }
        let last = rows.get_item(-1)?;
        if !last.is_instance_of::<PyDict>() {
            return Ok(None);
        }
        let payload = item(&last, "payload")?;
        if !payload.is_instance_of::<PyDict>() {
            return Ok(None);
        }
        item(&payload, "new_state")?
    } else {
        return Ok(None);
    };
    if !state.is_instance_of::<PyString>() || !state.is_truthy()? {
        return Ok(None);
    }
    let values = kw!(py,"entity_id"=>&entity,"state"=>state);
    let options = kw!(py,"sort_keys"=>true,"separators"=>(",",":"));
    let bytes = py
        .import("json")?
        .call_method("dumps", (values,), Some(&options))?
        .call_method1("encode", ("utf-8",))?;
    let digest = py
        .import("hashlib")?
        .call_method1("sha256", (bytes,))?
        .call_method0("hexdigest")?;
    Ok(Some((entity, digest)))
}

/// Grouped PostgreSQL rows retain datetime.isoformat() for their durable
/// identity. Normalize the explicit UTC suffix only when checking age.
#[pyfunction]
pub(super) fn stale_batch(
    py: Python<'_>,
    members: &Bound<'_, PyList>,
    cutoff: &Obj<'_>,
    parse: &Obj<'_>,
) -> PyResult<bool> {
    let mut known = false;
    for member in members.iter() {
        let Ok(row) = member.cast::<PyDict>() else {
            continue;
        };
        let Some(timestamp) = row.get_item("occurred_at")? else {
            continue;
        };
        if !timestamp.is_instance_of::<PyString>() {
            continue;
        }
        let text = timestamp.call_method1("removesuffix", ("+00:00",))?;
        let normalized = if text.eq(&timestamp)? {
            timestamp
        } else {
            text.add("Z")?
        };
        match parse.call1((normalized,)) {
            Ok(parsed) if !parsed.lt(cutoff)? => return Ok(false),
            Ok(_) => known = true,
            Err(e) if e.is_instance_of::<pyo3::exceptions::PyValueError>(py) => (),
            Err(e) => return Err(e),
        }
    }
    Ok(known)
}
