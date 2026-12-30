//! Decisions for durable action-chain writes. SQL row locks and revision
//! comparisons stay in the same PostgreSQL transaction as the journal append.
use super::{
    chain_checks::{capability_evidence, digest, hex, integer, same},
    Obj,
};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyInt};

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(storage_progress, m)?)?;
    m.add_function(wrap_pyfunction!(storage_draft_history, m)?)?;
    m.add_function(wrap_pyfunction!(storage_claim_current, m)?)?;
    m.add_function(wrap_pyfunction!(storage_step, m)?)?;
    m.add_function(wrap_pyfunction!(storage_lease_failure, m)?)?;
    m.add_function(wrap_pyfunction!(storage_effect_authority, m)?)?;
    m.add_function(wrap_pyfunction!(storage_stop_header, m)?)?;
    m.add_function(wrap_pyfunction!(storage_stop_matches, m)?)?;
    m.add_function(wrap_pyfunction!(storage_call_started, m)?)
}

#[pyfunction]
fn storage_claim_current(row: &Obj<'_>, claim: &Obj<'_>, now: &Obj<'_>) -> PyResult<bool> {
    Ok(row.getattr("state")?.eq("claimed")?
        && row.getattr("lease_owner")?.eq(claim.getattr("worker_id")?)?
        && integer(row, "revision")?.eq(claim.getattr("attention_revision")?)?
        && same(row, claim, &["lease_expires_at"])?
        && claim.getattr("lease_expires_at")?.gt(now)?)
}

// Exact lookup is also required for an idempotent retry of a running step.
// A fresh dispatch additionally requires successful completion of every dependency.
#[pyfunction]
fn storage_step<'p>(chain: &Obj<'p>, claim: &Obj<'p>, ready: bool) -> PyResult<Option<Obj<'p>>> {
    let steps = chain.getattr("steps")?;
    let states = PyDict::new(chain.py());
    if ready {
        for step in steps.try_iter()? {
            let step = step?;
            states.set_item(step.getattr("plan_step_id")?, step.getattr("state")?)?;
        }
    }
    'candidate: for step in steps.try_iter()? {
        let step = step?;
        if !claim.is_none() && !same(&step, claim, &["plan_step_id", "logical_step_key"])? {
            continue;
        }
        if ready {
            if step.getattr("state")?.ne("ready")? {
                continue;
            }
            for dep in step.getattr("dependency_step_ids")?.try_iter()? {
                let Some(state) = states.get_item(dep?)? else {
                    continue 'candidate;
                };
                if state.ne("succeeded")? {
                    continue 'candidate;
                }
            }
        }
        return Ok(Some(step));
    }
    Ok(None)
}
#[pyfunction]
fn storage_lease_failure<'p>(
    py: Python<'p>,
    checkpoint: &Obj<'p>,
    error_text: &Obj<'p>,
) -> PyResult<(Obj<'p>, i64, bool)> {
    let fingerprint = py
        .import("hashlib")?
        .call_method1("sha256", (error_text.call_method0("encode")?,))?
        .call_method0("hexdigest")?;
    let prior = "last_error_fingerprint";
    let count = if !checkpoint.getattr(prior)?.is_none() && hex(checkpoint, prior)?.eq(&fingerprint)? {
        integer(checkpoint, "retry_count")?.extract::<i64>()?.saturating_add(1).min(3)
    } else {
        1
    };
    Ok((fingerprint, count, count >= 3))
}

