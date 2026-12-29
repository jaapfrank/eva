//! Scope and chronology checks shared by the durable outbox and the people view.
//! The caller owns transactions, canonical serialization and typed contracts.
use super::Obj;
use pyo3::exceptions::PyRuntimeError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyInt, PyList, PyString};
use std::collections::HashSet;
mod chronology;
mod recall;
mod retention;
const HINDSIGHT: &str = "eva.adapters.projection.hindsight";
const OUTBOX: &str = "eva.adapters.postgres.memory_outbox";
const DATE: &str = "%Y-%m-%dT%H:%M:%SZ";

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(memory_event_parts, m)?)?;
    m.add_function(wrap_pyfunction!(memory_dream_members, m)?)?;
    m.add_function(wrap_pyfunction!(memory_document_fields, m)?)?;
    m.add_function(wrap_pyfunction!(memory_source_erasure, m)?)?;
    m.add_function(wrap_pyfunction!(memory_source_scope, m)?)?;
    chronology::register(m)?;
    recall::register(m)?;
    retention::register(m)
}

fn require(condition: bool, message: &'static str) -> PyResult<()> {
    if condition {
        Ok(())
    } else {
        Err(PyRuntimeError::new_err(message))
    }
}

fn fields(data: &Obj<'_>, required: &[&str], optional: &[&str]) -> PyResult<bool> {
    if !data.is_instance_of::<PyDict>()
        || data.len()? < required.len()
        || data.len()? > required.len() + optional.len()
    {
        return Ok(false);
    }
    for &key in required {
        if !data.contains(key)? {
            return Ok(false);
        }
    }
    if data.len()? > required.len() {
        for key in data.try_iter()? {
            let key = key?;
            let Ok(key) = key.extract::<&str>() else { return Ok(false) };
            if !required.contains(&key) && !optional.contains(&key) {
                return Ok(false);
            }
        }
    }
    Ok(true)
}

fn exact(data: &Obj<'_>, required: &[&str]) -> PyResult<bool> {
    fields(data, required, &[])
}
fn hash(value: &Obj<'_>) -> bool {
    value.extract::<&str>().is_ok_and(|s| s.len() == 64 && s.bytes().all(|c| matches!(c,b'0'..=b'9'|b'a'..=b'f')))
}
fn text(value: &Obj<'_>) -> bool {
    value.extract::<&str>().is_ok_and(|s| !s.trim().is_empty())
}
fn sha<'p>(value: &Obj<'p>) -> PyResult<Obj<'p>> {
    value
        .py()
        .import("hashlib")?
        .call_method1("sha256", (value.call_method0("encode")?,))?
        .call_method0("hexdigest")
}
fn canonical<'p>(value: &Obj<'p>) -> PyResult<Obj<'p>> {
    value.py().import(OUTBOX)?.call_method1("canonical_sha256", (value,))
}
fn count(value: &Obj<'_>, min: i32, max: i32) -> PyResult<bool> {
    Ok(value.is_exact_instance_of::<PyInt>() && value.ge(min)? && value.le(max)?)
}

#[pyfunction]
fn memory_event_parts<'p>(
    event: &Obj<'p>,
    error: &Obj<'p>,
    source: &str,
    historical: bool,
) -> PyResult<(Obj<'p>, Obj<'p>)> {
    let fail = |suffix: &str| -> PyResult<(Obj<'p>, Obj<'p>)> {
        Err(PyErr::from_value(error.call1((format!("{source} event {suffix}"),))?))
    };
    let payload = event.getattr("payload")?;
    if !exact(&payload, &["checkpoint", "data"])? {
        return fail("payload is malformed");
    }
    let cp = payload.get_item("checkpoint")?;
    let data = payload.get_item("data")?;
    if !cp.is_instance_of::<PyDict>() || !data.is_instance_of::<PyDict>() {
        return fail("payload is malformed");
    }
    if !exact(
        &cp,
        &[
            "checkpoint_id",
            "deadline",
            "last_error_fingerprint",
            "operation_id",
            "phase",
            "retry_count",
            "revision",
            "status",
            "updated_at",
        ],
    )? {
        return fail("checkpoint is malformed");
    }
    if cp.get_item("checkpoint_id")?.ne(event.getattr("checkpoint_id")?)?
        || cp.get_item("operation_id")?.ne(event.getattr("operation_id")?)?
        || cp.get_item("revision")?.ne(event.getattr("sequence")?)?
        || cp.get_item("updated_at")?.ne(event.getattr("occurred_at")?.call_method1("strftime", (DATE,))?)?
        || !cp.get_item("deadline")?.is_none()
    {
        return fail("checkpoint differs");
    }
    if historical {
        let fp = cp.get_item("last_error_fingerprint")?;
        if !count(&cp.get_item("retry_count")?, 0, 3)? || (!fp.is_none() && !hash(&fp)) {
            return fail("checkpoint differs");
        }
    }
    Ok((cp, data))
}

