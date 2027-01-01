use super::*;
use pyo3::types::PyInt;

mod followup;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(review_opportunity, m)?)?;
    m.add_function(wrap_pyfunction!(review_prompt, m)?)?;
    m.add_function(wrap_pyfunction!(review_guard, m)?)?;
    m.add_function(wrap_pyfunction!(review_response, m)?)?;
    m.add_function(wrap_pyfunction!(review_followup, m)?)?;
    m.add_function(wrap_pyfunction!(review_family, m)?)?;
    m.add_function(wrap_pyfunction!(review_choice, m)?)?;
    m.add_function(wrap_pyfunction!(review_draft, m)?)?;
    followup::register(m)
}

#[pyfunction]
fn review_opportunity(identity: &Obj<'_>, rules: &str, tone: &str, allowed: bool) -> PyResult<String> {
    let permission = if allowed { ALLOW } else { DISALLOW };
    Ok(format!(
        "Je bent {}. {} {rules}{tone}{OPPORTUNITY}{permission}{INITIATE}",
        field(identity, "name")?,
        field(identity, "description")?
    ))
}

#[pyfunction]
fn review_prompt(header: &str, source: &str, orientation: &str, attention: &Obj<'_>) -> PyResult<String> {
    if source == "initiative-review" {
        return Ok(format!("{header}{DAY}{orientation}{LEARNING}"));
    }
    let mut line = format!("{header}{SENSORY}");
    if source == "household-initiative" {
        line += HOUSE;
    }
    if !attention.is_none() && attention.getattr("disposition")?.eq("model")? {
        line += &format!("{ATTENTION}{}{FLOOR}", field(attention, "urgency_floor")?);
    }
    Ok(line)
}

fn bounded(value: &Obj<'_>) -> PyResult<bool> {
    Ok(value.is_instance_of::<PyDict>()
        && no(&get(value, "is_execution_permission")?)
        && value
            .py()
            .import("eva.contracts.canonical_json")?
            .call_method1("canonical_json_bytes", (value,))?
            .len()?
            <= 4096)
}

#[pyfunction]
fn review_guard(
    event: &Obj<'_>,
    contact: &Obj<'_>,
    outcomes: &Obj<'_>,
    search: &Obj<'_>,
    day: &Obj<'_>,
    household: &Obj<'_>,
) -> PyResult<()> {
    let source = event.getattr("source")?;
    let kind = event.getattr("event_type")?;
    let private = source.eq("initiative-review")? && kind.eq("private_opportunity_review")?;
    if !contact.is_instance_of::<PyBool>() || (yes(contact) && !private) {
        return Err(PyValueError::new_err(
            "private contact requires its host-authorized private opportunity review",
        ));
    }
    if outcomes.is_truthy()? && !source.eq("initiative-review")? {
        return Err(PyValueError::new_err("native source outcomes require a private opportunity review"));
    }
    if !search.is_none() && (!search.is_callable() || !private) {
        return Err(PyValueError::new_err("private context search requires its private opportunity review"));
    }
    if !day.is_none()
        && (!private
            || !day.is_instance_of::<PyDict>()
            || !get(day, "contract")?.eq("EvaPrivateDayContext/v1")?
            || !bounded(day)?)
    {
        return Err(PyValueError::new_err("private day context requires its bounded private review"));
    }
    if !household.is_none()
        && (!source.eq("household-initiative")?
            || !kind.eq("household_observation_review")?
            || !bounded(household)?)
    {
        return Err(PyValueError::new_err(
            "extension proposal requires bounded household observation context",
        ));
    }
    Ok(())
}

fn keys(obj: &Obj<'_>, required: &[&str], extra: &[&str]) -> PyResult<bool> {
    let Ok(data) = obj.cast::<PyDict>() else {
        return Ok(false);
    };
    for k in required {
        if !data.contains(*k)? {
            return Ok(false);
        }
    }
    for (key, _) in data.iter() {
        let Ok(name) = key.extract::<String>() else {
            return Ok(false);
        };
        if !required.contains(&name.as_str()) && !extra.contains(&name.as_str()) {
            return Ok(false);
        }
    }
    Ok(true)
}

