//! Canonical dream manifests and acknowledgement binding.
use super::*;
use pyo3::types::{PyInt, PyList, PyTuple};
use std::collections::{HashMap, HashSet};
mod transitions;
const API: &str = "eva.adapters.postgres.memory_outbox";
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    transitions::register(m)?;
    m.add_function(wrap_pyfunction!(retention_dispatch, m)?)?;
    m.add_function(wrap_pyfunction!(retention_cohort, m)?)?;
    m.add_function(wrap_pyfunction!(retention_member, m)?)?;
    m.add_function(wrap_pyfunction!(retention_ack, m)?)?;
    m.add_function(wrap_pyfunction!(retention_success, m)?)?;
    m.add_function(wrap_pyfunction!(retention_compact, m)?)
}

fn same_scope(first: &Obj<'_>, doc: &Obj<'_>) -> PyResult<bool> {
    for key in ["tenant_id", "installation_id", "principal_id", "privacy_class"] {
        if first.getattr(key)?.ne(doc.getattr(key)?)? {
            return Ok(false);
        }
    }
    Ok(first
        .getattr("audience")?
        .getattr("audience_id")?
        .eq(doc.getattr("audience")?.getattr("audience_id")?)?
        && first.getattr("occurred_at")?.extract::<&str>()?.chars().take(10).eq(doc
            .getattr("occurred_at")?
            .extract::<&str>()?
            .chars()
            .take(10)))
}

#[pyfunction]
fn retention_cohort<'p>(py: Python<'p>, sources: &Obj<'p>) -> PyResult<Option<(String, Bound<'p, PyDict>)>> {
    // Keep references only to the 32 earliest matching sources. A newly
    // encountered earlier scope switches the group; source validation still
    // covers every supplied document, including those outside the first batch.
    let mut group: Vec<((String, String), Obj<'p>)> = Vec::new();
    for doc in sources.try_iter()? {
        let doc = doc?;
        valid(doc.getattr("retention_mode")?.eq("dream")?, "dream batch contains an immediate record")?;
        let key = (
            doc.getattr("occurred_at")?.extract::<String>()?,
            doc.getattr("document_id")?.extract::<String>()?,
        );
        if let Some((first, source)) = group.first() {
            if !same_scope(source, &doc)? {
                if key >= *first {
                    continue;
                }
                group.clear();
            }
        }
        let pos = group.partition_point(|(other, _)| other <= &key);
        if pos < 32 {
            group.insert(pos, (key, doc));
            group.truncate(32);
        }
    }
    if group.is_empty() {
        return Ok(None);
    }
    let encoder = py.import("eva.contracts.canonical_json")?.getattr("canonical_json_bytes")?;
    let hasher = py.import("hashlib")?.getattr("sha256")?;
    let members = PyList::empty(py);
    let mut size = 0;
    for ((_, id), doc) in group {
        let payload = super::documents::retention_data(&doc)?;
        let bytes = encoder.call1((payload,))?;
        size += bytes.len()?;
        if members.len() > 0 && size > 131072 {
            break;
        }
        let entry = PyDict::new(py);
        entry.set_item("document_id", id)?;
        entry.set_item("source_payload_sha256", hasher.call1((bytes,))?.call_method0("hexdigest")?)?;
        members.append(entry)?;
    }
    let manifest = PyDict::new(py);
    manifest.set_item("contract", "EvaDreamMemoryBatch/v1")?;
    manifest.set_item("members", members)?;
    Ok(Some((format!("memory-dream:{}", canonical(manifest.as_any())?), manifest)))
}

#[pyfunction]
fn retention_member<'p>(
    py: Python<'p>,
    batch: &Obj<'p>,
    member: &Obj<'p>,
    state: &Obj<'p>,
    data: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    const ERROR: &str = "dream batch source was erased or changed; do not redispatch";
    require(data.is_instance_of::<PyDict>() && !get(data, "content_erasure")?.is_truthy()?, ERROR)?;
    let api = py.import(API)?;
    let doc = api.call_method1("conversation_memory_document_from_outbox_data", (data,))?;
    let digest = member.get_item("source_payload_sha256")?;
    if doc.is_instance(&api.getattr("CompactedPrivateMemorySource")?)? {
        let proof = doc.getattr("content_compaction")?;
        require(
            batch.getattr("status")?.eq("completed")?
                && state.getattr("status")?.eq("completed")?
                && proof.getattr("source_payload_sha256")?.eq(digest)?
                && proof
                    .getattr("cohort_manifest_sha256")?
                    .eq(batch.getattr("thread_id")?.call_method1("removeprefix", ("memory-dream:",))?)?,
            "compacted dream source binding differs",
        )?;
    } else {
        require(canonical(data)?.eq(digest)?, ERROR)?;
    }
    require(doc.getattr("retention_mode")?.eq("dream")?, "dream batch source scheduling differs")?;
    api.call_method1("DurableMemoryRetentionJob", (doc, state))
}

