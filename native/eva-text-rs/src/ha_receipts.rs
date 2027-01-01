//! Interpret retained HA observations without provider access or execution authority.
use super::ha_completion::Fields;
use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyInt, PyList, PyTuple};

type V<'p> = Bound<'p, PyAny>;
const API: &str = "home_assistant_request";
const INVENTORY: &str = "read_home_assistant_inventory";
const STATES: &str = "/api/states/";

fn rest_get(args: &V<'_>) -> PyResult<bool> {
    Ok(args.text("transport")? == "rest" && args.text("method")? == "GET")
}

fn verified(out: &V<'_>) -> PyResult<bool> {
    Ok(out.text("contract")? == "EvaConversationActionReceipt/v1"
        && out.flag("durable", true)?
        && out.text("status")? == "verified")
}

fn evidence<'p>(out: &V<'p>, observation: &V<'p>) -> PyResult<Option<V<'p>>> {
    let proof = out.field("proof")?;
    if !proof.is_instance_of::<PyDict>() || !observation.is_instance_of::<PyDict>() {
        return Ok(None);
    }
    let item = proof.field("evidence")?;
    Ok(
        (item.is_instance_of::<PyDict>() && item.field("observation")?.eq(observation)?)
            .then_some(item),
    )
}

// Keep the same JSON number and string semantics as the stored Python receipts.
fn decode<'p>(raw: V<'p>) -> PyResult<V<'p>> {
    let py = raw.py();
    match py.import("json")?.call_method1("loads", (raw,)) {
        Err(err)
            if err.is_instance_of::<PyTypeError>(py) || err.is_instance_of::<PyValueError>(py) =>
        {
            Ok(py.None().into_bound(py))
        }
        result => result,
    }
}

fn checkpoint_request(args: &V<'_>) -> PyResult<bool> {
    if args.text("method")? != "GET" {
        return Ok(false);
    }
    match args.text("transport")?.as_str() {
        "rest" => Ok(args.text("path")?.starts_with("/api/")),
        "websocket" => {
            // A GET envelope does not turn a WebSocket mutation into a read.
            let body = decode(args.field("body_json")?)?;
            Ok(body.is_instance_of::<PyDict>()
                && matches!(
                    body.text("type")?.as_str(),
                    "get_states"
                        | "get_config"
                        | "config_entries/get"
                        | "config/area_registry/list"
                        | "config/device_registry/list"
                        | "config/entity_registry/list"
                        | "hacs/repositories/list"
                        | "lovelace/config"
                        | "lovelace/dashboards/list"
                        | "config/entity_registry/get_entries"
                ))
        }
        _ => Ok(false),
    }
}

fn incomplete(item: &V<'_>) -> PyResult<bool> {
    let coverage = item.field("coverage")?;
    Ok(coverage.is_instance_of::<PyDict>() && coverage.flag("complete", false)?)
}

#[pyfunction]
fn ha_receipt_checkpoint<'p>(
    receipt: &V<'p>,
    fields: Vec<String>,
) -> PyResult<Option<(&'static str, Bound<'p, PyDict>)>> {
    let out = receipt.getattr("output")?;
    if !verified(&out)? || out.flag("external_state_verified", true)? {
        return Ok(None);
    }
    let call = receipt.getattr("call")?;
    let key = match call.getattr("name")?.extract::<String>()?.as_str() {
        API if checkpoint_request(&call.getattr("arguments")?)? => "result",
        INVENTORY => "inventory",
        _ => return Ok(None),
    };
    let obs = out.field(key)?;
    if evidence(&out, &obs)?.is_none()
        || obs.flag("external_state_verified", true)?
        || (key == "result" && !obs.flag("success", true)?)
    {
        return Ok(None);
    }
    for reason in ["error", "errors", "selection_error"] {
        if obs.field(reason)?.is_truthy()? {
            return Ok(None);
        }
    }
    if key == "inventory" {
        if incomplete(&obs)? || obs.field("missing")?.is_truthy()? {
            return Ok(None);
        }
        if let Some(rows) = obs.cast::<PyDict>()?.get_item("automations")? {
            for row in rows.try_iter()? {
                let row = row?;
                if !row.is_instance_of::<PyDict>()
                    || row.flag("configuration_read", false)?
                    || incomplete(&row)?
                    || row.field("reason")?.is_truthy()?
                {
                    return Ok(None);
                }
            }
        }
    }
    let metadata = PyDict::new(receipt.py());
    let data = obs.cast::<PyDict>()?;
    for name in fields {
        if let Some(value) = data.get_item(&name)? {
            metadata.set_item(name, value)?;
        }
    }
    Ok(Some((key, metadata)))
}

#[pyfunction]
fn ha_receipt_recoverable(status: &V<'_>, evidence: &V<'_>) -> PyResult<bool> {
    if !evidence.is_instance_of::<PyDict>() || evidence.text("operation_kind")? != "read" {
        return Ok(false);
    }
    match evidence.text("source")?.as_str() {
        "home_assistant_inventory_read_error" => status.eq("failed"),
        "home_assistant_api_read_error" => Ok(status.eq("failed")? || status.eq("timed_out")?),
        _ => Ok(false),
    }
}

#[pyfunction]
fn ha_receipt_observation(
    action: &str,
    args: &V<'_>,
) -> PyResult<(Option<&'static str>, Option<&'static str>)> {
    // Historical sources expose errors too. Only checkpoints require a successful observation.
    Ok(match action {
        INVENTORY => (Some("inventory"), None),
        API if rest_get(args)? => (Some("result"), None),
        _ => (None, Some("only_retained_rest_get_or_inventory")),
    })
}

