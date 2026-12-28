//! Append-only event and checkpoint projection. The caller retains the SQL
//! snapshot and locks. Never retain a row, payload or authority across calls.
use super::Obj;
use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString, PyTuple};

type Dict<'p> = Bound<'p, PyDict>;
type Events<'p> = Bound<'p, PyTuple>;
const API: &str = "eva.adapters.postgres.operational_timeline";
const MISMATCH: &str = "checkpoint projection differs from append-only timeline";
const FORMAT: &str = "%Y-%m-%dT%H:%M:%SZ";
const FIELDS: [&str; 9] = [
    "checkpoint_id",
    "deadline",
    "last_error_fingerprint",
    "operation_id",
    "phase",
    "retry_count",
    "revision",
    "status",
    "updated_at",
];

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("TIMELINE_VERSION", 1)?;
    m.add_function(wrap_pyfunction!(timeline_payload, m)?)?;
    m.add_function(wrap_pyfunction!(timeline_state, m)?)?;
    m.add_function(wrap_pyfunction!(timeline_event, m)?)?;
    m.add_function(wrap_pyfunction!(timeline_restore, m)?)?;
    m.add_function(wrap_pyfunction!(timeline_load, m)?)?;
    m.add_function(wrap_pyfunction!(timeline_history, m)?)?;
    m.add_function(wrap_pyfunction!(timeline_group, m)?)?;
    m.add_function(wrap_pyfunction!(timeline_verify, m)?)?;
    m.add_function(wrap_pyfunction!(timeline_rebuild, m)?)?;
    m.add_function(wrap_pyfunction!(timeline_values, m)?)?;
    m.add_function(wrap_pyfunction!(timeline_recovery, m)?)?;
    m.add_function(wrap_pyfunction!(timeline_isolation, m)?)?;
    Ok(())
}

fn error(py: Python<'_>, msg: &str) -> PyResult<PyErr> {
    Ok(PyErr::from_value(
        py.import(API)?
            .call_method1("OperationalTimelineError", (msg,))?,
    ))
}

fn checkpoint<'p>(state: &Obj<'p>, wire: bool) -> PyResult<Dict<'p>> {
    let py = state.py();
    let result = PyDict::new(py);
    for field in FIELDS {
        let v = state.getattr(field)?;
        let value = match field {
            "deadline" | "updated_at" if wire && (field == "updated_at" || !v.is_none()) => {
                py.import(API)?.call_method1("_canonical_timestamp", (v,))?
            }
            "last_error_fingerprint" if !wire && !v.is_none() => py
                .import("builtins")?
                .getattr("bytes")?
                .call_method1("fromhex", (v,))?,
            _ => v,
        };
        result.set_item(field, value)?;
    }
    Ok(result)
}

#[pyfunction]
fn timeline_values<'p>(state: &Obj<'p>) -> PyResult<Dict<'p>> {
    checkpoint(state, false)
}

#[pyfunction]
fn timeline_payload<'p>(state: &Obj<'p>, data: &Obj<'p>) -> PyResult<Dict<'p>> {
    let py = state.py();
    py.import(API)?
        .call_method1("validate_json_value", (data,))?;
    let payload = PyDict::new(py);
    payload.set_item("checkpoint", checkpoint(state, true)?)?;
    payload.set_item("data", data)?;
    Ok(payload)
}

