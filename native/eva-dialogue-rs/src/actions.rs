//! Per-turn action routing. The SQL-backed handlers retain transaction ownership.
//! Recheck provider availability, isolation and initiative scope on every turn.
use super::{action_jobs, Obj, INITIATIVE};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyFrozenSet, PyInt, PyList, PySet, PyTuple};
use std::collections::HashSet;

pub(super) const API: &str = "eva.adapters.postgres.conversation_actions";
type Tuple<'p> = Bound<'p, PyTuple>;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("ACTIONS_VERSION", 2)?;
    m.add_function(wrap_pyfunction!(action_reuse, m)?)?;
    m.add_function(wrap_pyfunction!(action_explicit, m)?)?;
    m.add_function(wrap_pyfunction!(action_names, m)?)?;
    m.add_function(wrap_pyfunction!(action_available, m)?)?;
    m.add_function(wrap_pyfunction!(action_providers, m)?)?;
    m.add_function(wrap_pyfunction!(action_continuations, m)?)?;
    m.add_function(wrap_pyfunction!(action_step, m)?)?;
    m.add_function(wrap_pyfunction!(action_pending, m)?)?;
    m.add_function(wrap_pyfunction!(action_interests, m)?)?;
    m.add_function(wrap_pyfunction!(action_execute, m)?)?;
    Ok(())
}

pub(super) fn unavailable<T>(py: Python<'_>, message: &str) -> PyResult<T> {
    Err(PyErr::from_value(py.import(API)?.call_method1("ConversationConflict", (message,))?))
}
fn audience<'p>(turn: &Obj<'p>) -> PyResult<Obj<'p>> {
    turn.getattr("audience")?.getattr("kind")
}
fn scope<'p>(host: &Obj<'p>) -> PyResult<Obj<'p>> {
    host.getattr("_tool_scope")?.call_method0("get")
}
fn initiative<'p>(turn: &Obj<'p>) -> PyResult<Obj<'p>> {
    turn.py().import(INITIATIVE)?.call_method1("require_initiative_context", (turn,))
}
fn indexed(p: &Obj<'_>) -> PyResult<bool> {
    p.getattr_opt("supports_indexed_steps")?.map_or(Ok(false), |v| v.is_truthy())
}

#[pyfunction]
fn action_names<'p>(host: &Obj<'p>) -> PyResult<Tuple<'p>> {
    Ok(registered_names(host)?.to_tuple())
}

fn registered_names<'p>(host: &Obj<'p>) -> PyResult<Bound<'p, PyList>> {
    let py = host.py();
    let api = py.import(API)?;
    let names = PyList::new(py, [api.getattr("_ACTION")?, api.getattr("_DOCUMENT_TASK_ACTION")?])?;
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
    Ok(names)
}

#[derive(PartialEq)]
enum View {
    Names,
    Providers,
    Both,
}

