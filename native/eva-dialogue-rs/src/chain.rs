//! Ordered admission and reload of a bounded plan. Python retains the schema
//! validators and canonical serialization. Both admission paths share action_validation.
use super::{action_validation, Obj};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};
use std::collections::{HashMap, HashSet};

const API: &str = "eva.application.action_chain";

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(chain_steps, m)?)?;
    m.add_function(wrap_pyfunction!(chain_admitted, m)?)?;
    m.add_function(wrap_pyfunction!(chain_authority, m)?)
}

pub(super) fn reject<T>(py: Python<'_>, message: &str) -> PyResult<T> {
    Err(PyErr::from_value(py.import(API)?.call_method1("ActionChainValidationError", (message,))?))
}

pub(super) fn kind(action: &Obj<'_>) -> PyResult<&'static str> {
    Ok(if action.getattr("kind")?.eq("request_read")? { "read" } else { "effect" })
}

#[pyfunction]
fn chain_steps<'p>(py: Python<'p>, decision: &Obj<'p>, input: &Obj<'p>, catalog: &Obj<'p>,
                   policy: &Obj<'p>) -> PyResult<(Bound<'p, PyList>, usize, Obj<'p>)> {
    let api = py.import(API)?;
    let choice = decision.getattr("decision")?;
    if !choice.eq("request_read")? && !choice.eq("propose_effect")? {
        return reject(py, "model decision contains no executable plan");
    }
    let digest = api.call_method1("canonical_sha256", (policy,))?;
    if digest.ne(input.getattr("policy_pack_sha256")?)? {
        return reject(py, "plan input is not bound to the active policy");
    }
    let presence = input.getattr("presence_context")?;
    for field in ["episode_id", "generation"] {
        if decision.getattr(field)?.ne(presence.getattr(field)?)? {
            return reject(py, "model decision is not bound to the requested episode generation");
        }
    }
    let allowed = input.getattr("allowed_operations")?.extract::<Vec<String>>()?;
    let names: HashSet<_> = allowed.iter().map(String::as_str).collect();
    if allowed.len() != names.len() {
        return reject(py, "allowed plan operations must be unique");
    }
    let enabled = catalog.getattr("enabled_operations")?.extract::<Vec<String>>()?;
    if names.len() != enabled.len() || enabled.iter().any(|op| !names.contains(op.as_str())) {
        return reject(py, "plan input operations differ from the active host catalog");
    }
    let max = input.getattr("maximum_steps")?.extract::<usize>()?;
    if max > 6 { return reject(py, "plan input exceeds the host step limit"); }
    let actions = decision.getattr("actions")?;
    if !(1..=max).contains(&actions.len()?) {
        return reject(py, "action chain exceeds the admitted step budget");
    }
    let mut policies = HashMap::new();
    for row in policy.getattr("effect_policies")?.try_iter()? {
        let row = row?;
        if policies.insert(row.getattr("operation")?.extract::<String>()?, row).is_some() {
            return reject(py, "active policy operations must be unique");
        }
    }
    let mut attempts = 0;
    let steps = PyList::empty(py);
    let mut has_read = HashMap::new();
    for action in actions.try_iter()? {
        let action = action?;
        let operation = action.getattr("operation")?;
        let op = operation.extract::<String>()?;
        let descriptor = action_validation::action_require(catalog, &operation)?;
        if !names.contains(op.as_str()) { return reject(py, "model plan requested an unadmitted tool"); }
        let expected = kind(&action)?;
        if descriptor.getattr("effect_class")?.ne(expected)? {
            return reject(py, "model action kind differs from the host tool descriptor");
        }
        if descriptor.getattr("policy_scope_sha256")?.ne(&digest)? {
            return reject(py, "tool descriptor is not bound to the active policy");
        }
        let Some(rule) = policies.get(&op) else { return reject(py, "tool is missing from the active policy"); };
        if rule.getattr("effect_class")?.ne(expected)? {
            return reject(py, "tool effect class differs from the active policy");
        }
        if rule.getattr("proof_floor")?.ne(descriptor.getattr("proof_floor")?)? {
            return reject(py, "tool proof floor differs from the active policy");
        }
        action_validation::validate_request(&action, &descriptor, false)?;
        // A single propagated bit suffices. No transitive ancestor sets.
        let mut read = expected == "read";
        for dep in action.getattr("depends_on")?.extract::<Vec<String>>()? {
            let Some(&prior) = has_read.get(&dep) else { return reject(py, "unknown action dependency"); };
            read |= prior;
        }
        if !read { return reject(py, "an effect step requires a prior read dependency"); }
        if has_read.insert(action.getattr("action_id")?.extract::<String>()?, read).is_some() {
            return reject(py, "duplicate action identity");
        }
        if expected == "effect" { attempts += rule.getattr("maximum_attempts")?.extract::<usize>()?; }
        steps.append(api.call_method1("_validated_step", (action, descriptor, catalog))?)?;
    }
    if policy.getattr("budgets")?.getattr("maximum_connector_calls")?.lt(steps.len())? {
        return reject(py, "plan exceeds the policy connector budget");
    }
    if attempts > 32 { return reject(py, "plan exceeds the contract effect budget"); }
    Ok((steps, attempts, digest))
}

