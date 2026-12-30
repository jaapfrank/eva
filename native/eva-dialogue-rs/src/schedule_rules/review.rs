//! Pre-dispatch review. No provider or connector calls. Keep the durable
//! model-start transition and post-dispatch ambiguity handling at the host.
use super::*;
use pyo3::exceptions::PyRuntimeError;
use pyo3::types::PyTuple;
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(m, review_prepare, review_recall, review_outcomes, review_admit, review_reuse)
}
fn now<'p>(worker: &Obj<'p>, at: &Obj<'p>) -> PyResult<Dict<'p>> {
    Ok(fields!(worker.py(),"now"=>worker.call_method1("_current_time",(at,))?))
}
fn silence(store: &Obj<'_>, claim: &Obj<'_>, time: &Dict<'_>, reason: &str, provider: &str) -> PyResult<()> {
    let decision =
        store.py().import(WILL)?.call_method1("FreeWillDecision", ("silence", reason, 0, provider))?;
    store.call_method("complete", (claim, decision), Some(time))?;
    Ok(())
}

#[pyfunction]
fn review_prepare<'p>(
    worker: &Obj<'p>,
    claim: &Obj<'p>,
    at: &Obj<'p>,
    blocker: &Obj<'p>,
) -> PyResult<(Option<String>, Obj<'p>, bool, Obj<'p>)> {
    let py = worker.py();
    let none = || py.None().into_bound(py);
    let stop = |status: &str| Ok((Some(status.to_owned()), none(), false, none()));
    let store = worker.getattr("_store")?;
    let event = claim.getattr("event")?;
    let source = event.getattr("source")?;
    let household = source.eq("household-initiative")?;
    let private = source.eq("initiative-review")?;
    let context = household || private;
    if household == worker.getattr("_household_context")?.is_none() {
        return Err(PyRuntimeError::new_err("initiative context audience differs from configured worker"));
    }
    let time = fields!(py,"now"=>at);
    let lookup = |name: &str| -> PyResult<Option<Obj<'p>>> {
        let method = attr(&store, name)?;
        if !method.is_callable() {
            return Ok(None);
        }
        Ok(Some(method.call((claim,), Some(&time))?))
    };
    if context {
        let authorize = worker.getattr("_context_review_authorizer")?;
        if authorize.is_none() {
            return Err(PyRuntimeError::new_err("private review authority is unavailable"));
        }
        authorize.call0()?;
        if let Some(cancel) = lookup("cancel_superseded_attention")? {
            if cancel.is_truthy()? {
                return stop("cancelled");
            }
        }
    }
    let api = py.import(WILL)?;
    let routine = api.call_method1("_bounded_routine_decision", (&event,))?;
    if !routine.is_none() {
        store.call_method("complete", (claim, &routine), Some(&time))?;
        return stop(&routine.getattr("disposition")?.extract::<String>()?);
    }
    if !context {
        if let Some(stale) = lookup("stale_historical_observation")? {
            if stale.is_truthy()? {
                silence(&store,claim,&time,"Verouderde of herhaald teruggeplaatste sensorhistorie vraagt geen nieuwe modelbeoordeling.","eva:stale-sensory-history")?;
                return stop("silence");
            }
        }
        if lookup("previous_sensory_silence")?.is_some_and(|x| !x.is_none()) {
            silence(
                &store,
                claim,
                &time,
                "Dezelfde recente sensortoestand is al beoordeeld en vraagt geen tweede modelaanroep.",
                "eva:sensory-state-deduplicated",
            )?;
            return stop("silence");
        }
    }
    let resident = worker.getattr("_resident_attention")?;
    let attention =
        if resident.is_none() { none() } else { resident.call_method("evaluate", (&event,), Some(&time))? };
    if !attention.is_none() && attention.getattr("disposition")?.eq("silence")? {
        silence(
            &store,
            claim,
            &time,
            &attention.getattr("reason")?.extract::<String>()?,
            &format!("eva:resident-attention:{}", attention.getattr("policy_rule")?.str()?),
        )?;
        return stop("silence");
    }
    if !blocker.is_none() {
        store.call_method("wait_for_admission", (claim, blocker), Some(&time))?;
        return stop("waiting_for_admission");
    }
    let compare = private
        && attention.is_none()
        && !worker.getattr("_private_day_context_reader")?.is_none()
        && api.call_method1("_ordinary_private_review", (&event,))?.is_truthy()?;
    let prior = if compare { lookup("previous_private_silence")?.unwrap_or_else(none) } else { none() };
    Ok((None, attention, compare, prior))
}