fn data_for<'p>(events: &Obj<'p>, kind: &str) -> PyResult<Vec<Obj<'p>>> {
    let mut out = Vec::new();
    for event in events.try_iter()? {
        let event = event?;
        if event.getattr("event_type")?.eq(kind)? {
            out.push(get(&event.getattr("payload")?, "data")?);
        }
    }
    Ok(out)
}

#[pyfunction]
fn retention_dispatch<'p>(events: &Obj<'p>) -> PyResult<Option<Obj<'p>>> {
    let mut bindings = data_for(events, "MEMORY_DREAM_DISPATCH_BOUND")?;
    require(bindings.len() <= 1, "dream operation has multiple bindings")?;
    let Some(binding) = bindings.pop() else {
        return Ok(None);
    };
    const ERROR: &str = "dream operation binding is invalid";
    require(binding.is_instance_of::<PyDict>() && binding.len()? == 2, ERROR)?;
    for field in ["bank_id", "operation_id"] {
        let value = get(&binding, field)?;
        require(value.is_instance_of::<PyString>() && value.is_truthy()?, ERROR)?;
    }
    Ok(Some(binding))
}

fn receipt_matches(doc: &Obj<'_>, receipt: &Obj<'_>, binding: &Obj<'_>) -> PyResult<bool> {
    let count = receipt.getattr("selected_fact_count")?;
    Ok(receipt.getattr("content_sha256")?.eq(doc.py().import(API)?.call_method1("_source_digest", (doc,))?)?
        && receipt.getattr("bank_id")?.eq(get(binding, "bank_id")?)?
        && receipt.getattr("operation_id")?.eq(get(binding, "operation_id")?)?
        && count.is_exact_instance_of::<PyInt>()
        && count.ge(0)?
        && receipt.getattr("disposition")?.eq(if count.eq(0)? { "not_selected" } else { "retained" })?)
}

#[pyfunction]
fn retention_ack<'p>(
    py: Python<'p>,
    current: &Obj<'p>,
    events: &Obj<'p>,
    receipts: &Obj<'p>,
) -> PyResult<Option<Bound<'p, PyDict>>> {
    let api = py.import(API)?;
    const BINDING: &str = "dream receipts lack one immutable dispatch binding";
    let binding = retention_dispatch(events)?.ok_or_else(|| pyo3::exceptions::PyRuntimeError::new_err(BINDING))?;
    require(receipts.is_instance_of::<PyTuple>(), BINDING)?;
    let mut expected = HashMap::new();
    for job in current.getattr("jobs")?.try_iter()? {
        let doc = job?.getattr("document")?;
        expected.insert(doc.getattr("document_id")?.extract::<String>()?, doc);
    }
    let mut records = Vec::with_capacity(expected.len());
    let mut found = HashSet::new();
    let model = api.getattr("MemoryRetentionReceipt")?;
    for receipt in receipts.try_iter()? {
        let receipt = receipt?;
        require(receipt.is_instance(&model)?, "dream receipt source differs")?;
        let id = receipt.getattr("document_id")?.extract::<String>()?;
        let doc = expected
            .get(&id)
            .ok_or_else(|| pyo3::exceptions::PyRuntimeError::new_err("dream receipt source differs"))?;
        require(receipt_matches(doc, &receipt, &binding)?, "dream receipt acknowledgement differs")?;
        found.insert(id.clone());
        records.push((id, py.import("dataclasses")?.call_method1("asdict", (receipt,))?));
    }
    require(
        records.len() == expected.len() && found.len() == expected.len(),
        "dream receipt membership differs",
    )?;
    records.sort_unstable_by(|a, b| a.0.cmp(&b.0));
    let payload = PyDict::new(py);
    payload.set_item("contract", "EvaDreamReceipts/v1")?;
    payload.set_item(
        "source_manifest_sha256",
        current.getattr("state")?.getattr("thread_id")?.call_method1("removeprefix", ("memory-dream:",))?,
    )?;
    payload.set_item("receipts", PyList::new(py, records.into_iter().map(|(_, r)| r))?)?;
    let previous = data_for(events, "MEMORY_DREAM_RECEIPTS_BOUND")?;
    if previous.is_empty() {
        return Ok(Some(payload));
    }
    require(previous.len() == 1 && previous[0].eq(payload)?, "dream acknowledgement replay differs")?;
    Ok(None)
}

