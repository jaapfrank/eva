//! Validate loaded database rows without opening a second transaction.
use super::*;

pub(super) fn reject<T>(error: &Obj<'_>, msg: &str) -> PyResult<T> {
    Err(PyErr::from_value(error.call1((msg,))?))
}
pub(super) fn check(ok: bool, error: &Obj<'_>, msg: &str) -> PyResult<()> {
    if ok {
        Ok(())
    } else {
        reject(error, msg)
    }
}
fn parse<'p>(class: &str, payload: &Obj<'p>, error: &Obj<'p>, message: &str) -> PyResult<Obj<'p>> {
    let py = payload.py();
    match py.import(LEDGER)?.getattr(class)?.call_method1("model_validate", (payload,)) {
        Err(err)
            if err.is_instance_of::<PyValueError>(py)
                || err.is_instance_of::<PyTypeError>(py)
                || err.is_instance_of::<PyKeyError>(py) =>
        {
            let conflict = PyErr::from_value(error.call1((message,))?);
            conflict.set_cause(py, Some(err));
            Err(conflict)
        }
        other => other,
    }
}
pub(super) fn valid_payload(row: &Obj<'_>) -> PyResult<bool> {
    digest(&row.getattr("payload")?)?.eq(hex(row, "payload_sha256")?)
}
fn formatted<'p>(date: &Obj<'p>) -> PyResult<Obj<'p>> {
    date.py().import("eva.contracts.timestamps")?.call_method1("format_required_utc_timestamp", (date,))
}
pub(super) fn from_payload<'p>(payload: &Obj<'p>, error: &Obj<'p>, msg: &str) -> PyResult<Obj<'p>> {
    let data = get(payload, "data")?;
    check(data.is_instance_of::<PyDict>(), error, msg)?;
    Ok(data)
}
#[pyfunction]
pub(super) fn journal_origin<'p>(
    event: &Obj<'p>,
    kind: &str,
    thread: &str,
    op: &Obj<'p>,
    phase: &str,
    deadline: &Obj<'p>,
    at: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = event.py();
    let err = py.import(LEDGER)?.getattr("ActionChainCorrupt")?;
    check(
        !event.is_none()
            && event.getattr("event_type")?.eq(kind)?
            && event.getattr("operation_id")?.eq(op)?
            && event.getattr("occurred_at")?.eq(at)?
            && valid_payload(event)?,
        &err,
        "action-chain timeline origin differs",
    )?;
    let checkpoint = PyDict::new(py);
    let id = format!("checkpoint:{thread}:admitted");
    checkpoint.set_item("checkpoint_id", &id)?;
    checkpoint.set_item("deadline", deadline)?;
    checkpoint.set_item("last_error_fingerprint", py.None())?;
    checkpoint.set_item("operation_id", op)?;
    checkpoint.set_item("phase", phase)?;
    checkpoint.set_item("retry_count", 0)?;
    checkpoint.set_item("revision", 1)?;
    checkpoint.set_item("status", "active")?;
    checkpoint.set_item("updated_at", formatted(at)?)?;
    let payload = event.getattr("payload")?;
    check(
        event.getattr("checkpoint_id")?.eq(id)?
            && fields(&payload, &["checkpoint", "data"])?
            && get(&payload, "checkpoint")?.eq(checkpoint)?,
        &err,
        "action-chain timeline checkpoint differs",
    )?;
    from_payload(&payload, &err, "action-chain timeline origin lacks data")
}
#[pyfunction]
pub(super) fn journal_current<'p>(
    cp: &Obj<'p>,
    latest: &Obj<'p>,
    op: &Obj<'p>,
    deadline: &Obj<'p>,
    root: bool,
) -> PyResult<Obj<'p>> {
    let py = cp.py();
    let err = py.import(LEDGER)?.getattr("ActionChainCorrupt")?;
    check(!cp.is_none() && !latest.is_none(), &err, "action-chain current timeline is absent")?;
    let typ = latest.getattr("event_type")?;
    let state = cp.getattr("status")?;
    let allowed = if root { ROOT_EVENTS } else { STEP_EVENTS };
    let status = match state.extract::<&str>()? {
        "active" | "completed" | "needs_help" => true,
        "failed" | "waiting_for_proof" => !root,
        _ => false,
    };
    let expected = PyDict::new(py);
    for k in ["checkpoint_id", "phase", "status"] {
        expected.set_item(k, cp.getattr(k)?.str()?)?;
    }
    for k in ["retry_count", "revision"] {
        expected.set_item(k, integer(cp, k)?)?;
    }
    let fingerprint = if cp.getattr("last_error_fingerprint")?.is_none() {
        py.None().into_bound(py)
    } else {
        hex(cp, "last_error_fingerprint")?
    };
    expected.set_item("last_error_fingerprint", fingerprint)?;
    expected.set_item("operation_id", op)?;
    expected.set_item("deadline", deadline)?;
    expected.set_item("updated_at", formatted(&cp.getattr("updated_at")?)?)?;
    let payload = latest.getattr("payload")?;
    check(
        allowed.contains(&typ.extract::<&str>()?)
            && latest.getattr("operation_id")?.eq(op)?
            && latest.getattr("sequence")?.eq(cp.getattr("revision")?)?
            && same(latest, cp, &["checkpoint_id"])?
            && latest.getattr("occurred_at")?.eq(cp.getattr("updated_at")?)?
            && cp.getattr("operation_id")?.eq(op)?
            && cp.getattr("deadline")?.eq(timestamp(deadline)?)?
            && status
            && (!root || integer(cp, "retry_count")?.eq(0)?)
            && valid_payload(latest)?
            && fields(&payload, &["checkpoint", "data"])?
            && get(&payload, "checkpoint")?.eq(expected)?,
        &err,
        "action-chain current timeline differs",
    )?;
    from_payload(&payload, &err, "action-chain current timeline lacks data")
}

