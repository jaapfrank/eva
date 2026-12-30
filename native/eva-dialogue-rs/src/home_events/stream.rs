use super::*;
const SOURCE: &str = "home_assistant";
fn sensory(py: Python<'_>) -> PyResult<Bound<'_, PyModule>> {
    py.import("eva.application.sensory")
}
fn covered(stream: &Obj<'_>, id: &str) -> PyResult<bool> {
    stream.getattr("_domains")?.contains(id.split('.').next().unwrap_or_default())
}
fn add_labels(payload: &Map<'_>, attributes: &Obj<'_>) -> PyResult<()> {
    for k in ["device_class", "friendly_name", "unit_of_measurement"] {
        payload.set_item(k, text(attributes, k)?)?;
    }
    Ok(())
}
#[pyfunction]
fn ha_stream_frame<'p>(stream: &Obj<'p>, frame: &Obj<'p>) -> PyResult<Option<Obj<'p>>> {
    let py = frame.py();
    if !get(frame, "type")?.eq("event")? || !get(frame, "id")?.eq(1)? {
        return Ok(None);
    }
    let envelope = get(frame, "event")?;
    let data = field(&envelope, "data")?;
    let new = field(&data, "new_state")?;
    let old = field(&data, "old_state")?;
    let id = val(&data, "entity_id")?;
    if !id.contains('.') || !covered(stream, &id)? || !new.is_instance_of::<PyDict>() {
        return Ok(None);
    }
    if envelope.contains("event_type")? && !envelope.get_item("event_type")?.eq("state_changed")? {
        return Ok(None);
    }
    for row in [&new, &old] {
        if row.is_instance_of::<PyDict>()
            && row.contains("entity_id")?
            && !row.get_item("entity_id")?.eq(&id)?
        {
            return Ok(None);
        }
    }
    let previous = if old.is_instance_of::<PyDict>() {
        old.call_method1("get", ("state", ""))?.str()?
    } else if id.starts_with("event.") {
        PyString::new(py, "")
    } else {
        return Ok(None);
    };
    let current = new.call_method1("get", ("state", ""))?.str()?;
    if !current.is_truthy()? || current.as_any().eq(&previous)? {
        return Ok(None);
    }
    let raw = get(&envelope, "time_fired")?;
    let module = sensory(py)?;
    let timestamp = module.call_method1("source_event_time", (&raw,))?;
    if timestamp.is_none() {
        return Ok(None);
    }
    let occurred = timestamp.call_method("replace", (), Some(&row!(py,"microsecond"=>0)))?;
    let payload = row!(py,"context_id"=>text(&get(&new,"context")?,"id")?,"entity_id"=>id,
        "new_state"=>current,"old_state"=>previous,"time_fired"=>raw);
    add_labels(&payload, &get(&new, "attributes")?)?;
    let key = format!("home-assistant:{}", digest(payload.as_any())?);
    Ok(Some(module.call_method1("SensoryEvent", (SOURCE, key, "state_changed", occurred, payload))?))
}
#[pyfunction]
fn ha_condition_binding<'p>(stream: &Obj<'p>, entity: &Obj<'p>) -> PyResult<Obj<'p>> {
    let invalid = || err("Invalid condition entity");
    let id = entity.extract::<&str>().map_err(|_| invalid())?;
    if entity.len()? > 255 || id.matches('.').count() != 1 {
        return Err(invalid());
    }
    let (_, name) = id.split_once('.').ok_or_else(invalid)?;
    if !covered(stream, id)?
        || !PyString::new(entity.py(), &name.replace('_', "a")).call_method0("isalnum")?.is_truthy()?
    {
        return Err(err("Condition entity outside stream coverage"));
    }
    digest(
        PyList::new(entity.py(), [stream.getattr("_url")?, stream.getattr("_token")?, entity.clone()])?
            .as_any(),
    )
}
#[pyfunction]
fn ha_condition_state<'p>(
    stream: &Obj<'p>,
    entity: &Obj<'p>,
    binding: &Obj<'p>,
    row: &Obj<'p>,
) -> PyResult<(Obj<'p>, Obj<'p>)> {
    let state = text(row, "state")?;
    let stamp = text(row, "last_changed")?;
    let unavailable = || err("Condition observation unavailable");
    if !get(row, "entity_id")?.eq(entity)? || state.is_none() || stamp.is_none() {
        return Err(unavailable());
    }
    let state = state.call_method0("strip")?.call_method0("lower")?;
    if matches!(state.extract::<&str>()?, "" | "unknown" | "unavailable") {
        return Err(unavailable());
    }
    let changed = sensory(stream.py())?.call_method1("source_event_time", (stamp,))?;
    if changed.is_none() || !stream.call_method1("condition_binding", (entity,))?.eq(binding)? {
        return Err(err("Condition observation changed"));
    }
    Ok((state, changed))
}
#[pyfunction]
fn ha_attention_source<'p>(stream: &Obj<'p>, event: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = stream.py();
    let id = val(&event.getattr("payload")?, "entity_id")?;
    if !event.getattr("source")?.eq(SOURCE)?
        || !event.getattr("event_type")?.eq("state_changed")?
        || !id.contains('.')
        || id.chars().count() > 255
        || !covered(stream, &id)?
    {
        return Err(err("source is not covered by the current event stream"));
    }
    let domains = py.import("builtins")?.call_method1("sorted", (stream.getattr("_domains")?,))?;
    let config = row!(py,"url"=>stream.getattr("_url")?,"domains"=>domains,"credential_sha256"=>sha_text(&stream.getattr("_token")?)?);
    sensory(py)?.call_method1(
        "SensoryAttentionSource",
        (
            SOURCE,
            "state_changed",
            "entity_id",
            id,
            digest(config.as_any())?,
            "state_value_changes_only; other_changes_require_scheduled_native_read",
        ),
    )
}
#[pyfunction]
fn ha_revalidate<'p>(stream: &Obj<'p>, event: &Obj<'p>, now: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = stream.py();
    let source = event.getattr("source")?;
    let payload = event.getattr("payload")?;
    let id = text(&payload, "entity_id")?;
    let at = event.getattr("occurred_at")?;
    if !source.eq(SOURCE)?
        || id.is_none()
        || !covered(stream, id.extract()?)?
        || now.getattr("tzinfo")?.is_none()
        || now.lt(&at)?
    {
        return Err(err("Home Assistant revalidation target is not admitted"));
    }
    let current =
        stream.getattr("_states")?.call_method("read_entity_state", (), Some(&row!(py,"entity_id"=>&id)))?;
    let value = text(&current, "state")?;
    let stamp = text(&current, "last_updated")?;
    let unavailable = "Home Assistant current state is unavailable";
    if !value.is_truthy()? || stamp.is_none() {
        return Err(fail(unavailable));
    }
    let updated = py
        .import("datetime")?
        .getattr("datetime")?
        .call_method1("fromisoformat", (stamp.call_method1("replace", ("Z", "+00:00"))?,))?;
    let check = if now.getattr("microsecond")?.eq(0)? {
        updated.call_method("replace", (), Some(&row!(py,"microsecond"=>0)))?
    } else {
        updated
    };
    if check.getattr("tzinfo")?.is_none() || check.gt(now)? {
        return Err(fail("Home Assistant current state timestamp is invalid"));
    }
    let module = sensory(py)?;
    if matches!(value.extract::<&str>()?, "unknown" | "unavailable") {
        return Err(PyErr::from_value(
            module.call_method1("SensoryObservationCurrentlyUnavailable", (unavailable,))?,
        ));
    }
    let prior = row!(py,"occurred_at"=>at.call_method0("isoformat")?,"event_type"=>event.getattr("event_type")?,"payload"=>payload);
    let result = row!(py,"entity_id"=>id,"current_state"=>value,"current_state_last_updated"=>stamp,
        "checked_at"=>now.call_method0("isoformat")?,"historical_observation"=>prior);
    add_labels(&result, &get(&current, "attributes")?)?;
    module.call_method1(
        "SensoryEvent",
        (source, event.getattr("source_event_id")?, "observation_revalidated", now, result),
    )
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    exports!(m, ha_stream_frame, ha_condition_binding, ha_condition_state, ha_attention_source, ha_revalidate)
}