#[pyfunction]
fn chain_admitted<'p>(py: Python<'p>, decision: &Obj<'p>, plan: &Obj<'p>, snapshot: &Obj<'p>) -> PyResult<Obj<'p>> {
    let api = py.import(API)?;
    for field in ["episode_id", "generation"] {
        if decision.getattr(field)?.ne(plan.getattr(field)?)? {
            return reject(py, "admitted decision and plan use another episode generation");
        }
    }
    if api.call_method1("canonical_sha256", (decision,))?.ne(plan.getattr("model_decision_sha256")?)? {
        return reject(py, "admitted model decision hash differs");
    }
    let actions = decision.getattr("actions")?;
    let steps = plan.getattr("steps")?;
    if actions.len()? != steps.len()? { return reject(py, "admitted action and step counts differ"); }
    for i in 0..steps.len()? {
        let action = actions.get_item(i)?;
        let step = steps.get_item(i)?;
        if action.getattr("action_id")?.ne(step.getattr("step_id")?)?
            || action.getattr("operation")?.ne(step.getattr("operation")?)?
            || action.getattr("resource")?.ne(step.getattr("resource")?)?
            || action.getattr("depends_on")?.ne(step.getattr("depends_on")?)?
            || step.getattr("kind")?.ne(kind(&action)?)? {
            return reject(py, "admitted model action differs from its validated step");
        }
    }
    if plan.getattr("maximum_connector_calls")?.ne(steps.len()?)? || plan.getattr("maximum_visible_deliveries")?.ne(0)? {
        return reject(py, "admitted plan budget shape differs");
    }
    let (descriptors, digest) = chain_authority(py, snapshot)?;
    for step in steps.try_iter()? {
        let step = step?;
        let Some(desc) = descriptors.get_item(step.getattr("operation")?)? else {
            return reject(py, "admitted step is absent or disabled in the authority snapshot");
        };
        if !desc.get_item("enabled")?.is_truthy()? {
            return reject(py, "admitted step is absent or disabled in the authority snapshot");
        }
        let manifest = api.call_method1("_plan_manifest", (&digest, desc.get_item("capability_manifest_id")?))?;
        if step.getattr("capability_manifest_id")?.ne(manifest)? {
            return reject(py, "admitted step differs from the complete catalog authority");
        }
        if step.getattr("kind")?.ne(desc.get_item("effect_class")?)?
            || step.getattr("input_schema_sha256")?.ne(desc.get_item("input_schema_sha256")?)?
            || step.getattr("output_schema_sha256")?.ne(desc.get_item("output_schema_sha256")?)?
            || step.getattr("proof_floor")?.ne(desc.get_item("proof_floor")?)?
            || plan.getattr("policy_sha256")?.ne(desc.get_item("policy_scope_sha256")?)? {
            return reject(py, "admitted step metadata differs from its tool authority");
        }
    }
    Ok(digest)
}

