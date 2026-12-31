//! Stateful dispatch gates for independent background calls. Each public entry
//! reads the active grant again. A replay refreshes one slot without charging it.
use super::runner::default_attr;
use super::*;
const CHECKS: &str = "eva.adapters.connectors.independent_checks";
const DISCOVERY: &str = "eva.application.tool_discovery";
use crate::evidence::{completion_read_error, completion_recoverable};
const SAVE: &str = "save_work_progress";

fn blocked<T>(py: Python<'_>, msg: &str) -> PyResult<T> {
    failure(py, RUNNER, "_BlockedWorkPlan", msg)
}
fn authorize(actor: &Obj<'_>, turn: &Obj<'_>) -> PyResult<()> {
    actor.call_method1("_authorize", (turn,))?;
    Ok(())
}
#[pyfunction]
fn delegation_catalog<'p>(actor: &Obj<'p>) -> PyResult<Dict<'p>> {
    let by_name = PyDict::new(actor.py());
    let msg = "background connector catalog differs from admitted capabilities";
    for tool in actor.getattr("_tools")?.try_iter()? {
        let tool = tool?;
        for key in tool.getattr("action_names")?.try_iter()? {
            let key = key?;
            if by_name.contains(&key)? {
                return invalid(msg);
            }
            by_name.set_item(key, &tool)?;
        }
    }
    if !actor
        .getattr("_allowed")?
        .call_method1("issubset", (&by_name,))?
        .is_truthy()?
    {
        return invalid(msg);
    }
    Ok(by_name)
}
#[pyfunction]
fn delegation_names<'p>(actor: &Obj<'p>, turn: &Obj<'p>, final_only: bool) -> PyResult<Bound<'p, PyTuple>> {
    authorize(actor, turn)?;
    let py = actor.py();
    let available = PySet::empty(py)?;
    for tool in actor.getattr("_tools")?.try_iter()? {
        let tool = tool?;
        if !tool.call_method1("available_for", (turn,))?.is_truthy()? {
            continue;
        }
        let filter = default_attr(&tool, "available_action_names")?;
        let offered = if filter.is_callable() {
            filter.call1((turn,))?
        } else {
            tool.getattr("action_names")?
        };
        let configured = tool.getattr("action_names")?;
        for name in offered.try_iter()? {
            let key = name?;
            if configured.contains(&key)? {
                available.add(key)?
            }
        }
    }
    let checks = actor.getattr("_final_checks")?;
    let mut names = Vec::new();
    for key in actor.getattr("action_names")?.try_iter()? {
        let key = key?;
        if available.contains(&key)? && (!final_only || checks.is_none() || checks.contains(&key)?) {
            names.push(key)
        }
    }
    PyTuple::new(py, names)
}
#[pyfunction]
fn delegation_checks(actor: &Obj<'_>, turn: &Obj<'_>, progress: &Obj<'_>) -> PyResult<bool> {
    let py = actor.py();
    let steps = progress.get_item("steps")?;
    let mut open = false;
    for step in steps.try_iter()? {
        let state = step?.get_item("state")?;
        if state.eq("working")? || state.eq("pending")? {
            open = true;
            break;
        }
    }
    if !open {
        return Ok(false);
    }
    let receipts = actor.getattr("receipts")?;
    for receipt in receipts.try_iter()? {
        let r = receipt?;
        if get(&r.getattr("output")?, "status")?.ne("verified")? && !completion_recoverable(&r)? {
            return Ok(false);
        }
    }
    let available = py
        .import("builtins")?
        .call_method1("set", (delegation_names(actor, turn, false)?,))?;
    let independent = py
        .import(CHECKS)?
        .call_method1("IndependentChecks", (receipts, &available))?;
    actor.setattr("_independent", &independent)?;
    let names = independent.getattr("names")?;
    if !available.contains(SAVE)? || !names.is_truthy()? {
        return Ok(false);
    }
    actor.setattr("_final_checks", names)?;
    let preserved = PyDict::new(py);
    for step in steps.try_iter()? {
        let step = step?;
        preserved.set_item(step.get_item("id")?, step)?;
    }
    actor.setattr("_preserved_steps", preserved)?;
    Ok(true)
}
fn selected_steps<'p>(call: &Obj<'p>, blocked: bool) -> PyResult<Bound<'p, PySet>> {
    let py = call.py();
    let selected = PySet::empty(py)?;
    let steps = call
        .getattr("arguments")?
        .call_method1("get", ("steps", PyTuple::empty(py)))?;
    for step in steps.try_iter()? {
        let step = step?;
        let state = get(&step, "state")?;
        if if blocked {
            state.eq("blocked")?
        } else {
            state.eq("done")? || state.eq("skipped")?
        } {
            selected.add(step.get_item("id")?)?;
        }
    }
    Ok(selected)
}
fn new_evidence(receipts: &Obj<'_>, call: &Obj<'_>) -> PyResult<()> {
    let py = call.py();
    let terminal = selected_steps(call, false)?;
    if terminal.is_empty() {
        return Ok(());
    }
    let by_id = PyDict::new(py);
    for r in receipts.try_iter()? {
        let r = r?;
        by_id.set_item(r.getattr("call")?.getattr("call_id")?, r)?;
    }
    let ordered = by_id.values();
    let discovery = py.import(DISCOVERY)?;
    let mut evidence: Vec<Obj<'_>> = Vec::new();
    for index in (0..ordered.len()).rev() {
        let receipt = ordered.get_item(index)?;
        let prior = receipt.getattr("call")?;
        let name = prior.getattr("name")?;
        if name.eq(SAVE)? {
            let blockers = selected_steps(&prior, true)?;
            if terminal.call_method1("isdisjoint", (&blockers,))?.is_truthy()? {
                continue;
            }
            let newer = PyList::new(py, evidence.iter().rev().cloned())?;
            if !py
                .import(RUNNER)?
                .call_method1("_has_completed_tool_evidence", (newer,))?
                .is_truthy()?
            {
                let kw = dict!(py,"prompt"=>"Voor die geblokkeerde stap ontbreekt nog een nieuwe controle. Controleer eerst het resultaat via een toegestane bron of behoud de blokkade.");
                return Err(PyErr::from_value(
                    py.import(CONVERSATION)?
                        .getattr("ConversationActionInputRejected")?
                        .call((("steps",),), Some(&kw))?,
                ));
            }
            terminal.call_method1("difference_update", (&blockers,))?;
            if terminal.is_empty() {
                return Ok(());
            }
        } else if name.ne("manage_connected_services")?
            && !discovery
                .call_method1("archive_receipt", (&receipt,))?
                .is_truthy()?
            && !discovery
                .call_method1("catalog_receipt", (&receipt, ordered.get_slice(0, index)))?
                .is_truthy()?
        {
            evidence.push(receipt)
        }
    }
    Ok(())
}
#[pyfunction]
fn delegation_advance(actor: &Obj<'_>, progress: &Obj<'_>, id: &Obj<'_>) -> PyResult<()> {
    let py = actor.py();
    let last = actor.getattr("receipts")?.get_item(-1)?;
    let call = last.getattr("call")?;
    if call.getattr("name")?.ne(SAVE)?
        || get(&last.getattr("output")?, "status")?.ne("verified")?
        || !progress.is_truthy()?
        || get(progress, "work_id")?.ne(id)?
        || progress
            .get_item("steps")?
            .ne(call.getattr("arguments")?.get_item("steps")?)?
        || !py
            .import(CHECKS)?
            .call_method1(
                "progress_advances",
                (actor.getattr("_preserved_steps")?, progress.get_item("steps")?),
            )?
            .is_truthy()?
    {
        return blocked(py, "no independently confirmed progress");
    }
    Ok(())
}
#[pyfunction]
fn delegation_archive<'p>(actor: &Obj<'p>, turn: &Obj<'p>, index: &Obj<'p>) -> PyResult<Obj<'p>> {
    authorize(actor, turn)?;
    let route = get(&actor.getattr("_by_name")?, "use_connector_tool")?;
    let archive = default_attr(&route, "archive_model_context")?;
    if !actor.getattr("_allowed")?.contains("use_connector_tool")?
        || route.is_none()
        || archive.is_none()
        || !route.call_method1("available_for", (turn,))?.is_truthy()?
    {
        return conflict(actor.py(), "historical context reader is not admitted");
    }
    let manifest = archive.call1((turn, index))?;
    authorize(actor, turn)?;
    Ok(manifest)
}
#[pyfunction]
fn delegation_guidance<'p>(
    actor: &Obj<'p>,
    turn: &Obj<'p>,
    available: &Obj<'p>,
) -> PyResult<Bound<'p, PyTuple>> {
    authorize(actor, turn)?;
    let py = actor.py();
    let allowed = actor.getattr("_allowed")?;
    let mut names = Vec::new();
    for value in available.try_iter()? {
        let key = value?;
        if allowed.contains(&key)? {
            names.push(key)
        }
    }
    let names = PyTuple::new(py, names)?;
    let values = PyDict::new(py);
    let skill = actor.getattr("_skill_hints")?;
    if skill.is_truthy()? {
        for hint in skill.call1((turn, &names))?.try_iter()? {
            values.set_item(hint?, py.None())?
        }
    }
    for tool in actor.getattr("_tools")?.try_iter()? {
        let guidance = default_attr(&tool?, "conversation_instructions")?;
        if guidance.is_callable() {
            for hint in guidance.call1((turn, &names))?.try_iter()? {
                values.set_item(hint?, py.None())?
            }
        }
    }
    PyTuple::new(py, values.keys().iter())
}