fn optional_text(v: Obj<'_>) -> PyResult<Obj<'_>> {
    if v.is_none() {
        Ok(v)
    } else {
        Ok(v.str()?.into_any())
    }
}
fn hex(v: Obj<'_>) -> PyResult<Obj<'_>> {
    v.py()
        .import("builtins")?
        .call_method1("bytes", (&v,))?
        .call_method0("hex")
}
fn parse_time(v: Obj<'_>) -> PyResult<Obj<'_>> {
    let py = v.py();
    let dt = py.import("datetime")?;
    let kw = PyDict::new(py);
    kw.set_item("tzinfo", dt.getattr("UTC")?)?;
    dt.getattr("datetime")?
        .call_method1("strptime", (v.str()?, FORMAT))?
        .call_method("replace", (), Some(&kw))
}

fn state_from<'p>(thread: Obj<'p>, source: &Obj<'p>, wire: bool) -> PyResult<Obj<'p>> {
    let py = source.py();
    let builtins = py.import("builtins")?;
    let read = |field: &str| {
        if wire {
            source.get_item(field)
        } else {
            source.getattr(field)
        }
    };
    let time = |v: Obj<'p>, optional: bool| {
        if wire && (!optional || !v.is_none()) {
            parse_time(v)
        } else {
            Ok(v)
        }
    };
    let updated = read("updated_at")?;
    if !wire && updated.is_none() {
        return Err(error(py, "checkpoint row lacks updated_at")?);
    }
    let fingerprint = read("last_error_fingerprint")?;
    let fingerprint = if wire || fingerprint.is_none() {
        optional_text(fingerprint)?
    } else {
        hex(fingerprint)?
    };
    py.import(API)?.call_method1(
        "CheckpointState",
        (
            thread,
            read("checkpoint_id")?.str()?,
            optional_text(read("operation_id")?)?,
            read("phase")?.str()?,
            read("status")?.str()?,
            builtins.call_method1("int", (read("retry_count")?,))?,
            fingerprint,
            time(read("deadline")?, true)?,
            builtins.call_method1("int", (read("revision")?,))?,
            time(updated, false)?,
        ),
    )
}

#[pyfunction]
fn timeline_state<'p>(row: &Obj<'p>) -> PyResult<Obj<'p>> {
    state_from(row.getattr("thread_id")?.str()?.into_any(), row, false)
}

#[pyfunction]
fn timeline_load<'p>(row: &Obj<'p>) -> PyResult<Obj<'p>> {
    let state = timeline_state(row)?;
    let payload = row.getattr("timeline_payload")?;
    if !payload.is_instance_of::<PyDict>()
        || !payload
            .call_method1("get", ("checkpoint",))?
            .eq(checkpoint(&state, true)?)?
    {
        return Err(error(row.py(), MISMATCH)?);
    }
    Ok(state)
}

fn event_from<'p>(row: &Obj<'p>, joined: bool) -> PyResult<Obj<'p>> {
    let py = row.py();
    let read = |field: &str| {
        if joined {
            row.getattr(format!("history_{field}"))
        } else {
            row.getattr(field)
        }
    };
    let text = |field: &str| {
        if joined {
            read(field)
        } else {
            if field == "operation_id" {
                optional_text(read(field)?)
            } else {
                Ok(read(field)?.str()?.into_any())
            }
        }
    };
    let seq = read("sequence")?;
    let seq = if joined {
        seq
    } else {
        py.import("builtins")?.call_method1("int", (seq,))?
    };
    py.import(API)?.call_method1(
        "TimelineEvent",
        (
            read("event_id")?,
            text("thread_id")?,
            seq,
            text("checkpoint_id")?,
            text("operation_id")?,
            text("event_type")?,
            read("payload")?,
            hex(read("payload_sha256")?)?,
            read("occurred_at")?,
        ),
    )
}

#[pyfunction]
fn timeline_event<'p>(row: &Obj<'p>) -> PyResult<Obj<'p>> {
    event_from(row, false)
}

