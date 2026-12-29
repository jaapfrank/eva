//! One pass over verified task receipts. A saved component only covers the
//! latest proposal. Catalog lookups cannot repair a missing operation.
use super::Obj;
use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyInt, PySlice};

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(completed_tool_evidence, m)?)
}

fn field<'p>(obj: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    obj.call_method1("get", (key,))
}

fn flag(obj: &Obj<'_>, key: &str) -> PyResult<Option<bool>> {
    let v = field(obj, key)?;
    v.is_exact_instance_of::<PyBool>()
        .then(|| v.is_truthy())
        .transpose()
}

fn saved(component: &Obj<'_>, args: &Obj<'_>) -> PyResult<bool> {
    let step = field(args, "component_step")?;
    let content = field(args, "content")?;
    if !step.is_none() {
        return Ok(content.is_none()
            && step.is_exact_instance_of::<PyInt>()
            && step.ge(0)?
            && step.eq(field(component, "component_step")?)?);
    }
    let expected = field(component, "operation_result")?;
    if content.is_none() || !expected.is_instance_of::<PyDict>() {
        return Ok(false);
    }
    let py = component.py();
    match py.import("json")?.call_method1("loads", (content,)) {
        Ok(value) => value.eq(expected),
        Err(e) if e.is_instance_of::<PyTypeError>(py) || e.is_instance_of::<PyValueError>(py) => {
            Ok(false)
        }
        Err(e) => Err(e),
    }
}

#[pyfunction]
fn completed_tool_evidence(py: Python<'_>, receipts: &Obj<'_>) -> PyResult<bool> {
    let adapter = py.import("eva.adapters.connectors.delegated_completion")?;
    let outcomes = py.import("eva.application.outcome_learning")?;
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
        let verified = field(&out, "status")?.eq("verified")?;
        // A later proposal supersedes even a previously rejected comparison.
        match name {
            "draft_own_component_improvement"
            | "evaluate_own_component_improvement"
            | "prepare_own_component_release"
            | "compare_own_component_improvements" => {
                selection_valid = true;
                if name == "compare_own_component_improvements" {
                    let result = field(&out, "operation_result")?;
                    selection_valid = verified
                        && result.is_instance_of::<PyDict>()
                        && field(&result, "contract")?.eq("EvaComponentDevelopmentSelection/v1")?
                        && matches!(
                            field(&result, "state")?.extract::<&str>().ok(),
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
        if adapter
            .call_method1("recoverable_completion_context", (&row,))?
            .is_truthy()?
        {
            if !adapter
                .call_method1("undispatched_native_status_refusal", (&row,))?
                .is_truthy()?
            {
                done = false;
            }
            continue;
        }
        match name {
            "save_work_progress" | "get_delegated_work" | "list_programming_tools" => continue,
            _ if !verified => return Ok(false),
            "manage_own_runtime_repair" => {
                let args = call.getattr("arguments")?;
                if args.len()? != 1 {
                    continue;
                }
                let action = field(&args, "action")?;
                let result = field(&out, "operation_result")?;
                if !result.is_instance_of::<PyDict>() {
                    if action.eq("submit")? {
                        return Ok(false);
                    }
                    continue;
                }
                let accepted = flag(&result, "accepted")?;
                let installed = flag(&result, "installed")?;
                if action.eq("submit")? {
                    if accepted != Some(true) || installed != Some(false) {
                        return Ok(false);
                    }
                    done = true;
                } else if action.eq("status")? || action.eq("describe")? {
                    done |= (action.eq("status")? && accepted == Some(true) && installed.is_some())
                        || (accepted == Some(false)
                            && installed == Some(false)
                            && flag(&result, "repairable")? == Some(false)
                            && field(&result, "contract")?.eq("EvaRuntimeRepairSuperseded/v1")?
                            && field(&result, "state")?.eq("superseded_by_installed_release")?);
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
                let result = field(&out, "program_result")?;
                if !result.is_instance_of::<PyDict>()
                    || !field(&result, "contract")?.eq("EvaTaskToolProgram/v1")?
                {
                    return Ok(false);
                }
                let state = field(&result, "state")?;
                if state.eq("input_not_transferable")? || state.eq("execution_failed")? {
                    missing = true;
                    done = false;
                } else if !state.eq("completed")? {
                    return Ok(false);
                }
            }
            "read_home_assistant_inventory" => done = true,
            "home_assistant_request" => {
                let result = field(&out, "result")?;
                if !result.is_instance_of::<PyDict>() {
                    return Ok(false);
                }
                let Some(success) = flag(&result, "success")? else {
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
                let result = field(&out, "operation_result")?;
                if !result.is_instance_of::<PyDict>()
                    || !field(&result, "contract")?.eq("ProcedureReferenceAction/v1")?
                {
                    return Ok(false);
                }
                let status = field(&result, "status")?;
                match (name, status.extract::<&str>().ok()) {
                    ("list_reusable_procedures", Some("candidates"))
                    | ("resolve_reusable_procedure", Some("unavailable")) => {}
                    ("designate_reusable_procedure", Some("designated"))
                        if field(&result, "reference")?.is_truthy()? =>
                    {
                        done = true
                    }
                    ("resolve_reusable_procedure", Some("resolved"))
                        if field(&result, "references")?.is_truthy()? =>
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
                let result = field(&out, "programming_result")?;
                if !result.is_instance_of::<PyDict>() || flag(&result, "isError")? != Some(false) {
                    return Ok(false);
                }
                let tool = py
                    .import("eva.adapters.postgres.programming_actions")?
                    .call_method1("programming_tool_name", (&call,))?;
                done |= !matches!(
                    tool.extract::<&str>().ok(),
                    Some(
                        "start_process"
                            | "interact_with_process"
                            | "list_sessions"
                            | "list_processes"
                    )
                );
            }
            _ => {
                if outcomes
                    .call_method1("receipt_failures", (&row,))?
                    .is_truthy()?
                {
                    failed = true;
                    done = false;
                } else if !adapter
                    .call_method1("archive_receipt", (&row,))?
                    .is_truthy()?
                {
                    if failed || missing {
                        if outcomes
                            .call_method1("only_discovery", (&row,))?
                            .is_truthy()?
                        {
                            continue;
                        }
                        let prefix = receipts.get_item(PySlice::new(py, 0, index as isize, 1))?;
                        if adapter
                            .call_method1("catalog_receipt", (&row, prefix))?
                            .is_truthy()?
                        {
                            continue;
                        }
                    }
                    done = true;
                    failed = false;
                }
            }
        }
    }
    Ok(done && !failed && home && procedure && selection_valid && unsaved.is_none())
}
