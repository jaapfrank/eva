//! One decision for a proposed action. No previous call is submitted again.
//! The caller owns current grants, cancellation and the final reply guard.
use super::Obj;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PySlice};

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(tool_explanation_only, m)?)?;
    m.add_function(wrap_pyfunction!(tool_allows, m)?)?;
    m.add_function(wrap_pyfunction!(tool_retry_source, m)?)?;
    m.add_function(wrap_pyfunction!(tool_unconfirmed, m)?)?;
    m.add_function(wrap_pyfunction!(tool_unavailable, m)?)
}

fn flag(review: &Obj<'_>, name: &str) -> PyResult<bool> {
    review.getattr(name)?.is_truthy()
}

// Use the existing compiled patterns. Only an inactive branch such as
// "als ... anders niets doen" can be ignored, never a later prohibition.
#[pyfunction]
fn tool_explanation_only(text: &Obj<'_>) -> PyResult<bool> {
    let py = text.py();
    let rules = py.import("eva.application.tool_followthrough")?;
    for item in rules.getattr("_EXPLAIN")?.call_method1("finditer", (text,))?.try_iter()? {
        let item = item?;
        let words = item.get_item(0)?.call_method0("casefold")?;
        if matches!(words.extract::<&str>()?, "niets doen" | "niks doen" | "do nothing") {
            let start = item.call_method0("start")?.extract()?;
            let before = text.get_item(PySlice::new(py, 0, start, 1))?;
            if !rules.getattr("_ELSE")?.call_method1("search", (&before,))?.is_none()
                && !rules.getattr("_CONDITION")?.call_method1("search", (&before,))?.is_none()
            {
                continue;
            }
        }
        return Ok(true);
    }
    Ok(false)
}

#[pyfunction]
fn tool_allows<'p>(review: &Obj<'p>, receipts: &Obj<'p>, call: &Obj<'p>) -> PyResult<bool> {
    let py = review.py();
    let name = call.getattr("name")?;
    let build = name.eq("build_and_run_capability")?;
    if flag(review, "reconsider_lookup")? && flag(review, "empty_lookup")? {
        if !build {
            return Ok(false);
        }
        let args = call.getattr("arguments")?;
        let action = args.call_method1("get", ("action",))?;
        return Ok((action.eq("create_or_update")? || action.eq("run")?)
            && !args.call_method1("get", ("service_id",))?.is_truthy()?);
    }
    let gap = review.getattr("gap")?;
    let enabled = flag(review, "enabled")?;
    if gap.is_none() && (!enabled || !receipts.is_truthy()? || (!build && !name.eq("use_connector_tool")?)) {
        return Ok(true);
    }

    // Decode the proposed connector call once. All subsequent checks use the
    // same identity, input and permission-bound provider configuration.
    let sources = py.import("eva.application.skill_sources")?;
    let request = sources.call_method1("_request", (call,))?;
    let target = sources.call_method1("_calculation_target", (&request,))?;
    let pending = flag(review, "pending_calculation")?;
    if pending && target.is_truthy()? && review.getattr("pending_calculation")?.ne(&target)? {
        return Ok(false);
    }
    let reason = if gap.is_none() { String::new() } else { gap.getattr("reason")?.extract()? };
    let reconsidered = flag(review, "reconsidered")?;
    let recovering = reconsidered && !gap.is_none() && reason != "public_current_required";
    if crate::recovery::followup(py, receipts, call, recovering, Some(request.clone()))? {
        return Ok(true);
    }
    if enabled && !flag(review, "explain")? && !pending && reason == "uncertain_effect" {
        return py.import("eva.application.skill_evidence")?
            .call_method1("_storage_inspection", (receipts, call, &request))?.is_truthy();
    }
    if enabled && !flag(review, "block_retry")? && !reconsidered
        && matches!(reason.as_str(), "fixture_input" | "fixture_output" | "fixture_both" | "checks_required")
        && flag(&gap, "retry_safe")?
        && crate::recovery::invalid_checks(&py.import("eva.application.skill_evidence")?, &request)?
    {
        review.setattr("rejected_checks", true)?;
    }
    if target.is_truthy()? && (gap.is_none() || reason == "public_schema_changed") {
        review.setattr("pending_calculation", target)?;
        review.setattr("rejected_at", receipts.len()?)?;
    }
    Ok(false)
}

#[pyfunction]
fn tool_retry_source(review: &Obj<'_>) -> PyResult<bool> {
    if flag(review, "rejected_checks")? && !flag(review, "reconsidered")? {
        review.setattr("reconsidered", true)?;
        return Ok(true);
    }
    let gap = review.getattr("gap")?;
    if flag(review, "source_retry")? || !flag(review, "pending_calculation")?
        || (!gap.is_none() && !flag(&gap, "retry_safe")?)
    {
        return Ok(false);
    }
    review.setattr("source_retry", true)?;
    Ok(true)
}

fn replace<'p>(draft: &Obj<'p>, text: &Obj<'p>, clear_action: bool) -> PyResult<Obj<'p>> {
    let py = draft.py();
    let values = PyDict::new(py);
    values.set_item("text", text)?;
    if clear_action {
        values.set_item("action_call", py.None())?;
        values.set_item("text_phase", py.None())?;
    }
    py.import("dataclasses")?.getattr("replace")?.call((draft,), Some(&values))
}

#[pyfunction]
fn tool_unconfirmed<'p>(review: &Obj<'p>, draft: &Obj<'p>) -> PyResult<Obj<'p>> {
    let notice = review.getattr("storage_notice")?;
    if notice.is_truthy()? {
        return replace(draft, &notice, true);
    }
    let gap = review.getattr("gap")?;
    let text = if flag(review, "pending_calculation")? || (!gap.is_none()
        && gap.getattr("reason")?.call_method1("startswith", ("public_",))?.is_truthy()?)
    {
        "Ik heb nog geen betrouwbare actuele waarde voor deze berekening."
    } else if !gap.is_none() && flag(&gap, "retry_safe")? {
        "De berekening heeft de controle voor je opdracht nog niet doorstaan. Ik heb geen betrouwbare uitkomst voor deze invoer."
    } else {
        "Ik heb geen bevestiging van de uitvoering. Ik heb de handeling niet opnieuw gestart."
    };
    replace(draft, &text.into_pyobject(draft.py())?.into_any(), true)
}

#[pyfunction]
fn tool_unavailable<'p>(review: &Obj<'p>, draft: &Obj<'p>) -> PyResult<Obj<'p>> {
    let read = flag(review, "read_context")?;
    let text = if flag(review, "change_claim")? {
        if read { "Ik heb alleen gekeken. Ik heb niets gewijzigd." } else { "Ik heb nog niets gewijzigd." }
    } else if !flag(review, "promised")? {
        return Ok(draft.clone());
    } else if read {
        "Ik heb het alleen nagekeken en geen vervolgtaak gestart."
    } else {
        "Ik heb voor dit bericht geen opdracht gestart."
    };
    replace(draft, &text.into_pyobject(draft.py())?.into_any(), false)
}

pub(crate) enum Decision<'p> {
    Allow,
    Retry,
    Reply(Obj<'p>),
}

pub(crate) fn decide<'p>(
    review: &Obj<'p>, receipts: &Obj<'p>, call: &Obj<'p>, draft: &Obj<'p>,
) -> PyResult<Decision<'p>> {
    if tool_allows(review, receipts, call)? {
        Ok(Decision::Allow)
    } else if tool_retry_source(review)? {
        Ok(Decision::Retry)
    } else {
        Ok(Decision::Reply(tool_unconfirmed(review, draft)?))
    }
}
