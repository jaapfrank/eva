//! Policy choice stays lazy. The provider interprets its own resource paths,
//! while the worker and foreground both enforce the same exact retry shape.
use super::{field, flag, API, INVENTORY, STATE};
use crate::Obj;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyInt, PyList};

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(read_requires_grant, m)?)?;
    m.add_function(wrap_pyfunction!(read_state_target, m)?)?;
    m.add_function(wrap_pyfunction!(read_failed_target, m)?)?;
    m.add_function(wrap_pyfunction!(read_alternative, m)?)?;
    m.add_function(wrap_pyfunction!(read_verification, m)?)?;
    m.add_function(wrap_pyfunction!(read_recheck, m)?)
}
const POLICIES: &str = "eva.providers.receipt_policies";
const CONVERSATION: &str = "eva.application.conversation";

fn policy<'p>(py: Python<'p>, name: &str) -> PyResult<Obj<'p>> {
    py.import(POLICIES)?.call_method1("receipt_policy", (name,))
}
#[pyfunction]
pub(crate) fn read_requires_grant(row: &Obj<'_>) -> PyResult<bool> {
    let out = row.getattr("output")?;
    let result = field(&out, "result")?;
    Ok(flag(&out, "recoverable_read_error")? == Some(true)
        || (row.getattr("call")?.getattr("name")?.eq(API)?
            && result.is_instance_of::<PyDict>()
            && flag(&result, "success")? == Some(false)))
}

fn failed(out: &Obj<'_>, source: &str) -> PyResult<bool> {
    if flag(out, "recoverable_read_error")? != Some(true) {
        return Ok(false);
    }
    let proof = field(out, "proof")?;
    if !proof.is_instance_of::<PyDict>() {
        return Ok(false);
    }
    let evidence = field(&proof, "evidence")?;
    let status = field(out, "status")?;
    Ok(evidence.is_instance_of::<PyDict>()
        && field(&evidence, "operation_kind")?.eq("read")?
        && field(&evidence, "source")?.eq(source)?
        && (status.eq("failed")?
            || (source == "home_assistant_api_read_error" && status.eq("timed_out")?)))
}

#[pyfunction]
pub(super) fn read_state_target(row: &Obj<'_>) -> PyResult<Option<String>> {
    let call = row.getattr("call")?;
    if call.getattr("name")?.ne(API)? {
        return Ok(None);
    }
    let module = policy(row.py(), API)?;
    if module.is_none() {
        return Ok(None);
    }
    module
        .call_method1("state_read_target", (call.getattr("arguments")?,))?
        .extract()
}
fn entity(s: &str, inventory: bool) -> bool {
    s.split_once('.').is_some_and(|(domain, name)| {
        (matches!(domain, "light" | "switch" | "climate") || (!inventory && domain == "sensor"))
            && (1..=140).contains(&name.len())
            && name
                .bytes()
                .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'_')
    })
}
fn page(args: &Obj<'_>, max: u32) -> PyResult<bool> {
    let offset = field(args, "offset")?;
    let limit = args.call_method1("get", ("limit", 50))?;
    Ok(offset.is_exact_instance_of::<PyInt>()
        && offset.eq(0)?
        && limit.is_exact_instance_of::<PyInt>()
        && limit.ge(1)?
        && limit.le(max)?)
}
fn inventory<'p>(py: Python<'p>, target: &str) -> PyResult<Bound<'p, PyDict>> {
    let d = PyDict::new(py);
    d.set_item("section", "entities")?;
    d.set_item("domain", target.split('.').next().unwrap_or_default())?;
    d.set_item("query", format!("entity_id={target}"))?;
    d.set_item("fields", PyList::new(py, ["entity_id", "state"])?)?;
    d.set_item("area_id", "")?;
    d.set_item("offset", 0)?;
    d.set_item("snapshot_sha256", "")?;
    d.set_item("automation_ids", PyList::empty(py))?;
    Ok(d)
}

