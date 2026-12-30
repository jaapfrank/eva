//! Worker operations run under the existing Python retention fences. Erasure
//! advances restore authority before removing any document, and checks both
//! raw-message and outbox receipts before closing the storage lease.
use super::*;
use pyo3::types::PyInt;
const JOBS: &str = "eva.application.memory_background";
const BUDGET: &str = "memory erasure requires a durable storage budget";
const RAW: &str = "raw conversation erasure is not configured";
const RESTORE: &str = "restore authority erasure is not configured";

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(retention_submit, m)?)?;
    m.add_function(wrap_pyfunction!(retention_erase, m)?)?;
    m.add_function(wrap_pyfunction!(retention_remove, m)?)?;
    m.add_function(wrap_pyfunction!(retention_erased, m)?)?;
    m.add_function(wrap_pyfunction!(retention_late, m)?)?;
    m.add_function(wrap_pyfunction!(retention_reflect, m)?)
}
fn attr<'p>(value: &Obj<'p>, field: &str) -> PyResult<Obj<'p>> {
    Ok(value.getattr_opt(field)?.unwrap_or_else(|| value.py().None().into_bound(value.py())))
}

#[pyfunction]
fn retention_submit<'p>(py: Python<'p>, worker: &Obj<'p>, source: &Obj<'p>) -> PyResult<Obj<'p>> {
    let queue = worker.getattr("_outbox")?;
    require(
        source.getattr("retention_mode")?.ne("dream")? || attr(&queue, "prepare_dream_batch")?.is_callable(),
        "dream memory requires the existing durable outbox",
    )?;
    worker.call_method0("_touch")?;
    let budget = worker.getattr("_storage_budget")?;
    let mut admission = py.None().into_bound(py);
    let mut document = source.clone();
    if !budget.is_none() {
        let args = PyDict::new(py);
        args.set_item("now", worker.call_method0("_now")?)?;
        admission = budget.call_method("admit_memory", (source,), Some(&args))?;
        let admitted = attr(&admission, "admitted")?;
        let until = attr(&admission, "retention_until")?;
        require(admitted.is_instance_of::<PyBool>(), "memory storage budget returned an invalid decision")?;
        if !admitted.is_truthy()? {
            return Ok(admission);
        }
        require(
            until.is_instance_of::<PyString>() && until.is_truthy()?,
            "admitted memory storage decision lacks a retention deadline",
        )?;
        let patch = PyDict::new(py);
        patch.set_item("retention_until", until)?;
        document = py.import("dataclasses")?.call_method("replace", (source,), Some(&patch))?;
    }
    let pending = if queue.is_none() {
        py.None().into_bound(py)
    } else {
        queue.call_method1("enqueue", (&document,))?
    };
    if !pending.is_none() {
        if let Some(value) = pending.getattr_opt("document")? {
            document = value;
        }
    }
    let job = worker.getattr("_job")?.call1((document, 1, pending))?;
    worker.getattr("_queue")?.call_method1("put_nowait", (job,))?;
    Ok(admission)
}

