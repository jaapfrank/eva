//! Only a bound, single-resource read may replace a failed observation.
use super::{field, flag, recovery, Obj, Recovery};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyInt, PyList, PyTuple};

const API: &str = "home_assistant_request";
const INVENTORY: &str = "read_home_assistant_inventory";
const STATE: &str = "read_home_assistant_state";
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
    if flag(&output, "recoverable_read_error")? == Some(true) {
        return Ok(true);
    }
    let result = field(&output, "result")?;
    Ok(receipt.getattr("call")?.getattr("name")?.eq(API)?
        && result.is_instance_of::<PyDict>() && flag(&result, "success")? == Some(false))
}

fn policy<'p>(py: Python<'p>, name: &str) -> PyResult<Obj<'p>> {
    py.import("eva.providers.receipt_policies")?.call_method1("receipt_policy", (name,))
}

#[pyfunction]
pub(super) fn state_read_target(receipt: &Obj<'_>) -> PyResult<Option<String>> {
    let call = receipt.getattr("call")?;
    if !call.getattr("name")?.eq(API)? {
        return Ok(None);
    }
    let provider = policy(receipt.py(), API)?;
    if provider.is_none() {
        return Ok(None);
    }
    provider.call_method1("state_read_target", (call.getattr("arguments")?,))?.extract()
}

fn entity(target: &str, sensor: bool) -> bool {
    target.split_once('.').is_some_and(|(domain, id)| {
        (matches!(domain, "light" | "switch" | "climate") || sensor && domain == "sensor")
            && (1..=140).contains(&id.len())
            && id.bytes().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'_')
    })
}

fn bounded(args: &Obj<'_>, maximum: u16, optional: bool) -> PyResult<bool> {
    let offset = field(args, "offset")?;
    if !offset.is_exact_instance_of::<PyInt>() || !offset.eq(0)? {
        return Ok(false);
    }
    let limit = field(args, "limit")?;
    Ok((optional && !args.contains("limit")?) || (limit.is_exact_instance_of::<PyInt>()
        && limit.ge(1)? && limit.le(maximum)?))
}

fn failed_read(row: &Obj<'_>, name: &str, source: &str) -> PyResult<bool> {
    let output = row.getattr("output")?;
    if recovery(row, name, &row.getattr("call")?, &output, false)? != Some(Recovery::Read) {
        return Ok(false);
    }
    let evidence = field(&field(&output, "proof")?, "evidence")?;
    field(&evidence, "source")?.eq(source)
}