#[pyfunction]
pub(super) fn read_failed_target(row: &Obj<'_>, name: &str) -> PyResult<Option<String>> {
    let call = row.getattr("call")?;
    if call.getattr("name")?.ne(name)? {
        return Ok(None);
    }
    let args = call.getattr("arguments")?;
    let out = row.getattr("output")?;
    if name == INVENTORY {
        if !failed(&out, "home_assistant_inventory_read_error")? || !page(&args, 200)? {
            return Ok(None);
        }
        let query = field(&args, "query")?;
        let Some(target) = query
            .extract::<&str>()
            .ok()
            .and_then(|s| s.strip_prefix("entity_id="))
        else {
            return Ok(None);
        };
        if !entity(target, true) {
            return Ok(None);
        }
        let expected = inventory(row.py(), target)?;
        if args.contains("limit")? {
            expected.set_item("limit", args.get_item("limit")?)?
        }
        return Ok(args.eq(&expected)?.then(|| target.to_string()));
    }
    if name != API
        || args.len()? != 7 + usize::from(args.contains("target_query")?)
        || !args.contains("path")?
        || !args.contains("limit")?
        || !page(&args, 50)?
        || field(&args, "transport")?.ne("rest")?
        || field(&args, "method")?.ne("GET")?
        || field(&args, "body_json")?.ne("")?
        || args.call_method1("get", ("target_query", ""))?.ne("")?
        || !matches!(
            field(&args, "response_pointer")?.extract::<&str>().ok(),
            Some("" | "/state")
        )
    {
        return Ok(None);
    }
    let Some(target) = read_state_target(row)? else {
        return Ok(None);
    };
    if !entity(&target, false) {
        return Ok(None);
    }
    if failed(&out, "home_assistant_api_read_error")? {
        return Ok(Some(target));
    }
    let r = field(&out, "result")?;
    if field(&out, "status")?.eq("verified")?
        && r.is_instance_of::<PyDict>()
        && flag(&r, "success")? == Some(false)
        && (!r.contains("request_sent")? || flag(&r, "request_sent")? == Some(true))
    {
        let status = field(&r, "http_status")?;
        for code in [404, 408, 500, 502, 503, 504] {
            if status.eq(code)? {
                return Ok(Some(target));
            }
        }
    }
    Ok(None)
}

fn action<'p>(
    rows: &Obj<'p>,
    prefix: &str,
    name: &str,
    args: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    let py = rows.py();
    let previous = rows.get_item(-1)?.getattr("call")?.getattr("call_id")?;
    let key = PyList::empty(py);
    key.append(previous)?;
    key.append(name)?;
    key.append(args)?;
    let hash: String = py
        .import("eva.contracts.canonical_json")?
        .call_method1("canonical_sha256", (key,))?
        .extract()?;
    let id = format!("{prefix}{}", &hash[..32]);
    for row in rows.try_iter()? {
        let call = row?.getattr("call")?;
        let old = call.getattr("call_id")?;
        if if prefix == "eva_alt_" {
            old.call_method1("startswith", (prefix,))?.is_truthy()?
                || (call.getattr("name")?.eq(name)? && call.getattr("arguments")?.eq(args)?)
        } else {
            old.eq(&id)?
        } {
            return Ok(None);
        }
    }
    Ok(Some(py.import(CONVERSATION)?.call_method1(
        "ConversationActionCall",
        (id, name, args),
    )?))
}