fn list_matches(row: &Obj<'_>, model: &Obj<'_>, key: &str) -> PyResult<bool> {
    row.py().import("builtins")?.call_method1("list", (row.getattr(key)?,))?.eq(model.getattr(key)?)
}
pub(crate) fn binding_matches(model: &Obj<'_>, row: &Obj<'_>) -> PyResult<bool> {
    for k in ["binding_id", "installation_id", "tenant_id", "owner_principal_id"] {
        if model.getattr(k)?.ne(row.getattr(k)?.str()?)? {
            return Ok(false);
        }
    }
    Ok(same(
        model,
        row,
        &["provider_id", "provider_account_id", "provider_resource_id", "credential_reference"],
    )? && list_matches(row, model, "confirmed_operations")?
        && list_matches(row, model, "confirmed_scopes")?)
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn storage_effect_authority(
    plan: &Obj<'_>,
    step: &Obj<'_>,
    action: &Obj<'_>,
    authority: &Obj<'_>,
    descriptor: &Obj<'_>,
    activation: &Obj<'_>,
    manifest: &Obj<'_>,
    row: &Obj<'_>,
    binding: &Obj<'_>,
    binding_row: &Obj<'_>,
    policy: &Obj<'_>,
) -> PyResult<bool> {
    Ok(capability_evidence(
        true,
        plan,
        step,
        authority,
        descriptor,
        activation,
        manifest,
        row,
        binding,
        binding_row,
        policy,
        Some(action),
    )? && same(activation, authority, &["connector_binding_id"])?
        && same(row, manifest, &["effect_class", "proof_floor", "maximum_freshness_ms"])?
        && hex(row, "input_schema_sha256")?.eq(manifest.getattr("input_schema_sha256")?)?
        && hex(row, "output_schema_sha256")?.eq(manifest.getattr("output_schema_sha256")?)?
        && list_matches(row, manifest, "required_provider_scopes")?
        && binding.getattr("status")?.eq("verified")?
        && binding_matches(binding, binding_row)?)
}

const STOP: &str = "eva.adapters.postgres.action_chain_effect_stop_requests";
const START: &str = "ACTION_CHAIN_EFFECT_PROVIDER_CALL_STARTED";
const CALL: [&str; 6] = [
    "effect_intent_id",
    "effect_attempt_id",
    "dispatch_permit_sha256",
    "request_sha256",
    "effect_intent_payload_sha256",
    "effect_attempt_payload_sha256",
];
fn time<'p>(v: &Obj<'p>) -> PyResult<Obj<'p>> {
    v.py().import(STOP)?.call_method1("_format_timestamp", (v,))
}
fn valid_event(event: &Obj<'_>) -> PyResult<bool> {
    digest(&event.getattr("payload")?)?.eq(hex(event, "payload_sha256")?)
}
fn call<'p>(event: &Obj<'p>) -> PyResult<Option<Bound<'p, PyDict>>> {
    if event.is_none() || event.getattr("event_type")?.ne(START)? {
        return Ok(None);
    }
    Ok(event.getattr("payload")?.call_method1("get", ("data",))?.cast_into::<PyDict>().ok())
}

