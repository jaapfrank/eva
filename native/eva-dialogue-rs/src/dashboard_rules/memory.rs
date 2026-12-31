//! An owner may see a recalled statement only with its current source. A
//! corrected statement also requires the selected revision in the same read.
use super::*;

fn kind(trust: &Obj<'_>, observation: bool, semantic: bool) -> PyResult<&'static str> {
    Ok(if observation || trust.eq("model_inference_unconfirmed")? || (semantic && trust.eq("host_policy")?) {
        "inference"
    } else if trust.eq("legacy_unverified")? {
        "legacy"
    } else {
        "source"
    })
}

#[pyfunction]
fn dashboard_memory_source<'p>(
    doc: &Obj<'p>, source_id: &Obj<'p>, state: &Obj<'p>, compacted: bool, record: &Obj<'p>,
    current: &Obj<'p>, current_id: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let py = doc.py();
    let trust = doc.getattr("trust")?;
    let conversation = doc.getattr("conversation_id")?;
    let exchange = doc.getattr("document_id")?.eq(format!("{conversation}:exchange:{}", doc.getattr("source_ref")?))?;
    let content = if compacted { py.None().into_bound(py) }
        else if record.is_none() { doc.getattr("content")? }
        else { record.get_item("interpretation")? };
    Ok(row!(py,
        "contract" => "EvaOwnerMemorySourceView/v1", "source_id" => source_id,
        "content" => content, "raw_state" => if compacted {"compacted"} else {"available"},
        "occurred_at" => doc.getattr("occurred_at")?, "retention_state" => state,
        "origin" => if conversation.extract::<&str>()?.starts_with("telegram:") {"Telegram"} else {"Eigen geheugen"},
        "kind" => kind(&trust, false, false)?, "trust" => trust, "learning" => record,
        "current_learning" => current, "current_source_id" => current_id,
        "can_forget" => state.eq("retained")? || doc.getattr("retention_mode")?.eq("dream")?,
        "erasure_scope" => if exchange {"exchange"} else {"memory_document"}
    ))
}

fn provenance<'p>(d: &Map<'p>, fact: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    if let Some(value) = d.get_item(key)? { Ok(value) } else { fact.getattr(key) }
}

#[pyfunction]
fn dashboard_memory_rows<'p>(facts: &Obj<'p>, resolve: &Obj<'p>) -> PyResult<(Bound<'p, PyList>, Bound<'p, PyList>)> {
    let py = facts.py();
    let mut references = Vec::new();
    let mut candidates = Vec::new();
    for fact in facts.try_iter()? {
        let fact = fact?;
        let Ok(value) = fact.getattr("value")?.cast_into::<PyDict>() else { continue };
        let text = get(&value, "text")?;
        if !text.is_instance_of::<PyString>() { continue; }
        let source = match value.get_item("reference_provenance")? {
            None => PyDict::new(py),
            Some(v) => match v.cast_into::<PyDict>() { Ok(d) => d, Err(_) => continue },
        };
        let subject = fact.getattr("subject")?;
        let selected = references.len();
        references.push((subject.clone(), provenance(&source, &fact, "source_ref")?,
            provenance(&source, &fact, "evidence_ref")?));
        let learning = get(&value, "learning_context")?;
        let records = if let Ok(context) = learning.cast::<PyDict>() { get(context, "records")? } else { py.None().into_bound(py) };
        let mut presented = text;
        if records.is_truthy()? {
            let head = records.get_item(0)?;
            references.push((subject, head.get_item("source_ref")?, head.get_item("evidence_ref")?));
            presented = head.get_item("record")?.get_item("interpretation")?;
        }
        candidates.push((fact, value, presented, selected, references.len() - 1));
    }
    let rows = PyList::empty(py);
    let names = PyDict::new(py);
    if references.is_empty() { return Ok((rows, names.keys())); }
    let references = PyTuple::new(py, references)?;
    let found = resolve.call1((&references,))?;
    if found.len()? != references.len() {
        return Err(invalid("owner memory references differ"));
    }
    for (fact, value, text, selected, current) in candidates {
        let resolved = found.get_item(current)?;
        if resolved.is_none() || found.get_item(selected)?.is_none() { continue; }
        let doc = resolved.get_item(1)?;
        let trust = match value.get_item("semantic_trust")? {
            Some(v) => v, None => doc.getattr("trust")?,
        };
        let class = kind(&trust, fact.getattr("predicate")?.eq("memory.observation")?, true)?;
        if let Ok(mentioned) = get(&value, "mentioned_names")?.cast_into::<PyList>() {
            for name in mentioned.iter() {
                if names.len() < 32 && name.is_instance_of::<PyString>() && (1..=120).contains(&name.len()?) {
                    names.set_item(name, py.None())?;
                }
            }
        }
        if rows.len() < 12 {
            rows.append(row!(py, "id" => fact.getattr("fact_id")?,
                "text" => text.get_item(pyo3::types::PySlice::new(py, 0, 4096, 1))?,
                "kind" => class, "trust" => trust, "source_id" => resolved.get_item(0)?,
                "source_at" => doc.getattr("occurred_at")?, "retention_state" => resolved.get_item(2)?))?;
        }
    }
    Ok((rows, names.keys()))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(dashboard_memory_rows, m)?)?;
    m.add_function(wrap_pyfunction!(dashboard_memory_source, m)?)
}
