//! One pass over verified task receipts. A saved component only covers the
//! latest proposal. Catalog lookups cannot repair a missing operation.
use super::tool_evidence::{catalog_at, tool_archive};
use super::Obj;
use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyInt, PyList, PyString, PyTuple};
// Only protocol constants are interned. Subclasses and other mappings can
// supply their own get() semantics, including error handling.
macro_rules! field {
    ($obj:expr, $key:literal) => {{
        let obj = $obj;
        $crate::evidence::get_field(obj, pyo3::intern!(obj.py(), $key))
    }};
}

mod reads;
pub(crate) use reads::{alternative_read, requires_read_grant, verification_read};
pub(crate) use reads::{recoverable_completion_context, recoverable_read_error};

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(completion_capacity, m)?)?;
    m.add_function(wrap_pyfunction!(completed_tool_evidence, m)?)?;
    reads::register(m)
}

#[pyfunction(signature = (remaining, receipts, response_headroom))]
pub(super) fn completion_capacity<'p>(
    remaining: &Obj<'p>,
    receipts: &Obj<'p>,
    response_headroom: Option<i64>,
) -> PyResult<(Bound<'p, PyDict>, String)> {
    let py = remaining.py();
    let data = PyDict::new(py);
    let Some(headroom) = response_headroom else { return Ok((data, String::new())) };
    let (mut open, mut blocked) = (0_i64, 0_i64);
    for index in (0..receipts.len()?).rev() {
        let row = receipts.get_item(index)?;
        let call = row.getattr("call")?;
        if !call.getattr("name")?.eq("save_work_progress")?
            || !field!(&row.getattr("output")?, "status")?.eq("verified")?
        {
            continue;
        }
        let steps = field!(&call.getattr("arguments")?, "steps")?;
        if steps.is_truthy()? {
            for step in steps.try_iter()? {
                let state = field!(&step?, "state")?;
                match state.extract::<&str>().ok() {
                    Some("working" | "pending") => open += 1,
                    Some("blocked") => {
                        open += 1;
                        blocked += 1;
                    }
                    _ => {}
                }
            }
        }
        break;
    }
    let models = remaining.get_item("model_runs")?.extract::<i64>()?;
    let tools = remaining.get_item("tool_calls")?.extract::<i64>()?;
    let usable = models.min(headroom).saturating_sub(1).min(tools).max(0);
    let reserve = 1 + i64::from(open > 0);
    let capacity = PyDict::new(py);
    capacity.set_item("action_turns_before_reply", usable)?;
    capacity.set_item("open_steps", open)?;
    capacity.set_item("blocked_steps", blocked)?;
    capacity.set_item("progress_update_needed", open > 0)?;
    capacity.set_item("spare_turns_after_check_and_progress", (usable - reserve).max(0))?;
    data.set_item("completion", capacity)?;
    let mut guidance = String::new();
    if usable == 0 {
        guidance.push_str(
            "Er is geen ruimte meer voor een actie én een antwoord. Meld nu bewijs en wat onbevestigd is. ",
        );
    } else if usable <= reserve + open.max(2) {
        guidance.push_str("Rond gericht af met bewaarde resultaten. Gebruik acties voor ontbrekend bewijs of een andere bron. Herhaal geen mislukte bron of onzekere wijziging. ");
        if open > 0 {
            guidance.push_str("Reserveer één actie voor het bijwerken van stappen na controle, vóór je antwoord. Open of geblokkeerd is niet voltooid. ");
        }
    }
    Ok((data, guidance))
}

fn get_field<'p>(obj: &Obj<'p>, key: &Bound<'p, PyString>) -> PyResult<Obj<'p>> {
    if let Ok(dict) = obj.cast_exact::<PyDict>() {
        return Ok(dict.get_item(key)?.unwrap_or_else(|| obj.py().None().into_bound(obj.py())));
    }
    obj.call_method1(pyo3::intern!(obj.py(), "get"), (key,))
}

fn flag(value: &Obj<'_>) -> Option<bool> {
    value.cast_exact::<PyBool>().ok().map(|b| b.is_true())
}