#[pyfunction]
fn review_admit(worker: &Obj<'_>, claim: &Obj<'_>, at: &Obj<'_>) -> PyResult<bool> {
    let py = worker.py();
    let opts = now(worker, at)?;
    let admit = worker.getattr("_context_review_admission")?;
    let receipt = if !admit.is_none() {
        admit.call((claim,), Some(&opts))?
    } else {
        let budget = worker.getattr("_context_review_budget")?;
        if budget.is_none() {
            py.None().into_bound(py)
        } else {
            for key in ["tenant_id", "installation_id", "principal_id"] {
                opts.set_item(key, worker.getattr(format!("_{key}"))?)?;
            }
            opts.set_item("reservation_id", claim.getattr("thread_id")?)?;
            opts.set_item("spread_over_day", true)?;
            budget.call_method("admit_background_reflection", (), Some(&opts))?
        }
    };
    if !receipt.is_none() && receipt.getattr("admitted")?.is_truthy()? {
        return Ok(true);
    }
    silence(
        &worker.getattr("_store")?,
        claim,
        &now(worker, at)?,
        "Het bestaande achtergrondbudget laat nu geen nieuwe beoordeling toe.",
        "eva:background-budget",
    )?;
    Ok(false)
}

fn optional_call<'p>(obj: &Obj<'p>, name: &str) -> PyResult<Obj<'p>> {
    let f = attr(obj, name)?;
    if f.is_callable() {
        f.call0()
    } else {
        Ok(PyTuple::empty(obj.py()).into_any())
    }
}

#[pyfunction]
fn review_recall<'p>(
    worker: &Obj<'p>,
    claim: &Obj<'p>,
    at: &Obj<'p>,
    exchange: bool,
) -> PyResult<Option<(Obj<'p>, Obj<'p>, Obj<'p>, bool, Obj<'p>)>> {
    let py = worker.py();
    let api = py.import(WILL)?;
    let store = worker.getattr("_store")?;
    let event = claim.getattr("event")?;
    let source = event.getattr("source")?;
    let kind = event.getattr("event_type")?;
    let payload = event.getattr("payload")?;
    let mut query = py.None().into_bound(py);
    let mut history = PyTuple::empty(py).into_any();
    let private = source.eq("initiative-review")?;
    let memory = if source.eq("household-initiative")? {
        let ctx = worker.getattr("_household_context")?.call1((&event, at, worker.getattr("_memory")?))?;
        if !ctx.get_item(1)?.eq(get(&payload, "household_binding")?)? {
            return Err(PyRuntimeError::new_err("household initiative provenance changed"));
        }
        ctx.get_item(0)?
    } else {
        let stamp = at.call_method1("strftime", ("%Y-%m-%dT%H:%M:%SZ",))?;
        let recall_id = format!("free-will:{}", event.getattr("source_event_id")?.str()?);
        let options = fields!(py,"recall_id"=>recall_id,"tenant_id"=>worker.getattr("_tenant_id")?,
            "conversation_id"=>format!("sensory:{}",source.str()?),"project_id"=>py.None(),
            "query_purpose"=>if private{"private_opportunity_review"}else{"passive_event_decision"},"requested_valid_at"=>&stamp);
        if exchange {
            let mut reference = get(&payload, "private_family_source")?;
            if !reference.is_truthy()? {
                reference = payload.get_item("private_exchange_source")?;
            }
            let extras = fields!(py,"schema_version"=>1,"contract"=>"MemoryRecall/v1","principal_id"=>worker.getattr("_principal_id")?,
                "admitted_fact_ids_sha256"=>checksum(&PyList::empty(py))?,"selected"=>PyList::empty(py),"excluded_reasons"=>PyDict::new(py),
                "projection_version"=>"private-exchange-only-v1","created_at"=>stamp,"scope_sha256"=>checksum(&reference)?);
            options.call_method1("update", (extras,))?;
            let recall =
                py.import("eva.contracts.memory")?.call_method("MemoryRecall", (), Some(&options))?;
            return Ok(Some((
                api.call_method1("PresenceMemory", (recall, PyTuple::empty(py)))?,
                history,
                PyTuple::empty(py).into_any(),
                false,
                query,
            )));
        }
        let resolver = worker.getattr("_memory_principal_resolver")?;
        let principal =
            if resolver.is_none() { worker.getattr("_principal_id")? } else { resolver.call0()? };
        let audience = py.import("eva.application.memory_audience")?.getattr("MemoryAudience")?.call_method(
            "private_person",
            (),
            Some(&fields!(py,"principal_id"=>&principal)),
        )?;
        let text = if private {
            format!("Wie zijn de mensen in dit gezin, wat houdt hen bezig en welke persoonlijke interesses, gewoonten en langlopende doelen zijn bekend? {}",api.call_method1("_private_review_recall_context",(&event,))?.str()?)
        } else {
            let current = get(&payload, "current_state")?;
            let field = |key: &str| payload.call_method1("get", (key, ""));
            let state = if kind.eq("observation_revalidated")?
                && current.is_instance_of::<PyString>()
                && current.is_truthy()?
            {
                format!("actuele toestand: {}", current.str()?)
            } else {
                format!("{} naar {}", field("old_state")?.str()?, field("new_state")?.str()?)
            };
            format!("Persoonlijke plannen, dagelijkse behoeften, interesses en voorkeuren voor een nuttige eigen bijdrage. Context bij deze waarneming: {} {} {} {state}",source.str()?,kind.str()?,field("entity_id")?.str()?)
        };
        let scope = fields!(py,"event_type"=>&kind,"kind"=>if private{"private_opportunity"}else{"household_event"},"source"=>&source);
        let extras = fields!(py,"installation_id"=>worker.getattr("_installation_id")?,"principal_id"=>&principal,
            "audience"=>audience,"scope"=>scope,"subject_ids"=>(&principal,),"query_text"=>text,"maximum_facts"=>8);
        options.call_method1("update", (extras,))?;
        query = api.call_method("RecallCurrentFacts", (), Some(&options))?;
        let memory = worker.getattr("_memory")?.call_method1("recall_for_presence", (&query,))?;
        history = optional_call(&store, "recent_initiatives")?;
        let contacts = attr(&store, "recent_private_contacts")?;
        if private && contacts.is_callable() {
            history = history.add(contacts.call((), Some(&now(worker, at)?))?)?;
        }
        memory
    };
    let reader = attr(&store, "native_capabilities")?;
    let caps = if reader.is_callable() { reader.call0()? } else { PyTuple::empty(py).into_any() };
    if source.eq("household-initiative")?
        && !memory.getattr("confirmed_facts")?.is_truthy()?
        && !kind.eq("household_observation_review")?
        && !kind.eq("household_attention_review")?
    {
        silence(
            &store,
            claim,
            &now(worker, at)?,
            "Er is geen expliciet gedeelde context voor een nuttige huisbijdrage.",
            "eva:household-context-empty",
        )?;
        return Ok(None);
    }
    Ok(Some((memory, history, caps, reader.is_callable(), query)))
}

