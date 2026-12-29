//! Memory admission and source projection. The repository owns persistence and ranking.
use super::Obj;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyInt, PyList, PySet, PyTuple};

const API: &str = "eva.application.memory";

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(validate_memory_write, m)?)?;
    m.add_function(wrap_pyfunction!(recollect_memory, m)?)
}

fn reject<T>(py: Python<'_>, message: &str) -> PyResult<T> {
    Err(PyErr::from_value(py.import(API)?.call_method1("InvalidMemoryAssertion", (message,))?))
}

fn presence_trust(trust: &str) -> Option<&'static str> {
    match trust {
        "confirmed_direct_user" => Some("direct_user"),
        "verified_external" => Some("verified_external"),
        "model_inference_unconfirmed" | "legacy_unverified" => Some("host_policy"),
        _ => None,
    }
}

#[pyfunction]
fn validate_memory_write(py: Python<'_>, command: &Obj<'_>) -> PyResult<()> {
    let source = command.getattr("source_event")?;
    let fact = command.getattr("fact")?;
    let error = if !source.getattr("tenant_id")?.eq(fact.getattr("tenant_id")?)? {
        "source event and fact must share a tenant"
    } else if !source.getattr("subject_id")?.eq(fact.getattr("subject_id")?)? {
        "source event and fact must share a subject"
    } else if !fact.getattr("source_event_ids")?.contains(source.getattr("source_event_id")?)? {
        "the asserted fact must cite its source event"
    } else if presence_trust(&source.getattr("trust")?.extract::<String>()?).is_none() {
        "untrusted external content cannot become a canonical memory fact"
    } else if !fact.getattr("trust")?.eq(source.getattr("trust")?)? {
        "fact trust does not match source trust"
    } else if !fact.getattr("assertion_status")?.eq("active")? {
        "a newly remembered fact must be active"
    } else if fact.getattr("valid_from")?.lt(source.getattr("valid_from")?)? {
        "fact validity cannot precede its source"
    } else if fact.getattr("observed_at")?.lt(source.getattr("observed_at")?)? {
        "fact observation cannot precede its source"
    } else if command.getattr("committed_at")?.lt(source.getattr("ingested_at")?)? {
        "memory commit cannot precede source ingestion"
    } else if !command.getattr("installation_id")?.is_truthy()? || !command.getattr("current_fact_id")?.is_truthy()? {
        "installation and current-fact IDs are required"
    } else if !command.getattr("retention_policy_id")?.is_truthy()? {
        "retention policy is required"
    } else {
        return Ok(());
    };
    reject(py, error)
}