#[pyfunction]
fn retention_erase<'p>(
    py: Python<'p>,
    worker: &Obj<'p>,
    principal: &Obj<'p>,
    id: &Obj<'p>,
    now: &Obj<'p>,
    source: &Obj<'p>,
    document: &Obj<'p>,
) -> PyResult<bool> {
    let budget = worker.getattr("_storage_budget")?;
    require(!budget.is_none(), BUDGET)?;
    if !source.is_none() {
        require(!worker.getattr("_conversation_erasure")?.is_none(), RAW)?;
        require(!worker.getattr("_restore_authority_erasure")?.is_none(), RESTORE)?;
    }
    let args = PyDict::new(py);
    args.set_item("principal_id", principal)?;
    args.set_item("document_id", id)?;
    args.set_item("source_message_id", source)?;
    let mut doc = document.clone();
    if doc.is_none() {
        let resolve = attr(&worker.getattr("_outbox")?, "pending_erasure_document")?;
        if resolve.is_callable() {
            doc = resolve.call((), Some(&args))?;
        }
    }
    let api = py.import(JOBS)?;
    let compacted = doc.is_instance(&api.getattr("CompactedPrivateMemorySource")?)?;
    let dream = doc.is_instance(&api.getattr("ConversationMemoryDocument")?)?
        && doc.getattr("retention_mode")?.eq("dream")?;
    if compacted || dream {
        require(
            doc.getattr("document_id")?.eq(id)?
                && doc.getattr("principal_id")?.eq(principal)?
                && doc.getattr("source_ref")?.eq(source)?,
            if compacted {
                "compacted erasure source binding differs"
            } else {
                "pending erasure source binding differs"
            },
        )?;
    }
    args.set_item("now", now)?;
    let job = if dream {
        let address = attr(&worker.getattr("_memory")?, "document_retention_address")?;
        let pending = attr(&budget, "request_pending_erasure")?;
        require(address.is_callable() && pending.is_callable(), "pending memory erasure is not configured")?;
        let address = address.call1((&doc,))?;
        require(
            address.len()? == 2 && address.get_item(1)?.eq(id)?,
            "pending native erasure address differs",
        )?;
        args.del_item("document_id")?;
        args.del_item("principal_id")?;
        args.set_item("bank_id", address.get_item(0)?)?;
        pending.call((doc,), Some(&args))?
    } else {
        if source.is_none() {
            args.del_item("source_message_id")?;
        }
        budget.call_method("request_erasure", (), Some(&args))?
    };
    if job.is_none() {
        return Ok(false);
    }
    require(
        source.is_none() || attr(&job, "source_message_id")?.eq(source)?,
        "memory erasure source binding differs",
    )?;
    let kw = PyDict::new(py);
    kw.set_item("now", now)?;
    worker.call_method("_remove_job_fenced", (job,), Some(&kw))?;
    Ok(true)
}

#[pyfunction]
fn retention_erased(
    receipt: &Obj<'_>,
    operation: &Obj<'_>,
    principal: &Obj<'_>,
    source: &Obj<'_>,
    raw: bool,
) -> PyResult<()> {
    let count = attr(receipt, "redacted_event_count")?;
    let replayed = attr(receipt, "replayed")?;
    let field = if raw { "message_sha256" } else { "document_sha256" };
    require(
        attr(receipt, "operation_sha256")?.eq(operation)?
            && attr(receipt, "principal_sha256")?.eq(principal)?
            && attr(receipt, field)?.eq(sha(source)?)?
            && replayed.is_instance_of::<PyBool>()
            && count.is_instance_of::<PyInt>()
            && count.ge(0)?
            && count.le(if raw { 2 } else { 1 })?
            && replayed.eq(count.eq(0)?)?,
        if raw {
            "raw conversation erasure receipt is invalid"
        } else {
            "memory outbox erasure receipt is invalid"
        },
    )
}