#[pyfunction]
pub(super) fn journal_attempt<'p>(
    row: &Obj<'p>,
    episode: &Obj<'p>,
    generation: &Obj<'p>,
    decision: &Obj<'p>,
) -> PyResult<()> {
    let err = row.py().import(LEDGER)?.getattr("ActionChainConflict")?;
    check(!row.is_none(), &err, "responded plan model attempt does not exist")?;
    let hash = digest(decision)?;
    check(
        row.getattr("episode_id")?.eq(episode)?
            && integer(row, "generation")?.eq(generation)?
            && row.getattr("purpose")?.eq("plan")?
            && row.getattr("state")?.eq("responded")?
            && !row.getattr("response_sha256")?.is_none()
            && hex(row, "response_sha256")?.eq(&hash)?
            && valid_payload(row)?,
        &err,
        "model attempt authority differs",
    )?;
    let attempt = parse("ModelAttempt", &row.getattr("payload")?, &err, "model attempt payload is invalid")?;
    check(
        same(&attempt, decision, &["episode_id", "generation"])?
            && attempt.getattr("purpose")?.eq("plan")?
            && attempt.getattr("state")?.eq("responded")?
            && attempt.getattr("response_sha256")?.eq(hash)?,
        &err,
        "model attempt payload binding differs",
    )
}
#[pyfunction]
pub(super) fn journal_plan<'p>(
    row: &Obj<'p>,
    id: &Obj<'p>,
    installation: &Obj<'p>,
) -> PyResult<(Obj<'p>, Obj<'p>)> {
    let api = row.py().import(LEDGER)?;
    if row.is_none() {
        return reject(&api.getattr("ActionChainNotFound")?, "action chain does not exist");
    }
    let err = api.getattr("ActionChainCorrupt")?;
    let plan = parse(
        "ValidatedPlan",
        &row.getattr("validated_plan_payload")?,
        &err,
        "stored validated plan is invalid",
    )?;
    let hash = digest(&plan)?;
    let derived = api.call_method1(
        "_plan_id",
        (installation, row.getattr("episode_id")?, plan.getattr("generation")?, &hash),
    )?;
    check(
        id.eq(derived)?
            && hex(row, "validated_plan_sha256")?.eq(&hash)?
            && hex(row, "model_decision_sha256")?.eq(plan.getattr("model_decision_sha256")?)?
            && hex(row, "policy_pack_sha256")?.eq(plan.getattr("policy_sha256")?)?
            && same(row, &plan, &["generation"])?
            && row.getattr("deadline")?.eq(timestamp(&plan.getattr("deadline")?)?)?
            && row.getattr("state")?.eq("current")?
            && row.getattr("revision")?.eq(1)?
            && row.getattr("updated_at")?.eq(row.getattr("created_at")?)?,
        &err,
        "stored plan columns differ from its payload",
    )?;
    Ok((plan, hash))
}
fn journal_chain_data<'p>(
    decision: &Obj<'p>,
    plan: &Obj<'p>,
    authority: &Obj<'p>,
    catalog: &Obj<'p>,
    attempt: &Obj<'p>,
    plan_id: &Obj<'p>,
    hash: &Obj<'p>,
    episode: &Obj<'p>,
) -> PyResult<Dict<'p>> {
    let out = PyDict::new(plan.py());
    out.set_item("authority_snapshot", authority)?;
    out.set_item("catalog_sha256", catalog)?;
    out.set_item("decision", json(decision)?)?;
    out.set_item("decision_sha256", digest(decision)?)?;
    out.set_item("model_attempt_id", attempt.str()?)?;
    out.set_item("plan", json(plan)?)?;
    out.set_item("plan_id", plan_id.str()?)?;
    out.set_item("plan_sha256", hash)?;
    out.set_item("storage_episode_id", episode.str()?)?;
    Ok(out)
}

