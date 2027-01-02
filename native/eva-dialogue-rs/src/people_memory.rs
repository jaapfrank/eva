//! Coarse status only. Keep the current database snapshot and its proof cache
//! in the adapter. A deleted source may carry identity and evidence, never text.
use super::Obj;
use pyo3::exceptions::{PyException, PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyString, PyTuple};

const PEOPLE: &str = "eva.adapters.postgres.people_memory_overview";
const OUTBOX: &str = "eva.adapters.postgres.memory_outbox";
const AUDIENCE: &str = "eva.application.memory_audience";
const UTC_SECOND: &str = "%Y-%m-%dT%H:%M:%SZ";

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(people_memory_snapshot, m)?)?;
    m.add_function(wrap_pyfunction!(people_memory_flow, m)?)?;
    m.add_function(wrap_pyfunction!(people_memory_reconciled, m)?)?;
    m.add_function(wrap_pyfunction!(people_memory_timestamp, m)?)?;
    m.add_function(wrap_pyfunction!(people_memory_erased, m)?)
}

#[pyfunction]
fn people_memory_snapshot<'p>(
    owner: &Obj<'p>,
    now: &Obj<'p>,
    hindsight: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = owner.py();
    let utc = py.import("datetime")?.getattr("UTC")?;
    if now.getattr("tzinfo")?.is_none()
        || now.call_method0("utcoffset")?.ne(utc.call_method1("utcoffset", (now,))?)?
    {
        return Err(PyValueError::new_err("people and memory snapshot time must be UTC"));
    }
    if now.getattr("microsecond")?.is_truthy()? {
        return Err(PyValueError::new_err("people and memory snapshot time must use whole seconds"));
    }
    let flow = owner.call_method0("_memory_flow_status")?;
    let fields = PyDict::new(py);
    fields.set_item("memory_flow", flow.get_item(0)?)?;
    fields.set_item("memory_diagnostic", flow.get_item(1)?)?;
    fields.set_item("dynamic_account", owner.call_method0("_safe_dynamic_account")?)?;
    fields.set_item("group_sharing", owner.call_method1("_safe_group_sharing", (now,))?)?;
    fields.set_item("hindsight", hindsight)?;
    py.import(PEOPLE)?.call_method("PeopleMemoryOverview", (), Some(&fields))
}

fn flow<'p>(owner: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = owner.py();
    let timeline = owner.getattr("_timeline")?;
    let filter = PyDict::new(py);
    filter.set_item("thread_prefix", "memory-dream:")?;
    filter.set_item("statuses", ("needs_help",))?;
    filter.set_item("limit", 1)?;
    if timeline.call_method("list_checkpoints", (), Some(&filter))?.is_truthy()? {
        return Ok(("needs_help", py.None()).into_pyobject(py)?.into_any());
    }
    let digest = owner.call_method0("_memory_retain_storage_digest")?;
    let attrs = owner.getattr("__dict__")?.cast_into::<PyDict>()?;
    if !digest.is_none() {
        if let Some(previous) = attrs.get_item("_last_memory_flow_digest")? {
            if previous.eq(&digest)? {
                if let Some(result) = attrs.get_item("_last_memory_flow_result")? {
                    return Ok(result);
                }
            }
        }
    }
    let filter = PyDict::new(py);
    filter.set_item("thread_prefix", "memory-retain:")?;
    let threads = timeline.call_method("iter_threads", (), Some(&filter))?;
    let cache = attrs.call_method1("setdefault", ("_validated_retain_cache", PyDict::new(py)))?;
    let result = py.import("eva_dialogue_rs")?.call_method1("retention_flow", (owner, threads, cache))?;
    if !digest.is_none() && result.get_item(1)?.is_none() {
        attrs.set_item("_last_memory_flow_digest", digest)?;
        attrs.set_item("_last_memory_flow_result", &result)?;
    }
    Ok(result)
}

#[pyfunction]
fn people_memory_flow<'p>(owner: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = owner.py();
    match flow(owner) {
        Err(error) if error.is_instance_of::<PyException>(py) => {
            let timeline_error = py.import("eva.adapters.postgres.operational_timeline")?
                .getattr("OperationalTimelineError")?;
            let chronology = error.value(py).is_instance(&timeline_error)?
                && error.value(py).str()?.as_any().eq("timeline time moved backwards")?;
            let diagnostic = chronology.then_some("historical_timeline_attention");
            Ok(("unavailable", diagnostic).into_pyobject(py)?.into_any())
        }
        result => result,
    }
}

#[pyfunction]
fn people_memory_reconciled<'p>(
    owner: &Obj<'p>,
    state: &Obj<'p>,
    events: &Bound<'p, PyTuple>,
) -> PyResult<bool> {
    if events.len() < 2
        || events.get_item(events.len() - 1)?.getattr("event_type")?.ne("MEMORY_RETAIN_RESULT_RECONCILED")?
    {
        return Ok(false);
    }
    // A verified repair can explain an alert, never establish success.
    let py = owner.py();
    match py.import("eva_dialogue_rs")?.call_method1("retention_timeline", (owner, state, events, true)) {
        Ok(_) => Ok(true),
        Err(error) if error.is_instance_of::<PyException>(py) => Ok(false),
        Err(error) => Err(error),
    }
}