#[pyfunction]
fn memory_dream_members<'p>(data: &Obj<'p>, thread_id: &Obj<'p>) -> PyResult<Obj<'p>> {
    require(
        exact(data, &["contract", "members"])?
            && data.get_item("contract")?.eq("EvaDreamMemoryBatch/v1")?
            && data.get_item("members")?.is_instance_of::<PyList>()
            && (1..=32).contains(&data.get_item("members")?.len()?)
            && thread_id.eq(format!("memory-dream:{}", canonical(data)?))?,
        "dream batch manifest differs",
    )?;
    let members = data.get_item("members")?;
    let mut ids = HashSet::new();
    for member in members.try_iter()? {
        let item = member?;
        require(
            exact(&item, &["document_id", "source_payload_sha256"])?
                && item.get_item("document_id")?.is_instance_of::<PyString>()
                && hash(&item.get_item("source_payload_sha256")?),
            "dream batch source binding is invalid",
        )?;
        ids.insert(item.get_item("document_id")?.extract::<String>()?);
    }
    require(ids.len() == members.len()?, "dream batch contains duplicate sources")?;
    Ok(members)
}

const SOURCE: &[&str] = &[
    "conversation_id",
    "document_id",
    "evidence_ref",
    "installation_id",
    "kind",
    "occurred_at",
    "principal_id",
    "privacy_class",
    "source_ref",
    "tenant_id",
    "trust",
];
fn source_fields(data: &Obj<'_>, erased: bool) -> PyResult<bool> {
    let optional = if erased {
        &["content_erasure", "audience", "project_id", "retention_until", "retention_mode", "content_compaction"][..]
    } else {
        &["content", "audience", "project_id", "retention_until", "retention_mode"][..]
    };
    if !fields(data, SOURCE, optional)?
        || !data.contains(optional[0])?
        || data.get_item("kind")?.ne("hindsight_memory_document")?
    {
        return Ok(false);
    }
    for &key in SOURCE {
        let value = data.get_item(key)?;
        if !value.is_instance_of::<PyString>() || (erased && value.len()? == 0) {
            return Ok(false);
        }
    }
    if !erased {
        for &key in optional {
            if key != "audience" && data.contains(key)? && !data.get_item(key)?.is_instance_of::<PyString>() {
                return Ok(false);
            }
        }
    }
    Ok(true)
}

#[pyfunction]
fn memory_document_fields<'p>(data: &Obj<'p>) -> PyResult<Bound<'p, PyDict>> {
    require(
        data.is_instance_of::<PyDict>() && data.call_method1("get", ("kind",))?.eq("hindsight_memory_document")?,
        "durable memory outbox document is malformed",
    )?;
    require(source_fields(data, false)?, "durable memory outbox document fields are malformed")?;
    let params = data.cast::<PyDict>()?.copy()?;
    params.del_item("kind")?;
    if data.call_method1("get", ("audience",))?.is_none() {
        require(
            !data.get_item("conversation_id")?.extract::<&str>()?.starts_with("telegram:-"),
            "legacy Telegram group memory lacks an audience",
        )?;
    }
    Ok(params)
}