#[pyfunction]
pub(super) fn journal_chain_read<'p>(
    host: &Obj<'p>,
    connection: &Obj<'p>,
    d: &Obj<'p>,
    row: &Obj<'p>,
    plan: &Obj<'p>,
    id: &Obj<'p>,
    hash: &Obj<'p>,
) -> PyResult<(Obj<'p>, Obj<'p>)> {
    let py = host.py();
    let api = py.import(LEDGER)?;
    let err = api.getattr("ActionChainCorrupt")?;
    check(
        fields(
            d,
            &[
                "authority_snapshot",
                "catalog_sha256",
                "decision",
                "decision_sha256",
                "model_attempt_id",
                "plan",
                "plan_id",
                "plan_sha256",
                "step_ids",
                "storage_episode_id",
            ],
        )?,
        &err,
        "action-chain admission fields differ",
    )?;
    let decision =
        parse("ModelDecision", &d.get_item("decision")?, &err, "action-chain admission decision is invalid")?;
    let authority = get(d, "authority_snapshot")?;
    check(authority.is_instance_of::<PyDict>(), &err, "action-chain authority snapshot is absent")?;
    let episode = row.getattr("episode_id")?;
    let attempt = row.getattr("model_attempt_id")?;
    let kw = PyDict::new(py);
    kw.set_item("storage_episode_id", &episode)?;
    kw.set_item("generation", plan.getattr("generation")?)?;
    kw.set_item("model_attempt_id", &attempt)?;
    kw.set_item("decision", &decision)?;
    let outcome = host
        .call_method("_validate_model_attempt", (connection,), Some(&kw))
        .and_then(|_| api.call_method1("validate_admitted_action_chain", (&decision, plan, &authority)));
    let catalog = match outcome {
        Err(e)
            if e.matches(py, api.getattr("ActionChainConflict")?)?
                || e.matches(py, api.getattr("ActionChainValidationError")?)? =>
        {
            let conflict = PyErr::from_value(err.call1((e.value(py).str()?,))?);
            conflict.set_cause(py, Some(e));
            return Err(conflict);
        }
        other => other?,
    };
    let expected = journal_chain_data(&decision, plan, &authority, &catalog, &attempt, id, hash, &episode)?;
    for (k, v) in expected.iter() {
        if k.ne("decision")? && d.get_item(k)?.ne(v)? {
            return reject(&err, "action-chain admission bindings differ");
        }
    }
    check(hex(row, "capability_set_sha256")?.eq(catalog)?, &err, "action-chain admission bindings differ")?;
    Ok((decision, authority))
}