#[pyfunction]
fn timeline_restore<'p>(event: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = event.py();
    let checkpoint = event
        .getattr("payload")?
        .call_method1("get", ("checkpoint",))?;
    let Ok(fields) = checkpoint.cast::<PyDict>() else {
        return Err(error(py, "event lacks a checkpoint snapshot")?);
    };
    if fields.len() != FIELDS.len()
        || FIELDS
            .iter()
            .any(|key| !fields.contains(*key).unwrap_or(false))
    {
        return Err(error(py, "event checkpoint snapshot has wrong fields")?);
    }
    let state = match state_from(event.getattr("thread_id")?, &checkpoint, true) {
        Err(e) if e.is_instance_of::<PyValueError>(py) || e.is_instance_of::<PyTypeError>(py) => {
            let err = error(py, "event checkpoint snapshot is malformed")?;
            err.set_cause(py, Some(e));
            return Err(err);
        }
        result => result?,
    };
    for (field, key, msg) in [
        (
            "checkpoint_id",
            "checkpoint_id",
            "event/checkpoint ID binding differs",
        ),
        (
            "operation_id",
            "operation_id",
            "event/operation ID binding differs",
        ),
        (
            "revision",
            "sequence",
            "event revision/sequence binding differs",
        ),
    ] {
        if !state.getattr(field)?.eq(event.getattr(key)?)? {
            return Err(error(py, msg)?);
        }
    }
    Ok(state)
}

fn checked<'p>(row: &Obj<'p>, joined: bool, digest: &Obj<'p>) -> PyResult<Obj<'p>> {
    let event = event_from(row, joined)?;
    if !digest
        .call1((event.getattr("payload")?,))?
        .eq(event.getattr("payload_sha256")?)?
    {
        return Err(error(
            row.py(),
            "append-only event payload hash differs from its payload",
        )?);
    }
    Ok(event)
}

#[pyfunction]
fn timeline_rebuild<'p>(row: &Obj<'p>) -> PyResult<(Obj<'p>, Dict<'p>)> {
    let digest = row.py().import(API)?.getattr("canonical_sha256")?;
    let state = timeline_restore(&checked(row, false, &digest)?)?;
    let values = timeline_values(&state)?;
    Ok((state, values))
}

#[pyfunction]
fn timeline_history<'p>(rows: &Obj<'p>, joined: bool) -> PyResult<Events<'p>> {
    let py = rows.py();
    let digest = py.import(API)?.getattr("canonical_sha256")?;
    let mut result = Vec::new();
    for row in rows.try_iter()? {
        let row = row?;
        if joined && row.getattr("history_event_id")?.is_none() {
            continue;
        }
        result.push(checked(&row, joined, &digest)?);
    }
    PyTuple::new(py, result)
}

#[pyfunction]
fn timeline_verify<'p>(state: &Obj<'p>, events: &Events<'p>) -> PyResult<()> {
    let py = state.py();
    if events.is_empty() || !state.getattr("revision")?.eq(events.len())? {
        return Err(error(py, MISMATCH)?);
    }
    let mut last = None;
    let mut reversed = false;
    for (index, event) in events.iter().enumerate() {
        if !event.getattr("sequence")?.eq(index + 1)? {
            return Err(error(py, MISMATCH)?);
        }
        let stamp = event.getattr("occurred_at")?;
        if let Some(previous) = last {
            reversed |= stamp.lt(previous)?;
        }
        last = Some(stamp);
    }
    if !timeline_restore(&events.get_item(events.len() - 1)?)?.eq(state)? {
        return Err(error(py, MISMATCH)?);
    }
    if reversed && !timeline_isolation(events)? {
        return Err(error(py, "timeline time moved backwards")?);
    }
    Ok(())
}

#[pyfunction]
fn timeline_recovery(
    current: &Obj<'_>,
    revision: &Obj<'_>,
    fingerprint: &str,
) -> PyResult<(u8, &'static str, &'static str)> {
    if !current.getattr("revision")?.eq(revision)? {
        return Err(PyErr::from_value(current.py().import(API)?.call_method1(
            "CheckpointConflict",
            ("checkpoint revision changed",),
        )?));
    }
    let retries = if current.getattr("last_error_fingerprint")?.eq(fingerprint)? {
        current
            .getattr("retry_count")?
            .extract::<u8>()?
            .saturating_add(1)
            .min(3)
    } else {
        1
    };
    Ok(if retries == 3 {
        (retries, "needs_help", "RECOVERY_NEEDS_HELP")
    } else {
        (retries, "failed", "RECOVERY_FAILED")
    })
}

