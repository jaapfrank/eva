//! Shared household review: normalized public metadata, never raw sensor
//! bodies, credentials or private memory. Validate provenance before recall.
use super::*;
use pyo3::types::{PyFloat, PySet};
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(
        m,
        shared_binding,
        shared_payload,
        shared_event,
        shared_attention,
        shared_observation,
        shared_matches,
        shared_context,
        shared_tick,
        shared_selected,
        initiative_preview
    );
    Ok(())
}
const BINDING: &[&str] = &[
    "tenant_id",
    "installation_id",
    "household_id",
    "actor_id",
    "satellite_id",
    "device_id",
    "consent_operation_id",
    "policy_sha256",
];
const EVENT: &[&str] = &["source", "source_event_id", "event_type", "occurred_at", "payload"];
const SOURCE: &str = "household-initiative";
const BATCH: &str = "household_observation_batch";
#[pyfunction]
fn shared_binding(binding: &Obj<'_>) -> PyResult<()> {
    for k in ["tenant_id", "installation_id"] {
        let v = binding.getattr(k)?;
        if !nonempty(&v)? || v.len()? > 200 {
            return Err(bad("household initiative scope is invalid"));
        }
    }
    let hex =
        |s: &str, n: usize| s.len() == n && s.bytes().all(|c| c.is_ascii_digit() || matches!(c, b'a'..=b'f'));
    let device = attr(binding, "device_id").unwrap_or_default();
    let satellite = attr(binding, "satellite_id").unwrap_or_default();
    if !hex(&device, 32)
        || !binding.getattr("actor_id")?.eq(format!("household-device:{device}"))?
        || !satellite.strip_prefix("assist_satellite.").is_some_and(|s| {
            (1..=183).contains(&s.len())
                && s.bytes().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'_')
        })
        || !hex(&attr(binding, "policy_sha256").unwrap_or_default(), 64)
    {
        return Err(bad("household initiative device or policy binding is invalid"));
    }
    binding.call_method0("_consent_reference")?;
    Ok(())
}
#[pyfunction]
fn shared_payload<'p>(binding: &Obj<'p>) -> PyResult<Bound<'p, PyDict>> {
    tagged(binding, BINDING)
}

fn utc(api: &Obj<'_>, time: &Obj<'_>) -> PyResult<bool> {
    Ok(time.is_instance(&api.get_item("datetime")?)?
        && !time.getattr("tzinfo")?.is_none()
        && time.call_method0("utcoffset")?.eq(api.get_item("timedelta")?.call1((0,))?)?
        && !time.getattr("microsecond")?.is_truthy()?)
}
fn prefix(binding: &Obj<'_>) -> PyResult<String> {
    let py = binding.py();
    let encoded = py.import("json")?.call_method(
        "dumps",
        (shared_payload(binding)?,),
        Some(&record!(py,"sort_keys"=>true,"separators"=>(",",":"))),
    )?;
    Ok(format!("{SOURCE}:{}:", sha(&encoded)?))
}
fn window(api: &Obj<'_>, now: &Obj<'_>) -> PyResult<u64> {
    if utc(api, now)? {
        let stamp = now.call_method0("timestamp")?.extract::<f64>()?;
        if stamp >= 0. {
            return Ok(stamp as u64 / 3600);
        }
    }
    Err(bad("household initiative event requires whole-second UTC"))
}
#[pyfunction]
fn shared_event<'p>(api: &Obj<'p>, binding: &Obj<'p>, now: &Obj<'p>) -> PyResult<Obj<'p>> {
    let hour = window(api, now)?;
    let payload = record!(api.py(),"household_binding"=>shared_payload(binding)?,"review_window"=>hour);
    api.get_item("SensoryEvent")?.call1((
        SOURCE,
        format!("{}{hour}", prefix(binding)?),
        "household_opportunity_review",
        now,
        payload,
    ))
}
#[pyfunction]
fn shared_attention<'p>(
    api: &Obj<'p>,
    binding: &Obj<'p>,
    now: &Obj<'p>,
    reference: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = api.py();
    let stamps = py.import("eva.contracts.timestamps")?;
    stamps.call_method1("require_utc_second", (now, "attention review"))?;
    window(api, now)?;
    let key = prefix(binding)?;
    py.import("eva.application.resident_attention")?.call_method(
        "validate_attention_reference",
        (reference,),
        Some(&record!(py,"prefix"=>format!("sensory:{key}"))),
    )?;
    if stamps.call_method1("parse_utc_timestamp", (reference.get_item("effective_at")?,))?.gt(now)? {
        return Err(bad("household attention is not due"));
    }
    let hash = digest(record!(py,"model_attention"=>reference).as_any())?;
    let suffix = py.get_type::<PyInt>().call1((hash, 16))?.str()?.to_str()?.to_owned();
    api.get_item("SensoryEvent")?.call1((
        SOURCE,
        format!("{key}{suffix}"),
        "household_attention_review",
        now,
        record!(py,"household_binding"=>shared_payload(binding)?,"attention_origin"=>reference),
    ))
}
fn exact(row: &Obj<'_>, keys: &[&str]) -> PyResult<bool> {
    if !dictionary(row) || row.len()? != keys.len() {
        return Ok(false);
    }
    for k in keys {
        if !row.contains(*k)? {
            return Ok(false);
        }
    }
    Ok(true)
}
fn original<'p>(api: &Obj<'p>, row: &Obj<'p>) -> PyResult<Obj<'p>> {
    api.get_item("SensoryEvent")?.call1((
        row.get_item("source")?,
        row.get_item("source_event_id")?,
        row.get_item("event_type")?,
        api.get_item("datetime")?.call_method1("fromisoformat", (row.get_item("occurred_at")?,))?,
        row.get_item("payload")?,
    ))
}
fn bytes(v: &Obj<'_>) -> PyResult<usize> {
    v.py().import("eva.contracts.canonical_json")?.call_method1("canonical_json_bytes", (v,))?.len()
}

