//! Recover a recorded dream operation while holding the existing retention
//! and erasure guards. This path cannot dispatch a new provider operation.
use crate::dream::{forget_pending, source_documents, validate_receipts};
use crate::memory::{claimed, now, Obj};
use pyo3::exceptions::PyRuntimeError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyTuple};
use std::collections::HashMap;

#[pyfunction]
pub(super) fn memory_read_late(w: &Obj<'_>) -> PyResult<()> {
    let box_ = w.getattr("_outbox")?;
    let Some(find) = box_
        .getattr_opt("next_blocked_dream")?
        .filter(|f| f.is_callable())
    else {
        return Ok(());
    };
    let Some(read) = box_
        .getattr_opt("read_dream_batch")?
        .filter(|f| f.is_callable())
    else {
        return Ok(());
    };
    let clock = w.py().import("time")?.getattr("monotonic")?;
    if clock.call0()?.lt(w.getattr("_next_receipt_check")?)? {
        return Ok(());
    }
    // Advance the cursor before a potentially failing read, so one bad
    // checkpoint cannot monopolize every idle window.
    w.setattr(
        "_next_receipt_check",
        clock.call0()?.extract::<f64>()? + 300.,
    )?;
    let thread = find.call1((w.getattr("_receipt_after")?,))?;
    if thread.is_truthy()? {
        w.setattr("_receipt_after", &thread)?;
        w.call_method1("_recover_bound_batch", (read.call1((thread,))?,))?;
    }
    Ok(())
}

#[pyfunction]
pub(super) fn memory_recover(w: &Obj<'_>, batch: &Obj<'_>) -> PyResult<bool> {
    let docs = source_documents(batch.getattr("jobs")?.cast::<PyTuple>()?)?;
    w.call_method1("_check_late_storage", (&docs, w.call_method0("_utc_now")?))?;
    let matches = w
        .getattr("_outbox")?
        .getattr_opt("matches_dream_dispatch")?
        .filter(|f| f.is_callable())
        .ok_or_else(|| {
            PyRuntimeError::new_err("dream recovery cannot verify the original operation")
        })?;
    let key = w.call_method1("_dream_key", (&docs,))?;
    let binding = PyDict::new(w.py());
    binding.set_item("bank_id", key.get_item(0)?)?;
    binding.set_item("operation_id", key.get_item(1)?)?;
    if !matches.call1((batch, &binding))?.is_truthy()? {
        return Err(PyRuntimeError::new_err(
            "dream operation no longer matches the original sources",
        ));
    }
    if batch
        .getattr("state")?
        .getattr("phase")?
        .eq("memory_dream_dispatched")?
    {
        let settle = w
            .getattr("_memory")?
            .getattr_opt("settle_dream_operation")?
            .filter(|f| f.is_callable())
            .ok_or_else(|| PyRuntimeError::new_err("dream operation cannot be verified"))?;
        let proof = settle.call((), Some(&binding))?;
        // Never allow a replay after a receipt has been bound. Even a
        // proven absence requires fresh storage authority after the wait.
        if proof.eq("not_found")? {
            w.call_method1("_check_late_storage", (&docs, w.call_method0("_utc_now")?))?;
            return Ok(false);
        }
        if !proof.eq("completed")? {
            return Err(PyRuntimeError::new_err(
                "dream operation has no completed proof",
            ));
        }
    }
    w.call_method("_accept_completed_dream", (batch, &binding), Some(&now(w)?))?;
    Ok(true)
}