fn physical<'p>(actor: &Obj<'p>, logical: &Obj<'p>) -> PyResult<(Obj<'p>, Option<Obj<'p>>)> {
    if !logical.is_exact_instance_of::<PyInt>() || logical.lt(0)? {
        return conflict(actor.py(), "background action index differs");
    }
    let read = actor.getattr("recorded_action_slots")?;
    if read.is_none() || logical.ge(1_u64 << 40)? {
        return Ok((logical.clone(), None));
    }
    let mut slots = actor.getattr("_recovered_slots")?;
    if slots.is_none() {
        slots = actor
            .py()
            .import("builtins")?
            .call_method1("tuple", (read.call0()?,))?;
        let mut next = 0_i64.into_pyobject(actor.py())?.into_any();
        for row in slots.try_iter()? {
            let step = row?.get_item(0)?;
            if step.ge(&next)? {
                next = step.add(1)?
            }
        }
        actor.setattr("_next_physical", next)?;
        actor.setattr("_recovered_slots", &slots)?;
    }
    let count = slots.len()?;
    if logical.lt(count)? {
        let binding = slots.get_item(logical)?;
        return Ok((binding.get_item(0)?, Some(binding)));
    }
    Ok((actor.getattr("_next_physical")?.add(logical)?.sub(count)?, None))
}
// Pin mutable call arguments by digest. A physical slot can contain multiple
// historical providers; a logical slot always has exactly one identity.
fn remember<'p>(actor: &Obj<'p>, logical: &Obj<'p>, physical: &Obj<'p>, receipt: &Obj<'p>) -> PyResult<()> {
    let call = receipt.getattr("call")?;
    let slots = actor.getattr("_receipt_slots")?;
    let list = actor.getattr("receipts")?;
    let name = call.getattr("name")?;
    let id = call.getattr("call_id")?;
    let hash = canonical(&call.getattr("arguments")?)?;
    let previous = slots.call_method1("get", (logical,))?;
    if previous.is_none() {
        slots.set_item(logical, (list.len()?, physical, name, id, hash))?;
        list.call_method1("append", (receipt,))?;
    } else {
        if previous.get_item(1)?.ne(physical)?
            || previous.get_item(2)?.ne(name)?
            || previous.get_item(3)?.ne(id)?
            || previous.get_item(4)?.ne(hash)?
        {
            return conflict(actor.py(), "background action changed during recovery");
        }
        list.set_item(previous.get_item(0)?, receipt)?;
    }
    Ok(())
}
fn normalize<'p>(r: Obj<'p>) -> PyResult<Obj<'p>> {
    let py = r.py();
    let call = r.getattr("call")?;
    if matches!(
        call.getattr("name")?.extract::<String>().as_deref(),
        Ok("list_reusable_procedures"
            | "resolve_reusable_procedure"
            | "designate_reusable_procedure"
            | "run_reusable_procedure")
    ) {
        return py.import(CONVERSATION)?.call_method1(
            "ConversationActionReceipt",
            (
                call,
                dict!(py,"status"=>"verified","operation_result"=>r.getattr("output")?),
            ),
        );
    }
    Ok(r)
}
#[pyfunction]
fn delegation_pending<'p>(actor: &Obj<'p>, turn: &Obj<'p>, logical: &Obj<'p>) -> PyResult<Option<Obj<'p>>> {
    authorize(actor, turn)?;
    let py = actor.py();
    let (step, binding) = physical(actor, logical)?;
    let allowed = actor.getattr("_allowed")?;
    let kwargs = dict!(py,"step_index"=>&step);
    let mut found = None;
    if let Some(slot) = binding {
        let name = slot.get_item(1)?;
        let provider = actor.getattr("_by_name")?.call_method1("get", (&name,))?;
        if provider.is_none() || !allowed.contains(&name)? {
            return conflict(py, "recorded background action is no longer admitted");
        }
        let r = provider.call_method("pending", (turn,), Some(&kwargs))?;
        if r.is_none()
            || r.getattr("call")?.getattr("name")?.ne(name)?
            || r.getattr("call")?.getattr("call_id")?.ne(slot.get_item(2)?)?
        {
            return conflict(py, "recorded background action requires reconciliation");
        }
        found = Some(r);
    } else {
        for tool in actor.getattr("_tools")?.try_iter()? {
            let tool = tool?;
            if !allowed
                .call_method1("intersection", (tool.getattr("action_names")?,))?
                .is_truthy()?
            {
                continue;
            }
            let r = tool.call_method("pending", (turn,), Some(&kwargs))?;
            if !r.is_none() {
                if !allowed.contains(r.getattr("call")?.getattr("name")?)? || found.is_some() {
                    return conflict(py, "background action admission differs");
                }
                found = Some(r)
            }
        }
    }
    let Some(found) = found else { return Ok(None) };
    let receipt = normalize(found)?;
    remember(actor, logical, &step, &receipt)?;
    actor
        .getattr("recovered_call_ids")?
        .call_method1("add", (receipt.getattr("call")?.getattr("call_id")?,))?;
    Ok(Some(receipt))
}