type Invalid = Option<(&'static str, &'static str)>;
#[pyfunction]
fn review_response(args: &Obj<'_>, event: &Obj<'_>) -> PyResult<Invalid> {
    if !keys(
        args,
        &["disposition", "expression", "reason", "urgency"],
        &["initiative", "next_attention", "feedback_application"],
    )? {
        return Ok(Some(("sensory decision fields are invalid", "invalid_fields")));
    }
    let choice = args.get_item("disposition")?;
    let urgency = args.get_item("urgency")?;
    let expression = args.get_item("expression")?;
    if !choice.is_instance_of::<PyString>()
        || !(choice.eq("silence")? || choice.eq("respond")?)
        || !args.get_item("reason")?.is_instance_of::<PyString>()
        || !urgency.is_instance_of::<PyInt>()
        || urgency.is_instance_of::<PyBool>()
        || !(expression.is_none() || expression.is_instance_of::<PyString>())
    {
        return Ok(Some(("sensory decision values are invalid", "invalid_values")));
    }
    let proposal = get(args, "initiative")?;
    let required = ["title", "motivation", "next_exploration"];
    if !proposal.is_none()
        && !keys(&proposal, &required, &[])?
        && !(event.getattr("source")?.eq("initiative-review")?
            && event.getattr("event_type")?.eq("private_opportunity_review")?
            && keys(
                &proposal,
                &["title", "motivation", "next_exploration", "parent_intent_id", "parent_result_sha256"],
                &[],
            )?)
    {
        return Ok(Some(("personal initiative fields are invalid", "invalid_initiative_fields")));
    }
    Ok(None)
}

#[pyfunction]
fn review_followup(name: &str, character: &str, contact: bool, revisit: bool) -> String {
    let timing = if revisit || !contact { AGAIN } else { WAIT };
    let choice = if contact { CONTACT } else { SILENT };
    format!("Je bent {name}. {character}{FOLLOW}{timing} {choice} Roep submit_sensory_decision aan.")
}

#[pyfunction]
fn review_family(name: &str, character: &str, moment: &Obj<'_>, revisit: bool) -> PyResult<String> {
    let asked = get(moment, "asked_later")?.is_truthy()?;
    let timing = if revisit {
        REVISIT
    } else if asked {
        ASKED
    } else if moment.contains("review_until")? {
        TIMING
    } else {
        "Gebruik null voor next_attention."
    };
    let preparation = if revisit && asked {
        REMINDER
    } else if get(moment, "prepare")?.is_truthy()? {
        PREPARE
    } else {
        ""
    };
    Ok(format!("Je bent {name}. {character}{FAMILY}{preparation}{FAMILY_RULES}{timing} Roep submit_sensory_decision aan."))
}

#[pyfunction]
fn review_choice(mode: &Obj<'_>, args: &Obj<'_>, contact: bool) -> PyResult<bool> {
    if mode.is_none() {
        return Ok(true);
    }
    let next = get(args, "next_attention")?;
    if mode.eq("prepare")? && !next.is_none() {
        return Ok(false);
    }
    if mode.eq("result")?
        && (!get(args, "initiative")?.is_none()
            || (next.is_instance_of::<PyDict>() && !get(&next, "source_event_id")?.is_none()))
    {
        return Ok(false);
    }
    response_allowed(args, contact && mode.eq("result")?, false)
}

// Both private reviews require a silent decision or a permitted urgency-one
// message. A result notice must be nonblank. An exchange has a length limit.
fn response_allowed(args: &Obj<'_>, contact: bool, exchange: bool) -> PyResult<bool> {
    let urgency = args.get_item("urgency")?;
    if args.get_item("disposition")?.eq("silence")? {
        return Ok(urgency.eq(0)? && args.get_item("expression")?.is_none());
    }
    if !contact || !urgency.eq(1)? {
        return Ok(false);
    }
    let expression = args.get_item("expression")?;
    if !expression.is_instance_of::<PyString>() {
        return Ok(false);
    }
    if exchange {
        Ok(expression.len()? <= 360)
    } else {
        expression.call_method0("strip")?.is_truthy()
    }
}

fn result_matches(result: &Obj<'_>, outcomes: &Obj<'_>) -> PyResult<bool> {
    if !result.is_instance_of::<PyDict>() || outcomes.len()? != 1 {
        return Ok(false);
    }
    let row = outcomes.get_item(0)?;
    for key in ["work_id", "spec_sha256", "result_sha256"] {
        let value = get(result, key)?;
        if !value.is_truthy()? || !value.eq(get(&row, key)?)? {
            return Ok(false);
        }
    }
    let work = get(&row, "work_outcome")?;
    if !work.is_instance_of::<PyDict>() {
        return Ok(false);
    }
    let state = get(&work, "state")?;
    let coverage = get(&row, "coverage")?;
    let empty = PyList::empty(row.py());
    Ok((state.eq("succeeded")? || state.eq("verified")?)
        && get(&row, "verified_reads")?.eq(&empty)?
        && get(&row, "unavailable_reads")?.eq(&empty)?
        && coverage.is_instance_of::<PyDict>()
        && no(&get(&coverage, "context_truncated")?)
        && no(&get(&coverage, "more_reads_omitted")?)
        && !get(&row, "research_evidence_sha256")?.is_truthy()?
        && get(&row, "reported_output")?.is_instance_of::<PyDict>())
}

