//! Corrections share the same owner lock and immutable execution identity.
//! Unknown effects remain unknown. Both legacy refusal paths demand a sealed
//! model journal and exact local dispatch accounting before any reconciliation.
use super::*;
use pyo3::exceptions::PyException;
const MODULE: &str = "eva.adapters.postgres.work_corrections";
fn identity<'p>(spec: &Obj<'p>) -> PyResult<Dict<'p>> {
    Ok(
        dict!(spec.py(),"execution_id"=>spec.getattr("execution_id")?,"source"=>wire(&spec.getattr("source")?)?),
    )
}
#[pyfunction]
fn delegation_correction_key(spec: &Obj<'_>) -> PyResult<String> {
    canonical(identity(spec)?.as_any())
}
#[pyfunction]
fn delegation_correct<'p>(
    spec: &Obj<'p>,
    instruction: &Obj<'p>,
    key: &Obj<'p>,
    now: &Obj<'p>,
    timeline: &Obj<'p>,
    thread: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = spec.py();
    let conflict = py.import("eva.adapters.postgres.operational_timeline")?.getattr("CheckpointConflict")?;
    let text = instruction.call_method0("strip")?;
    for _ in 0..3 {
        let events = timeline.call_method1("events", (thread,))?;
        for event in events.try_iter()? {
            let event = event?;
            let data = event.getattr("payload")?.get_item("data")?;
            if data.get_item("request_key")?.eq(key)? {
                if data.get_item("instruction")?.ne(&text)? {
                    return invalid("work correction changed during replay");
                }
                return event.getattr("occurred_at");
            }
        }
        let count = events.len()?;
        if count >= 16 {
            return invalid("start a new task after sixteen corrections");
        }
        let data = dict!(py,"request_key"=>key,"instruction"=>&text,"work_id"=>spec.getattr("work_id")?);
        let args = dict!(py,"thread_id"=>thread,"checkpoint_id"=>format!("{thread}:{}",count+1),"occurred_at"=>now,
            "phase"=>"correction_recorded","status"=>"completed","event_type"=>"OWNER_WORK_CORRECTION_RECORDED","data"=>data);
        let method = if count == 0 {
            "create_thread"
        } else {
            args.set_item("expected_revision", events.get_item(-1)?.getattr("sequence")?)?;
            "transition"
        };
        match timeline.call_method(method, (), Some(&args)) {
            Ok(_) => return Ok(now.clone()),
            Err(e) if e.is_instance(py, &conflict) => continue,
            Err(e) => return Err(e),
        }
    }
    invalid("work corrections changed concurrently; retry the same request")
}
#[pyfunction]
fn delegation_revise<'p>(store: &Obj<'p>, work: &Obj<'p>, args: &Obj<'p>) -> PyResult<Dict<'p>> {
    let py = store.py();
    let spec = work.getattr("spec")?;
    let id = spec.getattr("work_id")?;
    let key = format!("{id}:{}", spec.getattr("generation")?.add(1)?);
    let next = py
        .import("uuid")?
        .call_method1("uuid5", (store.getattr("scope")?.getattr("installation_id")?, key))?;
    let not_found = py.import("eva.adapters.postgres.delegated_work")?.getattr("DelegatedWorkNotFound")?;
    match args.get_item("load_work")?.call1((format!("work:eva-resume:{next}"),)) {
        Ok(newer) => {
            return Ok(
                dict!(py,"status"=>"newer_attempt_exists","work_id"=>newer.getattr("spec")?.getattr("work_id")?,
            "guidance"=>"Gebruik de nieuwere poging voor deze correctie; er is hier niets gewijzigd."),
            )
        }
        Err(e) if e.is_instance(py, &not_found) => (),
        Err(e) => return Err(e),
    }
    let clock = args.get_item("clock")?;
    let stopped = args.get_item("stop_work")?.call1((id, clock.call0()?))?;
    let id = stopped.getattr("spec")?.getattr("work_id")?;
    let state = stopped.getattr("state")?;
    if state.eq("succeeded")? || state.eq("verified")? {
        return Ok(dict!(py,"status"=>"already_finished","work_id"=>id,
            "guidance"=>"Deze opdracht is al afgerond. Bespreek het bewaarde resultaat en neem zo nodig een nieuwe vervolgopdracht aan."));
    }
    let result = dict!(py,"work_id"=>id,"in_flight_effects_may_complete"=>true);
    let record = py.import(MODULE)?.getattr("record_work_correction")?;
    let recorded = (|| -> PyResult<_> {
        let kw = dict!(py,"instruction"=>args.get_item("instruction")?,"request_key"=>args.get_item("request_key")?,"now"=>clock.call0()?);
        record.call((store.getattr("_engine")?, stopped.getattr("spec")?), Some(&kw))
    })();
    let (status,guidance)=match recorded{
        Err(e) if e.is_instance_of::<PyException>(py)=>("stop_recorded_correction_unconfirmed","De stop is vastgelegd. Het bewaren van je correctie is niet bevestigd. Controleer de taak en planning voordat je opnieuw probeert; ik herhaal dit verzoek niet automatisch."),
        Err(e)=>return Err(e),
        Ok(recorded)=>match args.get_item("schedule_resume")?.call1((stopped,recorded)){
            Err(e) if e.is_instance_of::<PyException>(py)=>("correction_saved_resume_unconfirmed","De stop en je correctie zijn vastgelegd. Het inplannen van de hervatting is niet bevestigd. Controleer de taak en planning voordat je opnieuw probeert; ik herhaal dit verzoek niet automatisch."),
            Err(e)=>return Err(e),
            Ok(queued)=>{
                result.set_item("schedule",queued)?;
                ("correction_saved","Correctie bewaard; de huidige poging stopt en één begrensde hervatting wacht daarop. Eerdere acties en resultaten blijven behouden.")
            }
        }
    };
    result.set_item("status", status)?;
    result.set_item("guidance", guidance)?;
    Ok(result)
}
#[pyfunction]
fn delegation_rejection(work: &Obj<'_>, host: bool) -> PyResult<bool> {
    let py = work.py();
    let signature = if host {
        "HTTPError:HTTP Error 400: Bad Request"
    } else {
        "ConversationModelRateLimited:conversation provider rate limited"
    };
    Ok(work.getattr("spec")?.get_type().is(&py.import(CONTRACT)?.getattr("DelegatedDigitalWorkSpec")?)
        && work.getattr("state")?.eq("ambiguous")?
        && work.getattr("error_code")?.eq("internal_error")?
        && work.getattr("error_fingerprint")?.eq(digest(PyString::new(py, signature).as_any())?)?)
}
#[pyfunction]
fn delegation_rejection_source(
    work: &Obj<'_>,
    source: &Obj<'_>,
    now: &Obj<'_>,
    host: bool,
) -> PyResult<bool> {
    if !delegation_rejection(work, host)? {
        return Ok(false);
    }
    for k in ["stop_requested_at", "lease_owner", "lease_expires_at", "result"] {
        if !work.getattr(k)?.is_none() {
            return Ok(false);
        }
    }
    for k in ["call_id", "call_started_at", "completed_at", "usage"] {
        if work.getattr(k)?.is_none() {
            return Ok(false);
        }
    }
    let count = work.getattr("usage")?.getattr("tool_calls")?;
    if work.getattr("retention_until")?.le(now)?
        || !count.is_exact_instance_of::<PyInt>()
        || host && count.lt(2)?
    {
        return Ok(false);
    }
    let ingress = work
        .py()
        .import("eva.adapters.postgres.conversation_journal")?
        .getattr("PostgresConversationJournal")?
        .call_method1("_ingress_data", (source,))?;
    work.getattr("spec")?.getattr("source_ingress_sha256")?.eq(canonical(&ingress)?)
}
fn head<'p>(thread: &Obj<'p>, payload: &Obj<'p>) -> PyResult<Dict<'p>> {
    Ok(dict!(thread.py(),"thread_id"=>thread,"sha256"=>canonical(payload)?))
}
fn sorted<'p>(entries: &Bound<'p, PyList>) -> PyResult<()> {
    let py = entries.py();
    let key = py.import("operator")?.call_method1("itemgetter", ("thread_id",))?;
    entries.call_method("sort", (), Some(&dict!(py,"key"=>key)))?;
    Ok(())
}
fn programming(action: &Obj<'_>, output: &Obj<'_>) -> PyResult<bool> {
    Ok(matches!(
        get(action, "name")?.extract::<String>().as_deref(),
        Ok("list_programming_tools"
            | "use_programming_tool"
            | "write_programming_file"
            | "start_programming_process")
    ) && get(output, "status")?.eq("verified")?
        && get(output, "programming_result")?.is_instance_of::<PyDict>())
}
fn close(spec: &Obj<'_>, id: &Dict<'_>, close: &Obj<'_>) -> PyResult<bool> {
    let key = id.copy()?;
    key.set_item("work_id", spec.getattr("work_id")?)?;
    let result = close.call1((canonical(&key)?,))?;
    Ok(result.is_instance_of::<PyDict>() && result.len()? == 1 && flag(&get(&result, "closed")?, true))
}
fn model_heads<'p>(
    work: &Obj<'p>,
    timeline: &Obj<'p>,
    accounting: &Obj<'p>,
    source: &Obj<'p>,
    names: &Obj<'p>,
    host: bool,
) -> PyResult<Option<Bound<'p, PyList>>> {
    let py = work.py();
    if names.len()? == 0 {
        return Ok(None);
    }
    if (host && work.getattr("usage")?.getattr("completed_model_responses")?.ne(names.len()?)?)
        || (!host
            && work.getattr("spec")?.getattr("grant")?.getattr("maximum_model_runs")?.lt(names.len()?)?)
    {
        return Ok(None);
    }
    let expected = attrs(accounting, &["conversation_id", "message_id"])?;
    expected.set_item("principal_id", if host { accounting } else { source }.getattr("principal_id")?)?;
    let heads = PyList::empty(py);
    let mut failed = None;
    for name in names.try_iter()? {
        let name = name?;
        let chain = timeline.call_method1("events", (&name,))?;
        if chain.len()? != 2 {
            return Ok(None);
        }
        let start = chain.get_item(0)?;
        let end = chain.get_item(1)?;
        if start.getattr("event_type")?.ne("CONVERSATION_MODEL_ADMITTED")?
            || end.getattr("event_type")?.ne("CONVERSATION_MODEL_RECORDED")?
        {
            return Ok(None);
        }
        let admission = start.getattr("payload")?.get_item("data")?;
        let record = end.getattr("payload")?.get_item("data")?;
        for (k, v) in expected.iter() {
            if admission.call_method1("get", (&k,))?.ne(&v)? || record.call_method1("get", (&k,))?.ne(&v)? {
                return Ok(None);
            }
        }
        let at = end.getattr("occurred_at")?;
        if get(&record, "request_id")?.ne(get(&admission, "request_id")?)?
            || !flag(&get(&record, "local_stream_closed")?, true)
            || start.getattr("occurred_at")?.lt(work.getattr("call_started_at")?)?
            || at.gt(work.getattr("completed_at")?)?
        {
            return Ok(None);
        }
        let outcome = if host {
            get(&record, "outcome")?
        } else {
            record.call_method1("get", ("outcome", "succeeded"))?
        };
        if !host && outcome.eq("failed")? && failed.is_none() {
            failed = Some(at.clone())
        } else if outcome.ne("succeeded")? {
            return Ok(None);
        }
        if host {
            heads.append(head(&name, &end.getattr("payload")?)?)?
        } else {
            heads.append((at, name, canonical(&end.getattr("payload")?)?))?
        }
    }
    if host {
        sorted(&heads)?;
        return Ok(Some(heads));
    }
    heads.call_method0("sort")?;
    let Some(failed) = failed else { return Ok(None) };
    if failed.ne(heads.get_item(heads.len() - 1)?.get_item(0)?)? {
        return Ok(None);
    }
    let entries = PyList::empty(py);
    for row in heads.iter() {
        entries.append(dict!(py,"thread_id"=>row.get_item(1)?,"sha256"=>row.get_item(2)?))?
    }
    Ok(Some(entries))
}
fn local<'p>(work: &Obj<'p>, timeline: &Obj<'p>, workspace: &str) -> PyResult<Option<Bound<'p, PyList>>> {
    let py = work.py();
    let limit = work.getattr("spec")?.getattr("grant")?.getattr("maximum_tool_calls")?.extract::<usize>()?;
    let rows = PyList::empty(py);
    for step in 0..=limit {
        let binding = dict!(py,"workspace"=>workspace,"step"=>step);
        let thread = PyString::new(py, &format!("programming-action:{}", canonical(&binding)?)).into_any();
        let chain = timeline.call_method1("events", (&thread,))?;
        if chain.len()? == 0 {
            continue;
        }
        let row = chain.get_item(0)?;
        let at = row.getattr("occurred_at")?;
        if at.lt(work.getattr("call_started_at")?)? {
            continue;
        }
        if chain.len()? != 1
            || row.getattr("event_type")?.ne("PROGRAMMING_ACTION_RECORDED")?
            || at.gt(work.getattr("completed_at")?)?
        {
            return Ok(None);
        }
        let payload = row.getattr("payload")?;
        let value = payload.get_item("data")?;
        let output = value.call_method1("get", ("output", PyDict::new(py)))?;
        if !programming(&value, &output)? {
            return Ok(None);
        }
        rows.append(head(&thread, &payload)?)?;
    }
    if work.getattr("usage")?.getattr("tool_calls")?.ne(rows.len())? {
        return Ok(None);
    }
    Ok(Some(rows))
}
fn host_heads<'p>(work: &Obj<'p>, rows: &Obj<'p>, opaque: &Obj<'p>) -> PyResult<Option<Bound<'p, PyList>>> {
    let py = work.py();
    let mut contract = false;
    let steps = PySet::empty(py)?;
    let calls = PySet::empty(py)?;
    let heads = PyList::empty(py);
    for row in rows.try_iter()? {
        let row = row?;
        if row.get_item("sequence")?.ne(1)? || !integrity(&row)? {
            return Ok(None);
        }
        let thread = row.get_item("thread_id")?;
        let value = row.get_item("payload")?.get_item("data")?;
        let call = get(&value, "call_id")?;
        if !opaque.contains(&thread)?
            || steps.contains(opaque.get_item(&thread)?)?
            || calls.contains(&call)?
        {
            return Ok(None);
        }
        steps.add(opaque.get_item(&thread)?)?;
        calls.add(call)?;
        let output = value.call_method1("get", ("output", PyDict::new(py)))?;
        if get(&output, "status")?.ne("verified")? {
            return Ok(None);
        }
        let kind = row.get_item("event_type")?;
        if kind.eq("PROGRAMMING_ACTION_RECORDED")? {
            if !programming(&value, &output)? {
                return Ok(None);
            }
        } else if kind.eq("COMPONENT_ACTION_RECORDED")? {
            let r = output.call_method1("get", ("operation_result", PyDict::new(py)))?;
            if get(&value, "name")?.ne("get_reviewed_component_application")?
                || !matches!(
                    get(&r, "contract")?.extract::<String>().as_deref(),
                    Ok("EvaOwnedPackageCandidate/v1" | "EvaOwnedPackageHandoff/v1")
                )
                || !matches!(
                    get(&r, "state")?.extract::<String>().as_deref(),
                    Ok("package_contract" | "not_submitted")
                )
                || !flag(&get(&r, "installed")?, false)
            {
                return Ok(None);
            }
            contract = true;
        } else {
            return Ok(None);
        }
        heads.append(head(&thread, &row.get_item("payload")?)?)?;
    }
    if !contract || work.getattr("usage")?.getattr("tool_calls")?.ne(heads.len() + 1)? {
        return Ok(None);
    }
    sorted(&heads)?;
    Ok(Some(heads))
}
fn host_proof<'p>(
    spec: &Obj<'p>,
    workspace: &str,
    read: &Obj<'p>,
    scope: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    let py = spec.py();
    let source = attrs(&spec.getattr("source")?, &IDS[..3])?;
    let expected = dict!(py,"task_id"=>spec.getattr("work_id")?,"scope_sha256"=>canonical(&source)?);
    let proof = read.call((), Some(&expected))?;
    expected.set_item("execution_id", spec.getattr("execution_id")?)?;
    expected.set_item("source_ingress_sha256", spec.getattr("source_ingress_sha256")?)?;
    expected.set_item("spec_sha256", spec.getattr("sha256")?)?;
    expected.set_item("workspace_key", workspace)?;
    expected.set_item(
        "owner_binding_sha256",
        py.import("eva.bootstrap.owned_package_host")?.call_method1("_owner_binding", (spec, scope))?,
    )?;
    if !proof.is_instance_of::<PyDict>()
        || get(&proof, "contract")?.ne("EvaOwnedPackageNoDispatch/v1")?
        || get(&proof, "origin")?.ne(expected)?
    {
        return Ok(None);
    }
    for k in ["handoff_exists", "application_requested", "installed"] {
        if !flag(&get(&proof, k)?, false) {
            return Ok(None);
        }
    }
    let validate = py.import("eva.operations.owned_package")?.getattr("key")?;
    for k in ["archive_sha256", "package_sha256"] {
        validate.call1((get(&proof, k)?,))?;
    }
    Ok(Some(proof))
}
#[pyfunction]
fn delegation_reconcile_refusal<'p>(
    work: &Obj<'p>,
    timeline: &Obj<'p>,
    accounting: &Obj<'p>,
    source: &Obj<'p>,
    names: &Obj<'p>,
    args: &Obj<'p>,
    host: bool,
) -> PyResult<Option<Dict<'p>>> {
    let py = work.py();
    let Some(model) = model_heads(work, timeline, accounting, source, names, host)? else { return Ok(None) };
    let spec = work.getattr("spec")?;
    let id = identity(&spec)?;
    id.set_item("source_ingress_sha256", spec.getattr("source_ingress_sha256")?)?;
    let workspace = canonical(&id)?;
    let receipt = dict!(py,"work_id"=>spec.getattr("work_id")?,"spec_sha256"=>spec.getattr("sha256")?,
        "call_id"=>work.getattr("call_id")?,"model_heads"=>model,"external_effects_reconciled"=>false);
    if host {
        let Some(heads) = host_heads(work, &args.get_item("rows")?, &args.get_item("opaque")?)? else {
            return Ok(None);
        };
        let Some(proof) = host_proof(
            &spec,
            &workspace,
            &args.get_item("read_host_proof")?,
            &args.get_item("queue_scope")?,
        )?
        else {
            return Ok(None);
        };
        if !close(&spec, &id, &args.get_item("close_session")?)? {
            return Ok(None);
        }
        receipt.set_item("contract", "EvaLocalHostRejectionReconciliation/v1")?;
        receipt.set_item("original_terminal_state_preserved", true)?;
        receipt.set_item("host_no_dispatch", proof)?;
        receipt.set_item("local_and_read_heads", heads)?;
    } else {
        let Some(heads) = local(work, timeline, &workspace)? else { return Ok(None) };
        if !heads.is_empty() && !close(&spec, &id, &args.get_item("close_session")?)? {
            return Ok(None);
        }
        receipt.set_item("contract", "EvaLegacyModelRefusalReconciliation/v1")?;
        receipt.set_item("workspace", workspace)?;
        receipt.set_item("session_closed", !heads.is_empty())?;
        receipt.set_item("local_heads", heads)?;
        receipt.set_item("source_ingress_sha256", spec.getattr("source_ingress_sha256")?)?;
    }
    Ok(Some(receipt))
}
register!(
    delegation_correction_key,
    delegation_correct,
    delegation_revise,
    delegation_rejection,
    delegation_rejection_source,
    delegation_reconcile_refusal
);
