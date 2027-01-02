//! Validate an effect independently of the connection used to reload it.
//! Never treat an accepted provider call as proof of the physical outcome.
use super::ledger::{check, from_payload, valid_payload};
use super::*;
const RESULT: &str = "eva.adapters.postgres.action_chain_effect_result_validation";
const READBACK: &str = "eva.adapters.postgres.action_chain_effect_readback_validation";
const PERMIT: &str = "ACTION_CHAIN_EFFECT_DISPATCH_AUTHORIZED";
const START: &str = "ACTION_CHAIN_EFFECT_PROVIDER_CALL_STARTED";
const AT: &str = "provider_call_started_at";
const WAIT: &str = "waiting_for_proof";

fn checkpoint(row: &Obj<'_>, phase: &str, status: &str, time: &Obj<'_>) -> PyResult<bool> {
    Ok(row.getattr("phase")?.eq(phase)?
        && row.getattr("status")?.eq(status)?
        && row.getattr("updated_at")?.eq(time)?)
}
fn data<'p>(row: &Obj<'p>) -> PyResult<Obj<'p>> {
    get(&row.getattr("payload")?, "data")
}
fn before(row: &Obj<'_>, created: &Obj<'_>, expected: &Obj<'_>) -> PyResult<bool> {
    Ok(!row.is_none()
        && row.getattr("event_type")?.eq(PERMIT)?
        && row.getattr("occurred_at")?.eq(created)?
        && data(row)?.eq(expected)?)
}
fn strip<'p>(d: &Obj<'p>) -> PyResult<(Dict<'p>, Obj<'p>)> {
    let out = d.cast::<PyDict>()?.copy()?;
    let time = out.call_method1("pop", (AT, d.py().None()))?;
    Ok((out, time))
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub(super) fn journal_effect_history<'p>(
    state: &Obj<'p>,
    intent_row: &Obj<'p>,
    attempt_row: &Obj<'p>,
    expected: &Obj<'p>,
    latest: &Obj<'p>,
    cp: &Obj<'p>,
    previous: &Obj<'p>,
    error: &Obj<'p>,
) -> PyResult<()> {
    let py = state.py();
    let api = py.import(RESULT)?;
    let intent = state.getattr("intent")?;
    let created = attempt_row.getattr("created_at")?;
    let occurred = latest.getattr("occurred_at")?;
    let event = latest.getattr("event_type")?;
    if state.getattr("cancelled_before_call")?.is_truthy()? {
        let cancelled = match api
            .getattr("EffectIntent")?
            .call_method1("model_validate", (intent_row.getattr("payload")?,))
        {
            Err(e) if e.is_instance_of::<PyValueError>(py) => {
                let conflict = PyErr::from_value(error.call1(("cancelled effect intent is invalid",))?);
                conflict.set_cause(py, Some(e));
                return Err(conflict);
            }
            other => other?,
        };
        let update = PyDict::new(py);
        update.set_item("state", "cancelled")?;
        let kw = PyDict::new(py);
        kw.set_item("update", update)?;
        return check(
            cancelled.eq(intent.call_method("model_copy", (), Some(&kw))?)?
                && intent_row.getattr("state")?.eq("cancelled")?
                && integer(intent_row, "revision")?.eq(3)?
                && intent_row.getattr("updated_at")?.eq(&occurred)?
                && before(previous, &created, expected)?
                && event.eq("ACTION_CHAIN_EFFECT_CANCELLED")?
                && checkpoint(cp, "action_chain_effect_cancelled", "completed", &occurred)?,
            error,
            "cancelled-before-call effect history differs",
        );
    }
    let raw = from_payload(&latest.getattr("payload")?, error, "authorized effect timeline data is invalid")?;
    let good = if event.eq(PERMIT)? {
        raw.eq(expected)? && checkpoint(cp, "action_chain_effect_dispatch_authorized", WAIT, &created)?
    } else if event.eq(START)? {
        let (call, stamp) = strip(&raw)?;
        let started = api.call_method1("_try_timestamp", (stamp,))?;
        call.eq(expected)?
            && !started.is_none()
            && started.eq(&occurred)?
            && created.le(&started)?
            && started.lt(api.call_method1("_parse_timestamp", (intent.getattr("deadline")?,))?)?
            && checkpoint(cp, "action_chain_effect_provider_call_started", WAIT, &started)?
            && before(previous, &created, expected)?
    } else {
        false
    };
    check(good, error, "authorized effect timeline binding differs")
}
// Replay uses only the pair that passed the physical and authorization checks
// in this transaction. A prepared or interrupted read cannot prove completion.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub(super) fn journal_effect_completion<'p>(
    physical: &Obj<'p>,
    projection: &Obj<'p>,
    resource: &Obj<'p>,
    args: &Obj<'p>,
    intent: &Obj<'p>,
    attempt: &Obj<'p>,
    deadline: &Obj<'p>,
    step: &Obj<'p>,
    latest: &Obj<'p>,
    cp: &Obj<'p>,
    error: &Obj<'p>,
) -> PyResult<()> {
    check(!physical.is_none(), error, "effect completion readback cardinality differs")?;
    let readback = physical.get_item(0)?;
    let observation = physical.get_item(1)?;
    let proof = crate::action_validation::chain_stored_proof(
        &intent.getattr("effect_intent_id")?,
        projection,
        resource,
        args,
        &readback,
        &observation,
        &attempt.getattr("updated_at")?,
        &intent.getattr("updated_at")?,
        deadline,
        error,
    )?;
    let py = latest.py();
    let msg = "verified effect released steps are invalid";
    let event = data(latest)?;
    check(event.is_instance_of::<PyDict>(), error, msg)?;
    let raw = get(&event, "released_step_ids")?;
    check(raw.is_instance_of::<PyList>(), error, msg)?;
    let uuid = py.import(RESULT)?.getattr("UUID")?;
    let released = PyList::empty(py);
    for item in raw.try_iter()? {
        released.append(super::advance::identity(&uuid, &item?, error, msg)?)?;
    }
    let expected = journal_effect_context(step, projection, &proof, &readback, &observation, &released)?;
    journal_effect_verified(latest, cp, intent, &expected, error)
}

