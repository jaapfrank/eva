//! Memory delivery and service lanes. The Python queue and stop event release
//! the interpreter on wait. No Rust mutex, detached task or second queue.
use pyo3::exceptions::{PyException, PyRuntimeError};
use pyo3::prelude::*;
use pyo3::types::PyDict;

pub(super) type Obj<'py> = Bound<'py, PyAny>;

pub(super) fn now<'py>(w: &Obj<'py>) -> PyResult<Bound<'py, PyDict>> {
    let kw = PyDict::new(w.py());
    kw.set_item("now", w.call_method0("_now")?)?;
    Ok(kw)
}

pub(super) fn report(w: &Obj<'_>, err: PyErr, prefix: &str) -> PyResult<()> {
    if !err.is_instance_of::<PyException>(w.py()) {
        return Err(err);
    }
    w.call_method1("_remember_error", (err.value(w.py()), prefix))?;
    Ok(())
}

pub(super) fn stopped(w: &Obj<'_>) -> PyResult<bool> {
    w.getattr("_stop")?.call_method0("is_set")?.is_truthy()
}

fn retry(w: &Obj<'_>, job: &Obj<'_>) -> PyResult<()> {
    if !w
        .getattr("_stop")?
        .call_method1("wait", (w.getattr("_retry_delay_seconds")?,))?
        .is_truthy()?
    {
        w.getattr("_queue")?.call_method1("put_nowait", (job,))?;
    }
    Ok(())
}

pub(super) fn claimed<'py>(w: &Obj<'py>, doc: &Obj<'py>, durable: &Obj<'py>) -> PyResult<Obj<'py>> {
    w.call_method1("_job", (doc, 1, durable))
}

/// Durable retries derive from the persisted checkpoint. Only non-durable
/// jobs use the local attempt counter.
#[pyfunction]
pub(super) fn memory_immediate<'py>(w: &Obj<'py>, job: &Obj<'py>) -> PyResult<()> {
    let outbox = w.getattr("_outbox")?;
    let active = if outbox.is_none() {
        job.clone()
    } else {
        match outbox.call_method("begin", (job.getattr("durable_job")?,), Some(&now(w)?)) {
            Ok(started) if started.is_none() => return Ok(()),
            Ok(started) => claimed(w, &job.getattr("document")?, &started)?,
            Err(error) => {
                report(w, error, "")?;
                return retry(w, job);
            }
        }
    };
    let Err(error) = w.call_method1("_retain_selected", (&active,)) else {
        return Ok(());
    };
    report(w, error.clone_ref(w.py()), "")?;
    if outbox.is_none() {
        let attempt = job.getattr("attempt")?.extract::<usize>()?;
        if attempt < 3 {
            retry(
                w,
                &w.call_method1("_job", (job.getattr("document")?, attempt + 1))?,
            )?;
        }
        return Ok(());
    }
    match outbox.call_method(
        "fail",
        (active.getattr("durable_job")?, error.value(w.py())),
        Some(&now(w)?),
    ) {
        Ok(state) => {
            if state
                .getattr_opt("status")?
                .map(|s| s.eq("needs_help"))
                .transpose()?
                .unwrap_or(false)
            {
                return Ok(());
            }
        }
        Err(other) => report(w, other, "")?,
    }
    retry(w, &active)
}

fn recover(w: &Obj<'_>, queue: &Obj<'_>) -> PyResult<bool> {
    let outbox = w.getattr("_outbox")?;
    if outbox.is_none() {
        return Ok(false);
    }
    let pending = match w.call_method0("_recover_jobs") {
        Ok(rows) => rows,
        Err(error) => {
            report(w, error, "")?;
            return Ok(false);
        }
    };
    let mut added = false;
    let document_type = w.getattr("_document_type")?;
    let dreams = w.getattr("_dream_pending")?;
    for row in pending.try_iter()? {
        let job = row?;
        let doc = job
            .getattr_opt("document")?
            .unwrap_or_else(|| w.py().None().into_bound(w.py()));
        if !doc.is_instance(&document_type)? {
            report(
                w,
                PyRuntimeError::new_err("durable memory outbox returned an invalid job"),
                "",
            )?;
        } else if !dreams.contains(doc.getattr("document_id")?)? {
            queue.call_method1("put_nowait", (claimed(w, &doc, &job)?,))?;
            added = true;
        }
    }
    Ok(added)
}