#[pyfunction]
fn retention_success<'p>(
    py: Python<'p>,
    doc: &Obj<'p>,
    receipt: &Obj<'p>,
) -> PyResult<(bool, Bound<'p, PyDict>)> {
    require(
        receipt.getattr("document_id")?.eq(doc.getattr("document_id")?)?,
        "Hindsight receipt belongs to another document",
    )?;
    let api = py.import(API)?;
    let digest = api.call_method1("_source_digest", (doc,))?;
    if doc.is_instance(&api.getattr("CompactedPrivateMemorySource")?)? {
        require(
            canonical(&py.import("dataclasses")?.call_method1("asdict", (receipt,))?)?
                .eq(doc.getattr("content_compaction")?.getattr("receipt_sha256")?)?,
            "compacted acknowledgement replay differs",
        )?;
    }
    require(receipt.getattr("content_sha256")?.eq(digest)?, "Hindsight receipt content hash differs")?;
    let disposition = receipt.getattr_opt("disposition")?;
    let zero = if let Some(value) = disposition {
        require(value.eq("retained")? || value.eq("not_selected")?, "Hindsight receipt disposition differs")?;
        value.eq("not_selected")?
    } else {
        false
    };
    let data = PyDict::new(py);
    for field in ["bank_id", "content_sha256", "document_id"] {
        data.set_item(field, receipt.getattr(field)?)?;
    }
    if zero {
        let count = receipt.getattr_opt("selected_fact_count")?.unwrap_or_else(|| py.None().into_bound(py));
        let op = receipt.getattr_opt("operation_id")?.unwrap_or_else(|| py.None().into_bound(py));
        require(
            count.is_exact_instance_of::<PyInt>() && count.eq(0)? && bounded(&op, usize::MAX),
            "Hindsight zero selection evidence is incomplete",
        )?;
        data.set_item("selected_fact_count", count)?;
        data.set_item("operation_id", op)?;
    }
    Ok((zero, data))
}

#[pyfunction]
fn retention_compact<'p>(
    py: Python<'p>,
    batch: &Obj<'p>,
    events: &Obj<'p>,
    cutoff: &Obj<'p>,
) -> PyResult<Option<(Bound<'p, PyDict>, Obj<'p>)>> {
    let jobs = batch.getattr("jobs")?;
    for job in jobs.try_iter()? {
        if job?.getattr("document")?.getattr("occurred_at")?.ge(cutoff)? {
            return Ok(None);
        }
    }
    let ack = data_for(events, "MEMORY_DREAM_RECEIPTS_BOUND")?;
    if ack.is_empty() {
        return Ok(None);
    }
    let binding = retention_dispatch(events)?.ok_or_else(||
        pyo3::exceptions::PyRuntimeError::new_err("compaction cohort acknowledgement differs"))?;
    let id = batch.getattr("state")?.getattr("thread_id")?;
    require(
        ack.len() == 1
            && get(&ack[0], "contract")?.eq("EvaDreamReceipts/v1")?
            && get(&ack[0], "source_manifest_sha256")?
                .eq(id.call_method1("removeprefix", ("memory-dream:",))?)?,
        "compaction cohort acknowledgement differs",
    )?;
    let receipts = ack[0].get_item("receipts")?;
    let records = PyDict::new(py);
    for item in receipts.try_iter()? {
        let item = item?;
        records.set_item(item.get_item("document_id")?, item)?;
    }
    const ERROR: &str = "compaction receipt membership differs";
    require(receipts.len()? == jobs.len()? && records.len() == jobs.len()?, ERROR)?;
    for job in jobs.try_iter()? {
        let job = job?;
        require(records.contains(job.getattr("document")?.getattr("document_id")?)?, ERROR)?;
        let state = job.getattr("state")?;
        if state.getattr("status")?.ne("completed")?
            || !matches!(
                state.getattr("phase")?.extract::<&str>()?,
                "memory_retained" | "memory_not_selected"
            )
        {
            return Ok(None);
        }
    }
    Ok(Some((records, binding)))
}