fn journal_step_data<'p>(
    id: &Obj<'p>,
    hash: &Obj<'p>,
    key: &Obj<'p>,
    step_id: &Obj<'p>,
    definition: &Obj<'p>,
) -> PyResult<Dict<'p>> {
    let out = PyDict::new(id.py());
    out.set_item("logical_step_key", key)?;
    out.set_item("plan_id", id.str()?)?;
    out.set_item("plan_sha256", hash)?;
    out.set_item("plan_step_id", step_id.str()?)?;
    out.set_item("step_definition_sha256", definition)?;
    Ok(out)
}
#[pyfunction]
pub(super) fn journal_step<'p>(
    row: &Obj<'p>,
    plan: &Obj<'p>,
    id: &Obj<'p>,
    hash: &Obj<'p>,
    step: &Obj<'p>,
    stored: &Obj<'p>,
    resolved: &Obj<'p>,
) -> PyResult<(&'static str, Obj<'p>, Dict<'p>)> {
    let py = plan.py();
    let api = py.import(LEDGER)?;
    let err = api.getattr("ActionChainCorrupt")?;
    let key = step.getattr("step_id")?;
    let payload = json(step)?;
    let dependencies = PyList::empty(py);
    for dependency in step.getattr("depends_on")?.try_iter()? {
        dependencies.append(resolved.get_item(dependency?)?)?;
    }
    let dependent = !dependencies.is_empty();
    let ready = if dependent { 2 } else { 1 };
    let running = ready + 1;
    let done = running + 1;
    let state = stored.getattr("state")?;
    let revision = stored.getattr("revision")?;
    let updated = stored.getattr("updated_at")?;
    let created = stored.getattr("created_at")?;
    let outcome = stored.getattr("outcome_ref")?;
    let free = absent(stored, &["read_intent_id", "effect_intent_id"])? && outcome.is_none();
    let initial = free
        && state.eq(if dependent { "pending" } else { "ready" })?
        && updated.eq(&created)?
        && revision.eq(1)?;
    let released = dependent && free && state.eq("ready")? && revision.eq(ready)? && updated.ge(&created)?;
    let read = step.getattr("kind")?.eq("read")?
        && !stored.getattr("read_intent_id")?.is_none()
        && stored.getattr("effect_intent_id")?.is_none()
        && updated.ge(&created)?
        && ((state.eq("running")? && revision.eq(running)? && outcome.is_none())
            || (state.eq("succeeded")?
                && revision.eq(done)?
                && outcome.extract::<&str>().is_ok_and(|s| s.starts_with("read-observation:"))));
    let effect = |name: &str, n: i32| api.call_method1(name, (step, stored, n))?.is_truthy();
    let mode = if initial || released {
        "idle"
    } else if read {
        "read"
    } else if effect("is_prepared_action_chain_effect", running)?
        || effect("is_completed_action_chain_effect", done)?
        || effect("is_cancelled_action_chain_effect", done)?
    {
        "effect"
    } else {
        return reject(&err, "stored plan-step binding differs");
    };
    let step_id = stored.getattr("plan_step_id")?;
    let definition = digest(&payload)?;
    let deps = dependencies.to_tuple();
    check(
        same(stored, row, &["episode_id", "retention_policy_id", "retention_until", "created_at"])?
            && same(stored, plan, &["generation"])?
            && same(stored, step, &["operation"])?
            && stored.getattr("effect_class")?.eq(step.getattr("kind")?)?
            && step_id.eq(api.call_method1("uuid5", (id, format!("step:{key}")))?)?
            && stored.getattr("step_definition")?.eq(payload)?
            && hex(stored, "step_definition_sha256")?.eq(&definition)?
            && py
                .import("builtins")?
                .call_method1("tuple", (stored.getattr("dependency_step_ids")?,))?
                .eq(&deps)?,
        &err,
        "stored plan-step binding differs",
    )?;
    let data = journal_step_data(id, hash, &key, &step_id, &definition)?;
    let result = api.call_method1(
        "StoredActionChainStep",
        (key, step_id, deps, state.str()?, stored.getattr("read_intent_id")?),
    )?;
    Ok((mode, result, data))
}
#[pyfunction]
pub(super) fn journal_attention<'p>(
    stored: &Obj<'p>,
    id: &Obj<'p>,
    plan: &Obj<'p>,
    row: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = plan.py();
    let err = py.import(LEDGER)?.getattr("ActionChainCorrupt")?;
    check(!stored.is_none(), &err, "action-chain continuation attention is absent")?;
    let a = parse(
        "AttentionWake",
        &stored.getattr("payload")?,
        &err,
        "continuation attention payload is invalid",
    )?;
    let lease = a.getattr("lease_expires_at")?;
    let bound = if lease.is_none() { lease } else { timestamp(&lease)? };
    check(
        digest(&a)?.eq(hex(stored, "payload_sha256")?)?
            && a.getattr("attention_id")?.eq(id.str()?)?
            && same(&a, plan, &["episode_id", "generation"])?
            && a.getattr("kind")?.eq("continuation")?
            && matches!(
                a.getattr("state")?.extract::<&str>(),
                Ok("pending" | "claimed" | "waiting" | "completed")
            )
            && same(stored, row, &["episode_id", "retention_policy_id", "retention_until", "created_at"])?
            && same(stored, &a, &["generation", "kind", "state", "reason", "lease_owner", "ordinal"])?
            && stored.getattr("not_before")?.eq(timestamp(&a.getattr("not_before")?)?)?
            && stored.getattr("deadline")?.eq(timestamp(&a.getattr("deadline")?)?)?
            && stored.getattr("lease_expires_at")?.eq(bound)?
            && stored.getattr("commitment_id")?.is_none()
            && stored.getattr("updated_at")?.ge(stored.getattr("created_at")?)?
            && stored.getattr("revision")?.ge(1)?,
        &err,
        "continuation attention binding differs",
    )?;
    Ok(a)
}
fn projection<'p>(
    attention: &Obj<'p>,
    revision: &Obj<'p>,
    plan_id: &Obj<'p>,
    context: &Obj<'p>,
) -> PyResult<Dict<'p>> {
    let expected = PyDict::new(attention.py());
    expected.set_item("attention", json(attention)?)?;
    expected.set_item("attention_payload_sha256", digest(attention)?)?;
    expected.set_item("attention_revision", revision)?;
    expected.set_item("plan_id", plan_id.str()?)?;
    if !context.is_none() {
        expected.set_item("transition_context", context)?;
    }
    Ok(expected)
}
#[pyfunction]
pub(super) fn journal_transition<'p>(
    stored: &Obj<'p>,
    attention: &Obj<'p>,
    plan_id: &Obj<'p>,
    current: &Obj<'p>,
    normal: &Obj<'p>,
    cancel: &Obj<'p>,
) -> PyResult<()> {
    let err = stored.py().import(LEDGER)?.getattr("ActionChainCorrupt")?;
    check(normal.is_none() || cancel.is_none(), &err, "cancellation overlaps a completion transition")?;
    let context = if normal.is_truthy()? { normal } else { cancel };
    let revision = integer(stored, "revision")?;
    if revision.eq(1)? {
        return check(
            attention.getattr("state")?.eq("pending")?
                && absent(attention, &["lease_owner", "lease_expires_at"])?
                && stored.getattr("updated_at")?.eq(stored.getattr("created_at")?)?,
            &err,
            "initial continuation attention differs",
        );
    }
    check(
        current.eq(projection(attention, &revision, plan_id, context)?)?,
        &err,
        "continuation attention differs from its timeline event",
    )
}
#[pyfunction]
pub(super) fn journal_cancelled<'p>(
    rows: &Obj<'p>,
    attention: &Obj<'p>,
    plan: &Obj<'p>,
    error: &Obj<'p>,
) -> PyResult<Option<(Obj<'p>, Obj<'p>)>> {
    let mut cancelled = None;
    let msg = "cancelled action-chain projection differs";
    let mut pending = false;
    for r in rows.try_iter()? {
        let r = r?;
        let state = r.getattr("state")?;
        if state.eq("cancelled")? {
            check(cancelled.is_none(), error, msg)?;
            cancelled = Some(r);
        } else {
            pending |= state.ne("succeeded")?;
        }
    }
    let Some(row) = cancelled else { return Ok(None) };
    check(
        !pending
            && attention.getattr("state")?.eq("completed")?
            && absent(attention, &["lease_owner", "lease_expires_at"])?,
        error,
        msg,
    )?;
    for item in plan.getattr("steps")?.try_iter()? {
        let item = item?;
        if item.getattr("step_id")?.eq(row.getattr("logical_step_key")?)? {
            if item.getattr("kind")?.eq("effect")?
                && !row.getattr("effect_intent_id")?.is_none()
                && absent(&row, &["read_intent_id", "outcome_ref"])?
            {
                return Ok(Some((row, item)));
            }
            break;
        }
    }
    reject(error, "cancelled action-chain effect binding differs")
}
#[pyfunction]
pub(super) fn journal_cancel_context<'p>(
    row: &Obj<'p>,
    stored: &Obj<'p>,
    id: &Obj<'p>,
    child: &Obj<'p>,
    root: &Obj<'p>,
    error: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = row.py();
    let intent = parse(
        "EffectIntent",
        &row.getattr("payload")?,
        error,
        "cancelled action-chain effect payload is invalid",
    )?;
    let data =
        from_payload(&child.getattr("payload")?, error, "cancelled action-chain effect lacks event data")?;
    let api = py.import(LEDGER)?;
    let msg = "cancelled action-chain event context differs";
    check(
        fields(
            &data,
            &[
                "binding_verification_evidence_id",
                "binding_subject_sha256",
                "binding_revision",
                "binding_verified_at",
                "cancellation_stage",
                "contract",
                "effect_attempt_id",
                "effect_intent_id",
                "effect_intent_payload_sha256",
                "logical_step_key",
                "owner_principal_id",
                "plan_id",
                "plan_step_id",
                "principal_binding_id",
            ],
        )? && get(&data, "contract")?.eq("ActionChainEffectCancellation/v1")?
            && py
                .import("eva.contracts.canonical_json")?
                .call_method1("is_hex_sha256", (get(&data, "binding_subject_sha256")?,))?
                .is_truthy()?
            && get(&data, "binding_revision")?.is_exact_instance_of::<PyInt>()
            && get(&data, "binding_revision")?.ge(1)?
            && get(&data, "effect_intent_id")?.eq(stored.getattr("effect_intent_id")?.str()?)?
            && get(&data, "effect_intent_payload_sha256")?.eq(digest(&intent)?)?
            && get(&data, "logical_step_key")?.eq(stored.getattr("logical_step_key")?)?
            && get(&data, "plan_id")?.eq(id.str()?)?
            && get(&data, "plan_step_id")?.eq(stored.getattr("plan_step_id")?.str()?)?,
        error,
        msg,
    )?;
    for (event, phase) in [(child, "action_chain_effect_cancelled"), (root, "action_chain_continuation")] {
        let cp = get(&event.getattr("payload")?, "checkpoint")?;
        check(
            event.getattr("event_type")?.eq("ACTION_CHAIN_EFFECT_CANCELLED")?
                && cp.is_instance_of::<PyDict>()
                && get(&cp, "phase")?.eq(phase)?
                && get(&cp, "status")?.eq("completed")?,
            error,
            msg,
        )?;
    }
    let validate = || -> PyResult<()> {
        for k in ["owner_principal_id", "principal_binding_id", "binding_verification_evidence_id"] {
            api.call_method1("UUID", (data.get_item(k)?.str()?,))?;
        }
        timestamp(data.get_item("binding_verified_at")?.str()?.as_any())?;
        Ok(())
    };
    if let Err(e) = validate() {
        if e.is_instance_of::<PyTypeError>(py) || e.is_instance_of::<PyValueError>(py) {
            return reject(error, "cancelled action-chain owner context is invalid");
        }
        return Err(e);
    }
    Ok(data)
}
#[pyfunction]
pub(super) fn journal_cancel_history<'p>(
    context: &Obj<'p>,
    rows: &Obj<'p>,
    intent: &Obj<'p>,
    calls: u64,
    proofs: u64,
    attention: &Obj<'p>,
    revision: &Obj<'p>,
    id: &Obj<'p>,
    current: &Obj<'p>,
    error: &Obj<'p>,
) -> PyResult<()> {
    let stage = get(context, "cancellation_stage")?;
    let attempt = get(context, "effect_attempt_id")?;
    let rev = integer(intent, "revision")?;
    let mut valid = stage.eq("prepared")? && attempt.is_none() && rows.len()? == 0 && rev.eq(2)?;
    if stage.eq("dispatch_authorized")? && rows.len()? == 1 && rev.eq(3)? {
        let row = rows.get_item(0)?;
        if attempt.eq(row.getattr("effect_attempt_id")?.str()?)? {
            let value = parse(
                "EffectAttempt",
                &row.getattr("payload")?,
                error,
                "cancelled action-chain attempt is invalid",
            )?;
            valid = value.getattr("state")?.eq("dispatch_authorized")?
                && row.getattr("state")?.eq("dispatch_authorized")?
                && integer(&row, "revision")?.eq(1)?
                && absent(&row, &["response_sha256", "transport_evidence_id"])?;
        }
    }
    check(
        calls == 0 && proofs == 0 && valid && current.eq(projection(attention, revision, id, context)?)?,
        error,
        "cancelled action-chain authority or history differs",
    )
}
const ROOT_EVENTS: &[&str] = &[
    "ACTION_CHAIN_ADMITTED",
    "ACTION_CHAIN_CONTINUATION_CLAIMED",
    "ACTION_CHAIN_CONTINUATION_NEEDS_HELP",
    "ACTION_CHAIN_CONTINUATION_RELEASED",
    "ACTION_CHAIN_EFFECT_CANCELLED",
    "ACTION_CHAIN_EFFECT_DEPENDENCIES_RELEASED",
    "ACTION_CHAIN_EFFECT_INTENT_PREPARED",
    "ACTION_CHAIN_READ_DEPENDENCIES_RELEASED",
    "ACTION_CHAIN_READ_INTENT_PREPARED",
];
const STEP_EVENTS: &[&str] = &[
    "ACTION_CHAIN_EFFECT_AMBIGUOUS",
    "ACTION_CHAIN_EFFECT_BLOCKED",
    "ACTION_CHAIN_EFFECT_CANCELLED",
    "ACTION_CHAIN_EFFECT_DISPATCH_AUTHORIZED",
    "ACTION_CHAIN_EFFECT_INTENT_PREPARED",
    "ACTION_CHAIN_EFFECT_PROVIDER_ACCEPTED",
    "ACTION_CHAIN_EFFECT_PROVIDER_CALL_STARTED",
    "ACTION_CHAIN_EFFECT_RATE_LIMITED",
    "ACTION_CHAIN_EFFECT_REJECTED",
    "ACTION_CHAIN_READ_AMBIGUOUS",
    "ACTION_CHAIN_READ_DISPATCH_AUTHORIZED",
    "ACTION_CHAIN_READ_INTENT_PREPARED",
    "ACTION_CHAIN_READ_OBSERVED",
    "ACTION_CHAIN_READ_PROVIDER_CALL_STARTED",
    "ACTION_CHAIN_READ_RATE_LIMITED",
    "ACTION_CHAIN_READ_REJECTED",
    "ACTION_CHAIN_STEP_ADMITTED",
    "ACTION_CHAIN_STEP_NEEDS_HELP",
    "ACTION_CHAIN_STEP_RETRY_FAILED",
    "STATE_VERIFIED",
];

