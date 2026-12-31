//! Validation of retained connector evidence. No timeline access or external dispatch.
use super::*;
use pyo3::types::{PyBool, PyBytes, PyInt, PyList, PyString};

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(connector_reader_parts, m)?)?;
    m.add_function(wrap_pyfunction!(connector_capture_bytes, m)?)?;
    m.add_function(wrap_pyfunction!(connector_capture_source, m)?)?;
    m.add_function(wrap_pyfunction!(connector_projection, m)?)?;
    m.add_function(wrap_pyfunction!(connector_source_identity, m)?)?;
    m.add_function(wrap_pyfunction!(connector_source_matches, m)?)?;
    m.add_function(wrap_pyfunction!(connector_local_pages, m)?)?;
    m.add_function(wrap_pyfunction!(connector_selection_slot, m)?)?;
    Ok(())
}

fn conflict(py: Python<'_>, message: &'static str) -> PyErr {
    match py
        .import("eva.application.conversation")
        .and_then(|m| m.call_method1("ConversationConflict", (message,)))
    {
        Ok(error) => PyErr::from_value(error),
        Err(error) => error,
    }
}

fn get<'p>(row: &Obj<'p>, field: &str) -> PyResult<Obj<'p>> {
    row.call_method1("get", (field,))
}

fn checksum<'p>(value: &Obj<'p>) -> PyResult<Obj<'p>> {
    value
        .py()
        .import("eva.contracts.canonical_json")?
        .call_method1("canonical_sha256", (value,))
}

#[pyfunction]
fn connector_reader_parts(reader: &Obj<'_>, prefix: &str) -> Option<(String, String)> {
    let value = reader.extract::<&str>().ok()?;
    let (id, digest) = value.strip_prefix(prefix)?.split_once(':')?;
    (crate::valid_sha256(id) && crate::valid_sha256(digest))
        .then(|| (id.to_owned(), digest.to_owned()))
}

fn data<'p>(event: &Obj<'p>) -> PyResult<Obj<'p>> {
    event.getattr("payload")?.get_item("data")
}

#[pyfunction]
fn connector_capture_bytes<'p>(
    events: &Obj<'p>,
    owner: &str,
    identifier: &str,
    limit: usize,
) -> PyResult<(Obj<'p>, Obj<'p>)> {
    let py = events.py();
    let count = events.len()?;
    if count == 0
        || !events
            .get_item(0)?
            .getattr("event_type")?
            .eq("CONNECTOR_CAPTURE_STARTED")?
    {
        return Err(conflict(py, "stored connector result is absent"));
    }
    let binding = data(&events.get_item(0)?)?;
    if !get(&binding, "owner")?.eq(owner)? || !checksum(&binding)?.eq(identifier)? {
        return Err(conflict(
            py,
            "stored connector result owner or request differs",
        ));
    }
    let end = events.get_item(count - 1)?;
    if !end.getattr("event_type")?.eq("CONNECTOR_CAPTURE_SEALED")? {
        return Err(conflict(
            py,
            "connector outcome uncertain; automatic invocation replay refused",
        ));
    }
    let seal = data(&end)?;
    let bad_hash = || conflict(py, "stored connector result hash differs");
    let decode = py.import("base64")?.getattr("b64decode")?;
    let options = PyDict::new(py);
    options.set_item("validate", true)?;
    let parts = PyList::empty(py);
    let mut length = 0;
    for position in 1..count - 1 {
        let event = events.get_item(position)?;
        let chunk = data(&event)?;
        if !event.getattr("event_type")?.eq("CONNECTOR_CAPTURE_CHUNK")?
            || !get(&chunk, "index")?.eq(position - 1)?
        {
            return Err(conflict(py, "stored connector result chunks differ"));
        }
        let decoded = decode.call((chunk.get_item("bytes")?,), Some(&options))?;
        length += decoded.len()?;
        if length > limit {
            return Err(bad_hash());
        }
        parts.append(decoded)?;
    }
    if !get(&seal, "length")?.eq(length)? {
        return Err(bad_hash());
    }
    let raw = PyBytes::new(py, b"").call_method1("join", (parts,))?;
    let digest = py
        .import("hashlib")?
        .call_method1("sha256", (&raw,))?
        .call_method0("hexdigest")?;
    if !digest.eq(get(&seal, "sha256")?)? {
        return Err(bad_hash());
    }
    Ok((raw, digest))
}