// A decision lives for one call only. Never cache a provider's availability
// across user turns, scope changes, or even two steps of the same turn.
fn routes<'p>(host: &Obj<'p>, turn: &Obj<'p>, view: View) -> PyResult<(Tuple<'p>, Tuple<'p>)> {
    let py = host.py();
    let kind = audience(turn)?;
    if kind.eq("telegram_group")? {
        return Ok((PyTuple::empty(py), PyTuple::empty(py)));
    }
    let household = kind.eq("household")?;
    let boundary = scope(host)?;
    let isolated = !boundary.is_none();
    let mut tools = host.getattr("_external_tools")?.cast_into::<PyTuple>()?;
    let mut names = PyList::empty(py);
    if isolated {
        // A provider with multiple names cannot cross a narrower scope.
        let subset = PyList::empty(py);
        for provider in tools.iter() {
            let owned = provider.getattr("action_names")?;
            if owned.is_truthy()? && boundary.call_method1("issuperset", (&owned,))?.is_truthy()? {
                subset.append(provider)?;
                if view != View::Providers {
                    names.call_method1("extend", (owned,))?;
                }
            }
        }
        tools = subset.to_tuple();
    }
    if isolated && view == View::Providers {
        return Ok((PyTuple::empty(py), tools));
    }
    let check_names = view != View::Providers || household;
    let blocked = PySet::empty(py)?;
    if check_names {
        if !isolated {
            if household {
                names.call_method1("extend", (host.getattr("_external_tool_by_action")?,))?;
            } else {
                names = registered_names(host)?;
            }
        }
        for p in tools.iter() {
            if let Some(select) = p.getattr_opt("available_action_names")?.filter(|f| f.is_callable()) {
                let owned = p.getattr("action_names")?;
                let available = select.call1((turn,))?;
                if !owned.is(&available) {
                    let denied = py.get_type::<PySet>().call1((owned,))?;
                    denied.call_method1("difference_update", (available,))?;
                    blocked.call_method1("update", (denied,))?;
                }
            } else if match p.getattr_opt("available_for")?.filter(|f| f.is_callable()) {
                Some(check) => !check.call1((turn,))?.is_truthy()?,
                None => household,
            } {
                blocked.call_method1("update", (p.getattr("action_names")?,))?;
            }
        }
    }
    let guard = initiative(turn)?;
    let allowed = PyList::empty(py);
    let admit = |name: Obj<'p>| -> PyResult<()> {
        if guard.is_none() || guard.call_method1("action_allowed", (&name,))?.is_truthy()? {
            allowed.append(name)?;
        }
        Ok(())
    };
    for name in names.iter() {
        if !blocked.contains(&name)? {
            admit(name)?;
        }
    }
    if check_names && !isolated && !turn.getattr("observation_binding")?.is_none() {
        admit(py.import(API)?.getattr("_OBSERVATION_IDENTITY_CORRECTION_ACTION")?)?;
    }
    if view != View::Names && !isolated {
        if household {
            let permitted = PySet::new(py, allowed.iter())?;
            let subset = PyList::empty(py);
            for p in tools.iter() {
                let owned = p.getattr("action_names")?;
                if !permitted.call_method1("isdisjoint", (owned,))?.is_truthy()? {
                    subset.append(p)?;
                }
            }
            tools = subset.to_tuple();
        } else {
            let key = if guard.is_none() { "_owner_research_steps" } else { "_native_research" };
            let research = host.getattr(key)?;
            if !research.is_none() {
                tools = tools.add(PyTuple::new(py, [research])?)?.cast_into()?;
            }
        }
    }
    Ok((allowed.to_tuple(), tools))
}

#[pyfunction]
fn action_providers<'p>(host: &Obj<'p>, turn: &Obj<'p>) -> PyResult<Tuple<'p>> {
    Ok(routes(host, turn, View::Providers)?.1)
}
#[pyfunction]
fn action_available<'p>(host: &Obj<'p>, turn: &Obj<'p>) -> PyResult<Tuple<'p>> {
    Ok(routes(host, turn, View::Names)?.0)
}

#[pyfunction]
fn action_continuations<'p>(host: &Obj<'p>, turn: &Obj<'p>) -> PyResult<Tuple<'p>> {
    let py = host.py();
    let (names, tools) = routes(host, turn, View::Both)?;
    let allowed = PySet::new(py, names.iter())?;
    let out = PyList::empty(py);
    for p in tools.iter() {
        if indexed(&p)? {
            for name in p.getattr("action_names")?.try_iter()? {
                let name = name?;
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
        return Err(PyValueError::new_err("continuation step index must be a positive integer"));
    }
    let kw = PyDict::new(py);
    kw.set_item("step_index", index)?;
    if pending {
        for p in action_providers(host, turn)?.iter() {
            if indexed(&p)? {
                let receipt = p.call_method("pending", (turn,), Some(&kw))?;
                if !receipt.is_none() {
                    return Ok(receipt);
                }
            }
        }
        return Ok(py.None().into_bound(py));
    }
    let (allowed, tools) = routes(host, turn, View::Both)?;
    let name = call.getattr("name")?;
    if allowed.contains(&name)? {
        for p in tools.iter() {
            if indexed(&p)? && p.getattr("action_names")?.contains(&name)? {
                return p.call_method("execute", (turn, call), Some(&kw));
            }
        }
    }
    unavailable(py, "conversation continuation action is unavailable")
}

#[pyfunction]
fn action_explicit<'p>(host: &Obj<'p>, turn: &Obj<'p>, available: &Obj<'p>) -> PyResult<Option<Obj<'p>>> {
    let owners = host.getattr("_external_tool_by_action")?.cast_into::<PyDict>()?;
    let mut seen = HashSet::with_capacity(owners.len());
    let mut choice = None;
    for name in available.try_iter()? {
        let Some(p) = owners.get_item(name?)? else {
            continue;
        };
        if !seen.insert(p.as_ptr()) {
            continue;
        }
        let Some(select) =
            p.getattr_opt(pyo3::intern!(host.py(), "explicit_action"))?.filter(|v| v.is_callable())
        else {
            continue;
        };
        let call = select.call1((turn,))?;
        if call.is_none() {
            continue;
        }
        if choice.is_some()
            || !call.is_instance(&host.py().import(API)?.getattr("ConversationActionCall")?)?
        {
            return Ok(None);
        }
        let key = call.getattr("name")?;
        if !available.contains(&key)? || !owners.get_item(key)?.is_some_and(|owner| owner.is(&p)) {
            return Ok(None);
        }
        choice = Some(call);
    }
    Ok(choice)
}

