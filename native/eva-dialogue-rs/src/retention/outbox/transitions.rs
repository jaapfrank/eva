//! Decide outbox transitions from an immutable snapshot. The adapter owns
//! the transaction and commits only against the revision it actually read.
use super::super::status::{failed_predecessor, retention_history};
use super::*;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(retention_attempt, m)?)?;
    m.add_function(wrap_pyfunction!(retention_failure, m)?)?;
    m.add_function(wrap_pyfunction!(retention_settlement, m)?)?;
    m.add_function(wrap_pyfunction!(retention_reconcile, m)?)?;
    m.add_function(wrap_pyfunction!(retention_redaction, m)?)
}

const MAX_ATTEMPTS: u32 = 3;

fn transition<'p>(
    current: &Obj<'p>,
    doc: &Obj<'p>,
    failure: Option<&Obj<'p>>,
) -> PyResult<Bound<'p, PyDict>> {
    let count = current.getattr("retry_count")?.extract::<u32>()?;
    let exhausted = count >= MAX_ATTEMPTS;
    let data = PyDict::new(current.py());
    data.set_item("document_id", doc.getattr("document_id")?)?;
    let mut retries = count;
    let fingerprint = if let Some(error) = failure {
        data.set_item("error_fingerprint", error)?;
        data.set_item("retry_count", count)?;
        error.clone()
    } else {
        if exhausted {
            data.set_item("reason", "retry_budget_exhausted_after_ambiguous_restart")?;
        } else {
            retries += 1;
            data.set_item("attempt", retries)?;
        }
        current.getattr("last_error_fingerprint")?
    };
    let (suffix, event, phase, status) = if exhausted {
        (
            "needs-help".to_owned(),
            "MEMORY_RETAIN_NEEDS_HELP",
            "memory_needs_help",
            "needs_help",
        )
    } else if failure.is_some() {
        (
            format!("retry:{count}"),
            "MEMORY_RETAIN_RETRY_SCHEDULED",
            "memory_retry",
            "failed",
        )
    } else {
        (
            format!("attempt:{retries}"),
            "MEMORY_RETAIN_ATTEMPTED",
            "memory_retaining",
            "waiting_for_proof",
        )
    };
    let plan = PyDict::new(current.py());
    plan.set_item(
        "checkpoint_id",
        format!("{}:{suffix}", current.getattr("thread_id")?),
    )?;
    plan.set_item("data", data)?;
    plan.set_item("event_type", event)?;
    plan.set_item("phase", phase)?;
    plan.set_item("status", status)?;
    plan.set_item("retry_count", retries)?;
    plan.set_item("last_error_fingerprint", fingerprint)?;
    Ok(plan)
}

#[pyfunction]
fn retention_attempt<'p>(current: &Obj<'p>, doc: &Obj<'p>) -> PyResult<Option<Bound<'p, PyDict>>> {
    let status = current.getattr("status")?;
    if status.eq("completed")? {
        return Ok(None);
    }
    require(
        !doc.is_instance(&doc.py().import(API)?.getattr("CompactedPrivateMemorySource")?)?,
        "compacted source cannot be a pending retention job",
    )?;
    if status.eq("needs_help")? {
        return Ok(None);
    }
    transition(current, doc, None).map(Some)
}

#[pyfunction]
fn retention_failure<'p>(
    current: &Obj<'p>,
    doc: &Obj<'p>,
    fingerprint: &Obj<'p>,
) -> PyResult<Bound<'p, PyDict>> {
    transition(current, doc, Some(fingerprint))
}

#[pyfunction]
fn retention_settlement<'p>(
    batch: &Obj<'p>,
    events: &Obj<'p>,
    receipt: &Obj<'p>,
) -> PyResult<(Obj<'p>, Bound<'p, PyDict>)> {
    const ERROR: &str = "settled dream receipt does not match its immutable operation/source";
    let binding =
        retention_dispatch(events)?.ok_or_else(|| pyo3::exceptions::PyRuntimeError::new_err(ERROR))?;
    let id = receipt.getattr("document_id")?;
    let mut found = None;
    for job in batch.getattr("jobs")?.try_iter()? {
        let job = job?;
        let doc = job.getattr("document")?;
        if doc.getattr("document_id")?.eq(&id)? {
            require(
                found.is_none() && receipt_matches(&doc, receipt, &binding)?,
                ERROR,
            )?;
            found = Some(job);
        }
    }
    let job = found.ok_or_else(|| pyo3::exceptions::PyRuntimeError::new_err(ERROR))?;
    let data = binding.cast::<PyDict>()?.copy()?;
    data.set_item("document_id", id)?;
    data.set_item("batch_thread_id", batch.getattr("state")?.getattr("thread_id")?)?;
    Ok((job, data))
}