#[pyfunction]
fn delegation_physical<'p>(actor: &Obj<'p>, logical: &Obj<'p>) -> PyResult<(Obj<'p>, Option<Obj<'p>>)> {
    physical(actor, logical)
}
#[pyfunction]
fn delegation_receipt<'p>(r: Obj<'p>) -> PyResult<Obj<'p>> {
    normalize(r)
}
#[pyfunction]
fn delegation_begin<'p>(
    actor: &Obj<'p>,
    turn: &Obj<'p>,
    call: &Obj<'p>,
    logical: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    authorize(actor, turn)?;
    let py = actor.py();
    let (step, binding) = physical(actor, logical)?;
    if binding.is_some() || actor.getattr("_receipt_slots")?.contains(logical)? {
        return conflict(py, "recorded background action must be recovered before new work");
    }
    let name = call.getattr("name")?;
    if !actor
        .call_method1("available_action_names", (turn,))?
        .contains(&name)?
    {
        if !actor.getattr("_final_checks")?.is_none() {
            return blocked(py, "final check cannot dispatch this action");
        }
        return conflict(py, "background action was not admitted");
    }
    let receipts = actor.getattr("receipts")?;
    let repair = actor.getattr("connector_repair")?;
    if !repair.is_none()
        && (repair.get_item(0)?.ne(&step)?
            || !repair
                .get_item(1)?
                .call_method1("accepts", (call, &receipts))?
                .is_truthy()?)
    {
        return blocked(
            py,
            "connector correction must preserve the slot and avoid repeated effects",
        );
    }
    let failed = actor.getattr("_failed_reads")?;
    if failed.is_truthy()? && failed.contains((&name, canonical(&call.getattr("arguments")?)?))? {
        actor.setattr("duplicate_read_declined", true)?;
        return failure(
            py,
            CONVERSATION,
            "ConversationReadAlreadyFailed",
            "Ik kon de informatie niet uitlezen en heb dezelfde stap niet herhaald.",
        );
    }
    let kw = dict!(py,"recovering"=>actor.getattr("recovering_skill")?);
    if !py
        .import("eva.application.skill_evidence")?
        .call_method("skill_followup_allowed", (&receipts, call), Some(&kw))?
        .is_truthy()?
    {
        return blocked(py, "skill recovery cannot repeat or substitute this action");
    }
    if name.eq(SAVE)? {
        new_evidence(&receipts, call)?
    }
    if !actor.getattr("_final_checks")?.is_none() {
        let independent = actor.getattr("_independent")?;
        if name.eq(SAVE)? {
            let progress = actor.getattr("_preserved_steps")?;
            let steps = call.getattr("arguments")?.get_item("steps")?;
            if !py
                .import(CHECKS)?
                .call_method1(
                    "progress_advances",
                    (progress, steps, independent.getattr("blocked_only")?),
                )?
                .is_truthy()?
            {
                return blocked(py, "final check must preserve blockers and prior results");
            }
        } else if !independent.call_method1("permits", (call,))?.is_truthy()? {
            return blocked(py, "final check must stay on an existing source");
        } else if independent
            .call_method1("duplicate", (call, &receipts))?
            .is_truthy()?
        {
            return blocked(py, "final check already present in the task journal");
        }
    }
    let maximum = actor.getattr("_maximum_calls")?;
    let calls = actor.getattr("calls")?;
    if calls.ge(&maximum)? || actor.getattr("dispatches")?.ge(&maximum)? {
        return Err(PyErr::from_value(
            py.import(RUNNER)?.call_method0("_StepNotStarted")?,
        ));
    }
    actor.setattr("calls", calls.add(1)?)?;
    let observer = actor.getattr("_activity_observer")?;
    if !observer.is_none() {
        observer.call0()?;
    }
    Ok(step)
}
#[pyfunction]
fn delegation_end<'p>(
    actor: &Obj<'p>,
    turn: &Obj<'p>,
    call: &Obj<'p>,
    logical: &Obj<'p>,
    step: &Obj<'p>,
    receipt: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = actor.py();
    actor.setattr("connector_repair", py.None())?;
    let observer = actor.getattr("_activity_observer")?;
    if !observer.is_none() {
        observer.call0()?;
    }
    remember(actor, logical, step, receipt)?;
    let name = call.getattr("name")?;
    if name.eq("run_tool_program")? {
        let result = get(&receipt.getattr("output")?, "program_result")?;
        if result.is_instance_of::<PyDict>() {
            let error = get(&result, "error")?;
            if error.is_instance_of::<PyDict>() && get(&error, "code")?.eq("step_limit")? {
                let count = get(&result, "subcalls")?;
                let count = if count.is_exact_instance_of::<PyInt>() && count.gt(0)? {
                    count
                } else {
                    0_i64.into_pyobject(py)?.into_any()
                };
                return Err(PyErr::from_value(
                    py.import(RUNNER)?.call_method1("_StepNotStarted", (count,))?,
                ));
            }
        }
    }
    actor.setattr("duplicate_read_declined", false)?;
    if completion_read_error(receipt)? {
        actor
            .getattr("_failed_reads")?
            .call_method1("add", ((name, canonical(&call.getattr("arguments")?)?),))?;
    }
    if !actor.getattr("_final_checks")?.is_none() {
        let validator = py.import(RUNNER)?.getattr("_has_completed_tool_evidence")?;
        let checks = actor
            .getattr("_independent")?
            .call_method1("after_check", (receipt, validator))?;
        actor.setattr("_final_checks", checks)?;
    }
    authorize(actor, turn)?;
    Ok(receipt.clone())
}
register!(
    delegation_catalog,
    delegation_names,
    delegation_checks,
    delegation_advance,
    delegation_archive,
    delegation_guidance,
    delegation_pending,
    delegation_physical,
    delegation_receipt,
    delegation_begin,
    delegation_end
);