#[pyfunction]
fn review_draft(body: &Obj<'_>, character: &str, contact: bool) -> PyResult<Option<&'static str>> {
    let py = body.py();
    let message = body.get_item("input")?.get_item(0)?;
    let view = py.import("json")?.call_method1("loads", (message.get_item("content")?,))?;
    let event = view.get_item("event")?;
    if !event.get_item("source")?.eq("initiative-review")?
        || !event.get_item("event_type")?.eq("private_opportunity_review")?
    {
        return Ok(None);
    }
    let payload = event.get_item("payload")?;
    let caps = get(&payload, "private_capability_context")?;
    if !caps.is_instance_of::<PyDict>()
        || !get(&caps, "contract")?.eq("PrivateCapabilityContext/v1")?
        || !no(&get(&caps, "is_execution_permission")?)
    {
        return Ok(None);
    }
    let rows = get(&caps, "capabilities")?;
    let Ok(rows) = rows.cast::<PyList>() else {
        return Ok(None);
    };
    let mut writable = false;
    let routes = PyList::new(py, ["digital_work"])?;
    for row in rows.iter() {
        if !row.is_instance_of::<PyDict>() || !get(&row, "routes")?.eq(&routes)? {
            return Ok(None);
        }
        let name = get(&row, "name")?;
        if name.eq("save_private_draft")? {
            writable = true;
        } else if !name.eq("save_work_progress")? {
            return Ok(None);
        }
    }
    if !writable
        || payload.contains("attention_origin")?
        || payload.contains("feedback_source")?
        || payload.contains("maintenance_source")?
    {
        return Ok(None);
    }
    let draft = get(&payload, "private_draft_source")?;
    let result = get(&payload, "native_completion_source")?;
    let outcomes = view.get_item("native_source_outcomes")?;
    let cause = get(&payload, "review_cause")?;
    let (mode, task) = if cause.eq("private_draft_opportunity")?
        && draft.is_instance_of::<PyDict>()
        && !contact
        && !outcomes.is_truthy()?
        && result.is_none()
        && get(&draft, "mandate_sha256")?.is_truthy()?
        && get(&draft, "mandate_sha256")?.eq(get(&caps, "source_mandate_sha256")?)?
    {
        ("prepare", DRAFT.to_owned())
    } else if !draft.is_truthy()? && !cause.is_truthy()? && result_matches(&result, &outcomes)? {
        let notify = if contact { NOTIFY } else { "Contact is niet toegestaan. " };
        ("result", format!("{RESULT}{notify}{LATER}"))
    } else {
        return Ok(None);
    };
    // This is a private copy. Never edit the original evidence or grants.
    for item in view.get_item("prior_private_initiatives")?.try_iter()? {
        let entry = item?;
        if get(&entry, "kind")?.eq("private_contact")?
            && get(&entry, "expression")?.eq(get(&entry, "question")?)?
        {
            entry.call_method1("pop", ("question", py.None()))?;
        }
        if mode == "result"
            && get(&entry, "intent_id")?.is_truthy()?
            && !get(&entry, "owner_feedback")?.is_truthy()?
            && !get(&entry, "followup_stopped")?.is_truthy()?
            && matches!(
                get(&entry, "phase")?.extract::<String>().ok().as_deref(),
                Some("completed" | "release_ready" | "initiative_completed")
            )
        {
            entry.call_method1("pop", ("question", py.None()))?;
            entry.set_item("partial", true)?;
            let previous = get(&entry, "recorded_result")?;
            if previous.is_truthy()?
                && !get(&previous, "content_sha256")?
                    .eq(get(&outcomes.get_item(0)?.get_item("reported_output")?, "output_sha256")?)?
            {
                entry.del_item("recorded_result")?;
            }
        }
    }
    let life = get(&payload, "life_context")?;
    let current = PyDict::new(py);
    for key in ["local_time", "observed_at_utc", "timezone", "ordinary_work", "own_work"] {
        if life.is_truthy()? && life.contains(key)? {
            current.set_item(key, life.get_item(key)?)?;
        }
    }
    current.set_item("partial", true)?;
    payload.set_item("life_context", current)?;
    payload.del_item("private_capability_context")?;
    view.del_item("available_native_actions")?;
    view.call_method1("pop", ("private_orientation_context", py.None()))?;
    message.set_item("content", encoded(&view, true)?)?;
    body.set_item("instructions", format!("{character} {task}{DRAFT_RULES}"))?;
    Ok(Some(mode))
}
