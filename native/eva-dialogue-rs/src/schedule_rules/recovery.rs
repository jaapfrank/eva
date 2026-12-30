//! Recovery is bounded to one successor and exact read receipts. No transient
//! error, user content or dispatch record is an authorization by itself.
use super::*;
const WORK: &str = "eva.adapters.postgres.scheduled_work";
const SPEC: &str = "eva.contracts.delegated_digital_work";
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(
        m,
        recovery_source,
        recovery_evidence,
        recovery_authorize,
        recovery_original_owner,
        recovery_corrected
    )
}

#[pyfunction]
fn recovery_original_owner(scheduler: &Obj<'_>, request: &Obj<'_>) -> PyResult<bool> {
    if !scheduler.getattr("audience_adapter")?.is_none() {
        return Ok(true);
    }
    let service = scheduler.getattr("service")?;
    let binding = get(request, "return_binding")?;
    let id = service.getattr("principal_binding_id")?.str()?;
    if binding.is_none() {
        let src = request.call_method1("get", ("source", PyDict::new(request.py())))?;
        return get(&src, "conversation_id")?.eq(format!("dashboard:{id}"));
    }
    Ok(get(&binding, "owner_principal_id")?.eq(service.getattr("owner_principal_id")?.str()?)?
        && get(&binding, "principal_binding_id")?.eq(id)?)
}

#[pyfunction]
fn recovery_source(
    spec: &Obj<'_>,
    previous: &Obj<'_>,
    profile: &Obj<'_>,
    now: &Obj<'_>,
    stopped: &Obj<'_>,
    selected: &Obj<'_>,
) -> PyResult<()> {
    let policy = selected.get_item(1)?;
    let grant = spec.getattr("grant")?;
    let invalid = || fail("private recovery source is stopped, active or not a retained provider failure");
    if !previous.getattr("spec")?.eq(spec)?
        || !spec.getattr("generation")?.eq(1)?
        || !spec.getattr("audience")?.eq("private")?
        || stopped.is_truthy()?
        || parse(&spec.getattr("created_at")?)?.lt(parse(&policy.get_item("source_admitted_not_before")?)?)?
        || !previous.getattr("state")?.eq("ambiguous")?
        || !previous.getattr("error_code")?.eq("provider_unavailable")?
        || previous.getattr("call_id")?.is_none()
        || previous.getattr("call_started_at")?.is_none()
        || previous.getattr("retention_until")?.le(now)?
        || profile.is_none()
    {
        return Err(invalid());
    }
    for key in ["stop_requested_at", "lease_owner", "lease_expires_at", "result"] {
        if !previous.getattr(key)?.is_none() {
            return Err(invalid());
        }
    }
    if !profile.call_method1("accepts_grant", (&grant,))?.is_truthy()?
        || !profile.getattr("timeout_seconds")?.eq(grant.getattr("timeout_seconds")?)?
    {
        return Err(invalid());
    }
    let release = profile.getattr("release")?;
    let digital = get(&selected.get_item(0)?, "digital_work")?;
    let unavailable =
        || fail("private recovery requires its separately authorized existing subscription route");
    if !grant.getattr("maximum_cost_usd_micros")?.is_none()
        || !profile.getattr("maximum_cost_usd_micros")?.is_none()
        || !spec.getattr("model_profile_id")?.eq(profile.getattr("model_profile_id")?)?
        || !spec
            .getattr("model_profile_release_sha256")?
            .eq(policy.get_item("model_profile_release_sha256")?)?
        || digital.is_none()
        || !get(&digital, "worker_profile_release_sha256")?
            .eq(release.getattr("worker_profile_release_sha256")?)?
    {
        return Err(unavailable());
    }
    for field in [
        "model_profile_release_sha256",
        "worker_profile_release_sha256",
        "engine_release_sha256",
        "output_schema_sha256",
    ] {
        if !spec.getattr(field)?.eq(release.getattr(field)?)? {
            return Err(unavailable());
        }
    }
    Ok(())
}

