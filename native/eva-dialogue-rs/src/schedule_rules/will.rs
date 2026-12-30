//! Host evidence, typed decisions and private initiative adoption.
use super::*;
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(m, will_proposal, will_adoption, will_lineage, will_decision, will_recorded_context)
}
fn fingerprint(value: &Obj<'_>) -> bool {
    value.extract::<String>().is_ok_and(|s| digest(&s))
}

#[pyfunction]
fn will_proposal(proposal: &Obj<'_>) -> PyResult<()> {
    let parent = proposal.getattr("parent_intent_id")?;
    let result = proposal.getattr("parent_result_sha256")?;
    if parent.is_none() != result.is_none()
        || (!parent.is_none()
            && (!parent
                .extract::<String>()
                .is_ok_and(|s| s.strip_prefix("personal-interest:").is_some_and(digest))
                || !fingerprint(&result)))
    {
        return Err(fail("personal follow-up needs its exact completed parent and result"));
    }
    for (name, limit) in [("title", 160), ("motivation", 800), ("next_exploration", 800)] {
        if !valid_text(&proposal.getattr(name)?, limit)? {
            return Err(fail("personal initiative proposal is invalid"));
        }
    }
    Ok(())
}

#[pyfunction]
fn will_adoption<'p>(proposal: &Obj<'p>, claim: &Obj<'p>, principal: &Obj<'p>) -> PyResult<Dict<'p>> {
    if !valid_text(principal, usize::MAX)? {
        return Err(fail("personal initiative needs the configured owner scope"));
    }
    let py = claim.py();
    let event = claim.getattr("event")?;
    let source = event.getattr("source_event_id")?.extract::<String>()?;
    let id = hash(py, format!("{}\0{}", principal.str()?, source).as_bytes())?;
    let out = fields!(py,"action_name"=>"adopt_personal_interest","action_call_id"=>format!("initiative:{id}"),
        "intent_id"=>format!("personal-interest:{id}"),"kind"=>"personal_interest","origin"=>"eva_initiative",
        "principal_id"=>principal,"conversation_id"=>format!("initiative:{}",event.getattr("source")?.str()?),
        "source_message_id"=>format!("sensory:{source}"),"source_event_id"=>source,
        "source_thread_id"=>claim.getattr("thread_id")?,"source_operation_id"=>claim.getattr("operation_id")?,
        "authority"=>"current_host_costless_mandate_required","execution_mode"=>"autonomous_task");
    for key in ["title", "motivation", "next_exploration"] {
        out.set_item(key, proposal.getattr(key)?.call_method0("strip")?)?;
    }
    let parent = proposal.getattr("parent_intent_id")?;
    if !parent.is_none() {
        out.set_item(
            "followup_source",
            fields!(py,"intent_id"=>parent,"content_sha256"=>proposal.getattr("parent_result_sha256")?),
        )?;
    }
    Ok(out)
}

#[pyfunction]
fn will_lineage(value: &Dict<'_>) -> PyResult<()> {
    let py = value.py();
    if !exact(value, &["contract", "context", "source_binding", "configuration"])?
        || !get(value, "contract")?.eq("EvaHouseholdProcedureLineage/v1")?
    {
        return Err(fail("household procedure lineage fields differ"));
    }
    let context = get(value, "context")?;
    let binding = get(value, "source_binding")?;
    let config = get(value, "configuration")?;
    let bad = || fail("household procedure lineage source differs");
    if !context.is_instance_of::<PyDict>()
        || !binding.is_instance_of::<PyDict>()
        || !config.is_instance_of::<PyDict>()
        || !get(&context, "is_execution_permission")?.is(PyBool::new(py, false))
    {
        return Err(bad());
    }
    let source = checksum(&binding)?;
    if !get(&context, "source_binding_sha256")?.eq(&source)?
        || !get(&context, "source_sha256")?
            .eq(get(&config.call_method1("get", ("config", PyDict::new(py)))?, "source_sha256")?)?
    {
        return Err(bad());
    }
    let inputs = fields!(py,"configuration"=>checksum(&config)?,"source"=>source);
    for name in ["parent_observation_sha256", "selected_observation_sha256"] {
        if context.contains(name)? {
            inputs.set_item(name, context.get_item(name)?)?;
        }
    }
    if !get(&context, "binding_sha256")?.eq(checksum(&inputs)?)? {
        return Err(fail("household procedure lineage guard differs"));
    }
    Ok(())
}