fn normalize<'p>(api: &Obj<'p>, event: &Obj<'p>, nested: bool) -> PyResult<Bound<'p, PyDict>> {
    let py = api.py();
    if !event.is_instance(&api.get_item("SensoryEvent")?)?
        || matches!(
            attr(event, "source")?.as_str(),
            "initiative-review" | SOURCE | "telegram" | "conversation"
        )
        || !utc(api, &event.getattr("occurred_at")?)?
    {
        return Err(bad("household observation source differs"));
    }
    let raw = event.getattr("payload")?;
    let at = event.getattr("occurred_at")?;
    let payload = if event.getattr("event_type")?.eq(BATCH)? {
        if nested {
            return Err(bad("nested household observation batches are invalid"));
        }
        let members = get(&raw, "observations")?;
        if !members.is_instance_of::<PyList>()
            || !(1..=16).contains(&members.len()?)
            || bytes(&members)? > 6144
        {
            return Err(bad("household observation batch is invalid"));
        }
        let rows = PyList::empty(py);
        for m in members.try_iter()? {
            let m = m?;
            if !exact(&m, EVENT)? {
                return Err(bad("household observation batch member is invalid"));
            }
            if m.get_item("event_type")?.eq(BATCH)? {
                return Err(bad("nested household observation batches are invalid"));
            }
            let public = normalize(api, &original(api, &m)?, true)?;
            if !public.as_any().eq(&m)? {
                return Err(bad("household observation batch contains unnormalized data"));
            }
            rows.append(public)?;
        }
        record!(py,"observations"=>rows,"selection_limit"=>16,"historical_observations_not_live_proof"=>true)
    } else {
        let out = PyDict::new(py);
        let invalid = || bad("household observation metadata is invalid");
        let entity = get(&raw, "entity_id")?;
        if !string(&entity) || !entity.is_truthy()? {
            return Err(invalid());
        }
        out.set_item("entity_id", entity)?;
        for k in [
            "device_class",
            "friendly_name",
            "old_state",
            "new_state",
            "unit_of_measurement",
            "time_fired",
            "current_state",
            "checked_at",
        ] {
            if raw.contains(k)? {
                let v = raw.get_item(k)?;
                if !(v.is_none()
                    || string(&v)
                    || v.is_instance_of::<PyInt>()
                    || v.is_instance_of::<PyFloat>())
                {
                    return Err(invalid());
                }
                out.set_item(k, v)?;
            }
        }
        if raw.contains("camera_observation")? {
            out.set_item(
                "camera_observation",
                py.import("eva.contracts.camera_observation")?
                    .call_method1("normalize_camera_observation", (raw.get_item("camera_observation")?,))?,
            )?;
        }
        out
    };
    let observation = tagged(event, &EVENT[..3])?;
    observation.set_item("occurred_at", at.call_method0("isoformat")?)?;
    observation.set_item("payload", payload)?;
    if bytes(observation.as_any())? > 8192 {
        return Err(bad("household observation metadata exceeds its bound"));
    }
    window(api, &at)?;
    Ok(observation)
}
#[pyfunction]
fn shared_observation<'p>(api: &Obj<'p>, binding: &Obj<'p>, event: &Obj<'p>) -> PyResult<Obj<'p>> {
    let public = normalize(api, event, false)?;
    let key = format!("{}observation:{}", prefix(binding)?, digest(public.as_any())?);
    api.get_item("SensoryEvent")?.call1((
        SOURCE,
        key,
        "household_observation_review",
        event.getattr("occurred_at")?,
        record!(api.py(),"household_binding"=>shared_payload(binding)?,"observation"=>public),
    ))
}