fn read_head<'p>(
    events: &Obj<'p>,
    thread: &Obj<'p>,
    turn: &Obj<'p>,
    namespace: &Obj<'p>,
) -> PyResult<Dict<'p>> {
    let py = events.py();
    let first = events.get_item(0)?;
    let last = events.get_item(-1)?;
    let admission = get(&first.getattr("payload")?, "data")?;
    if !first.getattr("event_type")?.eq("TOOL_REQUEST_ADMITTED")?
        || !last.getattr("event_type")?.eq("STATE_VERIFIED")?
        || !get(&admission, "principal_id")?.eq(turn.getattr("principal_id")?)?
        || !get(&admission, "conversation_id")?.eq(turn.getattr("conversation_id")?)?
        || !get(&admission, "source_message_id")?.eq(turn.getattr("message_id")?)?
        || !get(&admission, "execution_namespace")?.eq(namespace)?
    {
        return Err(fail("private recovery has an unresolved or unrelated effect"));
    }
    let bad = || fail("private recovery only reuses independently verified reads");
    let mut dispatch = None;
    for event in events.try_iter()? {
        let event = event?;
        if event.getattr("event_type")?.eq("TOOL_EXECUTED")? {
            if dispatch.is_some() {
                return Err(bad());
            }
            let body = event.getattr("payload")?.call_method1("get", ("data", PyDict::new(py)))?;
            dispatch = Some(get(&body, "dispatch")?);
        }
    }
    let done = dispatch.ok_or_else(bad)?;
    if !done.is_instance_of::<PyDict>() {
        return Err(bad());
    }
    let details = done.call_method1("get", ("details", PyDict::new(py)))?;
    let args = admission.call_method1("get", ("request_arguments", PyDict::new(py)))?;
    if !details.is_instance_of::<PyDict>() || !args.is_instance_of::<PyDict>() {
        return Err(fail("private recovery read metadata is malformed"));
    }
    let name = get(&admission, "request_tool_name")?;
    let deferred = get(&details, "read_deferred")?.is(PyBool::new(py, true))
        && (name.eq("discover_connector_tools")?
            || (name.eq("manage_connected_services")? && get(&args, "action")?.eq("status")?));
    if !get(&done, "accepted")?.is(PyBool::new(py, true))
        || !(get(&details, "operation_kind")?.eq("read")? || deferred)
    {
        return Err(bad());
    }
    Ok(
        fields!(py,"thread_id"=>thread,"revision"=>last.getattr("sequence")?,"payload_sha256"=>checksum(&last.getattr("payload")?)?),
    )
}

#[pyfunction]
fn recovery_evidence<'p>(
    previous: &Obj<'p>,
    turn: &Obj<'p>,
    selected: &Obj<'p>,
    namespace: &Obj<'p>,
    timeline: &Obj<'p>,
    threads: &Obj<'p>,
) -> PyResult<Dict<'p>> {
    let py = previous.py();
    let usage = previous.getattr("usage")?;
    let spec = previous.getattr("spec")?;
    if usage.is_none()
        || !usage.getattr("tool_calls")?.is_exact_instance_of::<PyInt>()
        || !threads.is_truthy()?
        || !usage.getattr("tool_calls")?.eq(threads.len()?)?
    {
        return Err(fail("private recovery lacks complete durable effect coverage"));
    }
    let heads = PyList::empty(py);
    for id in py.import("builtins")?.call_method1("sorted", (threads,))?.try_iter()? {
        let id = id?;
        let events = timeline.call_method1("events", (&id,))?;
        heads.append(read_head(&events, &id, turn, namespace)?)?;
    }
    Ok(fields!(py,"contract"=>"EvaPrivateWorkRecoveryAuthorization/v1",
        "accounting"=>"separately_authorized_new_bounded_attempt","policy_sha256"=>selected.get_item(2)?,
        "policy_admission"=>selected.get_item(3)?,"execution_id"=>spec.getattr("execution_id")?,
        "previous_work_id"=>spec.getattr("work_id")?,"previous_spec_sha256"=>spec.getattr("sha256")?,
        "previous_revision"=>previous.getattr("revision")?,"previous_usage_sha256"=>checksum(&usage.call_method0("to_payload")?)?,
        "source_ingress_sha256"=>spec.getattr("source_ingress_sha256")?,"verified_read_heads"=>heads,
        "maximum_additional_attempts"=>1,"manual_successors_count"=>true))
}

fn deadline<'p>(spec: &Obj<'p>, created: &Obj<'p>) -> PyResult<Obj<'p>> {
    let seconds = spec.getattr("grant")?.getattr("timeout_seconds")?;
    created.add(spec.py().import("datetime")?.call_method1("timedelta", (0, seconds))?)
}

#[pyfunction]
fn recovery_authorize(guard: &Obj<'_>, conn: &Obj<'_>) -> PyResult<()> {
    let py = guard.py();
    let scheduler = guard.getattr("scheduler")?;
    if !scheduler.get_type().is(py.import(WORK)?.getattr("ScheduledOwnerWork")?)
        || !scheduler.getattr("audience_adapter")?.is_none()
    {
        return Err(fail("private recovery requires its existing owner scheduler"));
    }
    let proof =
        scheduler.call_method1("_provider_recovery_evidence", (guard.getattr("previous_work_id")?, conn))?;
    let prior = proof.get_item(0)?.getattr("spec")?;
    let now = scheduler.getattr("service")?.call_method0("now")?;
    let spec = guard.getattr("work_spec")?;
    let created = parse(&spec.getattr("created_at")?)?;
    let expires = parse(&spec.getattr("deadline")?)?;
    if !proof.get_item(2)?.eq(guard.getattr("evidence")?)?
        || !spec.getattr("parent_task_id")?.eq(prior.getattr("work_id")?)?
        || !spec.getattr("grant")?.eq(prior.getattr("grant")?)?
        || created.gt(&now)?
        || expires.le(now)?
        || !expires.eq(deadline(&prior, &created)?)?
    {
        return Err(fail("private recovery authorization changed before admission"));
    }
    Ok(())
}