#[pyfunction]
fn review_outcomes<'p>(
    worker: &Obj<'p>,
    claim: &Obj<'p>,
    at: &Obj<'p>,
) -> PyResult<Option<Bound<'p, PyTuple>>> {
    let py = worker.py();
    let empty = || Ok(Some(PyTuple::empty(py)));
    let store = worker.getattr("_store")?;
    let event = claim.getattr("event")?;
    let read = worker.getattr("_source_outcome_reader")?;
    if !event.getattr("source")?.eq("initiative-review")? || read.is_none() {
        return empty();
    }
    let payload = event.getattr("payload")?;
    let mut trigger = get(&payload, "native_completion_source")?;
    let direct = trigger.is_instance_of::<PyDict>();
    if !direct {
        if !get(&payload, "attention_origin")?.is_instance_of::<PyDict>() {
            return empty();
        }
        let lookup = attr(&store, "attention_source_binding")?;
        if !lookup.is_callable() {
            return empty();
        }
        trigger = lookup.call1((claim,))?;
        if trigger.is_none() {
            return empty();
        }
    }
    let trigger = trigger.cast::<PyDict>()?;
    let id = get(trigger, "work_id")?;
    let opts = now(worker, at)?;
    opts.set_item("work_id", &id)?;
    let mut selected = Vec::new();
    'rows: for item in read.call((), Some(&opts))?.try_iter()? {
        let item = item?;
        for (k, v) in trigger.iter() {
            if !item.call_method1("get", (k,))?.eq(v)? {
                continue 'rows;
            }
        }
        selected.push(item);
    }
    if direct && attr(&store, "private_followups_only")?.is(PyBool::new(py, true)) {
        let mut valid = false;
        for row in &selected {
            let state = get(&row.call_method1("get", ("work_outcome", PyDict::new(py)))?, "state")?;
            if (state.eq("succeeded")? || state.eq("verified")?) && get(row, "result_sha256")?.is_truthy()? {
                valid = true;
                break;
            }
        }
        if !valid {
            silence(
                &store,
                claim,
                &now(worker, at)?,
                "De aanleiding voor deze terugkoppeling is niet meer beschikbaar.",
                "eva:private-result-unavailable",
            )?;
            return Ok(None);
        }
    }
    if selected.is_empty() {
        selected.push(fields!(py,"work_id"=>id,"status"=>"unavailable","reason"=>"original_native_outcome_no_longer_available","verified_reads"=>PyList::empty(py)).into_any());
    }
    Ok(Some(PyTuple::new(py, selected)?))
}

