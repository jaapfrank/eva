//! Exact-cohort handoff. Preserve original source order and bind the provider
//! operation before dispatch. Never fail a claim that has been acknowledged.
use crate::memory::{claimed, now, Obj};
use pyo3::exceptions::{PyException, PyRuntimeError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyTuple};
use std::collections::{HashMap, HashSet};

#[derive(Default)]
struct Stage<'py> {
    checkpoint: Option<Obj<'py>>,
    started: bool,
    active: Vec<Option<Obj<'py>>>,
}

pub(super) fn forget_pending(w: &Obj<'_>, jobs: &Bound<'_, PyTuple>) -> PyResult<()> {
    let pending = w.getattr("_dream_pending")?;
    for job in jobs.iter() {
        pending.call_method1(
            "pop",
            (
                job.getattr("document")?.getattr("document_id")?,
                w.py().None(),
            ),
        )?;
    }
    Ok(())
}

pub(super) fn source_documents<'py>(jobs: &Bound<'py, PyTuple>) -> PyResult<Bound<'py, PyTuple>> {
    PyTuple::new(
        jobs.py(),
        jobs.iter()
            .map(|job| job.getattr("document"))
            .collect::<PyResult<Vec<_>>>()?,
    )
}

// Validate the entire receipt set before any binding or partial acceptance.
// Retain provider order so a failure leaves the same claims unresolved.
pub(super) fn validate_receipts<'py>(
    w: &Obj<'py>,
    expected: &HashMap<String, Obj<'py>>,
    receipts: &Obj<'py>,
    message: &'static str,
) -> PyResult<Vec<String>> {
    let mismatch = || PyRuntimeError::new_err(message);
    let receipts = receipts.cast::<PyTuple>().map_err(|_| mismatch())?;
    if receipts.len() != expected.len() {
        return Err(mismatch());
    }
    let receipt_type = w.getattr("_receipt_type")?;
    let mut ids = Vec::with_capacity(receipts.len());
    for receipt in receipts.iter() {
        if !receipt.is_instance(&receipt_type)? {
            return Err(mismatch());
        }
        let id = receipt
            .getattr("document_id")?
            .extract::<String>()
            .map_err(|_| mismatch())?;
        if !expected.contains_key(&id) {
            return Err(mismatch());
        }
        ids.push(id);
    }
    if ids.iter().collect::<HashSet<_>>().len() != ids.len() {
        return Err(mismatch());
    }
    Ok(ids)
}