fn entity(id: &str) -> bool {
    id.split_once('.').is_some_and(|(domain, object)| {
        domain
            .as_bytes()
            .first()
            .is_some_and(u8::is_ascii_lowercase)
            && domain
                .bytes()
                .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'_')
            && !object.is_empty()
            && object
                .bytes()
                .all(|c| c.is_ascii_alphanumeric() || c == b'_')
    })
}

fn read_args<'p>(
    py: Python<'p>,
    path: &str,
    pointer: &str,
    limit: u8,
) -> PyResult<Bound<'p, PyDict>> {
    let out = PyDict::new(py);
    for (key, value) in [
        ("transport", "rest"),
        ("method", "GET"),
        ("path", path),
        ("target_query", ""),
        ("body_json", ""),
        ("response_pointer", pointer),
    ] {
        out.set_item(key, value)?;
    }
    out.set_item("offset", 0)?;
    out.set_item("limit", limit)?;
    Ok(out)
}

#[pyfunction]
fn ha_receipt_state_args<'p>(py: Python<'p>, target: &str) -> PyResult<Bound<'p, PyDict>> {
    if !target.split_once('.').is_some_and(|(domain, id)| {
        matches!(domain, "light" | "switch" | "climate")
            && (1..=140).contains(&id.len())
            && id
                .bytes()
                .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'_')
    }) {
        return Err(PyValueError::new_err("Invalid inventory state target"));
    }
    read_args(py, &format!("{STATES}{target}"), "/state", 1)
}

#[pyfunction]
pub(crate) fn ha_receipt_state_target(args: &V<'_>) -> PyResult<Option<String>> {
    if !rest_get(args)? {
        return Ok(None);
    }
    Ok(args
        .text("path")?
        .strip_prefix(STATES)
        .filter(|id| entity(id))
        .map(str::to_owned))
}

#[pyfunction]
fn ha_receipt_selectors<'p>(
    action: &str,
    args: &V<'p>,
    obs: &V<'p>,
) -> PyResult<Bound<'p, PyTuple>> {
    let py = args.py();
    if !obs.is_instance_of::<PyDict>() {
        return Ok(PyTuple::empty(py));
    }
    let mut ids = Vec::new();
    let page = if action == API
        && rest_get(args)?
        && obs.flag("success", true)?
        && obs.field("http_status")?.eq(200)?
        && !obs.field("selection_error")?.is_truthy()?
    {
        if let Some(id) = ha_receipt_state_target(args)? {
            if id.len() <= 255 {
                ids.push(id);
            }
            None
        } else if args.text("path")? == "/api/states" && obs.flag("truncated", false)? {
            Some(decode(obs.field("response_json")?)?)
        } else {
            None
        }
    } else if action == INVENTORY
        && args.text("section")? == "entities"
        && obs.text("section")? == "entities"
    {
        Some(obs.field("items")?)
    } else {
        None
    };
    if let Some(rows) = page.as_ref().and_then(|v| v.cast::<PyList>().ok()) {
        for row in rows.iter() {
            if !row.is_instance_of::<PyDict>() {
                continue;
            }
            let id = row.text("entity_id")?;
            if id.len() <= 255 && entity(&id) && !ids.contains(&id) {
                ids.push(id);
                if ids.len() == 4 {
                    break;
                }
            }
        }
    }
    let mut result = Vec::with_capacity(ids.len());
    for id in ids {
        let item = PyDict::new(py);
        item.set_item("source", "home_assistant")?;
        item.set_item("event_type", "state_changed")?;
        item.set_item("selector_key", "entity_id")?;
        item.set_item("selector_value", id)?;
        result.push(item);
    }
    PyTuple::new(py, result)
}

#[pyfunction]
fn ha_receipt_dispatch<'p>(
    receipt: &V<'p>,
    exact_path: &V<'p>,
) -> PyResult<Option<Bound<'p, PyDict>>> {
    let out = receipt.getattr("output")?;
    let call = receipt.getattr("call")?;
    if !call.getattr("name")?.eq(API)?
        || !verified(&out)?
        || out.text("operation_kind")? != "invoke"
        || !out.flag("external_state_verified", false)?
    {
        return Ok(None);
    }
    let result = out.field("result")?;
    let Some(proof) = evidence(&out, &result)? else {
        return Ok(None);
    };
    let code = result.field("http_status")?;
    if proof.text("source")? != "home_assistant_api_response"
        || !result.flag("success", true)?
        || result.flag("request_sent", false)?
        || !code.is_exact_instance_of::<PyInt>()
        || code.lt(200)?
        || code.ge(300)?
    {
        return Ok(None);
    }
    let path = exact_path.call1((call.getattr("arguments")?,))?;
    if !path.is_truthy()? {
        return Ok(None);
    }
    read_args(receipt.py(), &path.extract::<String>()?, "", 50).map(Some)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(ha_receipt_checkpoint, m)?)?;
    m.add_function(wrap_pyfunction!(ha_receipt_recoverable, m)?)?;
    m.add_function(wrap_pyfunction!(ha_receipt_observation, m)?)?;
    m.add_function(wrap_pyfunction!(ha_receipt_state_args, m)?)?;
    m.add_function(wrap_pyfunction!(ha_receipt_state_target, m)?)?;
    m.add_function(wrap_pyfunction!(ha_receipt_selectors, m)?)?;
    m.add_function(wrap_pyfunction!(ha_receipt_dispatch, m)?)?;
    Ok(())
}