#[pyfunction]
pub(super) fn failed_state_target(receipt: &Obj<'_>) -> PyResult<Option<String>> {
    let call = receipt.getattr("call")?;
    if !call.getattr("name")?.eq(API)? {
        return Ok(None);
    }
    let args = call.getattr("arguments")?;
    let pointer = field(&args, "response_pointer")?;
    if args.len()? != 7 + usize::from(args.contains("target_query")?)
        || !field(&args, "transport")?.eq("rest")? || !field(&args, "method")?.eq("GET")?
        || !field(&args, "body_json")?.eq("")? || !args.contains("path")?
        || !args.call_method1("get", ("target_query", ""))?.eq("")?
        || !(pointer.eq("")? || pointer.eq("/state")?) || !bounded(&args, 50, false)?
    {
        return Ok(None);
    }
    let Some(target) = state_read_target(receipt)?.filter(|id| entity(id, true)) else {
        return Ok(None);
    };
    if failed_read(receipt, API, "home_assistant_api_read_error")? {
        return Ok(Some(target));
    }
    // A verified HTTP exchange can still be a failed read.
    let output = receipt.getattr("output")?;
    let result = field(&output, "result")?;
    if !field(&output, "status")?.eq("verified")? || !result.is_instance_of::<PyDict>()
        || flag(&result, "success")? != Some(false)
        || (result.contains("request_sent")? && flag(&result, "request_sent")? != Some(true))
    {
        return Ok(None);
    }
    let codes = PyTuple::new(receipt.py(), [404, 408, 500, 502, 503, 504])?;
    Ok(codes.contains(field(&result, "http_status")?)?.then_some(target))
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
pub(super) fn failed_inventory_target(receipt: &Obj<'_>) -> PyResult<Option<String>> {
    let call = receipt.getattr("call")?;
    if !call.getattr("name")?.eq(INVENTORY)?
        || !failed_read(receipt, INVENTORY, "home_assistant_inventory_read_error")?
    {
        return Ok(None);
    }
    let args = call.getattr("arguments")?;
    let query = field(&args, "query")?;
    // Inventory does not grant access to raw sensor readings.
    let Some(target) = query.extract::<&str>().ok().and_then(|s| s.strip_prefix("entity_id="))
        .filter(|id| entity(id, false)) else { return Ok(None) };
    if !bounded(&args, 200, true)? {
        return Ok(None);
    }
    let expected = inventory_selector(receipt.py(), target)?;
    if args.contains("limit")? {
        expected.set_item("limit", args.get_item("limit")?)?;
    }
    Ok(args.eq(expected)?.then(|| target.to_owned()))
}

// Only an inventory-to-REST fallback carries a target which also has
// to be absent from all earlier reads, even with other argument shapes.
type Selection<'p> = (&'static str, Obj<'p>, Option<String>);

fn choice<'p>(row: &Obj<'p>, available: &Obj<'p>) -> PyResult<Option<Selection<'p>>> {
    let py = row.py();
    let call = row.getattr("call")?;
    let name = call.getattr("name")?;
    let selected = match name.extract::<&str>()? {
        API => {
            let Some(target) = failed_state_target(row)? else { return Ok(None) };
            let args = inventory_selector(py, &target)?;
            args.set_item("limit", 1)?;
            (INVENTORY, args.into_any(), None)
        }
        INVENTORY => {
            let Some(target) = failed_inventory_target(row)? else { return Ok(None) };
            let domain = target.split_once('.').map_or("", |(domain, _)| domain);
            if matches!(domain, "light" | "switch") && available.contains(STATE)? {
                let args = PyDict::new(py);
                args.set_item("target", &target)?;
                args.set_item("entity_kind", domain)?;
                (STATE, args.into_any(), None)
            } else {
                let provider = policy(py, API)?;
                if provider.is_none() {
                    return Ok(None);
                }
                (API, provider.call_method1("state_read_arguments", (&target,))?, Some(target))
            }
        }
        "use_connector_tool" if failed_read(row, "use_connector_tool", "mcp_gateway_read_error")? => {
            let out = row.getattr("output")?;
            let tool = field(&out, "tool_id")?;
            let connector = field(&out, "connector_id")?;
            let Ok(id) = connector.extract::<&str>() else { return Ok(None) };
            if !tool.is_truthy()? || !tool.eq(field(&call.getattr("arguments")?, "tool_id")?)?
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
    receipts: &Obj<'p>, name: &str, args: &Obj<'p>, alternative: bool, target: Option<String>,
) -> PyResult<Obj<'p>> {
    let py = receipts.py();
    let empty = py.None().into_bound(py);
    let source = receipts.get_item(receipts.len()? - 1)?.getattr("call")?.getattr("call_id")?;
    let key = PyList::new(py, [source, name.into_pyobject(py)?.into_any(), args.clone()])?;
    let hash: String = py.import("eva.contracts.canonical_json")?
        .call_method1("canonical_sha256", (key,))?.extract()?;
    let prefix = if alternative { "eva_alt_" } else { "eva_check_" };
    let id = format!("{prefix}{}", hash.chars().take(32).collect::<String>());
    for row in receipts.try_iter()? {
        let row = row?;
        let call = row.getattr("call")?;
        let previous = call.getattr("call_id")?;
        if previous.eq(&id)? || (alternative && (previous.extract::<&str>()?.starts_with(prefix)
            || (call.getattr("name")?.eq(name)? && call.getattr("arguments")?.eq(args)?)
            || (target.is_some() && state_read_target(&row)? == target)))
        {
            return Ok(empty);
        }
    }
    py.import(crate::CONVERSATION)?.call_method1("ConversationActionCall", (id, name, args))
}

#[pyfunction]
pub(crate) fn alternative_read<'p>(receipts: &Obj<'p>, available_actions: &Obj<'p>) -> PyResult<Obj<'p>> {
    if !receipts.is_empty()? {
        let row = receipts.get_item(receipts.len()? - 1)?;
        if let Some((name, args, target)) = choice(&row, available_actions)? {
            return make_call(receipts, name, &args, true, target);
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
    let name = row.getattr("call")?.getattr("name")?;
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
    make_call(receipts, name, &args, false, None)
}