#[pyfunction]
fn storage_call_started(event: &Obj<'_>, intent: &Obj<'_>, attempt: &Obj<'_>) -> PyResult<bool> {
    let Some(data) = call(event)? else {
        return Ok(false);
    };
    for key in ["effect_attempt_id", "dispatch_permit_sha256", "request_sha256"] {
        if data.call_method1("get", (key,))?.ne(attempt.getattr(key)?)? {
            return Ok(false);
        }
    }
    Ok(data.call_method1("get", ("effect_intent_id",))?.eq(intent.getattr("effect_intent_id")?)?
        && data.call_method1("get", ("effect_intent_payload_sha256",))?.eq(digest(intent)?)?
        && data.call_method1("get", ("effect_attempt_payload_sha256",))?.eq(digest(attempt)?)?
        && data
            .call_method1("get", ("provider_call_started_at",))?
            .eq(time(&event.getattr("occurred_at")?)?)?
        && valid_event(event)?)
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn storage_stop_header(
    event: &Obj<'_>,
    cp: &Obj<'_>,
    thread: &Obj<'_>,
    data: &Obj<'_>,
    intent: &Obj<'_>,
    attempt: &Obj<'_>,
    owner: &Obj<'_>,
    binding: &Obj<'_>,
    plan: &Obj<'_>,
    step: &Obj<'_>,
) -> PyResult<bool> {
    let fields = [
        "binding_verification_evidence_id",
        "binding_subject_sha256",
        "binding_revision",
        "binding_verified_at",
        "call_start_event_id",
        "call_start_payload_sha256",
        "call_start_sequence",
        "contract",
        "owner_principal_id",
        "plan_id",
        "plan_step_id",
        "principal_binding_id",
        "requested_at",
    ];
    if event.getattr("sequence")?.ne(1)?
        || event.getattr("thread_id")?.ne(thread)?
        || !same(event, cp, &["checkpoint_id", "operation_id"])?
        || event.getattr("event_type")?.ne("ACTION_CHAIN_EFFECT_STOP_REQUESTED")?
        || !data.is_instance_of::<PyDict>()
        || data.len()? != fields.len() + CALL.len()
    {
        return Ok(false);
    }
    for k in fields.into_iter().chain(CALL) {
        if !data.contains(k)? {
            return Ok(false);
        }
        if k.ends_with("sha256")
            && !data
                .get_item(k)?
                .extract::<&str>()
                .is_ok_and(|s| s.len() == 64 && s.bytes().all(|b| b.is_ascii_hexdigit()))
        {
            return Ok(false);
        }
    }
    for (field, id) in [
        ("effect_intent_id", intent),
        ("effect_attempt_id", attempt),
        ("owner_principal_id", owner),
        ("principal_binding_id", binding),
        ("plan_id", plan),
        ("plan_step_id", step),
    ] {
        if data.get_item(field)?.ne(id.str()?)? {
            return Ok(false);
        }
    }
    let api = event.py().import(STOP)?;
    Ok(data.get_item("contract")?.eq("ActionChainEffectStopRequest/v1")?
        && data.get_item("requested_at")?.eq(time(&event.getattr("occurred_at")?)?)?
        && data.get_item("call_start_sequence")?.is_instance_of::<PyInt>()
        && data.get_item("binding_revision")?.is_instance_of::<PyInt>()
        && data.get_item("binding_revision")?.ge(1)?
        && valid_event(event)?
        && cp.getattr("thread_id")?.eq(thread)?
        && cp.getattr("checkpoint_id")?.eq(api.call_method1("_stop_checkpoint_id", (thread, data))?)?
        && cp.getattr("operation_id")?.eq(thread)?
        && cp.getattr("phase")?.eq("action_chain_effect_stop_requested")?
        && cp.getattr("status")?.eq("waiting_for_proof")?
        && integer(cp, "retry_count")?.eq(0)?
        && cp.getattr("last_error_fingerprint")?.is_none()
        && cp.getattr("deadline")?.is_none()
        && integer(cp, "revision")?.eq(1)?
        && cp.getattr("updated_at")?.eq(event.getattr("occurred_at")?)?
        && event.getattr("payload")?.eq(api.call_method1("_checkpoint_payload", (cp, data))?)?)
}

#[pyfunction]
fn storage_stop_matches(
    data: &Obj<'_>,
    start: &Obj<'_>,
    operation: &Obj<'_>,
    historical: &Obj<'_>,
    owner: &Obj<'_>,
    binding_id: &Obj<'_>,
    binding: &Obj<'_>,
) -> PyResult<bool> {
    let Some(event) = call(start)? else {
        return Ok(false);
    };
    for k in CALL {
        if data.get_item(k)?.ne(event.call_method1("get", (k,))?)? {
            return Ok(false);
        }
    }
    Ok(data.get_item("call_start_sequence")?.eq(integer(start, "sequence")?)?
        && data.get_item("call_start_payload_sha256")?.eq(hex(start, "payload_sha256")?)?
        && valid_event(start)?
        && start.getattr("thread_id")?.eq(operation)?
        && !historical.is_none()
        && historical.getattr("episode_principal_id")?.eq(owner)?
        && historical.getattr("ingress_principal_id")?.eq(owner)?
        && historical.getattr("principal_binding_id")?.eq(binding_id)?
        && !binding.is_none()
        && data
            .get_item("binding_verification_evidence_id")?
            .eq(binding.getattr("verification_evidence_id")?.str()?)?
        && data.get_item("binding_subject_sha256")?.eq(hex(binding, "external_subject_sha256")?)?
        && data.get_item("binding_verified_at")?.eq(time(&binding.getattr("verified_at")?)?)?
        && data.get_item("binding_revision")?.le(integer(binding, "revision")?)?)
}

fn conflict<T>(py: Python<'_>, message: &str) -> PyResult<T> {
    Err(PyErr::from_value(
        py.import("eva.application.conversation")?.call_method1("ConversationConflict", (message,))?,
    ))
}

// Validate every revision, including entries after a replay. Resolve an
// existing call before applying the append-only step and identity checks.
#[pyfunction]
fn storage_progress<'p>(
    py: Python<'p>,
    events: &Obj<'p>,
    identity: &Obj<'p>,
    step: &Obj<'p>,
    args: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    let mut ids = std::collections::HashSet::new();
    if !args.is_none() {
        let mut missing = false;
        for item in args.get_item("steps")?.try_iter()? {
            let item = item?;
            let key = item.get_item("id")?;
            if !key.call_method0("strip")?.is_truthy()? || !ids.insert(key.extract::<String>()?) {
                return conflict(py, "task progress step identities must be unique");
            }
            if matches!(item.get_item("state")?.extract::<&str>()?, "done" | "blocked" | "skipped")
                && !item.get_item("evidence")?.call_method0("strip")?.is_truthy()?
            {
                missing = true;
            }
        }
        if missing {
            return conflict(py, "completed or blocked steps require an explanation");
        }
    }
    let mut replay = None;
    let mut latest = None;
    for event in events.try_iter()? {
        let event = event?;
        let data = event.getattr("payload")?.call_method1("get", ("data",))?;
        if event.getattr("event_type")?.ne("WORK_PROGRESS_SAVED")?
            || !data.is_instance_of::<PyDict>()
            || data.call_method1("get", ("identity",))?.ne(identity)?
        {
            return conflict(py, "task progress identity differs");
        }
        if !step.is_none() && replay.is_none() && data.get_item("step_index")?.eq(step)? {
            replay = Some(event);
        }
        latest = Some(data);
    }
    if replay.is_none() && !args.is_none() {
        if let Some(last) = latest {
            for prior in last.get_item("arguments")?.get_item("steps")?.try_iter()? {
                if !ids.contains(prior?.get_item("id")?.extract::<&str>()?) {
                    return conflict(
                        py,
                        "task progress must retain earlier steps; mark obsolete steps skipped",
                    );
                }
            }
            if step.le(last.get_item("step_index")?)? {
                return conflict(py, "task progress cannot overwrite a later step");
            }
        }
    }
    Ok(replay)
}

