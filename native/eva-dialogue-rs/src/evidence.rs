//! One pass over verified task receipts. A saved component only covers the
//! latest proposal. Catalog lookups cannot repair a missing operation.
use super::Obj;
use crate::tool_evidence::{tool_archive, tool_catalog, tool_discovery_only};
use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyInt, PySlice};
use pyo3::types::{PyList, PyString};
use std::collections::{HashMap, HashSet};

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    macro_rules! register {
        ($($f:ident),+) => { $(m.add_function(wrap_pyfunction!($f,m)?)?;)+ };
    }
    register!(
        completed_tool_evidence,
        completion_read_error,
        completion_recoverable,
        completion_status_refusal,
        completion_capacity,
        completion_unresolved,
        completion_catalog,
        completion_review
    );
    Ok(())
}

fn field<'p>(obj: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    if let Ok(d) = obj.cast_exact::<PyDict>() {
        return Ok(d
            .get_item(key)?
            .unwrap_or_else(|| obj.py().None().into_bound(obj.py())));
    }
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
        Err(e) if e.is_instance_of::<PyTypeError>(py) || e.is_instance_of::<PyValueError>(py) => Ok(false),
        Err(e) => Err(e),
    }
}

fn verified(receipts: &Obj<'_>) -> PyResult<bool> {
    let py = receipts.py();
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
        match classify(&row, name, &out, None)? {
            Context::Refusal => continue,
            Context::Read | Context::Other => {
                done = false;
                continue;
            }
            Context::None => {}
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
                    Some("start_process" | "interact_with_process" | "list_sessions" | "list_processes")
                );
            }
            _ => {
                if outcomes.call_method1("receipt_failures", (&row,))?.is_truthy()? {
                    failed = true;
                    done = false;
                } else if !tool_archive(&row)? {
                    if failed || missing {
                        if outcomes.call_method1("only_discovery", (&row,))?.is_truthy()? {
                            continue;
                        }
                        let prefix = receipts.get_item(PySlice::new(py, 0, index as isize, 1))?;
                        if tool_catalog(&row, &prefix)? {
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

const READS: &str = "eva.application.read_alternative";
const API: &str = "home_assistant_request";
const INVENTORY: &str = "read_home_assistant_inventory";
const STATE: &str = "read_home_assistant_state";

#[derive(PartialEq, Eq)]
enum Context {
    None,
    Read,
    Refusal,
    Other,
}

fn classify(row: &Obj<'_>, name: &str, out: &Obj<'_>, target_failed: Option<bool>) -> PyResult<Context> {
    let status = field(out, "status")?;
    let failed = status.eq("failed")?;
    if name == API
        && match target_failed {
            Some(failed) => failed,
            None => row
                .py()
                .import(READS)?
                .call_method1("failed_state_target", (row,))?
                .is_truthy()?,
        }
    {
        return Ok(Context::Read);
    }
    if failed || status.eq("timed_out")? {
        let proof = field(out, "proof")?;
        if proof.is_instance_of::<PyDict>() {
            let evidence = field(&proof, "evidence")?;
            if evidence.is_instance_of::<PyDict>() {
                let source = field(&evidence, "source")?;
                if failed
                    && flag(out, "recoverable_pre_dispatch_refusal")? == Some(true)
                    && field(&evidence, "provider_execution")?.eq("not_started")?
                {
                    if name == "manage_connected_services"
                        && source.eq("native_connector_status_pre_dispatch_refusal")?
                        && field(&evidence, "operation_kind")?.eq("read")?
                    {
                        let args = row.getattr("call")?.getattr("arguments")?;
                        let binding = field(&evidence, "resume_binding")?;
                        if args.len()? == 1
                            && field(&args, "action")?.eq("status")?
                            && binding.is_instance_of::<PyDict>()
                            && binding.is_truthy()?
                        {
                            return Ok(Context::Refusal);
                        }
                    }
                    if name == "research_current_options"
                        && source.eq("native_research_certified_pre_dispatch_refusal")?
                        && field(&evidence, "certificate_sha256")?
                            .eq("f9707883bf69747df06f1b42fd24fdf4d07e16b87f103108f7e054a75f3256b1")?
                    {
                        return Ok(Context::Other);
                    }
                }
                if flag(out, "recoverable_read_error")? == Some(true)
                    && field(&evidence, "operation_kind")?.eq("read")?
                {
                    let recoverable = match source.extract::<&str>().ok() {
                        Some("public_research_source_read_error") => {
                            failed
                                && name == "research_current_options"
                                && flag(&evidence, "provider_completed")? == Some(true)
                        }
                        Some("native_research_explicit_owner_resume") => {
                            failed
                                && name == "research_current_options"
                                && field(&evidence, "resume_binding")?.is_instance_of::<PyDict>()
                        }
                        Some("mcp_gateway_read_error" | "home_assistant_inventory_read_error") => failed,
                        Some("home_assistant_api_read_error") => true,
                        _ => false,
                    };
                    if recoverable {
                        return Ok(Context::Read);
                    }
                }
            }
        }
    }
    if name == "use_connector_tool"
        && status.eq("selection_invalid")?
        && field(out, "source")?.eq("stored_connector_result")?
        && flag(out, "external_state_verified")? == Some(false)
    {
        let tool = field(&row.getattr("call")?.getattr("arguments")?, "tool_id")?;
        if tool.is_instance_of::<PyString>()
            && tool
                .call_method1(
                    "startswith",
                    (row.py()
                        .import("eva.adapters.postgres.connector_results")?
                        .getattr("READER_PREFIX")?,),
                )?
                .is_truthy()?
        {
            return Ok(Context::Other);
        }
    }
    Ok(Context::None)
}
fn context(row: &Obj<'_>) -> PyResult<Context> {
    let name = row.getattr("call")?.getattr("name")?;
    classify(row, name.extract()?, &row.getattr("output")?, None)
}
#[pyfunction]
pub(crate) fn completion_recoverable(row: &Obj<'_>) -> PyResult<bool> {
    Ok(context(row)? != Context::None)
}
#[pyfunction]
pub(crate) fn completion_read_error(row: &Obj<'_>) -> PyResult<bool> {
    Ok(context(row)? == Context::Read)
}
#[pyfunction]
fn completion_status_refusal(row: &Obj<'_>) -> PyResult<bool> {
    Ok(context(row)? == Context::Refusal)
}

#[pyfunction]
pub(crate) fn completion_capacity<'p>(
    remaining: &Obj<'p>,
    receipts: &Obj<'p>,
    headroom: &Obj<'p>,
) -> PyResult<(Bound<'p, PyDict>, String)> {
    let py = remaining.py();
    let result = PyDict::new(py);
    if headroom.is_none() {
        return Ok((result, String::new()));
    }
    let mut open = 0i64;
    let mut blocked = 0i64;
    for i in (0..receipts.len()?).rev() {
        let row = receipts.get_item(i)?;
        let call = row.getattr("call")?;
        if call.getattr("name")?.ne("save_work_progress")?
            || field(&row.getattr("output")?, "status")?.ne("verified")?
        {
            continue;
        }
        let steps = field(&call.getattr("arguments")?, "steps")?;
        if steps.is_truthy()? {
            for step in steps.try_iter()? {
                match field(&step?, "state")?.extract::<&str>().ok() {
                    Some("blocked") => {
                        blocked += 1;
                        open += 1
                    }
                    Some("working" | "pending") => open += 1,
                    _ => {}
                }
            }
        }
        break;
    }
    let usable = remaining
        .get_item("model_runs")?
        .extract::<i64>()?
        .min(headroom.extract()?)
        .saturating_sub(1)
        .min(remaining.get_item("tool_calls")?.extract()?)
        .max(0);
    let reserved = if open > 0 { 2 } else { 1 };
    let capacity = PyDict::new(py);
    capacity.set_item("action_turns_before_reply", usable)?;
    capacity.set_item("open_steps", open)?;
    capacity.set_item("blocked_steps", blocked)?;
    capacity.set_item("progress_update_needed", open > 0)?;
    capacity.set_item("spare_turns_after_check_and_progress", (usable - reserved).max(0))?;
    result.set_item("completion", capacity)?;
    let mut guidance = String::new();
    if usable == 0 {
        guidance.push_str("Er is geen ruimte meer voor een actie én een antwoord. Geef nu het gecontroleerde resultaat en benoem precies wat nog onbevestigd is. ")
    } else if usable <= reserved + open.max(2) {
        guidance.push_str("Rond nu gericht af. Gebruik de bewaarde resultaten en besteed de beschikbare acties aan ontbrekend bewijs of een andere bruikbare bron. Laat extra detailonderzoek achterwege. Herhaal geen mislukte bron of onzekere wijziging. ");
        if open > 0 {
            guidance.push_str("Reserveer één actie voor het actualiseren van de bestaande stappen na controle, vóór je slotantwoord. Een open of geblokkeerde stap is geen voltooiing. ")
        }
    }
    Ok((result, guidance))
}

fn catalog_row<'p>(row: &Obj<'p>, rows: &Obj<'p>, index: usize) -> PyResult<bool> {
    if tool_archive(row)? {
        return Ok(true);
    }
    let prefix = rows.get_item(PySlice::new(rows.py(), 0, index as isize, 1))?;
    tool_catalog(row, &prefix)
}
#[pyfunction]
fn completion_catalog(rows: &Obj<'_>, alternatives: bool) -> PyResult<bool> {
    let mut found = false;
    for i in (0..rows.len()?).rev() {
        let row = rows.get_item(i)?;
        let name = row.getattr("call")?.getattr("name")?;
        let name = name.extract::<&str>()?;
        let out = row.getattr("output")?;
        let target = name == API
            && rows
                .py()
                .import(READS)?
                .call_method1("failed_state_target", (&row,))?
                .is_truthy()?;
        if target || field(&out, "status")?.ne("verified")? {
            let kind = classify(&row, name, &out, Some(target))?;
            if alternatives && !found && kind == Context::Read {
                continue;
            }
            return Ok(found && kind != Context::None);
        }
        if matches!(name, "save_work_progress" | "get_delegated_work") {
            continue;
        }
        if !catalog_row(&row, rows, i)? {
            return Ok(false);
        }
        found = true;
    }
    Ok(false)
}

fn known(v: &Obj<'_>) -> PyResult<bool> {
    if !v.is_instance_of::<PyString>() {
        return Ok(false);
    }
    let state = v.call_method0("strip")?.call_method0("casefold")?;
    Ok(!matches!(
        state.extract::<&str>()?,
        "" | "unknown" | "unavailable"
    ))
}
fn clear_entity(missing: &mut HashSet<String>, row: &Obj<'_>) -> PyResult<()> {
    if row.is_instance_of::<PyDict>() {
        if let Ok(id) = field(row, "entity_id")?.extract::<String>() {
            if missing.contains(&id) && known(&field(row, "state")?)? {
                missing.remove(&id);
            }
        }
    }
    Ok(())
}
#[pyfunction]
fn completion_unresolved(rows: &Obj<'_>) -> PyResult<bool> {
    let py = rows.py();
    let mut missing = HashSet::<String>::new();
    for row in rows.try_iter()? {
        let row = row?;
        let call = row.getattr("call")?;
        let name = call.getattr("name")?;
        let name = name.extract::<&str>()?;
        let failure = match name {
            API => "failed_state_target",
            INVENTORY => "failed_inventory_target",
            STATE if !missing.is_empty() => "",
            _ => continue,
        };
        if !failure.is_empty() {
            let failed = py.import(READS)?.call_method1(failure, (&row,))?;
            if failed.is_truthy()? {
                missing.insert(failed.extract()?);
                continue;
            }
        }
        if missing.is_empty() {
            continue;
        }
        let out = row.getattr("output")?;
        if field(&out, "status")?.ne("verified")? {
            continue;
        }
        let args = call.getattr("arguments")?;
        match name {
            INVENTORY if !field(&args, "snapshot_sha256")?.is_truthy()? => {
                let page = field(&out, "inventory")?;
                if !page.is_instance_of::<PyDict>() || field(&page, "section")?.ne("entities")? {
                    continue;
                }
                let items = field(&page, "items")?;
                if let Ok(list) = items.cast::<PyList>() {
                    for item in list.iter() {
                        clear_entity(&mut missing, &item)?
                    }
                }
            }
            STATE => {
                let state = field(&out, "state")?;
                let target = field(&args, "target")?;
                if state.is_instance_of::<PyDict>()
                    && target.is_instance_of::<PyString>()
                    && field(&state, "entity_id")?.eq(target)?
                    && field(&state, "source")?.eq("home_assistant_state")?
                {
                    clear_entity(&mut missing, &state)?
                }
            }
            API if field(&args, "method")?.eq("GET")? => {
                let result = field(&out, "result")?;
                if !result.is_instance_of::<PyDict>() || flag(&result, "success")? != Some(true) {
                    continue;
                }
                let target = py.import(READS)?.call_method1("state_read_target", (&row,))?;
                let Ok(id) = target.extract::<&str>() else {
                    continue;
                };
                if !missing.contains(id) {
                    continue;
                }
                let value = match py
                    .import("json")?
                    .call_method1("loads", (field(&result, "response_json")?,))
                {
                    Ok(v) => v,
                    Err(e) if e.is_instance_of::<PyValueError>(py) || e.is_instance_of::<PyTypeError>(py) => {
                        continue
                    }
                    Err(e) => return Err(e),
                };
                if (field(&args, "response_pointer")?.eq("/state")? && known(&value)?)
                    || (value.is_instance_of::<PyDict>()
                        && field(&value, "entity_id")?.eq(id)?
                        && known(&field(&value, "state")?)?)
                {
                    missing.remove(id);
                }
            }
            _ => {}
        }
    }
    Ok(!missing.is_empty())
}

fn gap<'p>(rows: &Obj<'p>) -> PyResult<Obj<'p>> {
    rows.py()
        .import("eva.application.skill_evidence")?
        .call_method1("skill_gap", (rows,))
}
fn rest(rows: &Obj<'_>) -> PyResult<bool> {
    let py = rows.py();
    let change = py
        .import("eva.adapters.connectors.home_assistant_completion")?
        .call_method1("rest_change_verified", (rows,))?;
    Ok(!change.is(PyBool::new(py, false)))
}
#[pyfunction]
fn completed_tool_evidence(receipts: &Obj<'_>) -> PyResult<bool> {
    Ok(!completion_catalog(receipts, false)?
        && !completion_unresolved(receipts)?
        && rest(receipts)?
        && gap(receipts)?.is_none()
        && verified(receipts)?)
}