// Build wire bytes, row columns and timeline bindings from one immutable plan.
// Each definition is serialized and hashed exactly once, even on large plans.
#[pyfunction]
pub(super) fn journal_insert<'p>(
    scope: &Obj<'p>,
    episode: &Obj<'p>,
    attempt: &Obj<'p>,
    decision: &Obj<'p>,
    plan: &Obj<'p>,
    snapshot: &Obj<'p>,
    catalog: &Obj<'p>,
    id: &Obj<'p>,
    hash: &Obj<'p>,
    policy: &Obj<'p>,
    until: &Obj<'p>,
    at: &Obj<'p>,
) -> PyResult<(Dict<'p>, Bound<'p, PyList>, Dict<'p>, Bound<'p, PyList>)> {
    let py = plan.py();
    let api = py.import(LEDGER)?;
    let bytes = py.import("builtins")?.getattr("bytes")?;
    let decode = |v: &Obj<'p>| bytes.call_method1("fromhex", (v,));
    let common = PyDict::new(py);
    attrs(&common, scope, &["tenant_id", "installation_id"])?;
    common.set_item("episode_id", episode)?;
    common.set_item("generation", plan.getattr("generation")?)?;
    common.set_item("revision", 1)?;
    common.set_item("retention_policy_id", policy)?;
    common.set_item("retention_until", until)?;
    common.set_item("created_at", at)?;
    common.set_item("updated_at", at)?;
    let deadline = timestamp(&plan.getattr("deadline")?)?;
    let admission = journal_chain_data(decision, plan, snapshot, catalog, attempt, id, hash, episode)?;
    let parent = common.copy()?;
    parent.set_item("plan_id", id)?;
    parent.set_item("model_attempt_id", attempt)?;
    parent.set_item("state", "current")?;
    parent.set_item("model_decision_sha256", decode(&plan.getattr("model_decision_sha256")?)?)?;
    parent.set_item("policy_pack_sha256", decode(&plan.getattr("policy_sha256")?)?)?;
    parent.set_item("capability_set_sha256", decode(catalog)?)?;
    parent.set_item("validated_plan_payload", get(&admission, "plan")?)?;
    parent.set_item("validated_plan_sha256", decode(hash)?)?;
    parent.set_item("deadline", &deadline)?;

    let uuid = api.getattr("uuid5")?;
    let steps = plan.getattr("steps")?;
    let identifiers = PyDict::new(py);
    let links = PyList::empty(py);
    for step in steps.try_iter()? {
        let key = step?.getattr("step_id")?;
        let sid = uuid.call1((id, format!("step:{key}")))?;
        identifiers.set_item(&key, &sid)?;
        let link = PyDict::new(py);
        link.set_item("logical_step_key", key)?;
        link.set_item("plan_step_id", sid.str()?)?;
        links.append(link)?;
    }
    admission.set_item("step_ids", links)?;
    let events = PyList::empty(py);
    let make_event = |op: &Obj<'p>, payload: &Dict<'p>, event: &str, phase: &str| -> PyResult<()> {
        let d = PyDict::new(py);
        d.set_item("thread_id", op)?;
        d.set_item("checkpoint_id", format!("checkpoint:{op}:admitted"))?;
        d.set_item("occurred_at", at)?;
        d.set_item("data", payload)?;
        d.set_item("event_type", event)?;
        d.set_item("phase", phase)?;
        d.set_item("status", "active")?;
        d.set_item("operation_id", op)?;
        d.set_item("deadline", &deadline)?;
        events.append(d)
    };
    make_event(
        &api.call_method1("action_chain_thread_id", (plan,))?,
        &admission,
        "ACTION_CHAIN_ADMITTED",
        "action_chain_admitted",
    )?;
    let children = PyList::empty(py);
    for step in steps.try_iter()? {
        let step = step?;
        let key = step.getattr("step_id")?;
        let sid = identifiers.as_any().get_item(&key)?;
        let payload = json(&step)?;
        let definition = digest(&payload)?;
        let row = common.copy()?;
        row.set_item("plan_step_id", &sid)?;
        row.set_item("plan_id", id)?;
        row.set_item("logical_step_key", &key)?;
        let dependencies = PyList::empty(py);
        for dep in step.getattr("depends_on")?.try_iter()? {
            dependencies.append(identifiers.as_any().get_item(dep?)?)?;
        }
        row.set_item("state", if dependencies.is_empty() { "ready" } else { "pending" })?;
        row.set_item("dependency_step_ids", dependencies)?;
        row.set_item("operation", step.getattr("operation")?)?;
        row.set_item("effect_class", step.getattr("kind")?)?;
        for column in ["read_intent_id", "effect_intent_id", "outcome_ref"] {
            row.set_item(column, py.None())?;
        }
        row.set_item("step_definition", payload)?;
        row.set_item("step_definition_sha256", decode(&definition)?)?;
        children.append(row)?;
        let op = api.call_method1("action_chain_step_operation_id", (plan, &key))?;
        let data = journal_step_data(id, hash, &key, &sid, &definition)?;
        make_event(&op, &data, "ACTION_CHAIN_STEP_ADMITTED", "action_chain_step_admitted")?;
    }
    let continuation = uuid.call1((id, "continuation:1"))?;
    let kw = PyDict::new(py);
    kw.set_item("schema_version", 1)?;
    kw.set_item("contract", "AttentionWake/v1")?;
    kw.set_item("attention_id", continuation.str()?)?;
    attrs(&kw, plan, &["episode_id", "generation", "deadline"])?;
    kw.set_item("kind", "continuation")?;
    kw.set_item("state", "pending")?;
    kw.set_item("reason", "hervat het gevalideerde meerstapsplan")?;
    kw.set_item("not_before", formatted(at)?)?;
    kw.set_item("lease_owner", py.None())?;
    kw.set_item("lease_expires_at", py.None())?;
    kw.set_item("ordinal", 1)?;
    let attention = api.getattr("AttentionWake")?.call((), Some(&kw))?;
    let payload = json(&attention)?;
    let wake = common;
    wake.set_item("attention_id", continuation)?;
    wake.set_item("commitment_id", py.None())?;
    attrs(&wake, &attention, &["kind", "state", "reason", "lease_owner", "lease_expires_at", "ordinal"])?;
    wake.set_item("not_before", at)?;
    wake.set_item("deadline", &deadline)?;
    wake.set_item("payload_sha256", decode(&digest(&payload)?)?)?;
    wake.set_item("payload", payload)?;
    Ok((parent, children, wake, events))
}