// Both persisted source bindings and ancestor views use the exact same closed fields.
#[pyfunction]
fn connector_source_identity(source: &Obj<'_>) -> PyResult<bool> {
    let Ok(row) = source.cast::<PyDict>() else {
        return Ok(false);
    };
    let keys = [
        "thread_id",
        "call_id",
        "step_index",
        "observation_key",
        "receipt_sha256",
        "proof_sha256",
        "source_ingress_sha256",
    ];
    if row.len() != keys.len() {
        return Ok(false);
    }
    for key in keys {
        if !row.contains(key)? {
            return Ok(false);
        }
    }
    let step = source.get_item("step_index")?;
    let observation = source.get_item("observation_key")?;
    Ok(step.is_exact_instance_of::<PyInt>()
        && step.ge(0)?
        && matches!(
            observation.extract::<&str>(),
            Ok("action_body" | "inventory" | "result")
        )
        && source
            .get_item("source_ingress_sha256")?
            .extract::<&str>()
            .is_ok_and(crate::valid_sha256))
}

#[pyfunction]
fn connector_source_matches(source: &Obj<'_>, receipt: &Obj<'_>) -> PyResult<bool> {
    let output = receipt.getattr("output")?;
    let key = source.get_item("observation_key")?;
    let proof = get(&output, "proof")?;
    if !source
        .get_item("call_id")?
        .eq(receipt.getattr("call")?.getattr("call_id")?)?
        || !source.get_item("receipt_sha256")?.eq(checksum(&output)?)?
        || !source.get_item("proof_sha256")?.eq(checksum(&proof)?)?
    {
        return Ok(false);
    }
    if key.eq("action_body")? {
        return get(&output, "status")?.eq("verified");
    }
    if !proof.is_instance_of::<PyDict>() || !(key.eq("result")? || key.eq("inventory")?) {
        return Ok(false);
    }
    let evidence = get(&proof, "evidence")?;
    let observation = output.call_method1("get", (key,))?;
    Ok(observation.is_instance_of::<PyDict>()
        && evidence.is_instance_of::<PyDict>()
        && get(&evidence, "observation")?.eq(observation)?)
}

fn local(row: &Obj<'_>) -> PyResult<bool> {
    Ok(row.is_instance_of::<PyDict>()
        && get(row, "external_state_verified")?.is(PyBool::new(row.py(), false)))
}

#[pyfunction]
fn connector_local_pages(output: &Obj<'_>, digest: &str) -> PyResult<bool> {
    const PAGE: &str = "EvaStoredConnectorPage/v1";
    let result = get(output, "result")?;
    if !local(output)? || !local(&result)? || !get(&result, "sha256")?.eq(digest)? {
        return Ok(false);
    }
    let contract = get(&result, "contract")?;
    let pages = if contract.eq(PAGE)? {
        PyList::new(output.py(), [result])?
    } else if contract.eq("EvaStoredConnectorPages/v1")? {
        let Ok(rows) = get(&result, "pages")?.cast_into::<PyList>() else {
            return Ok(false);
        };
        rows
    } else {
        return Ok(false);
    };
    if !(1..=8).contains(&pages.len()) {
        return Ok(false);
    }
    let mut total = 0;
    for page in pages.iter() {
        if !local(&page)?
            || !get(&page, "contract")?.eq(PAGE)?
            || !get(&page, "sha256")?.eq(digest)?
        {
            return Ok(false);
        }
        let text = get(&page, "text")?;
        let offset = get(&page, "offset")?;
        let next = get(&page, "next_offset")?;
        if !text.is_instance_of::<PyString>()
            || !offset.is_exact_instance_of::<PyInt>()
            || !next.is_exact_instance_of::<PyInt>()
            || !next.eq(offset.add(text.len()?)?)?
        {
            return Ok(false);
        }
        total += text.len()?;
        if total > 8192 {
            return Ok(false);
        }
    }
    Ok(true)
}