#[pyfunction]
pub(super) fn memory_accept_completed<'py>(
    w: &Obj<'py>,
    batch: &Obj<'py>,
    binding: &Bound<'py, PyDict>,
    timestamp: &Obj<'py>,
    erasing: &Obj<'py>,
) -> PyResult<()> {
    let outbox = w.getattr("_outbox")?;
    let read = w
        .getattr("_memory")?
        .getattr_opt("read_dream_operation_receipts")?
        .filter(|f| !outbox.is_none() && f.is_callable())
        .ok_or_else(|| PyRuntimeError::new_err("dream operation receipts unavailable"))?;
    let jobs = batch.getattr("jobs")?.cast_into::<PyTuple>()?;
    let docs = source_documents(&jobs)?;
    let receipts = read.call((&docs,), Some(binding))?;
    let at = if erasing.is_none() {
        let fresh = w.call_method0("_now")?;
        w.call_method1("_check_late_storage", (&docs, &fresh))?;
        fresh
    } else {
        timestamp.clone()
    };
    let args = PyDict::new(w.py());
    args.set_item("now", at)?;
    let mut expected = HashMap::with_capacity(jobs.len());
    for (job, doc) in jobs.iter().zip(docs.iter()) {
        expected.insert(doc.getattr("document_id")?.extract::<String>()?, job);
    }
    validate_receipts(
        w,
        &expected,
        &receipts,
        "settled dream receipts differ from exact cohort",
    )?;
    outbox.call_method("bind_dream_receipts", (batch, &receipts), Some(&args))?;
    for receipt in receipts.cast::<PyTuple>()?.iter() {
        let durable =
            outbox.call_method("reconcile_dream_receipt", (batch, &receipt), Some(&args))?;
        let doc = durable.getattr("document")?;
        if doc.getattr("document_id")?.eq(erasing)?
            || durable
                .getattr("state")?
                .getattr("status")?
                .eq("completed")?
        {
            // Validate exact receipts without charging storage for an erased
            // source or accounting for a previously accepted source twice.
            outbox.call_method("succeed", (durable, receipt), Some(&args))?;
        } else {
            if !doc.is_instance(&w.getattr("_document_type")?)? {
                return Err(PyRuntimeError::new_err(
                    "compacted dream source cannot be retained again",
                ));
            }
            w.call_method1("_accept_retention", (claimed(w, &doc, &durable)?, receipt))?;
        }
    }
    outbox.call_method("finish_dream_batch", (batch,), Some(&args))?;
    forget_pending(w, &jobs)
}

#[pyfunction]
pub(super) fn memory_settle_erasure(
    w: &Obj<'_>,
    document_id: &Obj<'_>,
    timestamp: &Obj<'_>,
) -> PyResult<()> {
    let outbox = w.getattr("_outbox")?;
    let Some(find) = outbox
        .getattr_opt("dream_batches_for_erasure")?
        .filter(|f| f.is_callable())
    else {
        return Ok(());
    };
    let batches = find
        .call1((document_id,))?
        .cast_into::<PyTuple>()
        .map_err(|_| PyRuntimeError::new_err("invalid dream batch list"))?;
    let args = PyDict::new(w.py());
    args.set_item("now", timestamp)?;
    for item in batches.iter() {
        let (state, binding): (Obj<'_>, Obj<'_>) = item.extract()?;
        let thread = state.getattr("thread_id")?;
        let phase = state.getattr("phase")?;
        if phase.eq("memory_dream_cancelled")? {
            continue;
        }
        if binding.is_none() {
            outbox.call_method("cancel_undispatched_dream_batch", (&thread,), Some(&args))?;
            continue;
        }
        let reason =
            PyRuntimeError::new_err("source erasure requested; settle native operation first");
        outbox.call_method(
            "block_dream_batch",
            (&thread, reason.value(w.py())),
            Some(&args),
        )?;
        let binding = binding.cast::<PyDict>()?;
        let proof =
            w.getattr("_memory")?
                .call_method("settle_dream_operation", (), Some(binding))?;
        if proof.eq("not_found")? {
            let cancellation = binding.copy()?;
            cancellation.set_item("now", timestamp)?;
            outbox.call_method("cancel_absent_dream_batch", (&thread,), Some(&cancellation))?;
        } else if proof.eq("completed")? {
            if !phase.eq("memory_dream_completed")? {
                let batch = outbox.call_method1("read_dream_batch", (&thread,))?;
                let erasure = args.copy()?;
                erasure.set_item("erasing", document_id)?;
                w.call_method("_accept_completed_dream", (batch, binding), Some(&erasure))?;
            }
        } else if !proof.eq("failed")? {
            return Err(PyRuntimeError::new_err(
                "native dream operation has not safely settled",
            ));
        }
    }
    w.getattr("_dream_pending")?
        .call_method1("pop", (document_id, w.py().None()))?;
    Ok(())
}