// Rebuild only the requested receipt. Other revisions must still pass every
// provenance check, but retaining their full private drafts serves no purpose.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn storage_draft_history<'p>(
    py: Python<'p>,
    events: &Obj<'p>,
    thread: &str,
    spec: &Obj<'p>,
    generations: &Obj<'p>,
    requested: &Obj<'p>,
    latest: bool,
    call_id: &Obj<'p>,
) -> PyResult<(Option<Obj<'p>>, usize, i64, bool)> {
    let api = py.import("eva.adapters.postgres.private_work_draft")?;
    let limit = spec.getattr("grant")?.getattr("maximum_tool_calls")?.extract::<i64>()?;
    let n = events.len()?;
    let mut seen = std::collections::HashSet::new();
    let mut previous = -1;
    let mut generation = 1;
    let mut receipt = None;
    for (i, event) in events.try_iter()?.enumerate() {
        let event = event?;
        let rev = i + 1;
        let payload = event.getattr("payload")?;
        let data = payload.call_method1("get", ("data",))?;
        if event.getattr("event_type")?.ne("PRIVATE_WORK_DRAFT_SAVED")?
            || event.getattr("sequence")?.ne(rev)?
            || event.getattr("thread_id")?.ne(thread)?
            || !data.is_instance_of::<PyDict>()
            || event.getattr("payload_sha256")?.ne(digest(&payload)?)?
        {
            return conflict(py, "private draft event differs");
        }
        let get = |key: &str| data.call_method1("get", (key,));
        let bad = "private draft step binding differs";
        let step = get("step_index")?;
        let work = get("work_id")?;
        let identifier = get("call_id")?;
        let args = get("arguments")?;
        if !step.is_exact_instance_of::<PyInt>()
            || !work.is_instance_of::<pyo3::types::PyString>()
            || !args.is_instance_of::<PyDict>()
        {
            return conflict(py, bad);
        }
        let Ok(step) = step.extract::<i64>() else {
            return conflict(py, bad);
        };
        let Ok(id) = identifier.extract::<String>() else {
            return conflict(py, bad);
        };
        let current = generations.call_method1("get", (&work, 0))?.extract::<i64>()?;
        if current < generation
            || step <= previous
            || step >= current.saturating_add(1).saturating_mul(limit)
            || event.getattr("checkpoint_id")?.ne(format!("{thread}:{step}"))?
            || !seen.insert(id)
        {
            return conflict(py, bad);
        }
        let action =
            api.call_method1("ConversationActionCall", (identifier, api.getattr("NAME")?, args))?;
        let expected = api.call_method1("_saved", (spec, &action, step))?;
        expected.set_item("work_id", &work)?;
        if data.ne(&expected)? {
            return conflict(py, "private draft persisted content differs");
        }
        previous = step;
        generation = current;
        if if latest { rev == n } else { requested.eq(step)? } {
            let output = PyDict::new(py);
            output.set_item("status", "verified")?;
            output.set_item("contract", "EvaPrivateDraftSaved/v1")?;
            output.set_item("revision", rev)?;
            output.set_item("step_index", step)?;
            output.set_item("work_id", work)?;
            output.set_item("output_sha256", expected.get_item("output_sha256")?)?;
            output.set_item("external_state_verified", false)?;
            let kw = PyDict::new(py);
            kw.set_item("binding", api.call_method1("_binding", (&action, &output))?)?;
            receipt = Some(api.call_method("_Readback", (action, output), Some(&kw))?);
        }
    }
    Ok((receipt, n, previous, call_id.extract::<&str>().is_ok_and(|s| seen.contains(s))))
}