#[pyfunction]
fn action_reuse<'p>(host: &Obj<'p>, turn: &Obj<'p>) -> PyResult<Option<Obj<'p>>> {
    if !scope(host)?.is_none() {
        return Ok(None);
    }
    let providers = if audience(turn)?.eq("private_person")? {
        host.getattr("_external_tool_by_action")?.call_method0("values")?
    } else {
        action_providers(host, turn)?.into_any()
    };
    let mut seen = HashSet::with_capacity(providers.len()?);
    for p in providers.try_iter()? {
        let p = p?;
        if !seen.insert(p.as_ptr()) {
            continue;
        }
        if let Some(reuse) =
            p.getattr_opt(pyo3::intern!(host.py(), "reuse_verified_action"))?.filter(|v| v.is_callable())
        {
            let receipt = reuse.call1((turn,))?;
            if !receipt.is_none() {
                return Ok(Some(receipt));
            }
        }
    }
    Ok(None)
}

#[pyfunction]
fn action_pending<'p>(host: &Obj<'p>, turn: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = host.py();
    let private = audience(turn)?.eq("private_person")? && scope(host)?.is_none();
    if private {
        for check in [action_jobs::goal, action_jobs::fanout] {
            let receipt = check(host, turn, None)?;
            if !receipt.is_none() {
                return Ok(receipt);
            }
        }
    }
    for p in action_providers(host, turn)?.iter() {
        let receipt = p.call_method1("pending", (turn,))?;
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
        ids.push("intent:".into_pyobject(py)?.as_any().add(host.call_method1(method, (turn,))?)?);
    }
    let present = match timeline.getattr_opt("existing_threads")?.filter(|f| f.is_callable()) {
        Some(check) => check.call1((PyTuple::new(py, ids.iter())?,))?.cast_into::<PyFrozenSet>().ok(),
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
            0 => return host.call_method1("_observation_identity_correction_receipt", (turn, events)),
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
            3 => ("_file_batch_receipt", "_resume_file_batch", "_FILE_BATCH_TERMINAL_EVENTS"),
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
                return host.call_method("_receipt_from_event", (turn, events.get_item(0)?), Some(&kw));
            }
        };
        let finished = if terminal.is_empty() {
            let status = timeline.call_method1("load", (id,))?.getattr("status")?;
            status.eq("completed")? || status.eq("needs_help")?
        } else {
            api.getattr(terminal)?.contains(events.get_item(-1)?.getattr("event_type")?)?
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
    if (!audience(turn)?.eq("private_person")? || !scope(host)?.is_none())
        && !action_available(host, turn)?.contains(&name)?
    {
        return unavailable(py, "conversation action is unavailable for this audience");
    }
    py.import(INITIATIVE)?.call_method1("authorize_initiative_action", (turn, &name))?;
    let api = py.import(API)?;
    if name.eq(api.getattr("_CURRENT_RESEARCH_ACTION")?)? && !initiative(turn)?.is_none() {
        let route = host.getattr("_native_research")?;
        if route.is_none() {
            return unavailable(py, "native research route is unavailable");
        }
        return route.call_method1("execute", (turn, call));
    }
    let provider = host.getattr("_external_tool_by_action")?.call_method1("get", (&name,))?;
    if !provider.is_none() {
        return provider.call_method1("execute", (turn, call));
    }
    if name.eq(api.getattr("_DURABLE_GOAL_ACTION")?)? { return action_jobs::goal(host, turn, Some(call)); }
    if name.eq(api.getattr("_DURABLE_GOAL_CANCEL_ACTION")?)? { return action_jobs::cancel(host, turn, call); }
    if name.eq(api.getattr("_FANOUT_DELIVERY_ACTION")?)? { return action_jobs::fanout(host, turn, Some(call)); }
    for (key, handler) in [
        ("_OBSERVATION_IDENTITY_CORRECTION_ACTION", "_execute_observation_identity_correction"),
        ("_VALIDATED_FILE_EDIT_ACTION", "_execute_validated_file_edit"),
        ("_REPOSITORY_IMPROVEMENT_ACTION", "_execute_repository_improvement"),
        ("_DOCUMENT_TASK_ACTION", "_execute_document_task"),
        ("_FILE_BATCH_ACTION", "_execute_file_batch"),
        ("_CURRENT_RESEARCH_ACTION", "_execute_research"),
        ("_ACTION", "_execute_personal_interest"),
    ] {
        if name.eq(api.getattr(key)?)? {
            return host.call_method1(handler, (turn, call));
        }
    }
    unavailable(py, &format!("unsupported conversation action {}", name.repr()?))
}