#[pyfunction]
pub(crate) fn read_alternative<'p>(
    rows: &Obj<'p>,
    available: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    if !rows.is_truthy()? {
        return Ok(None);
    }
    let py = rows.py();
    let row = rows.get_item(-1)?;
    let call = row.getattr("call")?;
    let name = call.getattr("name")?;
    let name = name.extract::<&str>()?;
    let (name, args) = if matches!(name, API | INVENTORY) {
        let Some(target) = read_failed_target(&row, name)? else {
            return Ok(None);
        };
        if name == API {
            let args = inventory(py, &target)?;
            args.set_item("limit", 1)?;
            (INVENTORY, args.into_any())
        } else {
            let domain = target.split('.').next().unwrap_or_default();
            if available.contains(STATE)? && matches!(domain, "light" | "switch") {
                let args = PyDict::new(py);
                args.set_item("target", &target)?;
                args.set_item("entity_kind", domain)?;
                (STATE, args.into_any())
            } else {
                if !available.contains(API)? {
                    return Ok(None);
                }
                let module = policy(py, API)?;
                if module.is_none() {
                    return Ok(None);
                }
                for prior in rows.try_iter()? {
                    if read_state_target(&prior?)?.as_deref() == Some(target.as_str()) {
                        return Ok(None);
                    }
                }
                (API, module.call_method1("state_read_arguments", (target,))?)
            }
        }
    } else if name == "use_connector_tool" {
        let out = row.getattr("output")?;
        if !failed(&out, "mcp_gateway_read_error")? {
            return Ok(None);
        }
        let tool = field(&out, "tool_id")?;
        let connector = field(&out, "connector_id")?;
        if !tool
            .extract::<&str>()
            .is_ok_and(|s| !s.is_empty() && !s.starts_with("eva-stored-result:"))
            || tool.ne(field(&call.getattr("arguments")?, "tool_id")?)?
            || !connector.extract::<&str>().is_ok_and(|s| {
                s.len() <= 120
                    && s.starts_with(|c: char| c.is_ascii_alphanumeric())
                    && s.bytes()
                        .all(|c| c.is_ascii_alphanumeric() || b"_.-".contains(&c))
            })
        {
            return Ok(None);
        }
        let args = PyDict::new(py);
        args.set_item("connector_id", connector)?;
        ("discover_connector_tools", args.into_any())
    } else {
        return Ok(None);
    };
    if !available.contains(name)? {
        return Ok(None);
    }
    action(rows, "eva_alt_", name, &args)
}

#[pyfunction]
fn read_verification<'p>(
    turn: &Obj<'p>,
    rows: &Obj<'p>,
    available: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    if !rows.is_truthy()? {
        return Ok(None);
    }
    let py = turn.py();
    let audience = turn.getattr("audience")?;
    if audience.getattr("kind")?.ne("private_person")?
        || py
            .import("eva.application.guest_conversation")?
            .call_method1("guest_turn", (turn,))?
            .is_truthy()?
        || audience
            .getattr("principal_id")?
            .ne(turn.getattr("principal_id")?)?
        || !turn.getattr("project_id")?.is_none()
        || turn
            .getattr("conversation_id")?
            .call_method1("startswith", ("telegram:-",))?
            .is_truthy()?
        || py
            .import("eva.application.direct_contact")?
            .call_method1("after_unbound_turn", (turn.getattr("text")?,))?
            .is_truthy()?
    {
        return Ok(None);
    }
    let last = rows.get_item(-1)?;
    let name = last.getattr("call")?.getattr("name")?;
    let name = name.extract::<&str>()?;
    if !available.contains(name)? {
        return Ok(None);
    }
    let module = policy(py, name)?;
    if module.is_none() || !module.hasattr("write_readback_arguments")? {
        return Ok(None);
    }
    let select = module.getattr("write_readback_arguments")?;
    if !select.is_callable() {
        return Ok(None);
    }
    let args = select.call1((last,))?;
    if !args.is_instance_of::<PyDict>() || !args.is_truthy()? {
        return Ok(None);
    }
    action(rows, "eva_check_", name, &args)
}

#[pyfunction]
pub(crate) fn read_recheck<'p>(
    actions: &Obj<'p>,
    turn: &Obj<'p>,
    rows: &Obj<'p>,
    call: &Obj<'p>,
) -> PyResult<()> {
    let choices = actions.call_method1("continuation_action_names", (turn,))?;
    if choices.contains(rows.get_item(-1)?.getattr("call")?.getattr("name")?)? {
        let selected = match read_alternative(rows, &choices)? {
            Some(action) => Some(action),
            None => read_verification(turn, rows, &choices)?,
        };
        if let Some(selected) = selected {
            if selected.eq(call)? {
                return Ok(());
            }
        }
    }
    Err(PyErr::from_value(
        turn.py().import(CONVERSATION)?.call_method1(
            "ConversationConflict",
            ("read alternative is no longer authorized",),
        )?,
    ))
}