#[pyfunction]
fn retention_remove(py: Python<'_>, worker: &Obj<'_>, job: &Obj<'_>, now: &Obj<'_>) -> PyResult<()> {
    let budget = worker.getattr("_storage_budget")?;
    require(!budget.is_none(), BUDGET)?;
    let bank = attr(job, "bank_id")?;
    let id = attr(job, "document_id")?;
    let source = attr(job, "source_message_id")?;
    let principal = attr(job, "principal_sha256")?;
    require(
        bank.is_instance_of::<PyString>() && id.is_instance_of::<PyString>(),
        "memory storage budget returned an invalid erasure job",
    )?;
    require(
        source.is_none() || (source.is_instance_of::<PyString>() && source.is_truthy()?),
        "memory erasure source binding is invalid",
    )?;
    require(hash(&principal), "memory erasure principal binding is missing")?;
    require(source.is_none() || !worker.getattr("_conversation_erasure")?.is_none(), RAW)?;
    let args = PyDict::new(py);
    args.set_item("principal_sha256", &principal)?;
    args.set_item("document_id", &id)?;
    args.set_item("source_message_id", &source)?;
    let operation = worker.call_method("_erasure_operation_sha256", (), Some(&args))?;
    let proof = PyDict::new(py);
    proof.set_item("operation_sha256", &operation)?;
    proof.set_item("erased_at", now)?;
    if !source.is_none() {
        let authority = worker.getattr("_restore_authority_erasure")?;
        require(!authority.is_none(), RESTORE)?;
        let receipt = authority.call_method("advance_erasure_generation", (), Some(&proof))?;
        let generation = attr(&receipt, "erasure_generation")?;
        require(
            attr(&receipt, "operation_sha256")?.eq(&operation)?
                && generation.is_instance_of::<PyInt>()
                && generation.ge(1)?
                && hash(&attr(&receipt, "authority_sha256")?)
                && attr(&receipt, "replayed")?.is_instance_of::<PyBool>(),
            "restore authority erasure receipt is invalid",
        )?;
    }
    let settle = PyDict::new(py);
    settle.set_item("document_id", &id)?;
    settle.set_item("now", now)?;
    worker.call_method("_settle_dream_erasure", (), Some(&settle))?;
    args.del_item("source_message_id")?;
    args.set_item("bank_id", bank)?;
    worker.getattr("_memory")?.call_method("remove_conversation_document", (), Some(&args))?;
    proof.set_item("principal_sha256", &principal)?;
    if !source.is_none() {
        proof.set_item("message_id", &source)?;
        let raw = worker.getattr("_conversation_erasure")?.call_method(
            "erase_message_content",
            (),
            Some(&proof),
        )?;
        retention_erased(&raw, &operation, &principal, &source, true)?;
        proof.del_item("message_id")?;
    }
    let outbox = worker.getattr("_outbox")?;
    if !outbox.is_none() {
        proof.set_item("document_id", &id)?;
        let receipt = outbox.call_method("erase_content", (), Some(&proof))?;
        retention_erased(&receipt, &operation, &principal, &id, false)?;
        let cancel = attr(&outbox, "cancel_settled_failed_dream_batch")?;
        let find = attr(&outbox, "dream_batches_for_erasure")?;
        if cancel.is_callable() && find.is_callable() {
            for row in find.call1((&id,))?.try_iter()? {
                let row = row?;
                let state = row.get_item(0)?;
                let binding = row.get_item(1)?;
                if state.getattr("status")?.ne("completed")? && !binding.is_none() {
                    let opts = binding.cast::<PyDict>()?.copy()?;
                    opts.set_item("now", now)?;
                    if let Err(e) = cancel.call((state.getattr("thread_id")?,), Some(&opts)) {
                        if !e.is_instance_of::<pyo3::exceptions::PyRuntimeError>(py) {
                            return Err(e);
                        }
                    }
                }
            }
        }
    }
    settle.del_item("document_id")?;
    budget.call_method("mark_removed", (job,), Some(&settle))?;
    Ok(())
}

#[pyfunction]
fn retention_late(py: Python<'_>, worker: &Obj<'_>, documents: &Obj<'_>, now: &Obj<'_>) -> PyResult<()> {
    let kind = py.import(JOBS)?.getattr("ConversationMemoryDocument")?;
    let budget = worker.getattr("_storage_budget")?;
    let opts = PyDict::new(py);
    opts.set_item("now", now)?;
    const ERROR: &str = "dream storage is no longer available";
    for document in documents.try_iter()? {
        let doc = document?;
        require(doc.is_instance(&kind)?, ERROR)?;
        let until = doc.getattr("retention_until")?;
        if until.is_truthy()? {
            let end = py
                .import("datetime")?
                .getattr("datetime")?
                .call_method1("fromisoformat", (until.call_method1("replace", ("Z", "+00:00"))?,))?;
            require(end.gt(now)?, ERROR)?;
        }
        require(
            budget.is_none()
                || budget.call_method("can_accept_late_receipt", (doc,), Some(&opts))?.is_truthy()?,
            ERROR,
        )?;
    }
    Ok(())
}

#[pyfunction]
fn retention_reflect(worker: &Obj<'_>, doc: &Obj<'_>, receipt: &Obj<'_>) -> PyResult<()> {
    if receipt.getattr_opt("disposition")?.map(|v| v.ne("retained")).transpose()?.unwrap_or(false)
        || attr(receipt, "selected_fact_count")?.eq(0)?
    {
        return Ok(());
    }
    let kind = doc.getattr("audience")?.getattr("kind")?;
    let principal = doc.getattr("principal_id")?;
    if kind.eq("private_person")?
        || (kind.eq("household")?
            && worker
                .py()
                .import("eva.adapters.projection.hindsight")?
                .call_method1("is_verified_person_principal", (&principal,))?
                .is_truthy()?)
    {
        worker.getattr("_reflection_scopes")?.call_method1(
            "add",
            ((doc.getattr("tenant_id")?, doc.getattr("installation_id")?, principal),),
        )?;
    }
    Ok(())
}
