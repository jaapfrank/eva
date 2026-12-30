//! Durable action-chain bindings. Keep the read and effect exceptions explicit:
//! a read checks its recorded attempt, an effect its reconstructed authorization.
use super::Obj;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyInt, PyString};

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(chain_intent_matches, m)?)?;
    m.add_function(wrap_pyfunction!(chain_capability_matches, m)?)?;
    m.add_function(wrap_pyfunction!(chain_attempt_matches, m)?)?;
    m.add_function(wrap_pyfunction!(chain_provider_valid, m)?)?;
    m.add_function(wrap_pyfunction!(chain_effect_matches, m)?)
}

pub(crate) fn same(a: &Obj<'_>, b: &Obj<'_>, fields: &[&str]) -> PyResult<bool> {
    for &field in fields {
        if a.getattr(field)?.ne(b.getattr(field)?)? {
            return Ok(false);
        }
    }
    Ok(true)
}

pub(crate) fn absent(obj: &Obj<'_>, fields: &[&str]) -> PyResult<bool> {
    for &field in fields {
        if !obj.getattr(field)?.is_none() {
            return Ok(false);
        }
    }
    Ok(true)
}

pub(crate) fn hex<'p>(row: &Obj<'p>, field: &str) -> PyResult<Obj<'p>> {
    let value = row.getattr(field)?;
    if value.is_instance_of::<PyBytes>() {
        return value.call_method0("hex");
    }
    row.py()
        .import("builtins")?
        .call_method1("bytes", (value,))?
        .call_method0("hex")
}

pub(crate) fn integer<'p>(row: &Obj<'p>, field: &str) -> PyResult<Obj<'p>> {
    row.py()
        .import("builtins")?
        .call_method1("int", (row.getattr(field)?,))
}

pub(crate) fn digest<'p>(model: &Obj<'p>) -> PyResult<Obj<'p>> {
    model
        .py()
        .import("eva.contracts.canonical_json")?
        .call_method1("canonical_sha256", (model,))
}

