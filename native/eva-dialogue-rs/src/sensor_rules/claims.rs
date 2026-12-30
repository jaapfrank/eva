//! Admission and delivery rules for a bounded page of sensory checkpoints.
//! The caller owns all reads, live policy checks and revision-guarded writes.
use super::*;
use pyo3::types::PyBool;

#[pyfunction]
fn sensor_claim_candidates<'p>(
    states: &Obj<'p>,
    lane: &str,
    now: &Obj<'p>,
) -> PyResult<Vec<(Obj<'p>, bool)>> {
    let revalidation = match lane {
        "revalidation" => true,
        "decision" | "expression" => false,
        _ => return Err(PyValueError::new_err("unknown sensory claim lane")),
    };
    let mut candidates = Vec::new();
    let count = states.len()?;
    for index in 0..count {
        // Revalidation is already oldest-first, other pages are newest-first.
        let state = states.get_item(if revalidation {
            index
        } else {
            count - 1 - index
        })?;
        let status = state.getattr("status")?;
        let recover = status.eq("active")?
            && match lane {
                "decision" => matches!(
                    state.getattr("phase")?.extract::<&str>()?,
                    "will_claimed" | "will_model_started"
                ),
                "expression" => state.getattr("phase")?.eq("expression_claimed")?,
                _ => true,
            };
        if recover {
            let deadline = state.getattr("deadline")?;
            if deadline.is_none() || deadline.gt(now)? {
                continue;
            }
        } else if !revalidation && status.eq("failed")? && state.getattr("retry_count")?.ge(3)? {
            continue;
        }
        candidates.push((state, recover));
    }
    Ok(candidates)
}

#[pyfunction]
fn sensor_dispatch_uncertain(state: &Obj<'_>, history: &Obj<'_>) -> PyResult<bool> {
    // Older evidence has no marker. Only literal False proves a pre-model lease.
    if state.getattr("phase")?.eq("will_model_started")? || history.len()? == 0 {
        return Ok(true);
    }
    let data = get(&history.get_item(-1)?.getattr("payload")?, "data")?;
    Ok(!data.is_instance_of::<PyDict>()
        || !get(&data, "model_dispatch_started")?.is(PyBool::new(history.py(), false)))
}

#[pyfunction]
fn sensor_household_prepared<'p>(
    history: &Obj<'p>,
    event: &Obj<'p>,
    binding: &Obj<'p>,
    now: &Obj<'p>,
    claiming: bool,
) -> PyResult<Option<Obj<'p>>> {
    let mismatch = || PyValueError::new_err("household expression preparation audience differs");
    let row =
        evidence::find_last(history, "PROACTIVE_EXPRESSION_PREPARED")?.ok_or_else(mismatch)?;
    let data = get(&row.getattr("payload")?, "data")?;
    if data.is_none() || !get(&data, "household_binding")?.eq(binding)? {
        return Err(mismatch());
    }
    let stale = now
        .sub(event.getattr("occurred_at")?)?
        .call_method0("total_seconds")?
        .gt(900)?;
    // Already stale proposals can be retired without exposing their text.
    if claiming && stale {
        return Ok(None);
    }
    let prepared = evidence::checked_prepared(data, true)?;
    if stale
        || (prepared.contains("expression_expires_at_epoch")?
            && now
                .call_method0("timestamp")?
                .ge(prepared.get_item("expression_expires_at_epoch")?)?)
    {
        return Ok(None);
    }
    Ok(Some(prepared))
}

#[pyfunction]
fn sensor_expression_matches(
    state: &Obj<'_>,
    claim: &Obj<'_>,
    prepared: &Obj<'_>,
    purpose: &str,
    now: &Obj<'_>,
) -> PyResult<bool> {
    let active = match purpose {
        "private" | "household" => {
            recovery::sensor_claim_current(state, claim, "expression_claimed", now)?
        }
        // A pre-transport guard rejection may be recorded after its deadline.
        "reject" => {
            state.getattr("phase")?.eq("expression_claimed")?
                && state.getattr("status")?.eq("active")?
                && state.getattr("revision")?.eq(claim.getattr("revision")?)?
        }
        _ => return Err(PyValueError::new_err("unknown expression check")),
    };
    Ok(active
        && (purpose == "household"
            || (state
                .getattr("retry_count")?
                .eq(claim.getattr("retry_count")?)?
                && state
                    .getattr("operation_id")?
                    .eq(claim.getattr("operation_id")?)?
                && prepared
                    .get_item("urgency")?
                    .eq(claim.getattr("urgency")?)?))
        && prepared
            .get_item("source_event_id")?
            .eq(claim.getattr("source_event_id")?)?
        && prepared
            .get_item("expression")?
            .eq(claim.getattr("text")?)?)
}

#[pyfunction]
fn sensor_expression_receipt<'p>(
    store: &Obj<'p>,
    claim: &Obj<'p>,
    channel: &Obj<'p>,
    provider_id: &Obj<'p>,
    household: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let expected = store.getattr("_household_binding")?;
    let valid_id = || -> PyResult<bool> {
        Ok(provider_id.call_method0("strip")?.is_truthy()? && provider_id.len()? <= 240)
    };
    let result = if household.is_none() {
        if !expected.is_none()
            || !PySet::new(store.py(), ["telegram", "test"])?.contains(channel)?
        {
            return Err(PyValueError::new_err(
                "proactive expression channel is invalid",
            ));
        }
        if !valid_id()? {
            return Err(PyValueError::new_err(
                "proactive expression receipt is invalid",
            ));
        }
        row!(store.py(), "channel" => channel)
    } else {
        let binding = household.get_item(0)?;
        let disposition = household.get_item(1)?;
        if !PySet::new(store.py(), ["offered", "interrupted"])?.contains(&disposition)? {
            return Err(PyValueError::new_err(
                "household expression receipt disposition is invalid",
            ));
        }
        if expected.is_none() || !binding.eq(expected.call_method0("to_payload")?)? {
            return Err(PyValueError::new_err(
                "household expression receipt binding differs",
            ));
        }
        if !claim
            .getattr("thread_id")?
            .call_method1("startswith", (store.getattr("_decision_prefix")?,))?
            .is_truthy()?
        {
            return Err(PyValueError::new_err(
                "household expression receipt origin differs",
            ));
        }
        if disposition.eq("offered")? && (!provider_id.is_instance_of::<PyString>() || !valid_id()?)
        {
            return Err(PyValueError::new_err(
                "household expression receipt is invalid",
            ));
        }
        row!(store.py(), "channel" => "home_assistant", "disposition" => disposition, "household_binding" => binding)
    };
    result.set_item("source_event_id", claim.getattr("source_event_id")?)?;
    result.set_item("provider_message_id", provider_id)?;
    Ok(result)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(sensor_claim_candidates, m)?)?;
    m.add_function(wrap_pyfunction!(sensor_dispatch_uncertain, m)?)?;
    m.add_function(wrap_pyfunction!(sensor_household_prepared, m)?)?;
    m.add_function(wrap_pyfunction!(sensor_expression_matches, m)?)?;
    m.add_function(wrap_pyfunction!(sensor_expression_receipt, m)?)
}