#[pyfunction]
fn recollect_memory<'p>(py: Python<'p>, repository: &Obj<'p>, query: &Obj<'p>) -> PyResult<Obj<'p>> {
    let set = py.import("builtins")?.getattr("set")?;
    if !query.getattr("conversation_id")?.is_truthy()? && !query.getattr("project_id")?.is_truthy()? {
        return reject(py, "recall requires conversation or project scope");
    }
    let ids = query.getattr("subject_ids")?;
    if !ids.is_truthy()? { return reject(py, "recall requires an admitted subject set"); }
    let subjects = set.call1((&ids,))?;
    if subjects.len()? != ids.len()? { return reject(py, "recall subject IDs must be unique"); }
    let limit = query.getattr("maximum_facts")?;
    if !limit.is_exact_instance_of::<PyInt>() || !limit.ge(1)? || !limit.le(64)? {
        return reject(py, "Presence recall is limited to 64 facts");
    }
    let privacy = query.getattr("allowed_privacy_classes")?;
    if !privacy.is_truthy()? {
        return reject(py, "recall requires an admitted privacy set");
    }
    let candidates = query.getattr("candidate_fact_ids")?;
    if !candidates.is_none() {
        if candidates.len()? > 256 { return reject(py, "projection returned too many candidate facts"); }
        if set.call1((&candidates,))?.len()? != candidates.len()? {
            return reject(py, "projection candidate fact IDs must be unique");
        }
    }
    let rows = repository.call_method1("recall_current", (query,))?;
    if limit.lt(rows.len()?)? { return reject(py, "repository exceeded the admitted recall limit"); }
    let tenant = query.getattr("tenant_id")?;
    let seen = PySet::empty(py)?;
    let selected = PyList::empty(py);
    let mut confirmed = Vec::new();
    let model = py.import(API)?.getattr("ConfirmedFact")?;
    for (index, item) in rows.try_iter()?.enumerate() {
        let item = item?;
        let fact = item.getattr("fact")?;
        let id = fact.getattr("fact_id")?;
        if seen.contains(&id)? { return reject(py, "repository returned a duplicate fact"); }
        seen.add(&id)?;
        let subject = fact.getattr("subject_id")?;
        if !fact.getattr("tenant_id")?.eq(&tenant)? || !subjects.contains(&subject)? {
            return reject(py, "repository widened the admitted memory scope");
        }
        let sources = item.getattr("source_events")?;
        if !fact.getattr("assertion_status")?.eq("active")? || !sources.is_truthy()? {
            return reject(py, "recall returned a non-current or sourceless fact");
        }
        let refs = fact.getattr("source_event_ids")?;
        let remaining = set.call1((&refs,))?;
        if remaining.len()? != refs.len()? { return reject(py, "duplicate recall source reference"); }
        let primary = refs.get_item(0)?;
        let mut source = None;
        for event in sources.try_iter()? {
            let event = event?;
            let key = event.getattr("source_event_id")?;
            if !remaining.contains(&key)? { return reject(py, "recall source provenance is incomplete or duplicated"); }
            remaining.call_method1("remove", (&key,))?;
            if !event.getattr("tenant_id")?.eq(&tenant)? {
                return reject(py, "recall source belongs to another tenant");
            }
            if !event.getattr("subject_id")?.eq(&subject)? || !privacy.contains(event.getattr("privacy_class")?)? {
                return reject(py, "recall source exceeds the admitted memory scope");
            }
            if presence_trust(&event.getattr("trust")?.extract::<String>()?).is_none() {
                return reject(py, "untrusted external content cannot become a canonical memory fact");
            }
            if key.eq(&primary)? { source = Some(event); }
        }
        let Some(source) = source else { return reject(py, "recall source provenance is incomplete"); };
        if remaining.is_truthy()? { return reject(py, "recall source provenance is incomplete"); }
        // MemoryRecall validates these rows once, in final rank order.
        let trust: String = fact.getattr("trust")?.extract()?;
        let row = PyDict::new(py);
        row.set_item("rank", index + 1)?;
        row.set_item("fact_id", &id)?;
        row.set_item("source_event_ids", refs)?;
        row.set_item("trust", &trust)?;
        row.set_item("ranking_reason", item.getattr("ranking_reason")?)?;
        selected.append(row)?;
        let Some(wire) = presence_trust(&trust) else { return reject(py, "unknown memory trust"); };
        let mut value = fact.getattr("value")?;
        if wire == "host_policy" {
            let marked = match value.cast::<PyDict>() {
                Ok(data) => data.copy()?,
                Err(_) => {
                    let data = PyDict::new(py);
                    data.set_item("value", &value)?;
                    data
                }
            };
            marked.set_item("semantic_trust", trust)?;
            value = marked.into_any();
        }
        let data = PyDict::new(py);
        data.set_item("fact_id", id)?;
        data.set_item("subject", subject)?;
        data.set_item("predicate", fact.getattr("predicate")?)?;
        data.set_item("value", value)?;
        data.set_item("source_ref", source.getattr("source_ref")?)?;
        data.set_item("evidence_ref", source.getattr("provenance_refs")?.get_item(0)?)?;
        data.set_item("observed_at", fact.getattr("observed_at")?)?;
        data.set_item("trust", wire)?;
        confirmed.push(model.call((), Some(&data))?);
    }
    Ok(PyTuple::new(py, [seen.into_any(), selected.into_any(), PyTuple::new(py, confirmed)?.into_any()])?.into_any())
}