pub(crate) fn json<'p>(model: &Obj<'p>) -> PyResult<Obj<'p>> {
    let kw = PyDict::new(model.py());
    kw.set_item("mode", "json")?;
    model.call_method("model_dump", (), Some(&kw))
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn chain_intent_matches(
    effect: bool,
    plan: &Obj<'_>,
    plan_row: &Obj<'_>,
    step: &Obj<'_>,
    stored: &Obj<'_>,
    action: &Obj<'_>,
    intent: &Obj<'_>,
    row: &Obj<'_>,
    id: &Obj<'_>,
    payload_sha: &Obj<'_>,
    prepared_at: &Obj<'_>,
) -> PyResult<bool> {
    let (kind, key, payload) = if effect {
        ("effect", "effect_intent_id", "frozen_payload_sha256")
    } else {
        ("read", "read_intent_id", "query_sha256")
    };
    let step_id = stored.getattr("plan_step_id")?;
    let resource = intent.getattr("resource_scope")?;
    let scope = PyDict::new(intent.py());
    for name in ["resource_type", "resource_id"] {
        scope.set_item(name, resource.getattr(name)?)?;
    }
    if stored.getattr(key)?.ne(id)?
        || intent.getattr(key)?.ne(id.str()?)?
        || !same(intent, plan, &["episode_id", "generation", "deadline"])?
        || !same(intent, step, &["operation"])?
        || resource
            .getattr("resource_id")?
            .ne(action.getattr("resource")?)?
        || resource
            .getattr("scope_sha256")?
            .ne(digest(scope.as_any())?)?
        || intent.getattr(payload)?.ne(payload_sha)?
        || digest(intent)?.ne(hex(row, "payload_sha256")?)?
        || !same(
            row,
            plan_row,
            &["episode_id", "retention_policy_id", "retention_until"],
        )?
        || integer(row, "generation")?.ne(plan.getattr("generation")?)?
        || row
            .getattr(format!("logical_{kind}_key"))?
            .ne(format!("action-chain:{step_id}:{kind}"))?
        || row.getattr("plan_step_id")?.ne(&step_id)?
        || !same(row, intent, &["operation", "capability_id"])?
        || row.getattr("resource_scope")?.ne(json(&resource)?)?
        || hex(row, "resource_scope_sha256")?.ne(resource.getattr("scope_sha256")?)?
        || hex(row, payload)?.ne(payload_sha)?
        || row.getattr("deadline")?.ne(intent
            .py()
            .import("eva.contracts.timestamps")?
            .call_method1("parse_utc_timestamp", (intent.getattr("deadline")?,))?)?
        || row.getattr("created_at")?.ne(prepared_at)?
    {
        return Ok(false);
    }
    if !effect {
        return Ok(intent.getattr("purpose")?.eq("business_read")?
            && intent.getattr("effect_intent_id")?.is_none()
            && intent.getattr("maximum_attempts")?.eq(2)?
            && same(row, intent, &["purpose"])?
            && absent(row, &["effect_intent_id", "circuit_breaker_id"])?
            && integer(row, "maximum_freshness_ms")?
                .eq(intent.getattr("maximum_freshness_ms")?)?
            && integer(row, "maximum_attempts")?.eq(intent.getattr("maximum_attempts")?)?);
    }
    let binding = row.getattr("connector_binding_id")?;
    Ok(intent.getattr("plan_step_id")?.eq(step_id.str()?)?
        && intent.getattr("connector_binding_id")?.eq(binding.str()?)?
        && binding.eq(intent
            .py()
            .import("uuid")?
            .call_method1("UUID", (intent.getattr("connector_binding_id")?,))?)?
        && intent
            .getattr("idempotency_key")?
            .eq(format!("action-chain:{id}:effect:v1"))?
        && same(intent, step, &["proof_floor"])?
        && matches!(
            intent.getattr("state")?.extract::<&str>()?,
            "prepared"
                | "cancelled"
                | "dispatch_authorized"
                | "provider_accepted"
                | "provider_rejected"
                | "ambiguous"
                | "waiting_breaker"
                | "blocked"
                | "verified"
        )
        && intent.getattr("supersedes_effect_intent_id")?.is_none()
        && same(row, intent, &["idempotency_key", "proof_floor", "state"])?
        && absent(row, &["supersedes_effect_intent_id", "consent_grant_id"])?
        && hex(row, "policy_pack_sha256")?.eq(plan.getattr("policy_sha256")?)?
        && row.getattr("updated_at")?.ge(prepared_at)?)
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn chain_capability_matches(
    effect: bool,
    plan: &Obj<'_>,
    step: &Obj<'_>,
    intent: &Obj<'_>,
    descriptor: &Obj<'_>,
    activation: &Obj<'_>,
    manifest: &Obj<'_>,
    manifest_row: &Obj<'_>,
    binding: &Obj<'_>,
    binding_row: &Obj<'_>,
    policy: &Obj<'_>,
) -> PyResult<bool> {
    capability_evidence(
        effect,
        plan,
        step,
        intent,
        descriptor,
        activation,
        manifest,
        manifest_row,
        binding,
        binding_row,
        policy,
        None,
    )
}

// Before dispatch there is no intent yet. Validate the host authority against
// the proposed action. Replay verifies the same evidence against the intent.
#[allow(clippy::too_many_arguments)]
pub(crate) fn capability_evidence(
    effect: bool,
    plan: &Obj<'_>,
    step: &Obj<'_>,
    intent: &Obj<'_>,
    descriptor: &Obj<'_>,
    activation: &Obj<'_>,
    manifest: &Obj<'_>,
    manifest_row: &Obj<'_>,
    binding: &Obj<'_>,
    binding_row: &Obj<'_>,
    policy: &Obj<'_>,
    preparing: Option<&Obj<'_>>,
) -> PyResult<bool> {
    if activation.is_none() || policy.is_none() || manifest_row.is_none() || binding_row.is_none() {
        return Ok(false);
    }
    let operation = match preparing {
        Some(action) => action.getattr("operation")?,
        None => step.getattr("operation")?,
    };
    let resource = intent.getattr("resource_scope")?;
    // Reads use the confirmed columns. Effect grants are tied to the signed binding.
    let confirmed = if effect { binding } else { binding_row };
    let scopes = confirmed.getattr("confirmed_scopes")?;
    if activation.getattr("state")?.ne("active")?
        || manifest_row.getattr("state")?.ne("active")?
        || binding_row.getattr("status")?.ne("verified")?
        || !same(
            activation,
            manifest_row,
            &[
                "capability_id",
                "operation",
                "executable_sha256",
                "sandbox_profile_sha256",
            ],
        )?
        || activation.getattr("operation")?.ne(&operation)?
        || (preparing.is_none() && !same(intent, activation, &["capability_id"])?)
        || activation
            .getattr("connector_binding_id")?
            .ne(binding_row.getattr("binding_id")?)?
        || !confirmed
            .getattr("confirmed_operations")?
            .contains(&operation)?
        || !scopes.contains(resource.getattr("resource_type")?)?
        || hex(activation, "policy_pack_sha256")?.ne(plan.getattr("policy_sha256")?)?
        || hex(policy, "canonical_sha256")?.ne(plan.getattr("policy_sha256")?)?
        || manifest.getattr("operation")?.ne(&operation)?
        || !same(
            manifest,
            step,
            &["input_schema_sha256", "output_schema_sha256", "proof_floor"],
        )?
        || manifest
            .getattr("effect_class")?
            .ne(if effect { "effect" } else { "read" })?
        || digest(manifest)?.ne(hex(manifest_row, "payload_sha256")?)?
        || digest(binding)?.ne(hex(binding_row, "payload_sha256")?)?
    {
        return Ok(false);
    }
    for required in manifest.getattr("required_provider_scopes")?.try_iter()? {
        if !scopes.contains(required?)? {
            return Ok(false);
        }
    }
    if !effect {
        return Ok(same(manifest, intent, &["maximum_freshness_ms"])?
            && binding.getattr("status")?.eq("verified")?);
    }
    for field in ["input_schema_sha256", "output_schema_sha256", "proof_floor"] {
        let required = if preparing.is_some() {
            descriptor.getattr(field)?
        } else {
            descriptor.call_method1("get", (field,))?
        };
        if manifest.getattr(field)?.ne(required)? {
            return Ok(false);
        }
    }
    Ok(policy.getattr("state")?.eq("current")?
        && intent
            .getattr("connector_binding_id")?
            .str()?
            .as_any()
            .eq(binding_row.getattr("binding_id")?.str()?)?
        && activation.getattr("scope")?.eq(json(&resource)?)?
        && hex(activation, "scope_sha256")?.eq(resource.getattr("scope_sha256")?)?
        && same(manifest_row, manifest, &["capability_id", "connector_id"])?
        && manifest
            .getattr("connector_id")?
            .eq(binding.getattr("provider_id")?)?
        && manifest.getattr("maximum_freshness_ms")?.is_none()
        && digest(&policy.getattr("payload")?)?.eq(hex(policy, "payload_sha256")?)?
        && policy
            .getattr("canonical_sha256")?
            .eq(policy.getattr("payload_sha256")?)?)
}

fn derived_id<'p>(attempt_id: &Obj<'p>, label: &str) -> PyResult<Obj<'p>> {
    attempt_id
        .py()
        .import("uuid")?
        .call_method1("uuid5", (attempt_id, label))
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn chain_attempt_matches(
    effect: bool,
    scope: &Obj<'_>,
    plan: &Obj<'_>,
    intent: &Obj<'_>,
    intent_row: &Obj<'_>,
    manifest: &Obj<'_>,
    binding: &Obj<'_>,
    attempt: &Obj<'_>,
    row: &Obj<'_>,
    dispatch: &Obj<'_>,
    retention_policy_id: &Obj<'_>,
    retention_until: &Obj<'_>,
    permit_sha: &Obj<'_>,
) -> PyResult<bool> {
    let (attempt_key, intent_key, payload_key) = if effect {
        (
            "effect_attempt_id",
            "effect_intent_id",
            "frozen_payload_sha256",
        )
    } else {
        ("read_attempt_id", "read_intent_id", "query_sha256")
    };
    let id = &dispatch.getattr("attempt_id")?;
    let capability = &dispatch.getattr("capability")?;
    let credential = &dispatch.getattr("credential")?;
    let timestamps = id.py().import("eva.contracts.timestamps")?;
    let created = row.getattr("created_at")?;
    let deadline =
        timestamps.call_method1("parse_utc_timestamp", (intent.getattr("deadline")?,))?;
    if attempt.getattr(attempt_key)?.ne(id.str()?)?
        || !same(attempt, intent, &[intent_key, "deadline"])?
        || attempt.getattr("ordinal")?.ne(1)?
        || attempt
            .getattr("request_sha256")?
            .ne(dispatch.getattr("request_sha256")?)?
        || attempt
            .getattr("created_at")?
            .ne(timestamps.call_method1("format_utc_timestamp", (&created,))?)?
        || capability
            .getattr("tenant_id")?
            .ne(scope.getattr("tenant_id")?.str()?)?
        || !same(
            capability,
            plan,
            &["episode_id", "generation", "policy_sha256"],
        )?
        || !same(
            capability,
            intent,
            &["capability_id", "operation", "resource_scope"],
        )?
        || capability
            .getattr("authorized_payload_sha256")?
            .ne(intent.getattr(payload_key)?)?
        || !credential.getattr("model_provider_profile_id")?.is_none()
        || !same(credential, manifest, &["executable_sha256"])?
        || credential
            .getattr("provider_scopes")?
            .ne(manifest.getattr("required_provider_scopes")?)?
        || credential
            .getattr("secret_descriptor_id")?
            .ne(binding.getattr("credential_reference")?)?
        || row.getattr(attempt_key)?.ne(id)?
        || !same(row, intent_row, &[intent_key])?
        || integer(row, "ordinal")?.ne(1)?
        || row.getattr("deadline")?.ne(&deadline)?
        || row
            .getattr("retention_policy_id")?
            .ne(retention_policy_id)?
        || row.getattr("retention_until")?.ne(retention_until)?
    {
        return Ok(false);
    }
    for (name, grant, key) in [
        ("capability", capability, "grant_id"),
        ("credential", credential, "credential_grant_id"),
    ] {
        let grant_id = derived_id(id, &format!("{name}-grant:v1"))?;
        let column = format!("{name}_grant_id");
        if attempt.getattr(column.as_str())?.ne(grant_id.str()?)?
            || grant.getattr(key)?.ne(grant_id.str()?)?
            || row.getattr(column.as_str())?.ne(&grant_id)?
            || grant
                .getattr("connector_binding_id")?
                .ne(binding.getattr("binding_id")?)?
            || grant
                .getattr("nonce")?
                .ne(derived_id(id, &format!("{name}-nonce:v1"))?.str()?)?
            || grant
                .getattr("issued_at")?
                .ne(attempt.getattr("created_at")?)?
            || !same(grant, intent, &["deadline"])?
            || hex(row, &format!("{name}_grant_sha256"))?
                .ne(dispatch.getattr(format!("{name}_grant_sha256"))?)?
            || row
                .getattr(format!("{name}_grant_nonce"))?
                .ne(grant.getattr("nonce")?)?
            || row
                .getattr(format!("{name}_grant_deadline"))?
                .ne(&deadline)?
            || (effect
                && row
                    .getattr(format!("{name}_grant_payload"))?
                    .ne(json(grant)?)?)
        {
            return Ok(false);
        }
    }
    for field in ["connector_manifest_sha256", "request_sha256"] {
        if hex(row, field)?.ne(attempt.getattr(field)?)? {
            return Ok(false);
        }
    }
    let status = attempt.getattr("state")?;
    let authorized = status.eq("dispatch_authorized")?;
    let response = attempt.getattr("response_sha256")?;
    if effect {
        return Ok(authorized
            && attempt.getattr("dispatch_permit_sha256")?.eq(permit_sha)?
            && response.is_none()
            && attempt.getattr("error_class")?.eq("none")?
            && absent(
                row,
                &[
                    "object_store_id",
                    "object_candidate_id",
                    "object_candidate_ciphertext_sha256",
                    "object_candidate_envelope_byte_length",
                    "object_candidate_temp_name_sha256",
                    "object_candidate_state",
                ],
            )?);
    }
    let updated = row.getattr("updated_at")?;
    Ok((authorized
        || matches!(
            status.extract::<&str>()?,
            "observed" | "ambiguous" | "rejected" | "rate_limited"
        ))
        && row.getattr("state")?.eq(&status)?
        && if row.getattr("response_sha256")?.is_none() {
            response.is_none()
        } else {
            hex(row, "response_sha256")?.eq(response)?
        }
        && hex(row, "payload_sha256")?.eq(digest(attempt)?)?
        && integer(row, "revision")?.eq(if authorized { 1 } else { 2 })?
        && (!authorized || created.eq(&updated)?)
        && updated.ge(created)?)
}