/// Keep the first adoption and the last result of each kind. Only inspect
/// result payloads after verifying the author and excluding owner-managed work.
#[pyfunction]
fn action_interests<'p>(
    host: &Obj<'p>, turn: &Obj<'p>, timeline: &Obj<'p>, states: &Obj<'p>, limit: usize,
) -> PyResult<Vec<String>> {
    let py = host.py();
    let principal = turn.getattr("principal_id")?;
    let owner = host.call_method1("available_action_names", (turn,))?.contains("list_own_initiatives")?;
    let data = |event: Obj<'p>| host.call_method1("_event_data", (event,));
    let field = |row: &Obj<'p>, key: &str, error: &str| -> PyResult<String> {
        match row.call_method1("get", (key,))?.extract::<String>() {
            Ok(value) if !value.is_empty() => Ok(value),
            _ => unavailable(py, error),
        }
    };
    let histories = timeline.call_method1("interest_events", (states,))?;
    let event_type = pyo3::intern!(py, "event_type");
    let mut result = Vec::new();
    for state in states.try_iter()? {
        if result.len() >= limit { break; }
        let state = state?;
        let events = histories.get_item(state.getattr("thread_id")?)?;
        let (mut first, mut explored, mut built, mut released) = (None, None, None, None);
        for event in events.cast::<PyList>()?.iter() {
            match event.getattr(event_type)?.extract::<&str>()? {
                "PERSONAL_INTENT_ADOPTED" if first.is_none() => first = Some(event),
                "PERSONAL_EXPLORATION_COMPLETED" => explored = Some(event),
                "PERSONAL_PROTOTYPE_COMPLETED" => built = Some(event),
                "PERSONAL_PRODUCT_RELEASE_COMPLETED" => released = Some(event),
                _ => {}
            }
        }
        let Some(event) = first else { continue };
        let row = data(event)?;
        if !row.call_method1("get", ("principal_id",))?.eq(&principal)?
            || (owner && row.call_method1("get", ("origin",))?.eq("eva_initiative")?)
        { continue; }
        let label = match state.getattr("status")?.extract::<&str>()? {
            "active" => "Actief eigen doel",
            "waiting_for_proof" => "Eigen doel wacht op bewijs",
            "completed" => "Eigen doel met afgeronde werkstap",
            "failed" => "Eigen doel met vastgelopen werkstap",
            _ => return unavailable(py, "unexpected personal intent status"),
        };
        let intent = |key| field(&row, key, "active personal intent is malformed");
        let mut summary = format!("{label} ‘{}’. Waarom: {} Eerste onderzoeksvraag: {}",
            intent("title")?, intent("motivation")?, intent("next_exploration")?);
        if let Some(event) = explored {
            let text = field(&data(event)?, "exploration_text", "active exploration result is malformed")?;
            summary += &format!(" Uitgevoerde eerste verkenning: {text}");
        }
        if let Some(event) = built {
            let row = data(event)?;
            let artifact = |key| field(&row, key, "active prototype is malformed");
            summary += &format!(" Werkelijk gemaakt prototype: {}, bestand {}, SHA-256 {}. Dit is nog niet gepubliceerd of verkocht.",
                artifact("title")?, artifact("filename")?, artifact("content_sha256")?);
        }
        if let Some(event) = released {
            let row = data(event)?;
            let error = "active product release is malformed";
            let file = field(&row, "filename", error)?;
            let digest = field(&row, "content_sha256", error)?;
            let cents = row.call_method1("get", ("price_eur_cents",))?;
            if !cents.is_instance_of::<PyInt>() { return unavailable(py, error); }
            let price = cents.extract::<f64>()? / 100.0;
            summary += &format!(" Verkoopklare bundel: {file}, SHA-256 {digest}, voorlopige prijs €{price:.2}. Nog zonder publicatie, betaling of omzet.");
        }
        result.push(summary);
    }
    Ok(result)
}
