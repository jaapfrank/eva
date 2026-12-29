use super::*;
use pyo3::types::PySlice;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(initiative_review, m)?)?;
    m.add_function(wrap_pyfunction!(initiative_review_hint, m)?)?;
    m.add_function(wrap_pyfunction!(initiative_review_sources, m)?)
}

#[pyfunction]
fn initiative_review(event: &Obj<'_>) -> PyResult<bool> {
    if !event.getattr("source")?.eq("initiative-review")?
        || !event
            .getattr("event_type")?
            .eq("private_opportunity_review")?
    {
        return Ok(false);
    }
    let payload = event.getattr("payload")?;
    let window = get(&payload, "review_window")?;
    if !window.is_exact_instance_of::<PyInt>()
        || !event
            .getattr("source_event_id")?
            .call_method1("rsplit", (":", 1))?
            .get_item(-1)?
            .eq(window.str()?)?
        || !get(&payload, "review_profile")?.is_instance_of::<PyString>()
        || !get(&payload, "private_capability_context")?.is_instance_of::<PyDict>()
    {
        return Ok(false);
    }
    for key in payload.try_iter()? {
        if !matches!(
            key?.extract::<String>().as_deref(),
            Ok("review_window"
                | "review_profile"
                | "review_profile_base"
                | "private_capability_context"
                | "life_context"
                | "maintenance_source")
        ) {
            return Ok(false);
        }
    }
    Ok(true)
}

// Copy only the paths that change. The caller serializes the result immediately
// and retains only a digest. Original observations remain untouched.
#[pyfunction]
fn initiative_review_sources<'p>(payload: &Dict<'p>) -> PyResult<Option<Dict<'p>>> {
    let py = payload.py();
    let life = get(payload, "life_context")?.cast::<PyDict>()?.copy()?;
    let stamp = life.call_method1("pop", ("local_time", py.None()))?;
    if !stamp.is_instance_of::<PyString>() {
        return Ok(None);
    }
    let local = match py
        .import("datetime")?
        .getattr("datetime")?
        .call_method1("fromisoformat", (stamp,))
    {
        Ok(v) => v,
        Err(e) if e.is_instance_of::<pyo3::exceptions::PyValueError>(py) => return Ok(None),
        Err(e) => return Err(e),
    };
    let offset = local.call_method0("utcoffset")?;
    if offset.is_none() {
        return Ok(None);
    }
    life.call_method1("pop", ("observed_at_utc", py.None()))?;
    life.set_item(
        "local_date",
        local.call_method0("date")?.call_method0("isoformat")?,
    )?;
    life.set_item(
        "utc_offset_seconds",
        offset
            .call_method0("total_seconds")?
            .call_method0("__int__")?,
    )?;
    let work = get(&life, "ordinary_work")?.cast::<PyDict>()?.copy()?;
    work.call_method1("pop", ("as_of", py.None()))?;
    life.set_item("ordinary_work", work)?;
    let history = PyList::empty(py);
    if let Some(items) = life.get_item("own_orientation_history")? {
        for item in items.try_iter()? {
            let item = item?;
            if !item.get_item("disposition")?.eq("silence")?
                || !item.get_item("initiative_status")?.is_none()
                || !item.get_item("next_attention")?.is_none()
            {
                history.append(item)?;
            }
        }
    }
    life.set_item("own_orientation_history", history)?;
    let capabilities = get(payload, "private_capability_context")?
        .cast::<PyDict>()?
        .copy()?;
    capabilities.call_method1("pop", ("observed_at", py.None()))?;
    let sources = payload.copy()?;
    sources.call_method1("pop", ("review_window", py.None()))?;
    sources.set_item("private_capability_context", capabilities)?;
    sources.set_item("life_context", life)?;
    Ok(Some(sources))
}

#[pyfunction]
fn initiative_review_hint(event: &Obj<'_>) -> PyResult<String> {
    if !event.getattr("source")?.eq("initiative-review")? {
        return Ok(String::new());
    }
    let py = event.py();
    let payload = event.getattr("payload")?;
    if let Ok(attention) = get(&payload, "attention_origin")?.cast::<PyDict>() {
        let reason = get(attention, "reason")?;
        if reason.is_instance_of::<PyString>() {
            return Ok(format!(
                "Eerder zelfgekozen aandacht (historische bedoeling, geen nieuwe opdracht): {}",
                reason.get_item(PySlice::new(py, 0, 400, 1))?.str()?
            ));
        }
    }
    let commitments = PyList::empty(py);
    if let Ok(context) = get(&payload, "life_context")?.cast::<PyDict>() {
        if let Some(work) = context.get_item("own_work")? {
            for item in work.try_iter()? {
                let item = item?;
                if !item.is_instance_of::<PyDict>() {
                    continue;
                }
                let status = get(&item, "status")?;
                if status.eq("active")? || status.eq("waiting_for_proof")? {
                    commitments.append(args!(py,"title"=>get(&item,"title")?,"phase"=>get(&item,"phase")?,"deadline"=>get(&item,"deadline")?))?;
                }
            }
        }
    }
    if commitments.is_empty() {
        return Ok(String::new());
    }
    let opts = args!(py,"ensure_ascii"=>false,"separators"=>(",",":"));
    let text = py
        .import("json")?
        .call_method("dumps", (commitments,), Some(&opts))?;
    Ok(format!(
        " Lopende eigen bedoelingen (bronhistorie, geen actuele bevestiging): {}",
        text.get_item(PySlice::new(py, 0, 1600, 1))?.str()?
    ))
}

pub(crate) fn initiative_project_exploration(
    worker: &Obj<'_>,
    completed: &Obj<'_>,
    now: &Obj<'_>,
) -> PyResult<()> {
    let py = worker.py();
    let api = py.import("eva.application.personal_interests")?;
    let claim = completed.getattr("claim")?;
    let exploration = completed.getattr("exploration")?;
    let principal = claim.getattr("principal_id")?;
    let intent = claim.getattr("intent_id")?;
    let audience = api.getattr("MemoryAudience")?.call_method(
        "private_person",
        (),
        Some(&args!(py,"principal_id"=>&principal)),
    )?;
    let content=format!("Eva's eigen ontwikkeldoel: {}\nWaarom dit bij haar past: {}\nOnderzoeksvraag: {}\nEva's eerste verkenning (modelinzicht, geen extern geverifieerd feit): {}",
        claim.getattr("title")?.str()?,claim.getattr("motivation")?.str()?,claim.getattr("question")?.str()?,exploration.getattr("text")?.str()?);
    let doc = args!(py,"tenant_id"=>claim.getattr("tenant_id")?,"installation_id"=>claim.getattr("installation_id")?,
        "principal_id"=>principal,"conversation_id"=>claim.getattr("conversation_id")?,
        "document_id"=>format!("{}:exploration:v1",intent.str()?),"content"=>content,
        "occurred_at"=>now.call_method1("strftime",("%Y-%m-%dT%H:%M:%SZ",))?,"source_ref"=>intent,
        "evidence_ref"=>format!("personal-exploration:{}",exploration.getattr("text_sha256")?.str()?),
        "privacy_class"=>"internal","trust"=>"model_inference_unconfirmed","audience"=>audience);
    let document = api.call_method("ConversationMemoryDocument", (), Some(&doc))?;
    let moment = args!(py,"now"=>now);
    worker
        .getattr("_memory")?
        .call_method("retain_bounded", (document,), Some(&moment))?;
    worker
        .getattr("_store")?
        .call_method("mark_projected", (completed,), Some(&moment))?;
    Ok(())
}