#[pyfunction]
fn memory_source_erasure<'p>(data: &Obj<'p>) -> PyResult<(Obj<'p>, Obj<'p>, Obj<'p>)> {
    require(source_fields(data, true)?, "erased memory source metadata is malformed")?;
    let proof = data.get_item("content_erasure")?;
    require(
        exact(
            &proof,
            &["contract", "erased_at", "message_sha256", "operation_sha256", "principal_sha256", "status"],
        )? && proof.get_item("contract")?.eq("EvaConversationContentErasure/v1")?
            && proof.get_item("status")?.eq("erased")?
            && hash(&proof.get_item("operation_sha256")?)
            && proof.get_item("message_sha256")?.eq(sha(&data.get_item("source_ref")?)?)?
            && proof.get_item("principal_sha256")?.eq(sha(&data.get_item("principal_id")?)?)?,
        "erased memory source proof differs",
    )?;
    let parse = data.py().import(OUTBOX)?.getattr("_parse_utc_second_text")?;
    let err = "erased memory source time is malformed";
    let occurred = parse.call1((data.get_item("occurred_at")?, err))?;
    let erased = parse.call1((proof.get_item("erased_at")?, err))?;
    require(erased.ge(&occurred)?, "memory erasure precedes its source")?;
    Ok((proof, occurred, erased))
}

#[pyfunction]
fn memory_source_scope(data: &Obj<'_>, audience: &Obj<'_>, mode: &str, occurred: &Obj<'_>) -> PyResult<()> {
    let trust = data.get_item("trust")?;
    let project = data.call_method1("get", ("project_id",))?;
    require(
        audience.getattr("principal_id")?.eq(data.get_item("principal_id")?)?
            && matches!(mode, "dream" | "immediate")
            && matches!(
                data.get_item("privacy_class")?.extract::<&str>()?,
                "public" | "internal" | "confidential" | "restricted"
            )
            && matches!(
                trust.extract::<&str>()?,
                "direct_user"
                    | "verified_external"
                    | "host_policy"
                    | "model_inference_unconfirmed"
                    | "legacy_unverified"
            ),
        "erased memory source scope is invalid",
    )?;
    require(
        project.is_none() || (text(&project) && project.len()? <= 200),
        "erased memory source project is invalid",
    )?;
    let until = data.call_method1("get", ("retention_until",))?;
    if !until.is_none() {
        let end = data
            .py()
            .import(OUTBOX)?
            .call_method1("_parse_utc_second_text", (until, "erased memory retention time is malformed"))?;
        require(end.ge(occurred)?, "erased memory retention precedes its source")?;
    }
    let conv = data.get_item("conversation_id")?;
    let kind = audience.getattr("kind")?;
    if mode == "dream" {
        require(
            kind.eq("private_person")?
                && trust.eq("direct_user")?
                && project.is_none()
                && data
                    .get_item("document_id")?
                    .eq(format!("{conv}:exchange:{}", data.get_item("source_ref")?))?,
            "erased dream source scope is invalid",
        )?;
    }
    if kind.eq("household")? {
        let prefix = format!("household:{}:conversation:", audience.getattr("household_id")?);
        let err = "erased household source has cross-scope provenance";
        require(
            conv.extract::<&str>()?.strip_prefix(&prefix).is_some_and(|s| !s.is_empty()) && project.is_none(),
            err,
        )?;
        let key_prefix = format!("{conv}:");
        for key in ["document_id", "source_ref", "evidence_ref"] {
            require(data.get_item(key)?.extract::<&str>()?.starts_with(&key_prefix), err)?;
        }
    }
    Ok(())
}

fn reject<T>(py: Python<'_>, kind: &str, message: &str) -> PyResult<T> {
    Err(PyErr::from_value(py.import(HINDSIGHT)?.call_method1(kind, (message,))?))
}
fn scope_error<T>(py: Python<'_>, message: &str) -> PyResult<T> {
    reject(py, "HindsightMemoryScopeError", message)
}
fn protocol<T>(py: Python<'_>, message: &str) -> PyResult<T> {
    reject(py, "HindsightProjectionProtocolError", message)
}
fn get<'p>(row: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    row.call_method1("get", (key,))
}
