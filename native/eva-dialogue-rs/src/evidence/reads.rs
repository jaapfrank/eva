//! Source checks for the delegated runner. A catalogue never proves a read,
//! and a failed state lookup needs evidence for the same entity.
use super::{field, flag, Obj};
use crate::tool_evidence::{catalog_at, tool_archive};
use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString};
use std::collections::HashSet;

const ADAPTER: &str = "eva.adapters.connectors.delegated_completion";
const READ: &str = "eva.application.read_alternative";

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(catalog_after_failed_read, m)?)?;
    m.add_function(wrap_pyfunction!(failed_catalog_read_notice, m)?)?;
    m.add_function(wrap_pyfunction!(unresolved_state_read, m)?)?;
    m.add_function(wrap_pyfunction!(interrupted_program_notice, m)?)
}

#[pyfunction(signature = (receipts, *, include_failed_alternatives=false))]
fn catalog_after_failed_read(receipts: &Obj<'_>, include_failed_alternatives: bool) -> PyResult<bool> {
    let py = receipts.py();
    let adapter = py.import(ADAPTER)?;
    let reads = py.import(READ)?;
    let mut catalog = false;
    for index in (0..receipts.len()?).rev() {
        let row = receipts.get_item(index)?;
        // Only a final notice may look beyond a failed alternative. This does
        // not extend the worker's permission to try a different operation.
        if include_failed_alternatives && !catalog
            && adapter.call_method1("recoverable_read_error", (&row,))?.is_truthy()?
        {
            continue;
        }
        let output = row.getattr("output")?;
        let name = row.getattr("call")?.getattr("name")?;
        if !field(&output, "status")?.eq("verified")?
            || (name.eq("home_assistant_request")? && reads.call_method1("failed_state_target", (&row,))?.is_truthy()?)
        {
            return Ok(catalog && adapter.call_method1("recoverable_completion_context", (&row,))?.is_truthy()?);
        }
        if name.eq("save_work_progress")? || name.eq("get_delegated_work")? {
            continue;
        }
        if !tool_archive(&row)? && !catalog_at(&row, receipts, index)? {
            return Ok(false);
        }
        catalog = true;
    }
    Ok(false)
}