fn status_error(py: Python<'_>, message: &str) -> PyResult<PyErr> {
    Ok(PyErr::from_value(py.import(PEOPLE)?.call_method1("PeopleMemoryOverviewError", (message,))?))
}

fn erased_error(py: Python<'_>, status: bool, message: &'static str) -> PyResult<PyErr> {
    if status {
        status_error(py, message)
    } else {
        Ok(PyRuntimeError::new_err(message))
    }
}

fn checked<'p>(py: Python<'p>, result: PyResult<Obj<'p>>, status: bool) -> PyResult<Obj<'p>> {
    match result {
        Err(error) if status && error.is_instance_of::<PyRuntimeError>(py) => {
            let converted = status_error(py, error.value(py).str()?.to_str()?)?;
            converted.set_cause(py, Some(error));
            Err(converted)
        }
        other => other,
    }
}

fn canonical_time(value: &Obj<'_>, parsed: &Obj<'_>) -> PyResult<()> {
    if parsed.call_method1("strftime", (UTC_SECOND,))?.ne(value)? {
        return Err(status_error(value.py(), "memory status timestamp is not canonical")?);
    }
    Ok(())
}

#[pyfunction]
fn people_memory_timestamp<'p>(value: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = value.py();
    let parsed = checked(py, py.import(OUTBOX)?.call_method1(
        "_parse_utc_second_text", (value, "memory status timestamp is malformed"),
    ), true)?;
    canonical_time(value, &parsed)?;
    Ok(parsed)
}

#[pyfunction]
pub(crate) fn people_memory_erased<'p>(data: &Obj<'p>, status: bool) -> PyResult<Obj<'p>> {
    let py = data.py();
    let native = py.import("eva_dialogue_rs")?;
    let verified = checked(py, native.call_method1("memory_source_erasure", (data,)), status)?;
    let (proof, occurred, erased): (Obj<'p>, Obj<'p>, Obj<'p>) = verified.extract()?;
    if status {
        canonical_time(&data.get_item("occurred_at")?, &occurred)?;
        canonical_time(&proof.get_item("erased_at")?, &erased)?;
    }
    if data.contains("content_compaction")? {
        // The original identity was signed before erasure. Only remove the
        // later marker on a copy, and validate the original compacted proof.
        let original = data.cast::<PyDict>()?.copy()?;
        original.del_item("content_erasure")?;
        let lifecycle = py.import("eva.application.memory_source_lifecycle")?;
        let source = lifecycle.call_method1("compacted_private_memory_source_from_data", (original,))?;
        let compact = source.getattr("content_compaction")?;
        let compacted = lifecycle.call_method1("_utc", (compact.getattr("compacted_at")?,))?;
        if erased.lt(compacted)? {
            return Err(erased_error(py, status, "memory erasure precedes its compaction")?);
        }
        if status {
            return Ok(source);
        }
        return Ok((
            source.getattr("tenant_id")?, source.getattr("installation_id")?,
            source.getattr("document_id")?, source.getattr("principal_id")?,
            source.getattr("audience")?, source.getattr("retention_mode")?,
            compact.getattr("content_sha256")?, compact.getattr("source_payload_sha256")?,
            erased, proof,
        ).into_pyobject(py)?.into_any());
    }

    let principal = data.get_item("principal_id")?;
    let conversation = data.get_item("conversation_id")?;
    let group = conversation.extract::<&str>()?
        .strip_prefix("telegram:")
        .filter(|chat| chat.starts_with('-'));
    let audience = if data.contains("audience")? {
        py.import(AUDIENCE)?.call_method1("memory_audience_from_wire", (data.get_item("audience")?,))?
    } else {
        if group.is_some() {
            return Err(erased_error(py, status, "erased group memory lacks its original audience")?);
        }
        let fields = PyDict::new(py);
        fields.set_item("principal_id", &principal)?;
        py.import(AUDIENCE)?.getattr("MemoryAudience")?.call_method("private_person", (), Some(&fields))?
    };
    if let Some(chat) = group {
        if let Err(error) = native.call_method1("retention_chat", (&audience, chat)) {
            if error.is_instance_of::<PyValueError>(py) {
                return Err(erased_error(py, status, "erased group memory audience differs from chat")?);
            }
            return Err(error);
        }
    }
    let mode = data.call_method1("get", ("retention_mode", "immediate"))?;
    if status && !mode.is_instance_of::<PyString>() {
        return Err(status_error(py, "erased memory source scope is invalid")?);
    }
    let mode = if status { mode } else { mode.str()?.into_any() };
    checked(py, native.call_method1("memory_source_scope", (data, &audience, &mode, occurred)), status)?;

    let tenant = data.get_item("tenant_id")?;
    let installation = data.get_item("installation_id")?;
    let document = data.get_item("document_id")?;
    if status {
        let until = data.call_method1("get", ("retention_until",))?;
        if !until.is_none() {
            people_memory_timestamp(&until)?;
        }
        return py.import(PEOPLE)?.call_method1(
            "_ErasedMemoryStatusSource", (tenant, installation, document, mode, principal, audience),
        );
    }
    Ok((tenant, installation, document, principal, audience, mode, py.None(), py.None(), erased, proof)
        .into_pyobject(py)?.into_any())
}
