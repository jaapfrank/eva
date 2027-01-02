//! Only a bound, single-resource read may replace a failed observation.
use super::{flag, recovery, Obj, ReadSource, Recovery};
use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;
use pyo3::types::{PyDict, PyInt, PyList, PyTuple};

pub(super) const API: &str = "home_assistant_request";
pub(super) const INVENTORY: &str = "read_home_assistant_inventory";
pub(super) const STATE: &str = "read_home_assistant_state";
const DISCOVER: &str = "discover_connector_tools";

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(requires_read_grant, m)?)?;
    m.add_function(wrap_pyfunction!(state_read_target, m)?)?;
    m.add_function(wrap_pyfunction!(failed_state_target, m)?)?;
    m.add_function(wrap_pyfunction!(failed_inventory_target, m)?)?;
    m.add_function(wrap_pyfunction!(alternative_read, m)?)?;
    m.add_function(wrap_pyfunction!(verification_read, m)?)
}

#[pyfunction]
pub(crate) fn requires_read_grant(receipt: &Obj<'_>) -> PyResult<bool> {
    let output = receipt.getattr("output")?;
    if flag(&field!(&output, "recoverable_read_error")?) == Some(true) {
        return Ok(true);
    }
    let result = field!(&output, "result")?;
    Ok(receipt.getattr("call")?.getattr("name")?.eq(API)?
        && result.is_instance_of::<PyDict>() && flag(&field!(&result, "success")?) == Some(false))
}

// Cache only Python's importer. Module replacement, optional provider
// removal, and the current policy's exceptions remain observable.
fn module<'p>(py: Python<'p>, name: &str) -> PyResult<Obj<'p>> {
    static IMPORT: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
    IMPORT.import(py, "importlib", "import_module")?.call1((name,))
}

fn policy<'p>(py: Python<'p>, name: &str) -> PyResult<Obj<'p>> {
    module(py, "eva.providers.receipt_policies")?.call_method1(pyo3::intern!(py, "receipt_policy"), (name,))
}

pub(super) fn state_target<'p>(args: &Obj<'p>, provider: &mut Option<Obj<'p>>) -> PyResult<Option<String>> {
    let py = args.py();
    let policy = match provider {
        Some(current) => current,
        None => provider.insert(policy(py, API)?),
    };
    if policy.is_none() {
        return Ok(None);
    }
    policy.call_method1(pyo3::intern!(py, "state_read_target"), (args,))?.extract()
}

#[pyfunction]
fn state_read_target(receipt: &Obj<'_>) -> PyResult<Option<String>> {
    let call = receipt.getattr("call")?;
    if !call.getattr("name")?.eq(API)? {
        return Ok(None);
    }
    state_target(&call.getattr("arguments")?, &mut None)
}

fn entity(target: &str, sensor: bool) -> bool {
    target.split_once('.').is_some_and(|(domain, id)| {
        (matches!(domain, "light" | "switch" | "climate") || sensor && domain == "sensor")
            && (1..=140).contains(&id.len())
            && id.bytes().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'_')
    })
}

fn bounded(args: &Obj<'_>, maximum: u16, optional: bool) -> PyResult<bool> {
    let offset = field!(args, "offset")?;
    if !offset.is_exact_instance_of::<PyInt>() || !offset.eq(0)? {
        return Ok(false);
    }
    let limit = field!(args, "limit")?;
    Ok((optional && !args.contains("limit")?) || (limit.is_exact_instance_of::<PyInt>()
        && limit.ge(1)? && limit.le(maximum)?))
}

// A verified HTTP exchange can still be a failed read.
fn failed_exchange(output: &Obj<'_>) -> PyResult<bool> {
    let py = output.py();
    if !field!(output, "status")?.eq(pyo3::intern!(py, "verified"))? {
        return Ok(false);
    }
    let result = field!(output, "result")?;
    if !result.is_instance_of::<PyDict>() || flag(&field!(&result, "success")?) != Some(false)
        || (result.contains("request_sent")? && flag(&field!(&result, "request_sent")?) != Some(true))
    {
        return Ok(false);
    }
    let codes = PyTuple::new(py, [404, 408, 500, 502, 503, 504])?;
    codes.contains(field!(&result, "http_status")?)
}