// Backward timestamps are accepted only behind one durable isolation proof.
// Retain the original payload hash through compaction. Physical erasure may
// remove the original digest but never exempts the tail from verification.
#[pyfunction]
fn timeline_isolation(events: &Events<'_>) -> PyResult<bool> {
    let py = events.py();
    let mut isolated = None;
    for (i, event) in events.iter().enumerate() {
        let kind = event.getattr("event_type")?;
        if kind.eq("MEMORY_RETAIN_CHRONOLOGY_ISOLATED")? {
            if i == 0 || isolated.is_some() {
                return Ok(false);
            }
            isolated = Some(i);
        } else if isolated.is_some()
            && !matches!(
                kind.extract::<String>()?.as_str(),
                "MEMORY_REFLECTION_CLAIMED"
                    | "MEMORY_RETAIN_ERASED"
                    | "MEMORY_RETAIN_RESULT_RECONCILED"
            )
        {
            return Ok(false);
        }
    }
    let Some(index) = isolated else {
        return Ok(false);
    };
    let item = events.get_item(index)?;
    let proof = item.getattr("payload")?.call_method1("get", ("data",))?;
    if !proof.is_instance_of::<PyDict>()
        || !proof
            .call_method1("get", ("contract",))?
            .eq("EvaHistoricalChronologyIsolation/v1")?
    {
        return Ok(false);
    }
    let first = events.get_item(0)?.getattr("payload")?;
    let Ok(first) = first.cast::<PyDict>() else {
        return Ok(false);
    };
    let Some(first) = first.get_item("data")? else {
        return Ok(false);
    };
    let Ok(first) = first.cast::<PyDict>() else {
        return Ok(false);
    };
    let digest = py.import(API)?.getattr("canonical_sha256")?;
    let cut = item.getattr("occurred_at")?;
    let mut previous = cut.clone();
    let records = PyList::empty(py);
    for (i, e) in events.iter().enumerate() {
        let stamp = e.getattr("occurred_at")?;
        if i >= index {
            if stamp.lt(&previous)? {
                return Ok(false);
            }
            previous = stamp;
            continue;
        }
        if stamp.gt(&cut)? {
            return Ok(false);
        }
        let row = PyDict::new(py);
        row.set_item("event_id", e.getattr("event_id")?.str()?)?;
        row.set_item("occurred_at", stamp.call_method1("strftime", (FORMAT,))?)?;
        for key in ["sequence", "event_type", "payload_sha256"] {
            row.set_item(key, e.getattr(key)?)?;
        }
        records.append(row)?;
    }
    let tail = records.get_slice(1, records.len());
    if !proof
        .call_method1("get", ("tail_history_sha256",))?
        .eq(digest.call1((tail,))?)?
    {
        return Ok(false);
    }
    if !first.contains("content_erasure")? {
        if let Some(compaction) = first.get_item("content_compaction")? {
            if let Ok(map) = compaction.cast::<PyDict>() {
                if let Some(hash) = map
                    .get_item("queued_payload_sha256")?
                    .filter(|v| v.is_instance_of::<PyString>())
                {
                    records.get_item(0)?.set_item("payload_sha256", hash)?;
                }
            }
        }
        if !proof
            .call_method1("get", ("source_history_sha256",))?
            .eq(digest.call1((records,))?)?
        {
            return Ok(false);
        }
    }
    Ok(true)
}

// Consume a keyset page directly from the SQLAlchemy result without
// materializing another page of rows or a second history tuple.
#[pyfunction]
fn timeline_group<'p>(rows: &Obj<'p>, groups: &Dict<'p>) -> PyResult<()> {
    let digest = rows.py().import(API)?.getattr("canonical_sha256")?;
    for row in rows.try_iter()? {
        let event = checked(&row?, false, &digest)?;
        groups
            .as_any()
            .get_item(event.getattr("thread_id")?)?
            .cast::<PyList>()?
            .append(event)?;
    }
    Ok(())
}
