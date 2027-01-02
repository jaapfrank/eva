//! Source checks for the delegated runner. A catalogue never proves a read,
//! and a failed state lookup needs evidence for the same entity.
use super::{flag, Obj};
use crate::tool_evidence::{catalog_at, tool_archive};
use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString};
use std::collections::HashSet;

mod alternatives;
pub(crate) use alternatives::{alternative_read, requires_read_grant, verification_read};
use alternatives::{failed_inventory, failed_state, state_target, API, INVENTORY, STATE};

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    alternatives::register(m)?;
    m.add_function(wrap_pyfunction!(undispatched_native_status_refusal, m)?)?;
    m.add_function(wrap_pyfunction!(recoverable_read_error, m)?)?;
    m.add_function(wrap_pyfunction!(recoverable_completion_context, m)?)?;
    m.add_function(wrap_pyfunction!(catalog_after_failed_read, m)?)?;
    m.add_function(wrap_pyfunction!(failed_catalog_read_notice, m)?)?;
    m.add_function(wrap_pyfunction!(unresolved_state_read, m)?)?;
    m.add_function(wrap_pyfunction!(interrupted_program_notice, m)?)
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum ReadSource {
    Api,
    Inventory,
    Mcp,
    Research,
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum Recovery {
    StatusRefusal,
    Read(ReadSource),
    Context,
}

// Only host-marked evidence counts. A refused status lookup preserves earlier
// results, while an unsuccessful source read still requires a new result.
pub(super) fn recovery(
    row: &Obj<'_>,
    name: &str,
    call: &Obj<'_>,
    output: &Obj<'_>,
) -> PyResult<Option<Recovery>> {
    let status = field!(output, "status")?;
    if name == "use_connector_tool"
        && status.eq("selection_invalid")?
        && flag(&field!(output, "external_state_verified")?) == Some(false)
        && tool_archive(row)?
    {
        return Ok(Some(Recovery::Context));
    }
    let failed = status.eq(pyo3::intern!(row.py(), "failed"))?;
    if !failed && !status.eq(pyo3::intern!(row.py(), "timed_out"))? {
        return Ok(None);
    }
    let proof = field!(output, "proof")?;
    if !proof.is_instance_of::<PyDict>() {
        return Ok(None);
    }
    let evidence = field!(&proof, "evidence")?;
    if !evidence.is_instance_of::<PyDict>() {
        return Ok(None);
    }
    let source = field!(&evidence, "source")?;
    let source = source.extract::<&str>().unwrap_or_default();
    let read = field!(&evidence, "operation_kind")?.eq(pyo3::intern!(row.py(), "read"))?;
    if failed
        && flag(&field!(output, "recoverable_pre_dispatch_refusal")?) == Some(true)
        && field!(&evidence, "provider_execution")?.eq("not_started")?
    {
        if name == "manage_connected_services"
            && source == "native_connector_status_pre_dispatch_refusal"
            && read
        {
            let args = call.getattr("arguments")?;
            let binding = field!(&evidence, "resume_binding")?;
            if args.len()? == 1
                && field!(&args, "action")?.eq("status")?
                && binding.is_instance_of::<PyDict>()
                && !binding.is_empty()?
            {
                return Ok(Some(Recovery::StatusRefusal));
            }
        }
        if name == "research_current_options"
            && source == "native_research_certified_pre_dispatch_refusal"
            && field!(&evidence, "certificate_sha256")?
                .eq("f9707883bf69747df06f1b42fd24fdf4d07e16b87f103108f7e054a75f3256b1")?
        {
            return Ok(Some(Recovery::Context));
        }
    }
    if !read
        || flag(&field!(output, "recoverable_read_error")?) != Some(true)
        || (!failed && source != "home_assistant_api_read_error")
    {
        return Ok(None);
    }
    let source = match source {
        "mcp_gateway_read_error" => ReadSource::Mcp,
        "home_assistant_inventory_read_error" => ReadSource::Inventory,
        "home_assistant_api_read_error" => ReadSource::Api,
        "public_research_source_read_error"
            if name == "research_current_options"
                && flag(&field!(&evidence, "provider_completed")?) == Some(true) => ReadSource::Research,
        "native_research_explicit_owner_resume"
            if name == "research_current_options"
                && field!(&evidence, "resume_binding")?.is_instance_of::<PyDict>() => ReadSource::Research,
        _ => return Ok(None),
    };
    Ok(Some(Recovery::Read(source)))
}

fn classify(row: &Obj<'_>) -> PyResult<Option<Recovery>> {
    let call = row.getattr("call")?;
    let name = call.getattr("name")?;
    let name = name.extract::<&str>()?;
    let output = row.getattr("output")?;
    let context = recovery(row, name, &call, &output)?;
    if name == API && context.is_none() && failed_state(&call, &output, context, &mut None)?.is_some() {
        return Ok(Some(Recovery::Read(ReadSource::Api)));
    }
    Ok(context)
}

#[pyfunction]
fn undispatched_native_status_refusal(receipt: &Obj<'_>) -> PyResult<bool> {
    Ok(classify(receipt)? == Some(Recovery::StatusRefusal))
}

#[pyfunction]
pub(crate) fn recoverable_read_error(receipt: &Obj<'_>) -> PyResult<bool> {
    Ok(matches!(classify(receipt)?, Some(Recovery::Read(_))))
}

#[pyfunction]
pub(crate) fn recoverable_completion_context(receipt: &Obj<'_>) -> PyResult<bool> {
    Ok(classify(receipt)?.is_some())
}

#[pyfunction(signature = (receipts, *, include_failed_alternatives=false))]
fn catalog_after_failed_read(receipts: &Obj<'_>, include_failed_alternatives: bool) -> PyResult<bool> {
    let mut catalog = false;
    for index in (0..receipts.len()?).rev() {
        let row = receipts.get_item(index)?;
        let context = classify(&row)?;
        // Only a final notice may look beyond a failed alternative.
        if include_failed_alternatives && !catalog && matches!(context, Some(Recovery::Read(_))) {
            continue;
        }
        let output = row.getattr("output")?;
        let name = row.getattr("call")?.getattr("name")?;
        if !field!(&output, "status")?.eq("verified")? || context.is_some() {
            return Ok(catalog && context.is_some());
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
    for (index, row) in receipts.try_iter()?.enumerate() {
        let row = row?;
        if field!(&row.getattr("output")?, "status")?.eq("verified")?
            && !tool_archive(&row)? && !catalog_at(&row, receipts, index)?
            // A partial result still needs write readback and skill verification.
            && super::completed_tool_evidence(py, PyList::new(py, [&row])?.as_any())?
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
    let page = field!(output, "inventory")?;
    if !page.is_instance_of::<PyDict>() || !field!(&page, "section")?.eq("entities")? {
        return Ok(());
    }
    let rows = field!(&page, "items")?;
    if let Ok(items) = rows.cast::<PyList>() {
        for row in items.iter() {
            if !row.is_instance_of::<PyDict>() {
                continue;
            }
            let id = field!(&row, "entity_id")?;
            if let Ok(target) = id.extract::<&str>() {
                if missing.contains(target) && known(&field!(&row, "state")?)? {
                    missing.remove(target);
                    if missing.is_empty() {
                        break;
                    }
                }
            }
        }
    }
    Ok(())
}

fn matches_state(value: &Obj<'_>, target: &str) -> PyResult<bool> {
    Ok(value.is_instance_of::<PyDict>()
        && field!(value, "entity_id")?.eq(target)?
        && known(&field!(value, "state")?)?)
}

fn rest_state(result: &Obj<'_>, args: &Obj<'_>, target: &str) -> PyResult<bool> {
    let py = result.py();
    let value = match py.import("json")?.call_method1("loads", (field!(result, "response_json")?,)) {
        Ok(value) => value,
        Err(err) if err.is_instance_of::<PyTypeError>(py) || err.is_instance_of::<PyValueError>(py) => {
            return Ok(false);
        }
        Err(err) => return Err(err),
    };
    Ok((field!(args, "response_pointer")?.eq("/state")? && known(&value)?) || matches_state(&value, target)?)
}

// Scope the optional provider to this scan, including a missing provider.
// Every receipt still needs its own validated target and observation.
#[derive(Default)]
pub(super) struct StateReads<'p> {
    missing: HashSet<String>,
    provider: Option<Obj<'p>>,
}

impl<'p> StateReads<'p> {
    pub(super) fn unresolved(&self) -> bool {
        !self.missing.is_empty()
    }

    pub(super) fn record(
        &mut self,
        name: &str,
        call: &Obj<'p>,
        output: &Obj<'p>,
        context: Option<Recovery>,
    ) -> PyResult<Option<Recovery>> {
        match name {
            API => {
                if let Some(target) = failed_state(call, output, context, &mut self.provider)? {
                    self.missing.insert(target);
                    return Ok(Some(Recovery::Read(ReadSource::Api)));
                }
            }
            INVENTORY if context == Some(Recovery::Read(ReadSource::Inventory)) => {
                if let Some(target) = failed_inventory(call)? {
                    self.missing.insert(target);
                }
                return Ok(context);
            }
            STATE | INVENTORY => {}
            _ => return Ok(context),
        }
        if self.missing.is_empty() || !field!(output, "status")?.eq(pyo3::intern!(call.py(), "verified"))? {
            return Ok(context);
        }
        let args = call.getattr(pyo3::intern!(call.py(), "arguments"))?;
        match name {
            INVENTORY if !field!(&args, "snapshot_sha256")?.is_truthy()? => {
                inventory(output, &mut self.missing)?;
            }
            STATE => {
                let state = field!(output, "state")?;
                let id = field!(&args, "target")?;
                if let Ok(target) = id.extract::<&str>() {
                    if self.missing.contains(target)
                        && matches_state(&state, target)?
                        && field!(&state, "source")?.eq("home_assistant_state")?
                    {
                        self.missing.remove(target);
                    }
                }
            }
            API if field!(&args, "method")?.eq("GET")? => {
                let result = field!(output, "result")?;
                if !result.is_instance_of::<PyDict>() || flag(&field!(&result, "success")?) != Some(true) {
                    return Ok(context);
                }
                if let Some(target) = state_target(&args, &mut self.provider)? {
                    if self.missing.contains(&target) && rest_state(&result, &args, &target)? {
                        self.missing.remove(&target);
                    }
                }
            }
            _ => {}
        }
        Ok(context)
    }
}

#[pyfunction]
fn unresolved_state_read(receipts: &Obj<'_>) -> PyResult<bool> {
    let py = receipts.py();
    let mut states = StateReads::default();
    for row in receipts.try_iter()? {
        let row = row?;
        let call = row.getattr(pyo3::intern!(py, "call"))?;
        let name = call.getattr(pyo3::intern!(py, "name"))?;
        let name = name.extract::<&str>()?;
        if matches!(name, API | INVENTORY | STATE) {
            let output = row.getattr(pyo3::intern!(py, "output"))?;
            let context = recovery(&row, name, &call, &output)?;
            states.record(name, &call, &output, context)?;
        }
    }
    Ok(states.unresolved())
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
        let result = field!(&row.getattr("output")?, "program_result")?;
        if !result.is_instance_of::<PyDict>()
            || !field!(&result, "state")?.eq("execution_failed")?
            || !field!(&result, "subcalls")?.eq(0)?
        {
            return Ok(None);
        }
        let error = field!(&result, "error")?;
        if !error.is_instance_of::<PyDict>() {
            return Ok(None);
        }
        let code = field!(&error, "code")?;
        let message = match code.extract::<&str>().ok() {
            Some("tool_not_admitted") => "De gekozen route stopte vóór de eerste aanroep van een dienst. Ik heb nog geen gecontroleerd eindresultaat voor je.",
            Some("unusable_local_report") => "Mijn lokale hulpmiddel viel uit vóór het een dienst aanriep. Ik heb nog geen gecontroleerd eindresultaat voor je.",
            _ => return Ok(None),
        };
        return Ok((!super::completed_tool_evidence(py, receipts)?).then_some(message));
    }
    Ok(None)
}
