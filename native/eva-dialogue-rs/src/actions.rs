//! Per-turn action routing. The SQL-backed handlers retain transaction ownership.
//! Recheck provider availability, isolation and initiative scope on every turn.
use super::{Obj, INITIATIVE};
use pyo3::exceptions::{PyStopIteration, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyFrozenSet, PyInt, PyList, PySet, PyTuple};

const API: &str = "eva.adapters.postgres.conversation_actions";
type Tuple<'p> = Bound<'p, PyTuple>;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("ACTIONS_VERSION", 1)?;
    m.add_function(wrap_pyfunction!(action_names, m)?)?;
    m.add_function(wrap_pyfunction!(action_available, m)?)?;
    m.add_function(wrap_pyfunction!(action_providers, m)?)?;
    m.add_function(wrap_pyfunction!(action_continuations, m)?)?;
    m.add_function(wrap_pyfunction!(action_step, m)?)?;
    m.add_function(wrap_pyfunction!(action_pending, m)?)?;
    m.add_function(wrap_pyfunction!(action_execute, m)?)?;
    Ok(())
}

fn unavailable<T>(py: Python<'_>, message: &str) -> PyResult<T> {
    Err(PyErr::from_value(
        py.import(API)?
            .call_method1("ConversationConflict", (message,))?,
    ))
}
fn audience<'p>(turn: &Obj<'p>) -> PyResult<Obj<'p>> {
    turn.getattr("audience")?.getattr("kind")
}
fn scope(py: Python<'_>) -> PyResult<Obj<'_>> {
    py.import(API)?.getattr("_TOOL_SCOPE")?.call_method0("get")
}
fn initiative<'p>(turn: &Obj<'p>) -> PyResult<Obj<'p>> {
    turn.py()
        .import(INITIATIVE)?
        .call_method1("require_initiative_context", (turn,))
}
fn indexed(p: &Obj<'_>) -> PyResult<bool> {
    p.getattr_opt("supports_indexed_steps")?
        .map_or(Ok(false), |v| v.is_truthy())
}

#[pyfunction]
fn action_names<'p>(host: &Obj<'p>) -> PyResult<Tuple<'p>> {
    let py = host.py();
    let api = py.import(API)?;
    let names = PyList::new(
        py,
        [
            api.getattr("_ACTION")?,
            api.getattr("_DOCUMENT_TASK_ACTION")?,
        ],
    )?;
    names.call_method1("extend", (host.getattr("_external_tool_by_action")?,))?;
    for (field, key) in [
        ("_research", "_CURRENT_RESEARCH_ACTION"),
        ("_file_batch", "_FILE_BATCH_ACTION"),
        ("_validated_file_edit", "_VALIDATED_FILE_EDIT_ACTION"),
        ("_repository_improvement", "_REPOSITORY_IMPROVEMENT_ACTION"),
        ("_fanout_delivery", "_FANOUT_DELIVERY_ACTION"),
    ] {
        if !host.getattr(field)?.is_none() {
            names.append(api.getattr(key)?)?;
        }
    }
    if !host.getattr("_durable_goal_provider")?.is_none() {
        names.append(api.getattr("_DURABLE_GOAL_ACTION")?)?;
        names.append(api.getattr("_DURABLE_GOAL_CANCEL_ACTION")?)?;
    }
    Ok(names.to_tuple())
}

#[pyfunction]
fn action_providers<'p>(host: &Obj<'p>, turn: &Obj<'p>) -> PyResult<Tuple<'p>> {
    let py = host.py();
    let kind = audience(turn)?;
    if kind.eq("telegram_group")? {
        return Ok(PyTuple::empty(py));
    }
    let boundary = scope(py)?;
    let tools = host.getattr("_external_tools")?;
    let out = PyList::empty(py);
    if !boundary.is_none() {
        // A provider with multiple names cannot cross a narrower scope.
        for provider in tools.try_iter()? {
            let p = provider?;
            let names = p.getattr("action_names")?;
            if names.is_truthy()? && boundary.call_method1("issuperset", (names,))?.is_truthy()? {
                out.append(p)?;
            }
        }
    } else if kind.eq("household")? {
        let available = host.call_method1("available_action_names", (turn,))?;
        let allowed = PySet::new(py, available.cast::<PyTuple>()?.iter())?;
        for provider in tools.try_iter()? {
            let p = provider?;
            if allowed
                .call_method1("intersection", (p.getattr("action_names")?,))?
                .is_truthy()?
            {
                out.append(p)?;
            }
        }
    } else {
        let key = if initiative(turn)?.is_none() {
            "_owner_research_steps"
        } else {
            "_native_research"
        };
        let research = host.getattr(key)?;
        out.call_method1("extend", (tools,))?;
        if !research.is_none() {
            out.append(research)?;
        }
    }
    Ok(out.to_tuple())
}

