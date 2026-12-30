//! One event envelope for journal and rolling inbox. Never promote a stale
//! reference, a different payload, or a non-HA event under a matching key.
use super::*;
fn is_ha(source: &str, kind: &str) -> bool {
    matches!(source, "home_assistant" | "home-assistant") && kind == "state_changed"
}
#[pyfunction]
fn ha_retain<'p>(store: &Obj<'p>, event: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = store.py();
    let adapter = py.import("eva.adapters.postgres.sensory_events")?;
    let timeline = store.getattr("_timeline")?;
    let id = event.getattr("source_event_id")?.extract::<String>()?;
    let kind = event.getattr("event_type")?.extract::<String>()?;
    let source = event.getattr("source")?.extract::<String>()?;
    let data = row!(py,"event_type"=>&kind,"source"=>&source,"source_event_id"=>&id,"payload"=>event.getattr("payload")?);
    if store.getattr("_buffer_home_assistant")?.is_truthy()? && is_ha(&source, &kind) {
        return adapter.getattr("sensor_inbox")?.call_method1("stage", (timeline, event, data));
    }
    let thread = format!("sensory:{id}");
    let options = row!(py,"thread_id"=>&thread,"checkpoint_id"=>format!("checkpoint:{id}:observed"),
        "occurred_at"=>event.getattr("occurred_at")?,"data"=>&data,"event_type"=>"SENSORY_EVENT_OBSERVED",
        "phase"=>"sensory_observed","status"=>"completed","operation_id"=>id);
    match timeline.call_method("create_thread", (), Some(&options)) {
        Ok(_) => Ok(PyString::new(py, "retained").into_any()),
        Err(e) if e.is_instance(py, &adapter.getattr("CheckpointConflict")?) => {
            let events = timeline.call_method1("events", (thread,))?;
            if !events.is_truthy()? || !get(&events.get_item(0)?.getattr("payload")?, "data")?.eq(data)? {
                return Err(fail("sensory event identity collision"));
            }
            Ok(PyString::new(py, "already_retained").into_any())
        }
        Err(e) => Err(e),
    }
}
#[pyfunction]
fn ha_inbox_source<'p>(row: &Obj<'p>, thread: &str, expected: &str) -> PyResult<(String, Obj<'p>)> {
    let payload = row.getattr("payload")?;
    let data = payload.get_item("data")?;
    let key = val(&data, "source_event_id")?;
    if key.is_empty()
        || thread.strip_prefix("sensory:") != Some(key.as_str())
        || !is_ha(&val(&data, "source")?, &val(&data, "event_type")?)
        || !digest(&payload)?.eq(expected)?
        || !row.getattr("payload_sha256")?.call_method0("hex")?.eq(expected)?
    {
        return Err(err("sensor inbox source differs"));
    }
    Ok((key, data))
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    exports!(m, ha_retain, ha_inbox_source)
}