fn deferred(worker: &Obj<'_>, claim: &Obj<'_>, at: &Obj<'_>) -> PyResult<bool> {
    let ready = worker.getattr("_dispatch_ready")?;
    if ready.is_none() || ready.call0()?.is_truthy()? {
        return Ok(false);
    }
    worker.getattr("_store")?.call_method(
        "defer_before_dispatch",
        (claim,),
        Some(&fields!(worker.py(),"reason"=>"foreground_active","now"=>at)),
    )?;
    Ok(true)
}

// Comparing inputs never authorizes reuse by itself. Re-read current sources
// and mandate, then recheck the foreground and durable claim before completing.
#[pyfunction]
fn review_reuse<'p>(
    worker: &Obj<'p>,
    claim: &Obj<'p>,
    original: &Obj<'p>,
    prior: &Obj<'p>,
    day: &Obj<'p>,
    input: &Obj<'p>,
) -> PyResult<(Option<String>, Obj<'p>, Obj<'p>, Obj<'p>)> {
    let py = worker.py();
    let api = py.import(WILL)?;
    let store = worker.getattr("_store")?;
    let clock = |ts: &Obj<'p>| worker.call_method1("_current_time", (ts,));
    let mut at = clock(original)?;
    let mut day = day.clone();
    let mut input = input.clone();
    if input.eq(prior.get_item("input_sha256")?)? {
        let current =
            worker.getattr("_private_day_context_reader")?.call((), Some(&fields!(py,"now"=>&at)))?;
        let mandate = worker.call_method0("_context_review_authorizer")?.get_item(1)?;
        at = clock(&at)?;
        if deferred(worker, claim, &at)? {
            return Ok((Some("deferred".into()), at, day, input));
        }
        let source = |x: &Obj<'p>| api.call_method1("_private_day_sources", (x,));
        let check = fields!(py,"now"=>&at,"check_carried_maintenance"=>true);
        if source(&current)?.eq(source(&day)?)?
            && mandate.eq(claim
                .getattr("event")?
                .getattr("payload")?
                .get_item("private_capability_context")?
                .get_item("source_mandate_sha256")?)?
            && store.call_method("context_review_claim_is_current", (claim,), Some(&check))?.is_truthy()?
        {
            let usage = fields!(py,"model_attempts"=>0,"tool_calls"=>0,"input_tokens"=>0,"output_tokens"=>0);
            let record = fields!(py,"is_execution_permission"=>false,"private_review_input_sha256"=>&input,
                "reused_decision_sha256"=>prior.get_item("decision_sha256")?);
            let args = fields!(py,"usage"=>api.getattr("ConversationModelUsage")?.call_method("measured",(),Some(&usage))?,
                "memory_search_context"=>record);
            let decision = api.call_method(
                "FreeWillDecision",
                (
                    "silence",
                    "Dezelfde actuele bronnen vragen geen tweede beoordeling.",
                    0,
                    "eva:private-context-unchanged",
                ),
                Some(&args),
            )?;
            store.call_method("complete", (claim, decision), Some(&fields!(py,"now"=>&at)))?;
            return Ok((Some("unchanged".into()), at, day, input));
        }
        day = current;
        input = py.None().into_bound(py);
    }
    at = clock(&at)?;
    if !store
        .call_method("context_review_claim_is_current", (claim,), Some(&fields!(py,"now"=>&at)))?
        .is_truthy()?
    {
        return Err(PyRuntimeError::new_err("private review claim expired during source comparison"));
    }
    let status = if !review_admit(worker, claim, &at)? {
        Some("waiting_for_budget".into())
    } else if deferred(worker, claim, &clock(&at)?)? {
        Some("deferred".into())
    } else {
        None
    };
    Ok((status, at, day, input))
}