#[pyfunction]
pub(super) fn memory_run(w: &Obj<'_>) -> PyResult<()> {
    // Record first use in the service journal, without task or household data.
    static ENTERED: std::sync::Once = std::sync::Once::new();
    ENTERED.call_once(|| {
        if std::env::var_os("JOURNAL_STREAM").is_some() {
            use std::io::Write;
            let _ = writeln!(std::io::stderr(), "Eva Rust active: memory queue");
        }
    });
    let idle = w.getattr("_idle_seconds")?.extract::<f64>()?;
    let queue = w.getattr("_queue")?;
    let empty = w.py().import("queue")?.getattr("Empty")?;
    let mut streak: u8 = 0;
    while !stopped(w)? {
        let poll = if idle >= 5.0 {
            1.0 + f64::from(streak.saturating_sub(3).min(6)) * 0.5
        } else {
            idle.min(1.0)
        };
        let job = match queue.call_method1("get", (true, poll)) {
            Ok(job) => job,
            Err(e) if e.is_instance(w.py(), &empty) => {
                if recover(w, &queue)? {
                    streak = 0;
                    continue;
                }
                streak = streak.saturating_add(1);
                if let Err(e) = w.call_method0("_flush_dream_if_idle") {
                    report(w, e, "dream memory: ")?;
                    w.getattr("_stop")?
                        .call_method1("wait", (w.getattr("_retry_delay_seconds")?,))?;
                }
                w.call_method0("_schedule_reflection_if_idle")?;
                continue;
            }
            Err(e) => return Err(e),
        };
        streak = 0;
        if job.is_none() {
            // A stop sentinel can outlive a generation. Recheck the event.
            queue.call_method0("task_done")?;
            continue;
        }
        if job
            .getattr("document")?
            .getattr("retention_mode")?
            .eq("dream")?
        {
            w.call_method1("_queue_dream", (&job,))?;
            queue.call_method0("task_done")?;
            continue;
        }
        let result = match w.call_method1("_immediate_fenced", (&job,)) {
            Ok(_) => Ok(()),
            Err(error) => report(w, error, "").and_then(|_| retry(w, &job)),
        };
        queue.call_method0("task_done")?;
        result?;
        w.call_method0("_schedule_reflection_if_idle")?;
    }
    Ok(())
}

#[pyfunction]
pub(super) fn memory_services(w: &Obj<'_>, tasks: &Obj<'_>) -> PyResult<()> {
    // Record first use in the service journal, without task or household data.
    static ENTERED: std::sync::Once = std::sync::Once::new();
    ENTERED.call_once(|| {
        if std::env::var_os("JOURNAL_STREAM").is_some() {
            use std::io::Write;
            let _ = writeln!(std::io::stderr(), "Eva Rust active: service loop");
        }
    });
    let mut streak: u8 = 0;
    let sentinel = (
        w.py().None(),
        false,
        "idle",
        "no_work",
        pyo3::types::PyTuple::empty(w.py()),
    )
        .into_pyobject(w.py())?;
    while !stopped(w)? {
        let selected = if tasks.is_none() {
            w.getattr("_service_tasks")?
        } else {
            tasks.clone()
        };
        let mut work = false;
        for task in selected.try_iter()? {
            if stopped(w)? {
                return Ok(());
            }
            match task?.call0().and_then(|outcome| sentinel.contains(outcome)) {
                Ok(is_idle) => work |= !is_idle,
                Err(error) => report(w, error, "")?,
            }
        }
        streak = if work { 0 } else { streak.saturating_add(1) };
        let wait = if w.getattr("_idle_seconds")?.extract::<f64>()? >= 5.0 {
            1.0 + f64::from(streak.saturating_sub(3).min(5))
        } else {
            1.0
        };
        if w.getattr("_stop")?
            .call_method1("wait", (wait,))?
            .is_truthy()?
        {
            break;
        }
    }
    Ok(())
}
