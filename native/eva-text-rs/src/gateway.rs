//! Closed, versioned gateway catalogs. Keep JSON decoding and domain constructors
//! in Python so schema validation and immutable configuration digests stay shared.
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyTuple};
use std::collections::HashSet;

type Obj<'p> = Bound<'p, PyAny>;
const CONFIG: &str = "MCP gateway tool configuration is invalid";
const CATALOG: &str = "MCP gateway catalog is invalid";
const ARG: &str = "MCP gateway argument bindings are invalid";
const PROOF: &str = "MCP gateway proof bindings are invalid";
const KIND: &str = "MCP gateway operation kind is invalid";

fn field<'p>(d: &Bound<'p, PyDict>, k: &str, msg: &'static str) -> PyResult<Obj<'p>> {
    d.get_item(k)?.ok_or_else(|| PyRuntimeError::new_err(msg))
}

fn text<'p>(d: &Bound<'p, PyDict>, k: &str, limit: usize) -> PyResult<Obj<'p>> {
    let v = field(d, k, CONFIG)?;
    let s = v.extract::<&str>().map_err(|_| PyRuntimeError::new_err(CONFIG))?;
    if s.len() > limit || s.chars().all(|c| c.is_whitespace() || ('\x1c'..='\x1f').contains(&c)) {
        return Err(PyRuntimeError::new_err(CONFIG));
    }
    Ok(v)
}

fn bindings<'p>(raw: Obj<'p>, constructor: &Obj<'p>, proof: bool, required: bool) -> PyResult<Bound<'p, PyTuple>> {
    let (to, max, msg) = if proof { ("observed_name", 32, PROOF) } else { ("provider_name", 128, ARG) };
    let invalid = || PyRuntimeError::new_err(msg);
    let list = raw.cast::<PyList>().map_err(|_| invalid())?;
    if list.len() > max || (required && list.is_empty()) { return Err(invalid()); }
    let mut result = Vec::with_capacity(list.len());
    for row in list.iter() {
        let d = row.cast::<PyDict>().map_err(|_| invalid())?;
        if d.len() != 2 || !d.contains("argument_name")? || !d.contains(to)? { return Err(invalid()); }
        let pair = (text(d, "argument_name", 80)?, text(d, to, 80)?);
        result.push(constructor.call1(pair).map_err(|e| {
            if e.is_instance_of::<PyValueError>(d.py()) { invalid() } else { e }
        })?);
    }
    PyTuple::new(list.py(), result)
}

#[pyfunction]
fn gateway_catalog<'p>(payload: &Obj<'p>, spec: &Obj<'p>, descriptor: &Obj<'p>,
                        argument: &Obj<'p>, proof: &Obj<'p>) -> PyResult<Bound<'p, PyTuple>> {
    let invalid = || PyRuntimeError::new_err(CATALOG);
    let root = payload.cast::<PyDict>().map_err(|_| invalid())?;
    let contract = field(root, "contract", CATALOG)?;
    let version = match contract.extract::<&str>().ok() {
        Some("EvaMcpGatewayProvider/v1") => 1,
        Some("EvaMcpGatewayProvider/v2") => 2,
        Some("EvaMcpGatewayProvider/v3") => 3,
        Some("EvaMcpGatewayProvider/v4") => 4,
        _ => return Err(invalid()),
    };
    let tools = field(root, "tools", CATALOG)?.cast_into::<PyList>().map_err(|_| invalid())?;
    if root.len() != 2 || !(1..=128).contains(&tools.len()) { return Err(invalid()); }
    let py = payload.py();
    let mut result = Vec::with_capacity(tools.len());
    let mut names = HashSet::with_capacity(tools.len());
    for item in tools.iter() {
        let bad = || PyRuntimeError::new_err(CONFIG);
        let d = item.cast::<PyDict>().map_err(|_| bad())?;
        // All named fields below are mandatory. The exact size forbids extra keys.
        if d.len() != match version { 1 => 11, 2 => 13, _ => 14 } { return Err(bad()); }
        let schema = field(d, "input_schema", CONFIG)?.cast_into::<PyDict>().map_err(|_| bad())?;
        let kind = if version < 3 { "effect".to_owned() } else {
            field(d, "operation_kind", CONFIG)?.extract::<String>().map_err(|_| PyRuntimeError::new_err(KIND))?
        };
        if !matches!(kind.as_str(), "effect" | "read") && !(version == 4 && kind == "invoke") {
            return Err(PyRuntimeError::new_err(KIND));
        }
        let proofs = bindings(field(d, "proof_bindings", CONFIG)?, proof, true, kind == "effect")?;
        let name = text(d, "eva_name", 120)?;
        names.insert(name.extract::<String>()?);
        let desc = descriptor.call1((name, text(d,"description",4096)?, &schema, text(d,"completion_guidance",4096)?))?;
        let (execute, observe) = if version == 1 {
            // McpGatewayToolSpec constructs both v1 identity projections once.
            let props = field(&schema, "properties", ARG)?.cast_into::<PyDict>().map_err(|_| PyRuntimeError::new_err(ARG))?;
            if props.len() > 128 { return Err(PyRuntimeError::new_err(ARG)); }
            for key in props.keys().iter() {
                if key.extract::<&str>()?.len() > 80 { return Err(bad()); }
            }
            (PyTuple::empty(py), PyTuple::empty(py))
        } else {
            (bindings(field(d,"execute_argument_bindings",CONFIG)?, argument, false, false)?,
             bindings(field(d,"observe_argument_bindings",CONFIG)?, argument, false, false)?)
        };
        result.push(spec.call1((desc, text(d,"execute_tool_name",240)?, text(d,"observe_tool_name",240)?,
            text(d,"execute_catalog_name",240)?, text(d,"observe_catalog_name",240)?,
            text(d,"execute_catalog_sha256",64)?, text(d,"observe_catalog_sha256",64)?,
            proofs, &contract, execute, observe, kind))?);
    }
    if result.len() != names.len() {
        return Err(PyRuntimeError::new_err("MCP gateway catalog contains duplicate Eva tools"));
    }
    PyTuple::new(py, result)
}

/// Never include unknown keys, values or descriptions from a rejected request.
#[pyfunction]
fn gateway_field_hint(expected: HashSet<String>, missing: HashSet<String>) -> (Vec<String>, String) {
    let mut safe: Vec<_> = expected.iter().filter(|s| (1..=40).contains(&s.len())
        && !s.as_bytes()[0].is_ascii_digit() && s.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')).collect();
    safe.sort_unstable();
    let mut fields: Vec<_> = safe.iter().filter(|s| missing.contains(s.as_str())).take(12)
        .map(|s| format!("arguments_json.{s}")).collect();
    if fields.is_empty() { fields.push("arguments_json".into()); }
    let names = safe.iter().map(|s| s.as_str()).collect::<Vec<_>>().join(", ");
    let hint = if safe.len() != expected.len() || names.len() > 96 { "Follow the registered schema.".into() }
        else if names.is_empty() { "Exact keys: none".into() } else { format!("Exact keys: {names}") };
    (fields, hint)
}

mod connector_rpc;

pub(super) fn register(m: &Bound<'_,PyModule>) -> PyResult<()> {
    connector_rpc::register(m)?;
    m.add_function(wrap_pyfunction!(gateway_catalog,m)?)?;
    m.add_function(wrap_pyfunction!(gateway_field_hint,m)?)
}