fn process<'py>(w: &Obj<'py>, stage: &mut Stage<'py>) -> PyResult<()> {
    let py = w.py();
    let outbox = w.getattr("_outbox")?;
    let time = now(w)?;
    let pending = w.getattr("_dream_pending")?.cast_into::<PyDict>()?;
    let candidates = pending
        .iter()
        .map(|(_, job)| job.getattr("durable_job"))
        .collect::<PyResult<Vec<_>>>()?;
    let batch = outbox.call_method(
        "prepare_dream_batch",
        (PyTuple::new(py, candidates)?,),
        Some(&time),
    )?;
    if batch.is_none() {
        pending.clear();
        w.call_method0("_read_late_receipts")?;
        return Ok(());
    }
    let state = batch
        .getattr_opt("state")?
        .filter(|s| !s.is_none())
        .ok_or_else(|| PyRuntimeError::new_err("dream batch is missing its checkpoint"))?;
    stage.checkpoint = Some(state.clone());
    let phase = state.getattr("phase")?;
    if (phase.eq("memory_dream_receipts_bound")? || phase.eq("memory_dream_dispatched")?)
        && w.call_method1("_recover_bound_batch", (&batch,))?
            .is_truthy()?
    {
        return Ok(());
    }
    let jobs = batch.getattr("jobs")?.cast_into::<PyTuple>()?;
    let mut complete = true;
    for job in jobs.iter() {
        let status = job.getattr("state")?.getattr("status")?;
        if status.eq("needs_help")? {
            let error =
                PyRuntimeError::new_err("dream cohort needs help; no new provider dispatch");
            outbox.call_method(
                "block_dream_batch",
                (state.getattr("thread_id")?, error.value(py)),
                Some(&time),
            )?;
            return Ok(());
        }
        complete &= status.eq("completed")?;
    }
    if complete {
        outbox.call_method("finish_dream_batch", (&batch,), Some(&time))?;
        return forget_pending(w, &jobs);
    }
    let checked = outbox.call_method1("read_dream_batch", (state.getattr("thread_id")?,))?;
    if !w.call_method0("_idle_ready")?.is_truthy()? {
        return Ok(());
    }
    let retain = w
        .getattr("_memory")?
        .getattr_opt("retain_dream_conversations")?
        .filter(|f| f.is_callable())
        .ok_or_else(|| {
            PyRuntimeError::new_err("selected memory provider does not support dream batches")
        })?;
    let jobs = checked.getattr("jobs")?.cast_into::<PyTuple>()?;
    let documents = source_documents(&jobs)?;
    let key = w.call_method1("_dream_key", (&documents,))?;
    stage.started = true;
    let doc_type = w.getattr("_document_type")?;
    let mut expected = HashMap::with_capacity(jobs.len());
    let mut claims = HashMap::with_capacity(jobs.len());
    for (job, doc) in jobs.iter().zip(documents.iter()) {
        expected.insert(
            doc.getattr("document_id")?.extract::<String>()?,
            job.clone(),
        );
        let state = job.getattr("state")?;
        if state.getattr("status")?.eq("completed")? {
            continue;
        }
        let durable = if state.getattr("phase")?.eq("memory_retaining")? {
            job
        } else {
            outbox.call_method("begin", (&job,), Some(&time))?
        };
        let document = durable
            .getattr_opt("document")?
            .ok_or_else(|| PyRuntimeError::new_err("dream source claim changed"))?;
        if !document.is_instance(&doc_type)? {
            return Err(PyRuntimeError::new_err("dream source claim changed"));
        }
        claims.insert(
            document.getattr("document_id")?.extract::<String>()?,
            stage.active.len(),
        );
        stage.active.push(Some(claimed(w, &document, &durable)?));
    }
    let args = time.copy()?;
    args.set_item("bank_id", key.get_item(0)?)?;
    args.set_item("operation_id", key.get_item(1)?)?;
    outbox.call_method("bind_dream_operation", (&batch,), Some(&args))?;
    let receipts = retain.call1((documents,))?;
    const ERROR: &str = "dream provider receipts differ from exact cohort";
    let ids = validate_receipts(w, &expected, &receipts, ERROR)?;
    let mismatch = || PyRuntimeError::new_err(ERROR);
    outbox.call_method("bind_dream_receipts", (&batch, &receipts), Some(&time))?;
    for (id, receipt) in ids.iter().zip(receipts.cast::<PyTuple>()?.iter()) {
        if let Some(&i) = claims.get(id) {
            let active = stage.active.get_mut(i).ok_or_else(mismatch)?;
            w.call_method1(
                "_accept_retention",
                (active.as_ref().ok_or_else(mismatch)?, receipt),
            )?;
            *active = None;
        } else {
            // Validate a previous success without charging storage twice.
            let source = expected.get(id).ok_or_else(mismatch)?;
            outbox.call_method("succeed", (source, receipt), Some(&time))?;
        }
    }
    outbox.call_method("finish_dream_batch", (batch,), Some(&now(w)?))?;
    forget_pending(w, &jobs)
}

#[pyfunction]
pub(super) fn memory_dream(w: &Obj<'_>) -> PyResult<()> {
    let mut stage = Stage::default();
    if let Err(error) = process(w, &mut stage) {
        if !error.is_instance_of::<PyException>(w.py()) {
            return Err(error);
        }
        let unresolved: Vec<_> = stage.active.into_iter().flatten().collect();
        w.call_method1(
            "_dream_failure",
            (
                error.value(w.py()),
                stage.checkpoint,
                stage.started,
                unresolved,
            ),
        )?;
    }
    Ok(())
}