#[pyfunction]
fn action_available<'p>(host: &Obj<'p>, turn: &Obj<'p>) -> PyResult<Tuple<'p>> {
    let py = host.py();
    let kind = audience(turn)?;
    if kind.eq("telegram_group")? {
        return Ok(PyTuple::empty(py));
    }
    let household = kind.eq("household")?;
    let isolated = !scope(py)?.is_none();
    let names = PyList::empty(py);
    let providers = if isolated {
        let tools = host.call_method1("_step_tools", (turn,))?;
        for p in tools.try_iter()? {
            names.call_method1("extend", (p?.getattr("action_names")?,))?;
        }
        tools
    } else {
        let tools = host.getattr("_external_tools")?;
        names.call_method1(
            "extend",
            (host.getattr(if household {
                "_external_tool_by_action"
            } else {
                "action_names"
            })?,),
        )?;
        tools
    };
    let blocked = PySet::empty(py)?;
    for item in providers.try_iter()? {
        let p = item?;
        let selector = p
            .getattr_opt("available_action_names")?
            .filter(|f| f.is_callable());
        let available = p.getattr_opt("available_for")?.filter(|f| f.is_callable());
        if let Some(select) = selector {
            let owned = py
                .import("builtins")?
                .call_method1("set", (p.getattr("action_names")?,))?;
            owned.call_method1("difference_update", (select.call1((turn,))?,))?;
            blocked.call_method1("update", (owned,))?;
        } else if match available {
            Some(check) => !check.call1((turn,))?.is_truthy()?,
            None => household,
        } {
            blocked.call_method1("update", (p.getattr("action_names")?,))?;
        }
    }
    let allowed = PyList::empty(py);
    for name in names.iter() {
        if !blocked.contains(&name)? {
            allowed.append(name)?;
        }
    }
    if !isolated && !turn.getattr("observation_binding")?.is_none() {
        allowed.append(
            py.import(API)?
                .getattr("_OBSERVATION_IDENTITY_CORRECTION_ACTION")?,
        )?;
    }
    let guard = initiative(turn)?;
    if guard.is_none() {
        return Ok(allowed.to_tuple());
    }
    let filtered = PyList::empty(py);
    for name in allowed.iter() {
        if guard
            .call_method1("action_allowed", (&name,))?
            .is_truthy()?
        {
            filtered.append(name)?;
        }
    }
    Ok(filtered.to_tuple())
}

#[pyfunction]
fn action_continuations<'p>(host: &Obj<'p>, turn: &Obj<'p>) -> PyResult<Tuple<'p>> {
    let py = host.py();
    let allowed = py.import("builtins")?.call_method1(
        "set",
        (host.call_method1("available_action_names", (turn,))?,),
    )?;
    let out = PyList::empty(py);
    for provider in host.call_method1("_step_tools", (turn,))?.try_iter()? {
        let p = provider?;
        if indexed(&p)? {
            for item in p.getattr("action_names")?.try_iter()? {
                let name = item?;
                if allowed.contains(&name)? {
                    out.append(name)?;
                }
            }
        }
    }
    Ok(out.to_tuple())
}

#[pyfunction]
fn action_step<'p>(
    host: &Obj<'p>,
    turn: &Obj<'p>,
    index: &Obj<'p>,
    call: &Obj<'p>,
    pending: bool,
) -> PyResult<Obj<'p>> {
    let py = host.py();
    if !index.is_exact_instance_of::<PyInt>() || index.lt(1)? {
        return Err(PyValueError::new_err(
            "continuation step index must be a positive integer",
        ));
    }
    let kw = PyDict::new(py);
    kw.set_item("step_index", index)?;
    if !pending
        && !host
            .call_method1("continuation_action_names", (turn,))?
            .contains(call.getattr("name")?)?
    {
        return unavailable(py, "conversation continuation action is unavailable");
    }
    for provider in host.call_method1("_step_tools", (turn,))?.try_iter()? {
        let p = provider?;
        if pending {
            if indexed(&p)? {
                let receipt = p.call_method("pending", (turn,), Some(&kw))?;
                if !receipt.is_none() {
                    return Ok(receipt);
                }
            }
        } else if p.getattr("action_names")?.contains(call.getattr("name")?)? {
            return p.call_method("execute", (turn, call), Some(&kw));
        }
    }
    if pending {
        Ok(py.None().into_bound(py))
    } else {
        Err(PyStopIteration::new_err(()))
    }
}

