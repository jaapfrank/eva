//! Cross-field rules for already typed planning contracts. All failures remain
//! ValueErrors at the Pydantic boundary, including nested model validation.
use super::chain_checks::{digest, same};
use super::Obj;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedStr;
use pyo3::types::PyList;
use std::collections::{HashMap, HashSet};

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(plan_validate, m)?)
}

fn require(ok: bool, message: &'static str) -> PyResult<()> {
    if !ok {
        return Err(PyValueError::new_err(message));
    }
    Ok(())
}

fn authority(context: &Obj<'_>) -> PyResult<()> {
    let identity = context.getattr("identity_pack")?;
    require(digest(&identity)?.eq(context.getattr("identity_pack_sha256")?)?,
        "identity_pack_sha256 must bind the embedded current IdentityPack")?;
    for row in context.getattr("relationships")?.try_iter()? {
        let row = row?;
        require(same(&row, context, &["tenant_id", "principal_id"])?
            && same(&row, &identity, &["identity_id"])?,
            "relationship context must match tenant, principal and identity")?;
    }
    for row in context.getattr("valid_consent_grants")?.try_iter()? {
        require(same(&row?, context, &["tenant_id", "principal_id", "episode_id", "generation"])?,
            "consent context must match tenant, principal, episode and generation")?;
    }
    Ok(())
}

fn ordered(value: &Obj<'_>, proposal: bool) -> PyResult<()> {
    let (field, id) = if proposal { ("actions", "action_id") } else { ("steps", "step_id") };
    let rows = value.getattr(field)?.cast_into::<PyList>()?;
    let mut positions = HashMap::with_capacity(rows.len());
    let (mut read_only, mut effect) = (true, false);
    for (i, row) in rows.iter().enumerate() {
        positions.insert(row.getattr(id)?.extract::<PyBackedStr>()?, i);
        if proposal {
            let kind = row.getattr("kind")?;
            read_only &= kind.eq("request_read")?;
            effect |= kind.eq("propose_effect")?;
        }
    }
    if proposal {
        let question = !value.getattr("clarification_question")?.is_none();
        let wait = !value.getattr("wait_reason")?.is_none();
        let choice = value.getattr("decision")?;
        if choice.eq("clarify")? {
            return require(question && !wait && rows.is_empty(), "clarify requires one question and no actions");
        }
        if choice.eq("wait")? {
            return require(wait && !question && rows.is_empty(), "wait requires a reason and no actions");
        }
        require(!question && !wait && !rows.is_empty(),
            "read/effect decisions require actions and no question or wait reason")?;
        if choice.eq("request_read")? {
            require(read_only, "request_read may contain only read actions")?;
        } else {
            require(effect, "propose_effect requires at least one proposed effect")?;
        }
    }
    // Duplicate IDs precede dependency errors. Only proposals forbid repeated edges.
    require(positions.len() == rows.len(), if proposal { "model action IDs must be unique" }
        else { "plan step IDs must be unique" })?;
    let mut seen = HashSet::new();
    for (i, row) in rows.iter().enumerate() {
        seen.clear();
        let mut earlier = true;
        for dependency in row.getattr("depends_on")?.try_iter()? {
            let key = dependency?.extract::<PyBackedStr>()?;
            earlier &= positions.get(&key).is_some_and(|&index| index < i);
            require(!proposal || seen.insert(key), "model action dependencies must be unique")?;
        }
        require(earlier, if proposal { "model actions must be topologically ordered and reference earlier actions" }
            else { "steps must be topologically ordered and reference earlier steps" })?;
    }
    Ok(())
}

#[pyfunction]
fn plan_validate(rule: &str, value: &Obj<'_>) -> PyResult<()> {
    match rule {
        "PresenceContext" => authority(value),
        "ModelDecision" | "ValidatedPlan" => ordered(value, rule == "ModelDecision"),
        "StepOutcome" => match &*value.getattr("status")?.extract::<PyBackedStr>()? {
            "completed" => require(value.getattr("evidence_refs")?.len()? > 0,
                "completed step requires evidence"),
            "ambiguous" | "blocked" | "failed" => require(value.getattr("unresolved_refs")?.len()? > 0,
                "non-conclusive step requires an unresolved reference"),
            _ => Ok(()),
        },
        "OutcomeView" => {
            let steps = value.getattr("steps")?.cast_into::<PyList>()?;
            let mut completed = 0;
            for step in steps.iter() {
                completed += usize::from(step.getattr("status")?.eq("completed")?);
            }
            match &*value.getattr("overall_status")?.extract::<PyBackedStr>()? {
                "completed" => require(!steps.is_empty() && completed == steps.len(),
                    "completed outcome requires every step to be completed"),
                "partially_completed" => require(completed > 0 && completed < steps.len(),
                    "partial outcome requires both completed and incomplete work"),
                _ => Ok(()),
            }
        }
        "PresenceReply" => {
            require(value.getattr("reply_candidate_sha256")?.is_none() != value.getattr("fallback_reason")?.is_none(),
                "exactly one of reply_candidate_sha256 or fallback_reason is required")?;
            require(!value.getattr("text")?.extract::<PyBackedStr>()?.contains(['\u{2013}', '\u{2014}']),
                "PresenceReply text may not contain en or em dashes")
        }
        _ => Err(PyValueError::new_err("unknown planning rule")),
    }
}