#[pyfunction]
fn failed_catalog_read_notice(receipts: &Obj<'_>) -> PyResult<Option<&'static str>> {
    if !catalog_after_failed_read(receipts, true)? {
        return Ok(None);
    }
    let py = receipts.py();
    let adapter = py.import(ADAPTER)?;
    for (index, row) in receipts.try_iter()?.enumerate() {
        let row = row?;
        if field(&row.getattr("output")?, "status")?.eq("verified")?
            && !tool_archive(&row)? && !catalog_at(&row, receipts, index)?
            // The adapter also checks HA write readback and unresolved skill gaps.
            && adapter.call_method1("completed_tool_evidence", (PyList::new(py, [&row])?,))?.is_truthy()?
        {
            return Ok(Some("Ik kon de gevraagde informatie niet uitlezen. De eerder gecontroleerde deelresultaten zijn bewaard."));
        }
    }
    Ok(Some("Ik kon de gevraagde informatie niet uitlezen. Ik heb de beschikbare hulpmiddelen bekeken, maar het antwoord nog niet kunnen controleren."))
}

fn known(value: &Obj<'_>) -> PyResult<bool> {
    if !value.is_instance_of::<PyString>() {
        return Ok(false);
    }
    let state = value.call_method0("strip")?.call_method0("casefold")?;
    Ok(state.is_truthy()? && !state.eq("unknown")? && !state.eq("unavailable")?)
}

fn inventory(output: &Obj<'_>, missing: &mut HashSet<String>) -> PyResult<()> {
    let page = field(output, "inventory")?;
    if !page.is_instance_of::<PyDict>() || !field(&page, "section")?.eq("entities")? {
        return Ok(());
    }
    let rows = field(&page, "items")?;
    if let Ok(items) = rows.cast::<PyList>() {
        for row in items.iter() {
            if !row.is_instance_of::<PyDict>() {
                continue;
            }
            if let Ok(target) = field(&row, "entity_id")?.extract::<String>() {
                if missing.contains(&target) && known(&field(&row, "state")?)? {
                    missing.remove(&target);
                }
            }
        }
    }
    Ok(())
}

fn matches_state(value: &Obj<'_>, target: &str) -> PyResult<bool> {
    Ok(value.is_instance_of::<PyDict>()
        && field(value, "entity_id")?.eq(target)?
        && known(&field(value, "state")?)?)
}

fn rest_state(result: &Obj<'_>, args: &Obj<'_>, target: &str) -> PyResult<bool> {
    let py = result.py();
    let value = match py.import("json")?.call_method1("loads", (field(result, "response_json")?,)) {
        Ok(value) => value,
        Err(err) if err.is_instance_of::<PyTypeError>(py) || err.is_instance_of::<PyValueError>(py) => {
            return Ok(false);
        }
        Err(err) => return Err(err),
    };
    Ok((field(args, "response_pointer")?.eq("/state")? && known(&value)?)
        || matches_state(&value, target)?)
}

#[pyfunction]
fn unresolved_state_read(receipts: &Obj<'_>) -> PyResult<bool> {
    let reads = receipts.py().import(READ)?;
    let mut missing = HashSet::new();
    for row in receipts.try_iter()? {
        let row = row?;
        let call = row.getattr("call")?;
        let name = call.getattr("name")?;
        let name = name.extract::<&str>()?;
        let failure: Option<String> = match name {
            "home_assistant_request" => reads.call_method1("failed_state_target", (&row,))?.extract()?,
            "read_home_assistant_inventory" => reads.call_method1("failed_inventory_target", (&row,))?.extract()?,
            "read_home_assistant_state" => None,
            _ => continue,
        };
        if let Some(target) = failure {
            missing.insert(target);
            continue;
        }
        let output = row.getattr("output")?;
        if missing.is_empty() || !field(&output, "status")?.eq("verified")? {
            continue;
        }
        let args = call.getattr("arguments")?;
        match name {
            "read_home_assistant_inventory" if !field(&args, "snapshot_sha256")?.is_truthy()? => {
                inventory(&output, &mut missing)?;
            }
            "read_home_assistant_state" => {
                let state = field(&output, "state")?;
                if let Ok(target) = field(&args, "target")?.extract::<String>() {
                    if missing.contains(&target) && matches_state(&state, &target)?
                        && field(&state, "source")?.eq("home_assistant_state")?
                    {
                        missing.remove(&target);
                    }
                }
            }
            "home_assistant_request" if field(&args, "method")?.eq("GET")? => {
                let result = field(&output, "result")?;
                if !result.is_instance_of::<PyDict>() || flag(&result, "success")? != Some(true) {
                    continue;
                }
                if let Some(target) = reads.call_method1("state_read_target", (&row,))?.extract::<Option<String>>()? {
                    if missing.contains(&target) && rest_state(&result, &args, &target)? {
                        missing.remove(&target);
                    }
                }
            }
            _ => {}
        }
    }
    Ok(!missing.is_empty())
}

#[pyfunction]
fn interrupted_program_notice(receipts: &Obj<'_>) -> PyResult<Option<&'static str>> {
    let py = receipts.py();
    for row in py.import("builtins")?.call_method1("reversed", (receipts,))?.try_iter()? {
        let row = row?;
        if !row.getattr("call")?.getattr("name")?.eq("run_tool_program")? {
            continue;
        }
        // Only the latest attempt can describe this step. Earlier attempts
        // might have invoked services, even when the last one did not.
        let result = field(&row.getattr("output")?, "program_result")?;
        if !result.is_instance_of::<PyDict>() || !field(&result, "state")?.eq("execution_failed")?
            || !field(&result, "subcalls")?.eq(0)?
        {
            return Ok(None);
        }
        let error = field(&result, "error")?;
        if !error.is_instance_of::<PyDict>() {
            return Ok(None);
        }
        let code = field(&error, "code")?;
        let message = match code.extract::<&str>().ok() {
            Some("tool_not_admitted") => "De gekozen route stopte vóór de eerste aanroep van een dienst. Ik heb nog geen gecontroleerd eindresultaat voor je.",
            Some("unusable_local_report") => "Mijn lokale hulpmiddel viel uit vóór het een dienst aanriep. Ik heb nog geen gecontroleerd eindresultaat voor je.",
            _ => return Ok(None),
        };
        return Ok((!py.import(ADAPTER)?.call_method1("completed_tool_evidence", (receipts,))?.is_truthy()?)
            .then_some(message));
    }
    Ok(None)
}