pub(super) fn admit<'p>(
    scheduler: &Obj<'p>,
    conn: &Obj<'p>,
    request: &Dict<'p>,
    at: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = scheduler.py();
    let service = scheduler.getattr("service")?;
    let proof = scheduler.call_method1("_provider_recovery_evidence", (get(request, "work_id")?, conn))?;
    let evidence = proof.get_item(2)?;
    if !evidence.eq(get(request, "provider_recovery")?)? {
        return Err(fail("private recovery source, policy or receipts changed"));
    }
    let previous = proof.get_item(0)?;
    let old = previous.getattr("spec")?;
    let id = old.getattr("work_id")?;
    let generation = old.getattr("generation")?.add(1)?;
    let uuid = py.import("uuid")?.call_method1(
        "uuid5",
        (
            scheduler.getattr("scope")?.getattr("installation_id")?,
            format!("{}:{}", id.str()?, generation.str()?),
        ),
    )?;
    let fields = fields!(py,"source"=>old.getattr("source")?.call_method("model_dump",(),Some(&fields!(py,"mode"=>"json")))?,
        "work_id"=>format!("work:eva-resume:{}",uuid.str()?),"generation"=>generation,"parent_task_id"=>&id,
        "created_at"=>at,"deadline"=>deadline(&old,at)?);
    for name in [
        "source_ingress_sha256",
        "execution_id",
        "grant",
        "episode_id",
        "owner_principal_id",
        "principal_binding_id",
        "task",
    ] {
        fields.set_item(name, old.getattr(name)?)?;
    }
    let spec = service.getattr("digital_profile")?.call_method("build_spec", (), Some(&fields))?;
    if parse(&spec.getattr("deadline")?)?.ge(previous.getattr("retention_until")?)? {
        return Err(fail("private recovery may not extend retained source authority"));
    }
    let guard = py.import(WORK)?.call_method1("_OwnerRecoveryGuard", (scheduler, &id, evidence, &spec))?;
    let opts = fields!(py,"spec"=>spec,"occurred_at"=>at,"resumes_work_id"=>id,"_connection"=>conn,"_owner_recovery_guard"=>guard);
    for name in ["title", "summary", "worker_role", "retention_policy_id", "retention_until"] {
        opts.set_item(name, previous.getattr(name)?)?;
    }
    let delivery = service.call_method1("_delivery_arguments", (proof.get_item(1)?,))?;
    for (key, value) in delivery.cast::<PyDict>()?.iter() {
        if opts.contains(&key)? {
            return Err(fail("recovery delivery conflicts with admission fields"));
        }
        opts.set_item(key, value)?;
    }
    let admitted = service.getattr("store")?.call_method("admit", (), Some(&opts))?;
    Ok(fields!(py,"work"=>fields!(py,"work_id"=>admitted.getattr("work")?.getattr("spec")?.getattr("work_id")?)).into_any())
}

#[pyfunction]
fn recovery_corrected<'p>(
    scheduler: &Obj<'p>,
    conn: &Obj<'p>,
    work: &Obj<'p>,
    request: &Obj<'p>,
    ids: &Obj<'p>,
) -> PyResult<(Obj<'p>, Option<Dict<'p>>)> {
    let py = scheduler.py();
    let class = py.import(SPEC)?.getattr("DelegatedDigitalWorkSpec")?;
    let mut prior = work.clone();
    for _ in 0..17 {
        let spec = prior.getattr("spec")?;
        let id = spec.getattr("work_id")?;
        if !ids.contains(&id)? {
            return Ok((prior, None));
        }
        let blocked = fields!(py,"state"=>"blocked","work_id"=>&id,"reason"=>"De gecorrigeerde voortzetting is niet eenduidig beschikbaar of is gestopt.");
        let matches = scheduler.call_method1("_correction_candidates", (conn, &id))?;
        if matches.len()? != 1 {
            return Ok((prior, Some(blocked)));
        }
        let row = matches.get_item(0)?;
        scheduler.call_method1(
            "_verified_request",
            (row.getattr("request_payload")?, row.getattr("request_digest")?),
        )?;
        let phase = row.getattr("phase")?;
        if phase.eq("scheduled")? || phase.eq("launching")? {
            return Ok((
                prior,
                Some(fields!(py,"state"=>"waiting","work_id"=>id,"schedule_id"=>row.getattr("thread_id")?)),
            ));
        }
        if !phase.eq("dispatched")? {
            return Ok((prior, Some(blocked)));
        }
        let successor = scheduler.call_method1("_load_work", (row.getattr("operation_id")?, request))?;
        let next = successor.getattr("spec")?;
        if !next.is_instance(&class)?
            || !next.getattr("execution_id")?.eq(spec.getattr("execution_id")?)?
            || !next.getattr("source")?.eq(spec.getattr("source")?)?
            || !next.getattr("parent_task_id")?.eq(id)?
            || !next.getattr("generation")?.eq(spec.getattr("generation")?.add(1)?)?
        {
            return Ok((prior, Some(blocked)));
        }
        prior = successor;
    }
    let blocked = fields!(py,"state"=>"blocked","work_id"=>prior.getattr("spec")?.getattr("work_id")?,
        "reason"=>"De correctieketen overschrijdt de ondersteunde grens.");
    Ok((prior, Some(blocked)))
}
