//! Validate an existing failed public read. This path cannot execute requests.
//! Current authorization and route-specific policy stay with the host adapter.
use super::Obj;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyList};

mod results;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(model_failed_read, m)?)?;
    results::register(m)
}

fn digest(value: &Obj<'_>) -> PyResult<bool> {
    let value = value.str()?.extract::<String>()?;
    Ok(value.len() == 64
        && value
            .bytes()
            .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase()))
}

type Read<'p> = (Obj<'p>, Obj<'p>, Obj<'p>, Obj<'p>);

#[pyfunction]
fn model_failed_read<'p>(
    tool: &Obj<'p>,
    turn: &Obj<'p>,
    events: &Obj<'p>,
    namespace: &Obj<'p>,
    created: &Obj<'p>,
    expected_error: &Obj<'p>,
) -> PyResult<Option<Read<'p>>> {
    const CHAIN: [&str; 3] = ["TOOL_REQUEST_ADMITTED", "TOOL_PREPARED", "RECOVERY_FAILED"];
    let owner = !expected_error.is_none();
    if owner != created.is_none() || events.len()? != CHAIN.len() {
        return Ok(None);
    }
    let py = events.py();
    let hash = py
        .import("eva.contracts.canonical_json")?
        .getattr("canonical_sha256")?;
    let first = events.get_item(0)?;
    let thread = first.getattr("thread_id")?;
    let operation = first
        .getattr("payload")?
        .get_item("checkpoint")?
        .get_item("operation_id")?;
    if owner && !thread.eq(format!("tool:{}", operation.extract::<String>()?))? {
        return Ok(None);
    }
    let mut previous = first.getattr("occurred_at")?;
    let mut data = Vec::with_capacity(CHAIN.len());
    for (i, kind) in CHAIN.iter().enumerate() {
        let event = events.get_item(i)?;
        let payload = event.getattr("payload")?;
        let checkpoint = payload.get_item("checkpoint")?;
        let at = event.getattr("occurred_at")?;
        if !event.getattr("event_type")?.eq(*kind)?
            || !hash.call1((&payload,))?.eq(event.getattr("payload_sha256")?)?
            || !event.getattr("sequence")?.eq(i + 1)?
            || !checkpoint.get_item("revision")?.eq(i + 1)?
            || !checkpoint.get_item("operation_id")?.eq(&operation)?
            || !event.getattr("thread_id")?.eq(&thread)?
            || (!owner && at.gt(created)?)
            || (i > 0 && at.lt(&previous)?)
            || (i == 2 && !checkpoint.get_item("status")?.eq("failed")?)
        {
            return Ok(None);
        }
        previous = at;
        data.push(payload.get_item("data")?);
    }
    let [admit, prepared, failed] = data.as_slice() else {
        return Ok(None);
    };
    let name = tool.getattr("tool_name")?;
    let error = failed.get_item("error_fingerprint")?;
    if !admit.get_item("action_name")?.eq("research_current_options")?
        || !admit
            .get_item("principal_id")?
            .eq(turn.getattr("principal_id")?)?
        || !admit
            .get_item("conversation_id")?
            .eq(turn.getattr("conversation_id")?)?
        || !admit
            .get_item("source_message_id")?
            .eq(turn.getattr("message_id")?)?
        || !admit
            .call_method1("get", ("execution_namespace",))?
            .eq(namespace)?
        || !admit.get_item("request_tool_name")?.eq(&name)?
        || !admit.get_item("request_observation_tool_name")?.eq(&name)?
        || !prepared.get_item("tool_name")?.eq(&name)?
        || !prepared.get_item("observation_tool_name")?.eq(&name)?
        || (owner && !error.eq(expected_error)?)
        || (!owner && !digest(&error)?)
    {
        return Ok(None);
    }

    let arguments = admit.get_item("action_arguments")?;
    if !arguments.contains("options")?
        || !admit.get_item("request_arguments")?.eq(&arguments)?
        || !admit.get_item("request_observation_arguments")?.eq(&arguments)?
        || !prepared.get_item("arguments")?.eq(&arguments)?
        || !prepared.get_item("observation_arguments")?.eq(&arguments)?
    {
        return Ok(None);
    }

    let output = admit.get_item("receipt_output")?;
    let body = output.get_item("provider_request_body")?;
    let body_hash = hash.call1((&body,))?;
    let proof = PyDict::new(py);
    proof.set_item("provider_envelope_sha256", &body_hash)?;
    let web = PyDict::new(py);
    web.set_item("search_context_size", "low")?;
    web.set_item("type", "web_search")?;
    let config = admit.get_item("request_tool_configuration_sha256")?;
    if !output
        .get_item("verification_scope")?
        .eq("research_artifact_only")?
        || !output
            .get_item("external_state_verified")?
            .is(PyBool::new(py, false))
        || !output.get_item("provider_request_body_sha256")?.eq(&body_hash)?
        || !admit.get_item("request_expected_proof")?.eq(&proof)?
        || !prepared.get_item("expected_proof")?.eq(&proof)?
        || !body.get_item("tools")?.eq(PyList::new(py, [web])?)?
        || !body.get_item("store")?.is(PyBool::new(py, false))
        || !prepared.get_item("tool_configuration_sha256")?.eq(&config)?
        || (owner && !config.eq(tool.call_method0("_configuration_sha256")?)?)
        || (!owner && !digest(&config)?)
    {
        return Ok(None);
    }
    for key in ["result", "research_artifact"] {
        if output.contains(key)? || failed.contains(key)? {
            return Ok(None);
        }
    }
    if failed.contains("proof")? || failed.contains("dispatch")? {
        return Ok(None);
    }
    Ok(Some((
        arguments,
        body,
        output.get_item("public_input_checks")?,
        failed.clone(),
    )))
}
