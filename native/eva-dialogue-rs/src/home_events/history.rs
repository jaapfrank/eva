//! Fold a single ordered, scope-bound event cursor. Verify every event using
//! the normal timeline reader but keep just the latest evidence per intent.
use super::*;
#[derive(Default)]
struct Evidence<'p> {
    feedback: Option<Obj<'p>>,
    artifact: Option<Obj<'p>>,
    stopped: bool,
}
#[pyfunction]
fn ha_intent_history<'p>(rows: &Obj<'p>, batches: &Obj<'p>, native: &Obj<'p>) -> PyResult<Tup<'p>> {
    let py = rows.py();
    let mut result = Vec::new();
    let mut history: HashMap<String, Evidence> = HashMap::new();
    for row in rows.try_iter()? {
        let row = row?;
        let payload = row.getattr("payload")?;
        if !digest(&payload)?.eq(row.getattr("payload_sha256")?.call_method0("hex")?)? {
            return Err(fail("initiative history payload hash differs"));
        }
        let data = payload.get_item("data")?;
        let item = row!(py,"intent_id"=>data.get_item("intent_id")?,"title"=>data.get_item("title")?,
            "question"=>data.get_item("next_exploration")?,"phase"=>row.getattr("phase")?);
        if data.contains("followup_source")? {
            let source = data.get_item("followup_source")?;
            let follow = PyDict::new(py);
            for k in ["intent_id", "content_sha256", "event_sha256"] {
                follow.set_item(k, source.get_item(k)?)?;
            }
            item.set_item("followup_source", follow)?;
        }
        let id = row.getattr("thread_id")?.extract::<String>()?;
        history.insert(id.clone(), Evidence::default());
        result.push((id, item));
    }
    for batch in batches.try_iter()? {
        let events = native.call_method1("timeline_history", (batch?, false))?;
        for event in events.try_iter()? {
            let event = event?;
            let id = event.getattr("thread_id")?.extract::<String>()?;
            let evidence = history.get_mut(&id).ok_or_else(|| fail("initiative history identity differs"))?;
            match event.getattr("event_type")?.extract::<String>()?.as_str() {
                "PERSONAL_INITIATIVE_FEEDBACK" => evidence.feedback = Some(event),
                "PERSONAL_INITIATIVE_FOLLOWUP_STOPPED" => evidence.stopped = true,
                "PERSONAL_INITIATIVE_COMPLETED" | "PERSONAL_PROTOTYPE_COMPLETED" => {
                    evidence.artifact = Some(event)
                }
                _ => {}
            }
        }
    }
    let mut completed = 0;
    for (thread, item) in &result {
        let evidence = &history[thread];
        if evidence.stopped {
            item.set_item("followup_stopped", true)?
        }
        if let Some(event) = &evidence.feedback {
            let feedback = get(&event.getattr("payload")?.get_item("data")?, "feedback")?;
            if feedback.is_truthy()? {
                item.set_item("owner_feedback", feedback)?;
                item.set_item("owner_feedback_sha256", event.getattr("payload_sha256")?)?;
                item.set_item("owner_feedback_at", event.getattr("occurred_at")?.call_method0("isoformat")?)?;
            }
        }
        if completed >= 3
            || !matches!(
                val(item.as_any(), "phase")?.as_str(),
                "completed" | "release_ready" | "initiative_completed"
            )
        {
            continue;
        }
        completed += 1;
        let Some(event) = &evidence.artifact else { continue };
        let data = event.getattr("payload")?.get_item("data")?;
        let content = get(&data, "content")?;
        let id = get(item.as_any(), "intent_id")?;
        let invalid = || fail("initiative recorded result differs");
        let text = content.extract::<&str>().map_err(|_| invalid())?;
        if !id.is_instance_of::<PyString>()
            || thread != &format!("intent:{id}")
            || !get(&data, "intent_id")?.eq(id)?
            || !sha_text(&content)?.eq(get(&data, "content_sha256")?)?
        {
            return Err(invalid());
        }
        let mut end = text.len().min(1200);
        while !text.is_char_boundary(end) {
            end -= 1;
        }
        item.set_item("recorded_result",row!(py,"content"=>&text[..end],"content_sha256"=>data.get_item("content_sha256")?,
            "event_sha256"=>event.getattr("payload_sha256")?,"occurred_at"=>event.getattr("occurred_at")?.call_method0("isoformat")?,
            "classification"=>"recorded_result_not_live_proof","truncated"=>end<text.len(),"is_execution_permission"=>false))?;
    }
    PyTuple::new(py, result.into_iter().map(|(_, item)| item))
}
#[pyfunction]
fn ha_previous_silence<'p>(
    store: &Obj<'p>,
    row: &Obj<'p>,
    key: &Tup<'p>,
    state_key: &Obj<'p>,
) -> PyResult<Option<Map<'p>>> {
    if row.is_none() {
        return Ok(None);
    }
    let payload = row.getattr("payload")?;
    if !digest(&payload)?.eq(row.getattr("payload_sha256")?.call_method0("hex")?)? {
        return Ok(None);
    }
    let data = get(&payload, "data")?;
    if val(&data, "disposition")? != "silence" || val(&data, "provider")? == "eva:proactive-cooldown" {
        return Ok(None);
    }
    let mut prior = field(&data, "state_digest")?;
    if !prior.is_instance_of::<PyString>() || prior.len()? != 64 {
        let fallback = || -> PyResult<Obj<'p>> {
            let event = store.call_method(
                "_event_from_thread",
                (row.getattr("thread_id")?,),
                Some(&row!(row.py(),"latest"=>true)),
            )?;
            state_key.call1((event,))?.get_item(1)
        };
        prior = match fallback() {
            Ok(value) => value,
            Err(e) if e.is_instance_of::<pyo3::exceptions::PyException>(row.py()) => return Ok(None),
            Err(e) => return Err(e),
        }
    }
    if !prior.eq(key.get_item(1)?)? {
        return Ok(None);
    }
    store.call_method1("_remember_silence", (key, row.getattr("updated_at")?))?;
    Ok(Some(row!(row.py(),"entity_id"=>key.get_item(0)?,"state_digest"=>prior)))
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    exports!(m, ha_intent_history, ha_previous_silence)
}