#[pyfunction]
fn chain_provider_valid(data: &Obj<'_>) -> PyResult<bool> {
    let revision = data.call_method1("get", ("provider_profile_revision",))?;
    if !revision.is_instance_of::<PyInt>() || revision.lt(1)? {
        return Ok(false);
    }
    for field in [
        "provider_registry_sha256",
        "release_manifest_sha256",
        "release_provenance_sha256",
        "release_verification_receipt_sha256",
    ] {
        let hash = data.call_method1("get", (field,))?;
        if !hash
            .extract::<&str>()
            .is_ok_and(|s| s.len() == 64 && s.bytes().all(|b| matches!(b,b'0'..=b'9'|b'a'..=b'f')))
        {
            return Ok(false);
        }
    }
    Ok(true)
}

#[pyfunction]
fn chain_effect_matches(
    step: &Obj<'_>,
    stored: &Obj<'_>,
    state: &str,
    revision: &Obj<'_>,
) -> PyResult<bool> {
    if step.getattr("kind")?.ne("effect")?
        || stored.getattr("state")?.ne(state)?
        || !stored.getattr("read_intent_id")?.is_none()
        || stored.getattr("effect_intent_id")?.is_none()
    {
        return Ok(false);
    }
    let outcome = stored.getattr("outcome_ref")?;
    let valid = match state {
        "running" | "cancelled" => outcome.is_none(),
        "succeeded" => {
            outcome.is_instance_of::<PyString>()
                && outcome
                    .call_method1("startswith", ("effect-readback:",))?
                    .is_truthy()?
        }
        _ => false,
    };
    Ok(valid
        && stored.getattr("revision")?.eq(revision)?
        && stored
            .getattr("updated_at")?
            .ge(stored.getattr("created_at")?)?)
}