fn saved(component: &Obj<'_>, args: &Obj<'_>) -> PyResult<bool> {
    let step = field!(args, "component_step")?;
    let content = field!(args, "content")?;
    if !step.is_none() {
        return Ok(content.is_none()
            && step.is_exact_instance_of::<PyInt>()
            && step.ge(0)?
            && step.eq(field!(component, "component_step")?)?);
    }
    let expected = field!(component, "operation_result")?;
    if content.is_none() || !expected.is_instance_of::<PyDict>() {
        return Ok(false);
    }
    let py = component.py();
    match py.import("json")?.call_method1("loads", (content,)) {
        Ok(value) => value.eq(expected),
        Err(e) if e.is_instance_of::<PyTypeError>(py) || e.is_instance_of::<PyValueError>(py) => Ok(false),
        Err(e) => Err(e),
    }
}

#[pyfunction]
pub(crate) fn completed_tool_evidence(py: Python<'_>, receipts: &Obj<'_>) -> PyResult<bool> {
    // Both protocol checks below must see the same evidence as the scan.
    if !receipts.is_exact_instance_of::<PyList>() && !receipts.is_exact_instance_of::<PyTuple>() {
        return Ok(false);
    }
    let mut states = reads::StateReads::default();
    let mut after_failure = false;
    let mut catalog_only = false;
    let mut unsaved = None;
    let mut selection_valid = true;
    let (mut failed, mut missing, mut done) = (false, false, false);
    let (mut home, mut procedure) = (true, true);
    for (index, row) in receipts.try_iter()?.enumerate() {
        let row = row?;
        let call = row.getattr("call")?;
        let name = call.getattr("name")?;
        let name = name.extract::<&str>()?;
        let out = row.getattr("output")?;
        let verified = field!(&out, "status")?.eq("verified")?;
        // A later proposal supersedes even a previously rejected comparison.
        match name {
            "draft_own_component_improvement"
            | "evaluate_own_component_improvement"
            | "prepare_own_component_release"
            | "compare_own_component_improvements" => {
                selection_valid = true;
                if name == "compare_own_component_improvements" {
                    let result = field!(&out, "operation_result")?;
                    selection_valid = verified
                        && result.is_instance_of::<PyDict>()
                        && field!(&result, "contract")?.eq("EvaComponentDevelopmentSelection/v1")?
                        && matches!(
                            field!(&result, "state")?.extract::<&str>().ok(),
                            Some("candidate_selected" | "baseline_retained")
                        );
                }
                unsaved = Some(out.clone());
            }
            "save_workspace_document" if verified => {
                if let Some(component) = &unsaved {
                    if saved(component, &call.getattr("arguments")?)? {
                        unsaved = None;
                    }
                }
            }
            _ => {}
        }
        let context = reads::recovery(&row, name, &call, &out)?;
        if let Some(context) = states.record(name, &call, &out, context)? {
            if context != reads::Recovery::StatusRefusal {
                done = false;
            }
            // A refused lookup preserves prior proof unless followed only by a catalog.
            after_failure = true;
            catalog_only = false;
            continue;
        }
        if after_failure && !matches!(name, "save_work_progress" | "get_delegated_work") {
            catalog_only = verified && (tool_archive(&row)? || catalog_at(&row, receipts, index)?);
            after_failure = catalog_only;
        }
        match name {
            "save_work_progress" | "get_delegated_work" | "list_programming_tools" => continue,
            _ if !verified => return Ok(false),
            "manage_own_runtime_repair" => {
                let args = call.getattr("arguments")?;
                if args.len()? != 1 {
                    continue;
                }
                let action = field!(&args, "action")?;
                let result = field!(&out, "operation_result")?;
                if !result.is_instance_of::<PyDict>() {
                    if action.eq("submit")? {
                        return Ok(false);
                    }
                    continue;
                }
                let accepted = flag(&field!(&result, "accepted")?);
                let installed = flag(&field!(&result, "installed")?);
                if action.eq("submit")? {
                    if accepted != Some(true) || installed != Some(false) {
                        return Ok(false);
                    }
                    done = true;
                } else if action.eq("status")? || action.eq("describe")? {
                    done |= (action.eq("status")? && accepted == Some(true) && installed.is_some())
                        || (accepted == Some(false)
                            && installed == Some(false)
                            && flag(&field!(&result, "repairable")?) == Some(false)
                            && field!(&result, "contract")?.eq("EvaRuntimeRepairSuperseded/v1")?
                            && field!(&result, "state")?.eq("superseded_by_installed_release")?);
                }
            }
            "save_private_draft" => {
                if py
                    .import("eva.adapters.postgres.private_work_draft")?
                    .call_method1("draft_output", (&row,))?
                    .is_none()
                {
                    return Ok(false);
                }
                done = true;
            }
            "run_tool_program" => {
                let result = field!(&out, "program_result")?;
                if !result.is_instance_of::<PyDict>()
                    || !field!(&result, "contract")?.eq("EvaTaskToolProgram/v1")?
                {
                    return Ok(false);
                }
                let state = field!(&result, "state")?;
                if state.eq("input_not_transferable")? || state.eq("execution_failed")? {
                    missing = true;
                    done = false;
                } else if !state.eq("completed")? {
                    return Ok(false);
                }
            }
            "read_home_assistant_inventory" => done = true,
            "home_assistant_request" => {
                let result = field!(&out, "result")?;
                if !result.is_instance_of::<PyDict>() {
                    return Ok(false);
                }
                let Some(success) = flag(&field!(&result, "success")?) else {
                    return Ok(false);
                };
                home = success;
                if success {
                    failed = false;
                    done = true;
                }
            }
            "list_reusable_procedures"
            | "resolve_reusable_procedure"
            | "designate_reusable_procedure"
            | "run_reusable_procedure" => {
                let result = field!(&out, "operation_result")?;
                if !result.is_instance_of::<PyDict>()
                    || !field!(&result, "contract")?.eq("ProcedureReferenceAction/v1")?
                {
                    return Ok(false);
                }
                let status = field!(&result, "status")?;
                match (name, status.extract::<&str>().ok()) {
                    ("list_reusable_procedures", Some("candidates"))
                    | ("resolve_reusable_procedure", Some("unavailable")) => {}
                    ("designate_reusable_procedure", Some("designated"))
                        if field!(&result, "reference")?.is_truthy()? =>
                    {
                        done = true
                    }
                    ("resolve_reusable_procedure", Some("resolved"))
                        if field!(&result, "references")?.is_truthy()? =>
                    {
                        done = true
                    }
                    ("run_reusable_procedure", Some("execution_completed")) => {
                        procedure = true;
                        done = true;
                    }
                    ("run_reusable_procedure", Some("execution_failed")) => procedure = false,
                    _ => return Ok(false),
                }
            }
            "use_programming_tool" | "write_programming_file" | "start_programming_process" => {
                let result = field!(&out, "programming_result")?;
                if !result.is_instance_of::<PyDict>() || flag(&field!(&result, "isError")?) != Some(false) {
                    return Ok(false);
                }
                let tool = py
                    .import("eva.adapters.postgres.programming_actions")?
                    .call_method1("programming_tool_name", (&call,))?;
                done |= !matches!(
                    tool.extract::<&str>().ok(),
                    Some("start_process" | "interact_with_process" | "list_sessions" | "list_processes")
                );
            }
            _ => {
                if !crate::work::receipt_failures(&row)?.is_empty() {
                    failed = true;
                    done = false;
                } else if !tool_archive(&row)? {
                    if failed || missing {
                        let catalog = py.import("eva.application.outcome_learning")?.getattr("CATALOG")?;
                        if crate::work::only_discovery(&row, &catalog)? {
                            continue;
                        }
                        if catalog_at(&row, receipts, index)? {
                            continue;
                        }
                    }
                    done = true;
                    failed = false;
                }
            }
        }
    }
    if !done
        || failed
        || !home
        || !procedure
        || !selection_valid
        || unsaved.is_some()
        || catalog_only
        || states.unresolved()
    {
        return Ok(false);
    }
    // Preserve each protocol's own lossless JSON and skill verification.
    let rest = py
        .import("eva.adapters.connectors.home_assistant_completion")?
        .call_method1("rest_change_verified", (receipts,))?;
    Ok(!rest.is(PyBool::new(py, false))
        && py.import("eva.application.skill_evidence")?.call_method1("skill_gap", (receipts,))?.is_none())
}