#[pyfunction]
fn shared_matches<'p>(api: &Obj<'p>, binding: &Obj<'p>, event: &Obj<'p>) -> PyResult<bool> {
    if !event.is_instance(&api.get_item("SensoryEvent")?)? {
        return Ok(false);
    }
    let at = event.getattr("occurred_at")?;
    let payload = event.getattr("payload")?;
    let expected = match attr(event, "event_type")?.as_str() {
        "household_opportunity_review" => shared_event(api, binding, &at)?,
        "household_attention_review" => {
            if !exact(&payload, &["household_binding", "attention_origin"])?
                || !payload.get_item("household_binding")?.eq(shared_payload(binding)?)?
            {
                return Ok(false);
            }
            shared_attention(api, binding, &at, &payload.get_item("attention_origin")?)?
        }
        "household_observation_review" => {
            if !exact(&payload, &["household_binding", "observation"])?
                || !payload.get_item("household_binding")?.eq(shared_payload(binding)?)?
            {
                return Ok(false);
            }
            let observation = payload.get_item("observation")?;
            if !exact(&observation, EVENT)? {
                return Ok(false);
            }
            shared_observation(api, binding, &original(api, &observation)?)?
        }
        _ => return Ok(false),
    };
    event.eq(expected)
}
fn ids<'p>(rows: &Obj<'p>) -> PyResult<Bound<'p, PySet>> {
    let out = PySet::empty(rows.py())?;
    for row in rows.try_iter()? {
        out.add(row?.getattr("fact_id")?)?;
    }
    Ok(out)
}
#[pyfunction]
fn shared_context<'p>(
    api: &Obj<'p>,
    host: &Obj<'p>,
    event: &Obj<'p>,
    now: &Obj<'p>,
    memory: &Obj<'p>,
) -> PyResult<(Obj<'p>, Bound<'p, PyDict>)> {
    let binding = host.getattr("binding")?;
    if !binding.call_method1("matches_event", (event,))?.is_truthy()? {
        return Err(bad("household initiative event binding differs"));
    }
    let id = format!("{SOURCE}:{}", sha(&event.getattr("source_event_id")?)?);
    let query =
        binding.call_method("recall_request", (), Some(&record!(api.py(),"recall_id"=>id,"now"=>now)))?;
    host.call_method0("_authorize")?;
    let result = memory.call_method1("recall_for_presence", (&query,))?;
    host.call_method0("_authorize")?;
    if !result.is_instance(&api.get_item("PresenceMemory")?)? {
        return Err(bad("household initiative memory response is invalid"));
    }
    let recall = result.getattr("recall")?;
    let invalid = || bad("household initiative memory response scope differs");
    // Adapter projection versions may differ without changing the audience.
    for field in [
        "recall_id",
        "tenant_id",
        "principal_id",
        "conversation_id",
        "project_id",
        "query_purpose",
        "requested_valid_at",
    ] {
        if !recall.getattr(field)?.eq(query.getattr(field)?)? {
            return Err(invalid());
        }
    }
    let facts = result.getattr("confirmed_facts")?;
    let selected = recall.getattr("selected")?;
    let max = query.getattr("maximum_facts")?.extract::<usize>()?;
    if !recall.getattr("scope_sha256")?.eq(digest(&query.getattr("scope")?)?)?
        || facts.len()? > max
        || selected.len()? > max
        || !ids(&facts)?.as_any().eq(ids(&selected)?)?
        || !result.getattr("style_mirror")?.is_none()
    {
        return Err(invalid());
    }
    Ok((result, shared_payload(&binding)?))
}
#[pyfunction]
fn shared_selected<'p>(host: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = host.py();
    let recent = host.getattr("server")?.getattr("sessions")?.call_method0("latest_native")?;
    let devices = host.getattr("voice")?.getattr("policy")?.getattr("devices")?;
    if !recent.is_none() {
        let satellite = get(&recent, "satellite_id")?;
        if devices.contains(&satellite)? && devices.get_item(&satellite)?.eq(get(&recent, "device_id")?)? {
            return Ok(recent);
        }
    }
    if let Some(item) = devices.call_method0("items")?.try_iter()?.next() {
        let item = item?;
        return Ok(record!(py,"satellite_id"=>item.get_item(0)?,"device_id"=>item.get_item(1)?).into_any());
    }
    Ok(py.None().into_bound(py))
}
#[pyfunction]
fn shared_tick<'p>(api: &Obj<'p>, host: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = host.py();
    let idle = || PyString::new(py, "idle").into_any();
    host.call_method0("_authorize")?;
    let target = host.call_method0("_selected")?;
    if target.is_none() {
        return Ok(idle());
    }
    let components = host.call_method1("_components_for", (target,))?;
    let store = components.get_item(0)?;
    let now = api.get_item("datetime")?.call_method1("now", (api.get_item("UTC")?,))?.call_method(
        "replace",
        (),
        Some(&record!(py,"microsecond"=>0)),
    )?;
    if !components.get_item(3)?.call1((&now,))?.is_truthy()? {
        return Ok(idle());
    }
    let delivered = components.get_item(2)?.call_method0("run_once")?;
    if !delivered.eq("idle")? {
        return Ok(delivered);
    }
    if !host.call_method0("can_decide")?.is_truthy()?
        || !host.getattr("model")?.call_method0("autonomous_admission_blocker")?.is_none()
    {
        return Ok(idle());
    }
    let setting = py
        .import("os")?
        .getattr("environ")?
        .call_method1("get", ("EVA_WILL_MIN_INTERVAL_SECONDS", "2700"))?;
    let seconds = py.get_type::<PyFloat>().call1((setting,))?.extract::<f64>()?;
    if !seconds.is_finite() || seconds < 0. {
        return Ok(PyString::new(py, "unavailable").into_any());
    }
    let mono = py.import("time")?.call_method0("monotonic")?.extract::<f64>()?;
    let source = (&store, seconds);
    let mut previous = host.getattr("_last_decision_mono")?.extract::<Option<f64>>()?;
    if !host.getattr("_interval_source")?.eq(source)? {
        let interval = api.get_item("timedelta")?.call((), Some(&record!(py,"seconds"=>seconds)))?;
        let last = store.call_method(
            "resume_household_interval",
            (),
            Some(&record!(py,"now"=>&now,"interval"=>interval)),
        )?;
        if !last.is_none() {
            let elapsed =
                now.call_method1("__sub__", (last,))?.call_method0("total_seconds")?.extract::<f64>()?;
            let restored = mono - elapsed.max(0.);
            if previous.is_none_or(|p| restored > p) {
                previous = Some(restored);
                host.setattr("_last_decision_mono", restored)?;
            }
        }
        host.setattr("_interval_source", source)?;
    }
    if previous.is_some_and(|p| mono - p < seconds) {
        return Ok(idle());
    }
    let args = record!(py,"now"=>now);
    let original = if host.getattr("source_store")?.is_none() {
        py.None().into_bound(py)
    } else {
        store.call_method("next_household_observation", (), Some(&args))?
    };
    if original.is_none() {
        store.call_method("schedule_context_review", (), Some(&args))?;
    } else {
        store.call_method("schedule_household_observation", (original,), Some(&args))?;
    }
    let outcome = components.get_item(1)?.call_method("run_once", (), Some(&args))?;
    if !outcome.eq("idle")? {
        host.setattr("_last_decision_mono", mono)?;
    }
    Ok(outcome)
}
// Keep the first 90 words and 1200 Unicode characters. Stop as soon as the
// preview fills, without materializing a list of the entire artifact.
#[pyfunction]
fn initiative_preview(title: &str, content: &str) -> String {
    let title: String = title.chars().take(250).collect();
    let mut text = format!("Ik heb mijn initiatief ‘{title}’ afgerond:\n\n");
    let mut used = 0;
    for (n, word) in content
        .split(|c: char| c.is_whitespace() || matches!(c, '\u{1c}'..='\u{1f}'))
        .filter(|w| !w.is_empty())
        .enumerate()
    {
        if n == 90 || used == 1200 {
            text.push_str(FULL);
            break;
        }
        if n > 0 {
            text.push(' ');
            used += 1;
        }
        for c in word.chars() {
            if used == 1200 {
                text.push_str(FULL);
                return text;
            }
            text.push(c);
            used += 1;
        }
    }
    text
}
const FULL: &str = "\n\nDe volledige uitwerking is bewaard en beschikbaar op verzoek.";