#[pyfunction]
pub(super) fn journal_effect_verified(
    latest: &Obj<'_>,
    cp: &Obj<'_>,
    intent: &Obj<'_>,
    expected: &Obj<'_>,
    error: &Obj<'_>,
) -> PyResult<()> {
    let time = intent.getattr("updated_at")?;
    check(
        latest.getattr("event_type")?.eq("STATE_VERIFIED")?
            && latest.getattr("occurred_at")?.eq(&time)?
            && data(latest)?.eq(expected)?
            && checkpoint(cp, "action_chain_effect_state_verified", "completed", &time)?,
        error,
        "verified effect timeline binding differs",
    )
}
fn optional(row: &Obj<'_>, value: &Obj<'_>, key: &str) -> PyResult<bool> {
    let v = value.getattr(key)?;
    if row.getattr(key)?.is_none() {
        Ok(v.is_none())
    } else {
        hex(row, key)?.eq(v)
    }
}
#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub(super) fn journal_effect_terminal<'p>(
    projection: &Obj<'p>,
    result: &Obj<'p>,
    d: &Obj<'p>,
    authorization: &Obj<'p>,
    latest: &Obj<'p>,
    cp: &Obj<'p>,
    previous: &Obj<'p>,
    observed: &Obj<'p>,
    recorded: &Obj<'p>,
    verified: bool,
    verified_at: &Obj<'p>,
    intent_row: &Obj<'p>,
    attempt_row: &Obj<'p>,
    stored_intent: &Obj<'p>,
    stored_attempt: &Obj<'p>,
    error: &Obj<'p>,
) -> PyResult<()> {
    let py = d.py();
    let api = py.import(RESULT)?;
    let attempt = projection.getattr("attempt")?;
    let intent = projection.getattr("intent")?;
    let state = attempt.getattr("state")?;
    let expected = outcome(&state, error, "terminal effect state is unsupported")?;
    let event = format!("ACTION_CHAIN_EFFECT_{}", expected.event);
    let phase = event.to_ascii_lowercase();
    let msg = "terminal effect timeline binding differs";
    let keys = api.getattr("_RESULT_KEYS")?;
    let auth = PyDict::new(py);
    for (k, v) in d.cast::<PyDict>()?.iter() {
        if k.ne(AT)? && !keys.contains(&k)? {
            auth.set_item(k, v)?;
        }
    }
    check(
        latest.getattr("event_type")?.eq(event)?
            && latest.getattr("occurred_at")?.eq(recorded)?
            && checkpoint(cp, &phase, expected.status, recorded)?
            && auth.eq(authorization)?
            && !previous.is_none()
            && previous.getattr("event_type")?.eq(START)?,
        error,
        msg,
    )?;
    let (call, stamp) = strip(&from_payload(&previous.getattr("payload")?, error, msg)?)?;
    let started = api.call_method1("_try_timestamp", (stamp,))?;
    let intent_hash = digest(&intent)?;
    let attempt_hash = digest(&attempt)?;
    check(
        !started.is_none()
            && started.le(observed)?
            && observed.le(recorded)?
            && call.eq(authorization)?
            // The projector hashes this exact typed response before building evidence.
            && projection.getattr("provider_result")?.is(result)
            && projection.getattr("provider_result_sha256")?.eq(get(d, "provider_result_sha256")?)?
            && get(d, "effect_terminal_state")?.eq(&state)?
            && get(d, "effect_intent_terminal_payload_sha256")?.eq(&intent_hash)?
            && get(d, "effect_attempt_terminal_payload_sha256")?.eq(&attempt_hash)?,
        error,
        msg,
    )?;
    let (expected, hash, revision, updated) = if verified {
        let wire = json(&intent)?;
        wire.set_item("state", "verified")?;
        let verified = api.getattr("EffectIntent")?.call_method1("model_validate", (wire,))?;
        let hash = digest(&verified)?;
        (verified, hash, 4, verified_at)
    } else {
        (intent, intent_hash, 3, recorded)
    };
    check(
        stored_intent.eq(&expected)?
            && stored_attempt.eq(&attempt)?
            && same(intent_row, &expected, &["state"])?
            && same(attempt_row, &attempt, &["state", "error_class"])?
            && hex(intent_row, "payload_sha256")?.eq(hash)?
            && hex(attempt_row, "payload_sha256")?.eq(attempt_hash)?
            && integer(intent_row, "revision")?.eq(revision)?
            && integer(attempt_row, "revision")?.eq(2)?
            && intent_row.getattr("updated_at")?.eq(updated)?
            && attempt_row.getattr("updated_at")?.eq(recorded)?
            && optional(attempt_row, &attempt, "dispatch_permit_sha256")?
            && optional(attempt_row, &attempt, "response_sha256")?
            && attempt_row
                .getattr("transport_evidence_id")?
                .str()?
                .as_any()
                .eq(projection.getattr("evidence")?.getattr("evidence_id")?)?,
        error,
        "terminal effect rows differ from provider result",
    )
}
#[allow(clippy::too_many_arguments)]
fn bound(
    row: &Obj<'_>,
    item: &Obj<'_>,
    d: &Obj<'_>,
    class: &str,
    prefix: &str,
    id: &str,
    policy: &Obj<'_>,
    until: &Obj<'_>,
) -> PyResult<bool> {
    if row.is_none() {
        return Ok(false);
    }
    let hash = digest(item)?;
    Ok(item
        .py()
        .import(RESULT)?
        .getattr(class)?
        .call_method1("model_validate", (row.getattr("payload")?,))?
        .eq(item)?
        && hex(row, "payload_sha256")?.eq(&hash)?
        && row.getattr("retention_policy_id")?.eq(policy)?
        && row.getattr("retention_until")?.eq(until)?
        && get(d, &format!("{prefix}_id"))?.eq(item.getattr(id)?)?
        && get(d, &format!("{prefix}_payload_sha256"))?.eq(hash)?)
}
#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub(super) fn journal_effect_evidence(
    projected: &Obj<'_>,
    d: &Obj<'_>,
    evidence: &Obj<'_>,
    rows: &Obj<'_>,
    count: &Obj<'_>,
    policy: &Obj<'_>,
    until: &Obj<'_>,
    recorded: &Obj<'_>,
    error: &Obj<'_>,
) -> PyResult<()> {
    check(
        bound(
            evidence,
            &projected.getattr("evidence")?,
            d,
            "EvidenceEnvelopeV2",
            "provider_evidence",
            "evidence_id",
            policy,
            until,
        )?,
        error,
        "terminal effect evidence differs",
    )?;
    let receipt = projected.getattr("receipt")?;
    if receipt.is_none() {
        return check(
            rows.len()? == 0
                && count.eq(0)?
                && get(d, "effect_receipt_id")?.is_none()
                && get(d, "effect_receipt_payload_sha256")?.is_none(),
            error,
            "terminal effect unexpectedly has a receipt",
        );
    }
    check(rows.len()? == 1, error, "terminal effect receipt cardinality differs")?;
    check(count.eq(0)? || count.eq(1)?, error, "terminal effect readback cardinality differs")?;
    let row = rows.get_item(0)?;
    check(
        bound(&row, &receipt, d, "EffectReceipt", "effect_receipt", "receipt_id", policy, until)?
            && row.getattr("created_at")?.eq(recorded)?,
        error,
        "terminal effect receipt differs",
    )
}