#[pyfunction]
fn retention_reconcile<'p>(
    py: Python<'p>,
    job: &Obj<'p>,
    receipt: &Obj<'p>,
    proof: &Obj<'p>,
    current: &Obj<'p>,
    events: &Bound<'p, PyTuple>,
) -> PyResult<Option<Bound<'p, PyDict>>> {
    const CLOSED: &str = "MEMORY_RETAIN_RESULT_RECONCILED";
    const SOURCE: &str = "closed memory reconciliation source changed";
    let doc = job.getattr("document")?;
    let count = receipt.getattr("selected_fact_count")?;
    let operation = receipt.getattr("operation_id")?;
    require(
        hash(proof)
            && receipt.getattr("disposition")?.eq("not_selected")?
            && count.is_exact_instance_of::<PyInt>()
            && count.eq(0)?
            && bounded(&operation, 512)
            && receipt.getattr("document_id")?.eq(doc.getattr("document_id")?)?
            && receipt
                .getattr("content_sha256")?
                .eq(sha(&doc.getattr("content")?)?)?,
        "closed memory reconciliation proof differs",
    )?;
    let n = events.len();
    require(n > 0, SOURCE)?;
    let first = events.get_item(0)?;
    let queued = get(&first.getattr("payload")?, "data")?;
    require(
        first.getattr("event_type")?.eq("MEMORY_RETAIN_QUEUED")?
            && queued.eq(super::super::documents::retention_data(&doc)?)?,
        SOURCE,
    )?;
    let last = events.get_item(n - 1)?;
    let reconciled = last.getattr("event_type")?.eq(CLOSED)?;
    let prefix = events.get_slice(0, n - usize::from(reconciled));
    let records = retention_history(py, &prefix, &queued)?;
    let data = PyDict::new(py);
    for field in [
        "document_id",
        "bank_id",
        "content_sha256",
        "operation_id",
        "selected_fact_count",
        "disposition",
    ] {
        data.set_item(field, receipt.getattr(field)?)?;
    }
    data.set_item("proof_sha256", proof)?;
    data.set_item("source_history_sha256", canonical(&records)?)?;
    let status = current.getattr("status")?;
    if status.eq("completed")? {
        require(
            reconciled && get(&last.getattr("payload")?, "data")?.eq(&data)?,
            "closed memory reconciliation replay differs",
        )?;
        return Ok(None);
    }
    let phase = current.getattr("phase")?;
    require(
        current
            .getattr("revision")?
            .eq(job.getattr("state")?.getattr("revision")?)?
            && ((phase.eq("memory_needs_help")? && status.eq("needs_help")?)
                || (phase.eq("memory_retry")? && status.eq("failed")?))
            && failed_predecessor(&last)?,
        "closed memory reconciliation job is no longer failed",
    )?;
    Ok(Some(data))
}

#[pyfunction]
fn retention_redaction<'p>(
    value: &Obj<'p>,
    principal: &Obj<'p>,
    document: &Obj<'p>,
    operation: &Obj<'p>,
    erased: &Obj<'p>,
) -> PyResult<(Obj<'p>, Option<Bound<'p, PyDict>>)> {
    require(
        value.is_instance_of::<PyDict>(),
        "memory outbox erasure target is malformed",
    )?;
    let owner = get(value, "principal_id")?;
    let source = get(value, "source_ref")?;
    require(
        get(value, "kind")?.eq("hindsight_memory_document")?
            && get(value, "document_id")?.eq(document)?
            && owner.is_instance_of::<PyString>()
            && sha(&owner)?.eq(principal)?
            && source.is_instance_of::<PyString>()
            && source.is_truthy()?,
        "memory outbox erasure scope differs",
    )?;
    let digest = sha(&source)?;
    let proof = PyDict::new(value.py());
    proof.set_item("contract", "EvaConversationContentErasure/v1")?;
    proof.set_item("erased_at", erased)?;
    proof.set_item("message_sha256", &digest)?;
    proof.set_item("operation_sha256", operation)?;
    proof.set_item("principal_sha256", principal)?;
    proof.set_item("status", "erased")?;
    let existing = get(value, "content_erasure")?;
    let raw = value.contains("content")?;
    if !existing.is_none() {
        require(!raw, "memory outbox content and erasure proof coexist")?;
        require(existing.eq(&proof)?, "memory outbox erasure proof differs")?;
        return Ok((digest, None));
    }
    let redacted = value.cast::<PyDict>()?.copy()?;
    if raw {
        redacted.del_item("content")?;
    } else {
        value
            .py()
            .import(API)?
            .call_method1("compacted_private_memory_source_from_data", (value,))?;
    }
    redacted.set_item("content_erasure", proof)?;
    Ok((digest, Some(redacted)))
}