#[pyfunction]
fn action_pending<'p>(host: &Obj<'p>, turn: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = host.py();
    let private = audience(turn)?.eq("private_person")? && scope(py)?.is_none();
    if private {
        for method in ["_pending_durable_goal", "_pending_fanout"] {
            let receipt = host.call_method1(method, (turn,))?;
            if !receipt.is_none() {
                return Ok(receipt);
            }
        }
    }
    for p in host.call_method1("_step_tools", (turn,))?.try_iter()? {
        let receipt = p?.call_method1("pending", (turn,))?;
        if !receipt.is_none() {
            return Ok(receipt);
        }
    }
    if !private || !initiative(turn)?.is_none() {
        return Ok(py.None().into_bound(py));
    }
    let timeline = host.call_method1("_timeline", (turn,))?;
    let api = py.import(API)?;
    // Probe once for all eight IDs. A legacy timeline without a definitive
    // presence set still requires an individual read in the same priority order.
    let mut ids = Vec::with_capacity(8);
    for method in [
        "_observation_identity_correction_thread_id",
        "_repository_improvement_thread_id",
        "_validated_file_edit_thread_id",
        "_file_batch_thread_id",
        "_document_episode_thread_id",
        "_research_thread_id",
    ] {
        ids.push(host.call_method1(method, (turn,))?);
    }
    for method in ["_native_intent_id", "_intent_id"] {
        ids.push(
            "intent:"
                .into_pyobject(py)?
                .as_any()
                .add(host.call_method1(method, (turn,))?)?,
        );
    }
    let present = match timeline
        .getattr_opt("existing_threads")?
        .filter(|f| f.is_callable())
    {
        Some(check) => check
            .call1((PyTuple::new(py, ids.iter())?,))?
            .cast_into::<PyFrozenSet>()
            .ok(),
        None => None,
    };
    for (i, id) in ids.iter().enumerate() {
        if let Some(set) = &present {
            if !set.contains(id)? {
                continue;
            }
        }
        let mut events = timeline.call_method1("events", (id,))?;
        if !events.is_truthy()? {
            continue;
        }
        let (receipt, resume, terminal) = match i {
            0 => {
                return host
                    .call_method1("_observation_identity_correction_receipt", (turn, events))
            }
            1 => (
                "_repository_improvement_receipt",
                "_resume_repository_improvement",
                "_REPOSITORY_IMPROVEMENT_TERMINAL_EVENTS",
            ),
            2 => (
                "_validated_file_edit_receipt",
                "_resume_validated_file_edit",
                "_VALIDATED_FILE_EDIT_TERMINAL_EVENTS",
            ),
            3 => (
                "_file_batch_receipt",
                "_resume_file_batch",
                "_FILE_BATCH_TERMINAL_EVENTS",
            ),
            4 => {
                let doc = host.call_method1("_document_receipt_for_turn", (turn, events))?;
                if !doc.is_none() {
                    return Ok(doc);
                }
                continue;
            }
            5 => ("_research_receipt", "_resume_research", ""),
            _ => {
                let kw = PyDict::new(py);
                kw.set_item("disposition", "already_adopted")?;
                return host.call_method(
                    "_receipt_from_event",
                    (turn, events.get_item(0)?),
                    Some(&kw),
                );
            }
        };
        let finished = if terminal.is_empty() {
            let status = timeline.call_method1("load", (id,))?.getattr("status")?;
            status.eq("completed")? || status.eq("needs_help")?
        } else {
            api.getattr(terminal)?
                .contains(events.get_item(-1)?.getattr("event_type")?)?
        };
        if !finished {
            host.call_method1(resume, (turn, events))?;
            events = timeline.call_method1("events", (id,))?;
        }
        return host.call_method1(receipt, (turn, events));
    }
    Ok(py.None().into_bound(py))
}

#[pyfunction]
fn action_execute<'p>(host: &Obj<'p>, turn: &Obj<'p>, call: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = host.py();
    let name = call.getattr("name")?;
    if (!audience(turn)?.eq("private_person")? || !scope(py)?.is_none())
        && !host
            .call_method1("available_action_names", (turn,))?
            .contains(&name)?
    {
        return unavailable(py, "conversation action is unavailable for this audience");
    }
    py.import(INITIATIVE)?
        .call_method1("authorize_initiative_action", (turn, &name))?;
    let api = py.import(API)?;
    if !initiative(turn)?.is_none() && name.eq(api.getattr("_CURRENT_RESEARCH_ACTION")?)? {
        let route = host.getattr("_native_research")?;
        if route.is_none() {
            return unavailable(py, "native research route is unavailable");
        }
        return route.call_method1("execute", (turn, call));
    }
    let provider = host
        .getattr("_external_tool_by_action")?
        .call_method1("get", (&name,))?;
    if !provider.is_none() {
        return provider.call_method1("execute", (turn, call));
    }
    for (key, handler) in [
        (
            "_OBSERVATION_IDENTITY_CORRECTION_ACTION",
            "_execute_observation_identity_correction",
        ),
        (
            "_VALIDATED_FILE_EDIT_ACTION",
            "_execute_validated_file_edit",
        ),
        (
            "_REPOSITORY_IMPROVEMENT_ACTION",
            "_execute_repository_improvement",
        ),
        ("_DOCUMENT_TASK_ACTION", "_execute_document_task"),
        ("_FILE_BATCH_ACTION", "_execute_file_batch"),
        ("_CURRENT_RESEARCH_ACTION", "_execute_research"),
        ("_DURABLE_GOAL_ACTION", "_execute_durable_goal"),
        (
            "_DURABLE_GOAL_CANCEL_ACTION",
            "_execute_durable_goal_cancellation",
        ),
        ("_FANOUT_DELIVERY_ACTION", "_execute_fanout"),
        ("_ACTION", "_execute_personal_interest"),
    ] {
        if name.eq(api.getattr(key)?)? {
            return host.call_method1(handler, (turn, call));
        }
    }
    unavailable(
        py,
        &format!("unsupported conversation action {}", name.repr()?),
    )
}