#[pyfunction]
fn will_decision(decision: &Obj<'_>) -> PyResult<()> {
    let py = decision.py();
    let api = py.import(WILL)?;
    let checked = |field: &str, typ: &str, msg: &'static str| -> PyResult<()> {
        let item = decision.getattr(field)?;
        if !item.is_none() && !item.is_instance(&api.getattr(typ)?)? {
            return Err(fail(msg));
        }
        Ok(())
    };
    checked(
        "household_procedure_lineage",
        "HouseholdProcedureLineage",
        "household lineage must be opaque host evidence",
    )?;
    let guard = decision.getattr("expression_guard_sha256")?;
    if !guard.is_none() && !fingerprint(&guard) {
        return Err(fail("expression guard must be a source/configuration digest"));
    }
    let expiry = decision.getattr("expression_expires_at_epoch")?;
    if !expiry.is_none() && (!expiry.is_exact_instance_of::<PyInt>() || expiry.lt(0)?) {
        return Err(fail("expression expiry must be whole Unix seconds"));
    }
    let feedback = decision.getattr("feedback_application")?;
    if !feedback.is_none() {
        py.import("eva.application.human_understanding")?
            .call_method1("validate_feedback_application", (feedback,))?;
    }
    let memory = decision.getattr("memory_search_context")?;
    if !memory.is_none() && (!memory.is_instance_of::<PyDict>() || canonical(&memory)?.len()? > 8192) {
        return Err(fail("private memory search context is invalid"));
    }
    checked("next_attention", "NextAttention", "next attention must be a validated choice")?;
    let source = decision.getattr("source_context_sha256")?;
    if !source.is_none() && !fingerprint(&source) {
        if !source.is_instance_of::<PyString>() {
            return Err(pyo3::exceptions::PyTypeError::new_err("expected string or bytes-like object"));
        }
        return Err(fail("source outcome context hash is invalid"));
    }
    checked("initiative", "PersonalInitiativeProposal", "personal initiative must be a validated proposal")?;
    let kind = decision.getattr("disposition")?;
    let silent = kind.eq("silence")?;
    if !silent && !kind.eq("respond")? {
        return Err(fail("free-will disposition is invalid"));
    }
    let reason = decision.getattr("reason")?;
    if !reason.call_method0("strip")?.is_truthy()? || reason.len()? > 600 {
        return Err(fail("free-will reason is invalid"));
    }
    let urgency = decision.getattr("urgency")?;
    if !urgency.ge(0)? || !urgency.le(3)? {
        return Err(fail("free-will urgency is outside 0..3"));
    }
    if !decision.getattr("provider")?.call_method0("strip")?.is_truthy()? {
        return Err(fail("free-will provider is required"));
    }
    let text = decision.getattr("expression")?;
    if silent {
        if !text.is_none() {
            return Err(fail("silent free-will decision cannot have an expression"));
        }
    } else {
        if urgency.lt(1)? {
            return Err(fail("expressed free-will decision requires urgency"));
        }
        if !valid_text(&text, 600)? {
            return Err(fail("free-will expression is invalid"));
        }
    }
    Ok(())
}

#[pyfunction]
fn will_recorded_context<'p>(
    decision: &Obj<'p>,
    day: &Obj<'p>,
    search: &Obj<'p>,
    input: &Obj<'p>,
    outcomes: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = decision.py();
    let mut context = py.import("copy")?.call_method1("deepcopy", (search,))?;
    let available = !day.is_none() && get(day, "available")?.is(PyBool::new(py, true));
    let reusable = !input.is_none()
        && search.is_none()
        && decision.getattr("disposition")?.eq("silence")?
        && decision.getattr("urgency")?.eq(0)?
        && decision.getattr("initiative")?.is_none()
        && decision.getattr("next_attention")?.is_none()
        && decision.getattr("feedback_application")?.is_none();
    if (available || reusable) && !context.is_truthy()? {
        context = fields!(py,"is_execution_permission"=>false).into_any();
    }
    if available {
        let sources = day.get_item("sources")?;
        let rows = PyList::empty(py);
        for source in sources.try_iter()? {
            let source = source?;
            let row = PyDict::new(py);
            for k in
                ["document_id", "principal_id", "source_ref", "evidence_ref", "occurred_at", "content_sha256"]
            {
                if source.contains(k)? {
                    row.set_item(k, source.get_item(k)?)?;
                }
            }
            rows.append(row)?;
        }
        context.set_item("private_day_context",fields!(py,"context_sha256"=>checksum(day)?,"as_of"=>day.get_item("as_of")?,
            "source_count"=>sources.len()?,"sources_sha256"=>checksum(&rows)?,"is_execution_permission"=>false))?;
    }
    if reusable {
        context.set_item("private_review_input_sha256", input)?;
    }
    // One immutable replacement revalidates the combined host-owned provenance.
    let fields = fields!(py,"memory_search_context"=>context);
    if outcomes.is_truthy()? {
        fields.set_item(
            "source_context_sha256",
            checksum(&py.import("builtins")?.call_method1("list", (outcomes,))?)?,
        )?;
    }
    py.import("dataclasses")?.call_method("replace", (decision,), Some(&fields))
}