// A snapshot lasts only for this response. Replaying a slot can replace its
// output in place, so neither the list length nor call IDs are a safe cache.
#[pyfunction]
fn completion_review<'p>(rows: &Obj<'p>, completed: bool) -> PyResult<(Obj<'p>, bool, bool, bool, bool)> {
    let gap = if completed {
        rows.py().None().into_bound(rows.py())
    } else {
        gap(rows)?
    };
    let mut packages = HashMap::new();
    for item in rows.try_iter()? {
        let result = field(&item?.getattr("output")?, "operation_result")?;
        if result.is_instance_of::<PyDict>() && field(&result, "contract")?.eq("EvaOwnedPackageHandoff/v1")? {
            let pending = matches!(
                field(&result, "state")?.extract::<&str>().ok(),
                Some(
                    "waiting_for_builder"
                        | "awaiting_independent_review"
                        | "waiting_for_configuration"
                        | "application_requested"
                )
            );
            packages.insert(result.get_item("review_id")?.extract::<String>()?, pending);
        }
    }
    let pending = packages.into_values().any(|v| v);
    let discovered = tool_discovery_only(rows)?;
    let catalog = discovered || (!completed && completion_catalog(rows, false)?);
    let unresolved = !completed && completion_unresolved(rows)?;
    Ok((gap, pending, discovered, catalog, unresolved))
}