#[pyfunction]
fn connector_selection_slot(
    row: &Obj<'_>,
    owner: &str,
    threads: &Obj<'_>,
    prefix: &str,
) -> PyResult<()> {
    let py = row.py();
    let api = py.import("eva.application.connector_receipts")?;
    let action = api.getattr("CONNECTOR_ACTION_NAME")?;
    let data = row.get_item("payload")?.get_item("data")?;
    let thread = row.get_item("thread_id")?;
    let operation = row.get_item("operation_id")?;
    let step = get(&data, "step_index")?;
    let call_id = get(&data, "action_call_id")?;
    let arguments = get(&data, "action_arguments")?;
    if !step.is_exact_instance_of::<PyInt>()
        || !threads.call_method1("get", (&thread,))?.eq(step)?
        || !get(&data, "owner")?.eq(owner)?
        || !get(&data, "action_name")?.eq(&action)?
        || !call_id.is_instance_of::<PyString>()
        || !arguments.is_instance_of::<PyDict>()
        || !operation.eq(thread.call_method1("removeprefix", ("tool:",))?)?
        || !row.get_item("current_operation")?.eq(operation)?
    {
        return Err(conflict(py, "stored selection slot binding differs"));
    }
    let call = api.call_method1("ConversationActionCall", (call_id, action, arguments))?;
    let reader = api
        .call_method1("parse_connector_arguments", (call,))?
        .get_item(0)?;
    if !reader.call_method1("startswith", (prefix,))?.is_truthy()? {
        return Err(conflict(py, "stored selection reader differs"));
    }
    let revision = row.get_item("revision")?;
    let phase = row.get_item("phase")?;
    let status = row.get_item("status")?;
    // Admitted slots stay occupied. Their recovery is owned by pending() on the host.
    if revision.eq(1)? && phase.eq("selection_admitted")? && status.eq("active")? {
        return Ok(());
    }
    let final_payload = row.get_item("final_payload")?;
    if !revision.eq(2)?
        || !phase.eq("selection_completed")?
        || !status.eq("completed")?
        || !row
            .get_item("final_type")?
            .eq("CONNECTOR_SELECTION_COMPLETED")?
        || !final_payload.is_instance_of::<PyDict>()
        || !checksum(&final_payload)?.eq(py
            .import("builtins")?
            .call_method1("bytes", (row.get_item("final_sha256")?,))?
            .call_method0("hex")?)?
    {
        return Err(conflict(py, "stored selection completion differs"));
    }
    let output = get(&final_payload.get_item("data")?, "receipt_output")?;
    if !local(&output)?
        || !get(&output, "source")?.eq("stored_connector_result")?
        || !(get(&output, "status")?.eq("verified")?
            || get(&output, "status")?.eq("selection_invalid")?)
    {
        return Err(conflict(py, "stored selection receipt differs"));
    }
    if get(&output, "status")?.eq("verified")? && !local(&get(&output, "result")?)? {
        return Err(conflict(py, "stored selection lacks a local page"));
    }
    Ok(())
}

// The writer supplies hashes already checked against retained bytes. The
// reader omits source and derives its expectation from the original receipt.
#[pyfunction]
fn connector_projection<'p>(
    output: &Obj<'p>,
    key: &str,
    manifest: &Obj<'p>,
    source: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let py = output.py();
    if !matches!(key, "result" | "inventory") {
        return Err(conflict(py, "retained read source is malformed"));
    }
    let proof = output.get_item("proof")?;
    let (receipt_hash, proof_hash) = if source.is_none() {
        (checksum(output)?, checksum(&proof)?)
    } else {
        (
            source.get_item("receipt_sha256")?,
            source.get_item("proof_sha256")?,
        )
    };
    let reference = PyDict::new(py);
    reference.set_item("model_view_reference", format!("/{key}"))?;
    reference.set_item("observation_sha256", checksum(&output.get_item(key)?)?)?;
    reference.set_item("durable_proof_sha256", &proof_hash)?;
    let metadata = PyDict::new(py);
    metadata.set_item("contract", "EvaRetainedActionModelView/v1")?;
    metadata.set_item("source_receipt_sha256", receipt_hash)?;
    metadata.set_item("source_proof_sha256", proof_hash)?;
    metadata.set_item("observation_key", key)?;
    let evidence = proof.get_item("evidence")?.cast::<PyDict>()?.copy()?;
    evidence.set_item("observation", reference)?;
    let proof = proof.cast::<PyDict>()?.copy()?;
    proof.set_item("evidence", evidence)?;
    let view = output.cast::<PyDict>()?.copy()?;
    view.set_item(key, manifest)?;
    view.set_item("proof", proof)?;
    view.set_item("model_projection", metadata)?;
    Ok(view)
}

#[pyfunction]
fn connector_capture_source<'p>(
    receipt: &Obj<'p>,
    thread: &Obj<'p>,
    step: &Obj<'p>,
    key: &str,
    ingress: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let py = receipt.py();
    let output = receipt.getattr("output")?;
    let proof = if key == "action_body" {
        get(&output, "proof")?
    } else {
        output.get_item("proof")?
    };
    let d = PyDict::new(py);
    d.set_item("thread_id", thread)?;
    d.set_item("call_id", receipt.getattr("call")?.getattr("call_id")?)?;
    d.set_item("step_index", step)?;
    d.set_item("observation_key", key)?;
    d.set_item("receipt_sha256", checksum(&output)?)?;
    d.set_item("proof_sha256", checksum(&proof)?)?;
    d.set_item("source_ingress_sha256", checksum(ingress)?)?;
    Ok(d)
}
