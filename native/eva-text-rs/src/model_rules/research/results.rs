//! Bound source results. Observation is read-only, even for an interrupted dispatch.
use super::Obj;
use crate::prompt_rules::sha256_hex;
use pyo3::{
    prelude::*,
    types::{PyBool, PyDict, PyList},
};

mod citations;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(model_research_dispatch, m)?)?;
    m.add_function(wrap_pyfunction!(model_research_observe, m)?)?;
    citations::register(m)
}

const SCOPE: &str = "research_artifact_only";
type Dict<'p> = Bound<'p, PyDict>;
fn get<'p>(d: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    d.call_method1("get", (key,))
}

fn hash<'p>(value: &Obj<'p>) -> PyResult<Obj<'p>> {
    value
        .py()
        .import("eva.contracts.canonical_json")?
        .call_method1("canonical_sha256", (value,))
}
fn conflict(py: Python<'_>, message: &str) -> PyResult<PyErr> {
    Ok(PyErr::from_value(
        py.import("eva.application.conversation")?
            .call_method1("ConversationConflict", (message,))?,
    ))
}
fn request_hash<'p>(request: &Obj<'p>) -> PyResult<Obj<'p>> {
    let d = PyDict::new(request.py());
    d.set_item("operation_id", request.getattr("operation_id")?)?;
    d.set_item(
        "configuration_sha256",
        request.getattr("tool_configuration_sha256")?,
    )?;
    d.set_item("arguments", request.getattr("arguments")?)?;
    hash(&d)
}

fn valid_content(result: &Obj<'_>, content: &str) -> PyResult<bool> {
    get(result, "content_sha256")?.eq(sha256_hex(content.as_bytes()))
}

fn artifact_output<'p>(arguments: &Obj<'p>, artifact: &Obj<'p>) -> PyResult<Dict<'p>> {
    let py = arguments.py();
    let result = PyDict::new(py);
    for key in [
        "title",
        "question",
        "content",
        "content_sha256",
        "provider",
        "researched_at",
    ] {
        result.set_item(key, artifact.getattr(key)?)?;
    }
    if !artifact
        .getattr("question")?
        .eq(arguments.get_item("question")?)?
        || !artifact
            .getattr("title")?
            .eq(arguments.get_item("title")?)?
        || !valid_content(&result, &artifact.getattr("content")?.extract::<String>()?)?
    {
        return Err(conflict(
            py,
            "research artifact differs from its admitted request",
        )?);
    }
    let sources = PyList::empty(py);
    for item in artifact.getattr("sources")?.try_iter()? {
        let source = item?;
        let row = PyDict::new(py);
        row.set_item("title", source.getattr("title")?)?;
        row.set_item("url", source.getattr("url")?)?;
        sources.append(row)?;
    }
    result.set_item("sources", sources)?;
    result.set_item(
        "model_usage",
        artifact.getattr("usage")?.call_method0("to_wire")?,
    )?;
    result.set_item("verification_scope", SCOPE)?;
    result.set_item(
        "source_coverage",
        if get(arguments, "research_mode")?.eq("topic")? {
            "cited_topic_sources"
        } else {
            "named_options"
        },
    )?;
    result.set_item("semantic_claims_independently_verified", false)?;
    Ok(result)
}

fn fields(failure: bool) -> (&'static str, &'static str) {
    if failure {
        ("research_read_error", "read_error_sha256")
    } else {
        ("research_artifact", "artifact_sha256")
    }
}

#[pyfunction]
fn model_research_dispatch<'p>(
    request: &Obj<'p>,
    artifact: &Obj<'p>,
    failure: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = request.py();
    let failed = !failure.is_none();
    let result = if failed {
        failure.clone()
    } else {
        artifact_output(&request.getattr("arguments")?, artifact)?.into_any()
    };
    let digest = hash(&result)?;
    let details = PyDict::new(py);
    let (key, seal) = fields(failed);
    details.set_item(key, result)?;
    details.set_item(seal, &digest)?;
    details.set_item("request_sha256", request_hash(request)?)?;
    py.import("eva.application.orchestration")?
        .call_method1("ToolDispatchResult", (true, digest, details))
}

fn checked_failure(failure: &Obj<'_>, request: &Obj<'_>) -> PyResult<bool> {
    Ok(failure.len()? == 4
        && failure.contains("model_usage")?
        && get(failure, "code")?.eq("required_source_missing")?
        && request
            .getattr("arguments")?
            .get_item("options")?
            .contains(get(failure, "required_source")?)?
        && get(failure, "provider_completed")?.is(PyBool::new(request.py(), true)))
}

#[pyfunction]
fn model_research_observe<'p>(request: &Obj<'p>, dispatch: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = request.py();
    let observed = py
        .import("eva.application.orchestration")?
        .getattr("ToolProofObservation")?;
    let evidence = PyDict::new(py);
    if dispatch.is_none() {
        let usage = PyDict::new(py);
        usage.set_item("measurement", "unknown")?;
        evidence.set_item("model_usage", usage)?;
        evidence.set_item("outcome", "unknown")?;
        evidence.set_item(
            "reason",
            "Research may have started; automatic replay is disabled.",
        )?;
        return observed.call1(("conflict", PyDict::new(py), evidence));
    }
    let details = dispatch.getattr("details")?;
    let failed = !get(&details, "research_read_error")?.is_none();
    let (key, seal) = fields(failed);
    let result = get(&details, key)?;
    let error = if failed {
        "durable research failure binding differs"
    } else {
        "durable research receipt binding differs"
    };
    if !dispatch.getattr("accepted")?.is_truthy()?
        || !result.is_instance_of::<PyDict>()
        || (failed
            && (!checked_failure(&result, request)?
                || !get(&details, "research_artifact")?.is_none()))
        || !get(&details, "request_sha256")?.eq(request_hash(request)?)?
    {
        return Err(conflict(py, error)?);
    }
    let digest = hash(&result)?;
    if !get(&details, seal)?.eq(&digest)? || !dispatch.getattr("provider_ref")?.eq(&digest)? {
        return Err(conflict(py, error)?);
    }
    evidence.set_item("external_state_verified", false)?;
    if failed {
        let usage = py
            .import("eva.application.conversation")?
            .getattr("ConversationModelUsage")?
            .call_method1("from_wire", (result.get_item("model_usage")?,))?;
        if !usage.getattr("measurement")?.eq("measured")?
            || !usage.getattr("model_attempts")?.eq(1)?
        {
            return Err(conflict(
                py,
                "research failure usage is not one completed response",
            )?);
        }
        evidence.set_item("source", "public_research_source_read_error")?;
        evidence.set_item("operation_kind", "read")?;
        evidence.set_item("provider_completed", true)?;
        evidence.set_item("error", result)?;
        return observed.call1(("conflict", PyDict::new(py), evidence));
    }
    evidence.set_item("observation", result)?;
    evidence.set_item("artifact_sha256", digest)?;
    evidence.set_item("verification_scope", SCOPE)?;
    let proof = py
        .import("builtins")?
        .getattr("dict")?
        .call1((request.getattr("expected_proof")?,))?;
    observed.call1(("verified", proof, evidence))
}