fn sha(value: &Obj<'_>) -> bool {
    value.extract::<&str>().is_ok_and(crate::valid_sha256)
}

pub(super) fn identifier(value: &Obj<'_>) -> bool {
    value.extract::<&str>().is_ok_and(|s| (1..=192).contains(&s.len())
        && s.as_bytes()[0].is_ascii_alphanumeric()
        && s.bytes().all(|c| c.is_ascii_alphanumeric() || b":._/@+-=".contains(&c)))
}

#[pyfunction]
fn chain_authority<'p>(py: Python<'p>, snapshot: &Obj<'p>) -> PyResult<(Bound<'p, PyDict>, Obj<'p>)> {
    let api = py.import(API)?;
    api.call_method1("validate_json_value", (snapshot,))?;
    if !snapshot.is_instance_of::<PyDict>() || snapshot.len()? != 2
        || !snapshot.contains("catalog_sha256")? || !snapshot.contains("descriptors")? {
        return reject(py, "authority snapshot fields differ");
    }
    let digest = snapshot.get_item("catalog_sha256")?;
    let rows = snapshot.get_item("descriptors")?;
    if !sha(&digest) { return reject(py, "authority snapshot catalog hash is invalid"); }
    if !rows.is_instance_of::<PyList>() || !(1..=64).contains(&rows.len()?) {
        return reject(py, "authority snapshot descriptor count is invalid");
    }
    let mut previous = String::new();
    let descriptors = PyDict::new(py);
    let fields = ["capability_manifest_id", "effect_class", "enabled", "operation", "permission_class", "proof_floor"];
    let hashes = ["input_schema_sha256", "output_schema_sha256", "policy_scope_sha256", "validator_sha256"];
    for row in rows.try_iter()? {
        let row = row?;
        let Ok(raw) = row.cast::<PyDict>() else { return reject(py, "authority descriptor fields differ"); };
        let verification = raw.get_item("effect_verification")?;
        if raw.len() != fields.len() + hashes.len() + usize::from(verification.is_some()) {
            return reject(py, "authority descriptor fields differ");
        }
        for key in fields.into_iter().chain(hashes) {
            if !raw.contains(key)? { return reject(py, "authority descriptor fields differ"); }
        }
        let operation = row.get_item("operation")?;
        if !identifier(&operation) { return reject(py, "authority operation is invalid"); }
        let op = operation.extract::<&str>()?;
        if op <= previous.as_str() { return reject(py, "authority descriptors are not uniquely sorted"); }
        let class = row.get_item("effect_class")?;
        if !(class.eq("read")? || class.eq("effect")?) || !row.get_item("enabled")?.is_instance_of::<pyo3::types::PyBool>() {
            return reject(py, "authority effect class is invalid");
        }
        if let Some(value) = verification.filter(|v| !v.is_none()) {
            if !class.eq("effect")? { return reject(py, "read authority cannot define effect verification"); }
            action_validation::validate_projection(&value)?;
        }
        let proof = row.get_item("proof_floor")?;
        if !identifier(&row.get_item("permission_class")?) || !proof.is_instance_of::<pyo3::types::PyString>()
            || !proof.call_method0("strip")?.is_truthy()? || proof.len()? > 512 {
            return reject(py, "authority policy metadata is invalid");
        }
        for field in hashes {
            if !sha(&row.get_item(field)?) { return reject(py, "authority digest is invalid"); }
        }
        let manifest = raw.copy()?;
        manifest.del_item("capability_manifest_id")?;
        let hash = api.call_method1("canonical_sha256", (manifest,))?.extract::<String>()?;
        if row.get_item("capability_manifest_id")?.ne(format!("capability:sha256:{hash}"))? {
            return reject(py, "authority descriptor content address differs");
        }
        descriptors.set_item(op, raw)?;
        previous = op.to_owned();
    }
    if api.call_method1("canonical_sha256", (rows,))?.ne(&digest)? {
        return reject(py, "authority catalog content address differs");
    }
    Ok((descriptors, digest))
}