pub(super) fn failed_state<'p>(
    call: &Obj<'p>, output: &Obj<'p>, context: Option<Recovery>, provider: &mut Option<Obj<'p>>,
) -> PyResult<Option<String>> {
    if context != Some(Recovery::Read(ReadSource::Api)) && !failed_exchange(output)? {
        return Ok(None);
    }
    let py = call.py();
    let args = call.getattr(pyo3::intern!(py, "arguments"))?;
    let pointer = field!(&args, "response_pointer")?;
    let query = pyo3::intern!(py, "target_query");
    let empty = pyo3::intern!(py, "");
    if args.len()? != 7 + usize::from(args.contains(query)?)
        || !field!(&args, "transport")?.eq(pyo3::intern!(py, "rest"))?
        || !field!(&args, "method")?.eq(pyo3::intern!(py, "GET"))?
        || !field!(&args, "body_json")?.eq(empty)? || !args.contains(pyo3::intern!(py, "path"))?
        || !args.call_method1(pyo3::intern!(py, "get"), (query, empty))?.eq(empty)?
        || !(pointer.eq(empty)? || pointer.eq(pyo3::intern!(py, "/state"))?) || !bounded(&args, 50, false)?
    {
        return Ok(None);
    }
    Ok(state_target(&args, provider)?.filter(|id| entity(id, true)))
}

#[pyfunction]
fn failed_state_target(receipt: &Obj<'_>) -> PyResult<Option<String>> {
    let call = receipt.getattr("call")?;
    if !call.getattr("name")?.eq(API)? {
        return Ok(None);
    }
    let output = receipt.getattr("output")?;
    let context = recovery(receipt, API, &call, &output)?;
    failed_state(&call, &output, context, &mut None)
}

fn inventory_selector<'p>(py: Python<'p>, target: &str) -> PyResult<Bound<'p, PyDict>> {
    let args = PyDict::new(py);
    args.set_item("section", "entities")?;
    args.set_item("domain", target.split_once('.').map_or("", |(domain, _)| domain))?;
    args.set_item("query", format!("entity_id={target}"))?;
    args.set_item("fields", PyList::new(py, ["entity_id", "state"])?)?;
    args.set_item("area_id", "")?;
    args.set_item("offset", 0)?;
    args.set_item("snapshot_sha256", "")?;
    args.set_item("automation_ids", PyList::empty(py))?;
    Ok(args)
}

#[pyfunction]
fn failed_inventory_target(receipt: &Obj<'_>) -> PyResult<Option<String>> {
    let call = receipt.getattr("call")?;
    if !call.getattr("name")?.eq(INVENTORY)?
        || recovery(receipt, INVENTORY, &call, &receipt.getattr("output")?)?
            != Some(Recovery::Read(ReadSource::Inventory))
    {
        return Ok(None);
    }
    failed_inventory(&call)
}

pub(super) fn failed_inventory(call: &Obj<'_>) -> PyResult<Option<String>> {
    let args = call.getattr("arguments")?;
    let query = field!(&args, "query")?;
    // Inventory does not grant access to raw sensor readings.
    let Some(target) = query.extract::<&str>().ok().and_then(|s| s.strip_prefix("entity_id="))
        .filter(|id| entity(id, false)) else { return Ok(None) };
    if !bounded(&args, 200, true)? {
        return Ok(None);
    }
    let expected = inventory_selector(call.py(), target)?;
    if args.contains("limit")? {
        expected.set_item("limit", args.get_item("limit")?)?;
    }
    Ok(args.eq(expected)?.then(|| target.to_owned()))
}

// Only an inventory-to-REST fallback carries a target which also has
// to be absent from all earlier reads, even with other argument shapes.
type Selection<'p> = (&'static str, Obj<'p>, Option<String>);

fn choice<'p>(
    row: &Obj<'p>, call: &Obj<'p>, available: &Obj<'p>, provider: &mut Option<Obj<'p>>,
) -> PyResult<Option<Selection<'p>>> {
    let py = row.py();
    let name = call.getattr(pyo3::intern!(py, "name"))?;
    let name = name.extract::<&str>()?;
    if !matches!(name, API | INVENTORY | "use_connector_tool") {
        return Ok(None);
    }
    let out = row.getattr(pyo3::intern!(py, "output"))?;
    let context = recovery(row, name, call, &out)?;
    let selected = match name {
        API => {
            let Some(target) = failed_state(call, &out, context, provider)? else { return Ok(None) };
            let args = inventory_selector(py, &target)?;
            args.set_item("limit", 1)?;
            (INVENTORY, args.into_any(), None)
        }
        INVENTORY if context == Some(Recovery::Read(ReadSource::Inventory)) => {
            let Some(target) = failed_inventory(call)? else { return Ok(None) };
            let domain = target.split_once('.').map_or("", |(domain, _)| domain);
            if matches!(domain, "light" | "switch") && available.contains(STATE)? {
                let args = PyDict::new(py);
                args.set_item("target", &target)?;
                args.set_item("entity_kind", domain)?;
                (STATE, args.into_any(), None)
            } else {
                let provider = provider.insert(policy(py, API)?);
                if provider.is_none() {
                    return Ok(None);
                }
                (API, provider.call_method1("state_read_arguments", (&target,))?, Some(target))
            }
        }
        "use_connector_tool" if context == Some(Recovery::Read(ReadSource::Mcp)) => {
            let tool = field!(&out, "tool_id")?;
            let connector = field!(&out, "connector_id")?;
            let Ok(id) = connector.extract::<&str>() else { return Ok(None) };
            if !tool.is_truthy()? || !tool.eq(field!(&call.getattr("arguments")?, "tool_id")?)?
                || !tool.extract::<&str>().is_ok_and(|s| !s.starts_with("eva-stored-result:"))
                || !(1..=120).contains(&id.len()) || !id.as_bytes()[0].is_ascii_alphanumeric()
                || !id.bytes().all(|c| c.is_ascii_alphanumeric() || b"_.-".contains(&c))
            {
                return Ok(None);
            }
            let args = PyDict::new(py);
            args.set_item("connector_id", connector)?;
            (DISCOVER, args.into_any(), None)
        }
        _ => return Ok(None),
    };
    Ok(available.contains(selected.0)?.then_some(selected))
}