fn parse<'p>(name: &str, row: &Obj<'p>) -> PyResult<Obj<'p>> {
    row.py().import(READBACK)?.getattr(name)?.call_method1("model_validate", (row.getattr("payload")?,))
}
#[pyfunction]
pub(super) fn journal_accepted<'p>(
    row: &Obj<'p>,
    attempts: &Obj<'p>,
    receipts: &Obj<'p>,
) -> PyResult<(Obj<'p>, Obj<'p>, Obj<'p>)> {
    let stored = parse("EffectIntent", row)?;
    let effect = if stored.getattr("state")?.eq("verified")? {
        let d = json(&stored)?;
        d.set_item("state", "provider_accepted")?;
        row.py().import(READBACK)?.getattr("EffectIntent")?.call_method1("model_validate", (d,))?
    } else {
        stored
    };
    value(attempts.len()? == 1 && receipts.len()? == 1, "accepted effect proof is incomplete")?;
    let attempt = parse("EffectAttempt", &attempts.get_item(0)?)?;
    let receipt = parse("EffectReceipt", &receipts.get_item(0)?)?;
    let state = row.getattr("state")?;
    value(
        effect.getattr("state")?.eq("provider_accepted")?
            && (state.eq("provider_accepted")? || state.eq("verified")?)
            && attempt.getattr("state")?.eq("provider_accepted")?
            && receipt.getattr("decision")?.eq("accepted")?
            && !receipt.getattr("provider_resource_id")?.is_none()
            && same(&receipt, &attempt, &["effect_attempt_id"])?
            && receipt.getattr("request_payload_sha256")?.eq(effect.getattr("frozen_payload_sha256")?)?,
        "effect is not accepted for readback",
    )?;
    Ok((effect, attempt, receipt))
}
#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub(super) fn journal_read_authority<'p>(
    activation: &Obj<'p>,
    row: &Obj<'p>,
    binding_row: &Obj<'p>,
    policy: &Obj<'p>,
    binding_id: &Obj<'p>,
    resource: &Obj<'p>,
    effect: &Obj<'p>,
    policy_hash: &Obj<'p>,
) -> PyResult<(Obj<'p>, Obj<'p>, Obj<'p>)> {
    let py = row.py();
    value(
        !activation.is_none() && !row.is_none() && !binding_row.is_none() && !policy.is_none(),
        "effect readback authority is incomplete",
    )?;
    let manifest = parse("CapabilityManifest", row)?;
    let binding = parse("ConnectorBinding", binding_row)?;
    let msg = "effect readback authority differs";
    value(
        activation.getattr("state")?.eq("active")?
            && row.getattr("state")?.eq("active")?
            && binding_row.getattr("status")?.eq("verified")?
            && binding.getattr("status")?.eq("verified")?
            && policy.getattr("state")?.eq("current")?
            && same(activation, row, &["capability_manifest_id"])?
            && activation.getattr("connector_binding_id")?.eq(binding_row.getattr("binding_id")?)?
            && binding.getattr("binding_id")?.eq(effect.getattr("connector_binding_id")?)?
            && binding.getattr("binding_id")?.eq(binding_id.str()?)?
            && crate::storage_rules::binding_matches(&binding,binding_row)?
            && same(
                row,
                &manifest,
                &[
                    "capability_id",
                    "connector_id",
                    "operation",
                    "effect_class",
                    "proof_floor",
                    "maximum_freshness_ms",
                ],
            )?
            && hex(row, "input_schema_sha256")?.eq(manifest.getattr("input_schema_sha256")?)?
            && hex(row, "output_schema_sha256")?.eq(manifest.getattr("output_schema_sha256")?)?,
        msg,
    )?;
    let required = manifest.getattr("required_provider_scopes")?;
    value(
        py.import("builtins")?
            .call_method1("list", (row.getattr("required_provider_scopes")?,))?
            .eq(&required)?
            && manifest.getattr("connector_id")?.eq(binding.getattr("provider_id")?)?
            && manifest.getattr("operation")?.eq("effect.readback")?
            && manifest.getattr("effect_class")?.eq("verification_read")?
            && manifest.getattr("maximum_freshness_ms")?.eq(0)?
            && same(activation, &manifest, &["capability_id", "operation"])?
            && activation.getattr("connector_binding_id")?.eq(binding_id)?
            && activation.getattr("scope")?.eq(json(resource)?)?
            && hex(activation, "scope_sha256")?.eq(resource.getattr("scope_sha256")?)?
            && resource.eq(effect.getattr("resource_scope")?)?
            && binding.getattr("confirmed_operations")?.contains("effect.readback")?,
        msg,
    )?;
    let scopes = binding.getattr("confirmed_scopes")?;
    for scope in required.try_iter()? {
        value(scopes.contains(scope?)?, msg)?;
    }
    value(
        hex(activation, "policy_pack_sha256")?.eq(policy_hash)?
            && hex(policy, "canonical_sha256")?.eq(policy_hash)?
            && hex(activation, "executable_sha256")?.eq(hex(row, "executable_sha256")?)?
            && hex(activation, "sandbox_profile_sha256")?.eq(hex(row, "sandbox_profile_sha256")?)?
            && digest(&manifest)?.eq(hex(row, "payload_sha256")?)?
            && digest(&binding)?.eq(hex(binding_row, "payload_sha256")?)?
            && valid_payload(policy)?
            && hex(policy, "canonical_sha256")?.eq(hex(policy, "payload_sha256")?)?,
        msg,
    )?;
    Ok((activation.clone(), manifest, binding))
}
fn timestamp<'p>(obj: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    obj.py().import("eva.contracts.timestamps")?.call_method1("parse_utc_timestamp", (obj.getattr(key)?,))
}
#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub(super) fn journal_read_intent<'p>(
    effect: &Obj<'p>,
    parent: &Obj<'p>,
    row: &Obj<'p>,
    receipt: &Obj<'p>,
    manifest: &Obj<'p>,
    activation: &Obj<'p>,
    intent: &Obj<'p>,
    step_id: &Obj<'p>,
    error: &Obj<'p>,
) -> PyResult<Dict<'p>> {
    let py = row.py();
    let api = py.import(READBACK)?;
    let id = parent.getattr("effect_intent_id")?;
    let expected_id = api.call_method1("uuid5", (&id, "effect-readback-intent:v1"))?;
    let request = PyDict::new(py);
    request.set_item("idempotencyKey", effect.getattr("idempotency_key")?)?;
    request.set_item("providerResourceId", receipt.getattr("provider_resource_id")?)?;
    request.set_item("requestSha256", effect.getattr("frozen_payload_sha256")?)?;
    let resource = effect.getattr("resource_scope")?;
    let scope = json(&resource)?;
    let kw = PyDict::new(py);
    attrs(&kw, effect, &["episode_id", "generation", "effect_intent_id", "deadline"])?;
    attrs(&kw, manifest, &["capability_id"])?;
    kw.set_item("schema_version", 1)?;
    kw.set_item("contract", "ReadIntent/v1")?;
    kw.set_item("read_intent_id", expected_id.str()?)?;
    kw.set_item("purpose", "effect_verify")?;
    kw.set_item("operation", "effect.readback")?;
    kw.set_item("resource_scope", &scope)?;
    kw.set_item("query_sha256", digest(&request)?)?;
    kw.set_item("maximum_freshness_ms", 0)?;
    kw.set_item("maximum_attempts", 2)?;
    let expected = api.call_method("ReadIntent", (), Some(&kw))?;
    check(
        intent.eq(&expected)?
            && row.getattr("read_intent_id")?.eq(expected_id)?
            && same(
                row,
                parent,
                &["episode_id", "effect_intent_id", "retention_policy_id", "retention_until"],
            )?
            && integer(row, "generation")?.eq(effect.getattr("generation")?)?
            && row.getattr("logical_read_key")?.eq(format!("action-chain:{id}:readback"))?
            && row.getattr("plan_step_id")?.eq(step_id)?
            && same(row, &expected, &["purpose", "operation", "capability_id"])?
            && row.getattr("circuit_breaker_id")?.is_none()
            && row.getattr("resource_scope")?.eq(scope)?
            && hex(row, "resource_scope_sha256")?.eq(resource.getattr("scope_sha256")?)?
            && hex(row, "query_sha256")?.eq(expected.getattr("query_sha256")?)?
            && integer(row, "maximum_freshness_ms")?.eq(0)?
            && integer(row, "maximum_attempts")?.eq(2)?
            && row.getattr("capability_activation_id")?.eq(activation.getattr("activation_id")?)?
            && row.getattr("deadline")?.eq(timestamp(effect, "deadline")?)?
            && hex(row, "payload_sha256")?.eq(digest(&expected)?)?
            && (parent.getattr("state")?.ne("provider_accepted")?
                || row.getattr("created_at")?.ge(parent.getattr("updated_at")?)?)
            && row.getattr("created_at")?.lt(row.getattr("deadline")?)?,
        error,
        "effect verification intent binding differs",
    )?;
    Ok(request)
}
#[pyfunction]
pub(super) fn journal_physical(
    row: &Obj<'_>,
    stored: &Obj<'_>,
    read: &Obj<'_>,
    policy: &Obj<'_>,
    until: &Obj<'_>,
    error: &Obj<'_>,
) -> PyResult<()> {
    let uuid = read.py().import(READBACK)?.getattr("UUID")?;
    let msg = "physical effect readback binding differs";
    check(stored.eq(read)?, error, msg)?;
    for key in ["readback_id", "effect_intent_id", "read_intent_id", "read_attempt_id"] {
        check(row.getattr(key)?.eq(uuid.call1((read.getattr(key)?,))?)?, error, msg)?;
    }
    check(
        same(row, read, &["provider_resource_id", "idempotency_key", "match_status"])?
            && hex(row, "request_sha256")?.eq(read.getattr("request_sha256")?)?
            && row.getattr("observed_at")?.eq(timestamp(read, "observed_at")?)?
            && hex(row, "state_sha256")?.eq(read.getattr("state_sha256")?)?
            && row.getattr("evidence_id")?.eq(uuid.call1((read.getattr("evidence_ref")?,))?)?
            && hex(row, "payload_sha256")?.eq(digest(read)?)?
            && row.getattr("retention_policy_id")?.eq(policy)?
            && row.getattr("retention_until")?.eq(until)?,
        error,
        msg,
    )
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub(super) fn journal_read_prepared<'p>(
    events: &Obj<'p>,
    cp: &Obj<'p>,
    thread: &Obj<'p>,
    intent: &Obj<'p>,
    request: &Obj<'p>,
    activation: &Obj<'p>,
    binding: &Obj<'p>,
    attempt: &Obj<'p>,
    receipt: &Obj<'p>,
    plan: &Obj<'p>,
    step: &Obj<'p>,
    policy: &Obj<'p>,
    created: &Obj<'p>,
    error: &Obj<'p>,
) -> PyResult<()> {
    let py = events.py();
    check(!cp.is_none() && events.is_truthy()?, error, "effect verification timeline is absent")?;
    let first = events.get_item(0)?;
    let d = PyDict::new(py);
    d.set_item("capability_activation_id", activation.getattr("activation_id")?.str()?)?;
    d.set_item("capability_manifest_id", activation.getattr("capability_manifest_id")?.str()?)?;
    d.set_item("connector_binding_id", binding.getattr("binding_id")?)?;
    attrs(&d, attempt, &["effect_attempt_id"])?;
    attrs(&d, intent, &["effect_intent_id"])?;
    d.set_item("effect_receipt_id", receipt.getattr("receipt_id")?)?;
    d.set_item("effect_receipt_payload_sha256", digest(receipt)?)?;
    d.set_item("plan_id", plan.str()?)?;
    d.set_item("plan_step_id", step.str()?)?;
    d.set_item("policy_sha256", policy)?;
    d.set_item("read_intent", json(intent)?)?;
    d.set_item("read_intent_payload_sha256", digest(intent)?)?;
    d.set_item("request_payload", request)?;
    d.set_item("request_payload_sha256", digest(request)?)?;
    let point = PyDict::new(py);
    point.set_item("checkpoint_id", format!("checkpoint:{thread}:prepared"))?;
    point.set_item("deadline", intent.getattr("deadline")?)?;
    point.set_item("last_error_fingerprint", py.None())?;
    point.set_item("operation_id", thread)?;
    point.set_item("phase", "action_chain_effect_readback_intent_prepared")?;
    point.set_item("retry_count", 0)?;
    point.set_item("revision", 1)?;
    point.set_item("status", WAIT)?;
    point.set_item(
        "updated_at",
        py.import("eva.contracts.timestamps")?.call_method1("format_utc_timestamp", (created,))?,
    )?;
    let expected = PyDict::new(py);
    expected.set_item("checkpoint", point)?;
    expected.set_item("data", d)?;
    check(
        first.getattr("sequence")?.eq(1)?
            && first.getattr("event_type")?.eq("ACTION_CHAIN_EFFECT_READBACK_INTENT_PREPARED")?
            && first.getattr("operation_id")?.eq(thread)?
            && first.getattr("occurred_at")?.eq(created)?
            && first.getattr("payload")?.eq(expected)?
            && valid_payload(&first)?,
        error,
        "effect verification timeline differs",
    )
}
#[pyfunction]
pub(super) fn journal_read_dispatch<'p>(
    events: &Obj<'p>,
    cp: &Obj<'p>,
    attempts: &Obj<'p>,
    thread: &Obj<'p>,
    intent: &Obj<'p>,
    created: &Obj<'p>,
    error: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    let count = events.len()?;
    if attempts.len()? == 0 {
        check(
            count == 1
                && cp.getattr("revision")?.eq(1)?
                && checkpoint(cp, "action_chain_effect_readback_intent_prepared", WAIT, created)?
                && cp.getattr("operation_id")?.eq(thread)?
                && cp.getattr("deadline")?.eq(timestamp(intent, "deadline")?)?,
            error,
            "effect verification prepared state differs",
        )?;
        return Ok(None);
    }
    check(
        attempts.len()? == 1 && (2..=4).contains(&count),
        error,
        "effect verification dispatch cardinality differs",
    )?;
    for index in 0..count {
        let item = events.get_item(index)?;
        check(
            integer(&item, "sequence")?.eq(index + 1)?
                && item.getattr("operation_id")?.eq(thread)?
                && valid_payload(&item)?,
            error,
            "effect verification dispatch history differs",
        )?;
    }
    let auth = events.get_item(1)?;
    let admission = data(&auth)?;
    check(
        auth.getattr("event_type")?.eq("ACTION_CHAIN_READ_DISPATCH_AUTHORIZED")?
            && auth.getattr("occurred_at")?.eq(attempts.get_item(0)?.getattr("created_at")?)?
            && admission.is_instance_of::<PyDict>(),
        error,
        "effect verification authorization event differs",
    )?;
    let latest = events.get_item(count - 1)?;
    let current =
        from_payload(&latest.getattr("payload")?, error, "effect verification current event data differs")?;
    if count >= 3 {
        let start = events.get_item(2)?;
        let msg = "effect verification call-start event differs";
        let (call, stamp) = strip(&from_payload(&start.getattr("payload")?, error, msg)?)?;
        check(
            start.getattr("event_type")?.eq("ACTION_CHAIN_READ_PROVIDER_CALL_STARTED")?
                && call.eq(admission)?
                && stamp.eq(events
                    .py()
                    .import("eva.contracts.timestamps")?
                    .call_method1("format_utc_timestamp", (start.getattr("occurred_at")?,))?)?,
            error,
            msg,
        )?;
        check(count != 3 || latest.is(&start), error, "effect verification call-start ordering differs")?;
        if count == 4 {
            check(
                matches!(
                    latest.getattr("event_type")?.extract::<&str>(),
                    Ok("ACTION_CHAIN_READ_OBSERVED"
                        | "ACTION_CHAIN_READ_AMBIGUOUS"
                        | "ACTION_CHAIN_READ_REJECTED"
                        | "ACTION_CHAIN_READ_RATE_LIMITED")
                ),
                error,
                "effect verification result event differs",
            )?;
        }
    }
    check(
        integer(cp, "revision")?.eq(count)?
            && cp.getattr("operation_id")?.eq(thread)?
            && cp.getattr("deadline")?.eq(timestamp(intent, "deadline")?)?,
        error,
        "effect verification dispatch checkpoint differs",
    )?;
    Ok(Some(current))
}