fn make_call<'p>(
    receipts: &Obj<'p>, last: &Obj<'p>, name: &str, args: &Obj<'p>, alternative: bool,
    target: Option<String>, mut provider: Option<Obj<'p>>,
) -> PyResult<Obj<'p>> {
    let py = receipts.py();
    let empty = py.None().into_bound(py);
    let source = last.getattr(pyo3::intern!(py, "call_id"))?;
    let key = PyList::new(py, [source, name.into_pyobject(py)?.into_any(), args.clone()])?;
    let hash: String = module(py, "eva.contracts.canonical_json")?
        .call_method1(pyo3::intern!(py, "canonical_sha256"), (key,))?.extract()?;
    let prefix = if alternative { "eva_alt_" } else { "eva_check_" };
    let id = format!("{prefix}{}", hash.chars().take(32).collect::<String>());
    for row in receipts.try_iter()? {
        let row = row?;
        let call = row.getattr(pyo3::intern!(py, "call"))?;
        let previous = call.getattr(pyo3::intern!(py, "call_id"))?;
        if previous.eq(&id)? {
            return Ok(empty);
        }
        if alternative {
            if previous.extract::<&str>()?.starts_with(prefix) {
                return Ok(empty);
            }
            if call.getattr(pyo3::intern!(py, "name"))?.eq(name)? {
                let prior = call.getattr(pyo3::intern!(py, "arguments"))?;
                if prior.eq(args)? || (target.is_some() && state_target(&prior, &mut provider)? == target) {
                    return Ok(empty);
                }
            }
        }
    }
    module(py, crate::CONVERSATION)?.call_method1(pyo3::intern!(py, "ConversationActionCall"), (id, name, args))
}

#[pyfunction]
pub(crate) fn alternative_read<'p>(receipts: &Obj<'p>, available_actions: &Obj<'p>) -> PyResult<Obj<'p>> {
    let len = receipts.len()?;
    if len != 0 {
        let row = receipts.get_item(len - 1)?;
        let call = row.getattr(pyo3::intern!(receipts.py(), "call"))?;
        let mut provider = None;
        if let Some((name, args, target)) = choice(&row, &call, available_actions, &mut provider)? {
            return make_call(receipts, &call, name, &args, true, target, provider);
        }
    }
    Ok(receipts.py().None().into_bound(receipts.py()))
}

#[pyfunction]
pub(crate) fn verification_read<'p>(
    turn: &Obj<'p>, receipts: &Obj<'p>, available: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = turn.py();
    let empty = py.None().into_bound(py);
    if receipts.is_empty()? {
        return Ok(empty);
    }
    let audience = turn.getattr("audience")?;
    if !audience.getattr("kind")?.eq("private_person")? || crate::authority::guest_turn(turn)?
        || !audience.getattr("principal_id")?.eq(turn.getattr("principal_id")?)?
        || !turn.getattr("project_id")?.is_none()
        || turn.getattr("conversation_id")?.extract::<&str>()?.starts_with("telegram:-")
        || py.import("eva.application.direct_contact")?
            .call_method1("after_unbound_turn", (turn.getattr("text")?,))?.is_truthy()?
    {
        return Ok(empty);
    }
    let row = receipts.get_item(receipts.len()? - 1)?;
    let call = row.getattr("call")?;
    let name = call.getattr("name")?;
    if !available.contains(&name)? {
        return Ok(empty);
    }
    let name = name.extract::<&str>()?;
    let Some(selector) = policy(py, name)?.getattr_opt("write_readback_arguments")? else {
        return Ok(empty);
    };
    if !selector.is_callable() {
        return Ok(empty);
    }
    let args = selector.call1((row,))?;
    if !args.is_instance_of::<PyDict>() || args.is_empty()? {
        return Ok(empty);
    }
    make_call(receipts, &call, name, &args, false, None, None)
}