/// A provider decision has one timeline label and one intent state.
/// "verified" additionally requires a readback after provider acceptance.
struct Outcome {
    intent: &'static str,
    event: &'static str,
    status: &'static str,
    receipt: bool,
}
fn outcome(state: &Obj<'_>, error: &Obj<'_>, msg: &str) -> PyResult<Outcome> {
    let (intent, event, status, receipt) = match state.extract::<&str>() {
        Ok("provider_accepted") => ("provider_accepted", "PROVIDER_ACCEPTED", WAIT, true),
        Ok("definitive_reject") => ("provider_rejected", "REJECTED", "failed", true),
        Ok("ambiguous_transport") => ("ambiguous", "AMBIGUOUS", "needs_help", false),
        Ok("rate_limited") => ("waiting_breaker", "RATE_LIMITED", "active", false),
        Ok("policy_denied" | "internal_failure") => ("blocked", "BLOCKED", "failed", false),
        _ => return super::ledger::reject(error, msg),
    };
    Ok(Outcome { intent, event, status, receipt })
}
#[pyfunction]
pub(super) fn journal_effect_state<'p>(
    intent: &Obj<'p>,
    row: &Obj<'p>,
    attempt: &Obj<'p>,
    stored: &Obj<'p>,
    permit: &Obj<'p>,
    counts: &Obj<'p>,
    error: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = intent.py();
    let api = py.import(RESULT)?;
    let authorized = "dispatch_authorized";
    let i = json(intent)?;
    i.set_item("state", authorized)?;
    let pre_intent = api.getattr("EffectIntent")?.call_method1("model_validate", (i,))?;
    let a = json(attempt)?;
    a.set_item("state", authorized)?;
    a.set_item("dispatch_permit_sha256", permit)?;
    a.set_item("response_sha256", py.None())?;
    a.set_item("error_class", "none")?;
    let pre_attempt = api.getattr("EffectAttempt")?.call_method1("model_validate", (a,))?;
    let state = attempt.getattr("state")?;
    let status = intent.getattr("state")?;
    let verified = status.eq("verified")?;
    let terminal = state.ne(authorized)?;
    let cancelled = !terminal && status.eq("cancelled")?;
    let created = stored.getattr("created_at")?;
    let updated = stored.getattr("updated_at")?;
    let msg = "authorized effect storage state differs";
    if !terminal {
        let valid = if cancelled {
            row.getattr("state")?.eq("cancelled")? && integer(row, "revision")?.eq(3)?
        } else {
            status.eq(authorized)?
                && row.getattr("state")?.eq(authorized)?
                && integer(row, "revision")?.eq(2)?
                && row.getattr("updated_at")?.eq(&created)?
        };
        check(
            valid
                && attempt.eq(&pre_attempt)?
                && stored.getattr("state")?.eq(authorized)?
                && optional(stored, &pre_attempt, "dispatch_permit_sha256")?
                && absent(stored, &["response_sha256", "transport_evidence_id"])?
                && stored.getattr("error_class")?.eq("none")?
                && hex(stored, "payload_sha256")?.eq(digest(&pre_attempt)?)?
                && integer(stored, "revision")?.eq(1)?
                && created.eq(&updated)?
                && !py.import("builtins")?.call_method1("any", (counts,))?.is_truthy()?,
            error,
            msg,
        )?;
    } else {
        let expected = outcome(&state, error, msg)?;
        let accepted = expected.intent == "provider_accepted";
        let valid = if verified {
            accepted
                && integer(row, "revision")?.eq(4)?
                && updated.le(row.getattr("updated_at")?)?
                && counts.eq((1, 1))?
        } else {
            let readbacks = counts.get_item(1)?;
            status.eq(expected.intent)?
                && integer(row, "revision")?.eq(3)?
                && updated.eq(row.getattr("updated_at")?)?
                && counts.get_item(0)?.eq(i32::from(expected.receipt))?
                && (readbacks.eq(0)? || accepted && readbacks.eq(1)?)
        };
        check(
            valid
                && row.getattr("state")?.eq(status)?
                && hex(row, "payload_sha256")?.eq(digest(intent)?)?
                && same(stored, attempt, &["state", "error_class"])?
                && optional(stored, attempt, "dispatch_permit_sha256")?
                && optional(stored, attempt, "response_sha256")?
                && !stored.getattr("transport_evidence_id")?.is_none()
                && hex(stored, "payload_sha256")?.eq(digest(attempt)?)?
                && integer(stored, "revision")?.eq(2)?
                && updated.ge(created)?,
            error,
            msg,
        )?;
    }
    api.call_method1(
        "ReconstructedActionChainEffectState",
        (pre_intent, pre_attempt, terminal, verified, cancelled),
    )
}
#[pyfunction]
pub(super) fn journal_effect_context<'p>(
    step: &Obj<'p>,
    projection: &Obj<'p>,
    proof: &Obj<'p>,
    readback: &Obj<'p>,
    observation: &Obj<'p>,
    released: &Obj<'p>,
) -> PyResult<Dict<'p>> {
    let py = readback.py();
    let out = PyDict::new(py);
    out.set_item("contract", "ActionChainEffectAdvance/v1")?;
    attrs(&out, readback, &["effect_intent_id", "read_attempt_id"])?;
    let id = readback.getattr("readback_id")?;
    out.set_item("effect_outcome_ref", format!("effect-readback:{id}"))?;
    out.set_item("effect_readback_id", id)?;
    out.set_item("effect_step_id", step.str()?)?;
    out.set_item("read_observation_id", observation.getattr("observation_id")?)?;
    let ids = PyList::empty(py);
    for id in released.try_iter()? {
        ids.append(id?.str()?)?;
    }
    out.set_item("released_step_ids", ids)?;
    out.set_item("verification_expected_sha256", proof.getattr("expected_sha256")?)?;
    out.set_item("verification_observed_sha256", proof.getattr("observed_sha256")?)?;
    out.set_item("verification_projection_sha256", digest(&projection.call_method0("authority_payload")?)?)?;
    Ok(out)
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub(super) fn journal_read_terminal<'p>(
    projected: &Obj<'p>,
    manifest: &Obj<'p>,
    result: &Obj<'p>,
    observed: &Obj<'p>,
    recorded: &Obj<'p>,
    expected: &Obj<'p>,
    actual: &Obj<'p>,
    row: &Obj<'p>,
    latest: &Obj<'p>,
    cp: &Obj<'p>,
    error: &Obj<'p>,
) -> PyResult<()> {
    let attempt = projected.getattr("attempt")?;
    let evidence = projected.getattr("evidence")?;
    let observation = projected.getattr("observation")?;
    let state = attempt.getattr("state")?;
    let status = match state.extract::<&str>()? {
        "observed" | "rate_limited" => "active",
        "ambiguous" => "needs_help",
        "rejected" => "failed",
        _ => return Err(PyKeyError::new_err(state.to_string())),
    };
    let phase = format!("action_chain_read_{state}");
    let time = row.py().import("eva.contracts.timestamps")?;
    let hash = digest(&attempt)?;
    expected.set_item("connector_manifest", json(manifest)?)?;
    expected.set_item("provider_evidence_id", evidence.getattr("evidence_id")?)?;
    expected.set_item("provider_evidence_payload_sha256", digest(&evidence)?)?;
    expected.set_item("provider_result", json(result)?)?;
    expected
        .set_item("provider_result_observed_at", time.call_method1("format_utc_timestamp", (observed,))?)?;
    expected
        .set_item("provider_result_recorded_at", time.call_method1("format_utc_timestamp", (recorded,))?)?;
    expected.set_item("provider_result_sha256", projected.getattr("provider_result_sha256")?)?;
    expected.set_item("read_attempt_terminal_payload_sha256", &hash)?;
    if observation.is_none() {
        expected.set_item("read_observation_id", row.py().None())?;
        expected.set_item("read_observation_payload_sha256", row.py().None())?;
    } else {
        expected.set_item("read_observation_id", observation.getattr("observation_id")?)?;
        expected.set_item("read_observation_payload_sha256", digest(&observation)?)?;
    }
    expected.set_item("read_terminal_state", &state)?;
    check(
        parse("ReadAttempt", row)?.eq(&attempt)?
            && row.getattr("state")?.eq(state)?
            && optional(row, &attempt, "response_sha256")?
            && hex(row, "payload_sha256")?.eq(hash)?
            && integer(row, "revision")?.eq(2)?
            && row.getattr("updated_at")?.eq(recorded)?
            && actual.eq(expected)?
            && latest.getattr("event_type")?.eq(phase.to_ascii_uppercase())?
            && checkpoint(cp, &phase, status, recorded)?,
        error,
        "terminal read attempt or timeline binding differs",
    )
}
#[pyfunction]
pub(super) fn journal_read_evidence(
    row: &Obj<'_>,
    evidence: &Obj<'_>,
    policy: &Obj<'_>,
    until: &Obj<'_>,
    error: &Obj<'_>,
) -> PyResult<()> {
    check(
        !row.is_none()
            && row.getattr("payload")?.eq(json(evidence)?)?
            && hex(row, "payload_sha256")?.eq(digest(evidence)?)?
            && same(
                row,
                evidence,
                &[
                    "aggregate_type",
                    "aggregate_id",
                    "idempotency_key",
                    "producer",
                    "subject_contract",
                    "subject_id",
                    "privacy_class",
                ],
            )?
            && integer(row, "sequence")?.eq(evidence.getattr("sequence")?)?
            && hex(row, "subject_payload_sha256")?.eq(evidence.getattr("subject_payload_sha256")?)?
            && absent(row, &["object_ref_id", "object_sha256", "predecessor_sha256"])?
            && row.getattr("provenance_refs")?.try_iter()?.next().transpose()?.is_none()
            && row.getattr("captured_at")?.eq(timestamp(evidence, "captured_at")?)?
            && row.getattr("retention_policy_id")?.eq(policy)?
            && row.getattr("retention_until")?.eq(until)?,
        error,
        "terminal read evidence binding differs",
    )
}
#[pyfunction]
pub(super) fn journal_read_observation(
    rows: &Obj<'_>,
    observation: &Obj<'_>,
    policy: &Obj<'_>,
    until: &Obj<'_>,
    error: &Obj<'_>,
) -> PyResult<()> {
    if observation.is_none() {
        return check(rows.len()? == 0, error, "failed terminal read has an observation");
    }
    check(rows.len()? == 1, error, "observed terminal read lacks one observation")?;
    let row = rows.get_item(0)?;
    let uuid = rows.py().import("uuid")?.getattr("UUID")?;
    check(
        parse("ReadObservation", &row)?.eq(observation)?
            && hex(&row, "payload_sha256")?.eq(digest(observation)?)?
            && row.getattr("observation_id")?.eq(uuid.call1((observation.getattr("observation_id")?,))?)?
            && row.getattr("read_intent_id")?.eq(uuid.call1((observation.getattr("read_intent_id")?,))?)?
            && same(&row, observation, &["provider_resource_id", "normalized_value", "trust"])?
            && row.getattr("retrieved_at")?.eq(timestamp(observation, "retrieved_at")?)?
            && row.getattr("observed_at")?.eq(timestamp(observation, "observed_at")?)?
            && hex(&row, "normalized_value_sha256")?
                .eq(digest(&observation.getattr("normalized_value")?)?)?
            && hex(&row, "response_sha256")?.eq(observation.getattr("response_sha256")?)?
            && row.getattr("evidence_id")?.eq(uuid.call1((observation.getattr("evidence_ref")?,))?)?
            && row.getattr("retention_policy_id")?.eq(policy)?
            && row.getattr("retention_until")?.eq(until)?,
        error,
        "terminal read observation binding differs",
    )
}
