//! Only a completed independent assessment bound to the exact saved bytes
//! can be proposed as a household version. A proposal never installs it.
use super::*;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(
        m,
        household_assessment,
        household_target,
        household_choices,
        household_handoff,
        household_lineage,
        household_chain_rows,
        household_bound,
        household_trial_matches,
        household_trial_proof,
        household_trial_empty
    );
    Ok(())
}

fn sha(v: &Obj<'_>) -> PyResult<String> {
    v.py().import("eva.contracts.canonical_json")?.call_method1("canonical_sha256", (v,))?.extract()
}
fn raw_hash(v: &Obj<'_>) -> PyResult<String> {
    v.py().import("hashlib")?.call_method1("sha256", (v,))?.call_method0("hexdigest")?.extract()
}
fn valid_row(row: &Obj<'_>) -> PyResult<bool> {
    let py = row.py();
    py.import("builtins")?
        .call_method1("bytes", (row.get_item("payload_sha256")?,))?
        .call_method0("hex")?
        .eq(sha(&row.get_item("payload")?)?)
}
fn payload<'p>(row: &Obj<'p>) -> PyResult<Obj<'p>> {
    row.get_item("payload")?.get_item("data")
}
fn empty_default<'p>(d: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    d.call_method1("get", (key, PyDict::new(d.py())))
}
fn affirmative(d: &Obj<'_>, k: &str) -> PyResult<bool> {
    Ok(get(d, k)?.is(true.into_pyobject(d.py())?.as_any()))
}

#[pyfunction]
fn household_assessment<'p>(
    status: &Obj<'p>,
    review: &str,
    original: &Obj<'p>,
    baseline: &Obj<'p>,
    verify: &Obj<'p>,
) -> PyResult<(Obj<'p>, Obj<'p>)> {
    let assessment = empty_default(status, "assessment")?;
    let application = empty_default(status, "application")?;
    let receipt = empty_default(&application, "saved_artifact")?;
    let publication = empty_default(&receipt, "publication")?;
    let source = baseline.get_item("source_sha256")?;
    if !get(status, "review_id")?.eq(review)?
        || !affirmative(status, "installed")?
        || !get(&assessment, "decision")?.eq("accept")?
        || !affirmative(&assessment, "semantic_improvement_verified")?
        || !get(&assessment, "baseline_sha256")?.eq(&source)?
        || !get(&assessment, "candidate_sha256")?.eq(get(&publication, "candidate_sha256")?)?
        || !get(&application, "state")?.eq("completed")?
        || !affirmative(&application, "installed")?
        || !get(&publication, "review_id")?.eq(review)?
        || !get(&publication, "source_target")?.eq(original.get_item("source_target")?)?
        || !get(&publication, "baseline_sha256")?.eq(&source)?
        || !verify.call1((&receipt, &publication, get(&application, "task_id")?))?.is_truthy()?
    {
        return Err(error("source lacks its original accepted assessment and verified publication"));
    }
    Ok((receipt, publication))
}

#[pyfunction]
fn household_target<'p>(
    target: &Obj<'p>,
    original: &Obj<'p>,
    reference: &Obj<'p>,
    receipt: &Obj<'p>,
    publication: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let raw = target.get_item("baseline_content")?.call_method1("encode", ("utf-8",))?;
    let source = target.get_item("source_target")?;
    let recorded = receipt.get_item("reference")?;
    if !(1..=16384).contains(&raw.len()?)
        || !recorded.get_item("document_id")?.eq(reference)?
        || !source.get_item("scope")?.eq(original.get_item("source_target")?.get_item("scope")?)?
        || !source.get_item("content_sha256")?.eq(publication.get_item("candidate_sha256")?)?
        || !publication.get_item("candidate_sha256")?.eq(raw_hash(&raw)?)?
        || !source.get_item("artifact_path")?.eq(publication.get_item("destination_path")?)?
        || !source.get_item("receipt_sha256")?.eq(recorded.get_item("receipt_sha256")?)?
    {
        return Err(error("current source reference differs from reviewed saved bytes"));
    }
    Ok(raw)
}

#[pyfunction]
fn household_choices<'p>(
    host: &Obj<'p>,
    rows: Vec<Obj<'p>>,
    config: &Obj<'p>,
    source: &Obj<'p>,
) -> PyResult<Vec<Obj<'p>>> {
    let py = host.py();
    let mut choices = Vec::new();
    let mut seen = BTreeSet::new();
    for row in rows {
        if !valid_row(&row)? {
            return Err(error("saved release handoff hash differs"));
        }
        let data = payload(&row)?.get_item("output")?.get_item("operation_result")?;
        let package = data.get_item("package")?;
        let review = get(&empty_default(&data, "final_assessment_handoff")?, "review_id")?;
        if review.is_none() || !review.eq(get(&package, "candidate_package_sha256")?)? {
            continue;
        }
        let Ok(id) = review.extract::<String>() else {
            continue;
        };
        if !seen.insert(id) {
            continue;
        }
        let status = match host.call_method1("_reviewed", (&review, py.None(), config)) {
            Ok(pair) => pair.get_item(1)?,
            Err(e) if e.is_instance_of::<PyValueError>(py) => continue,
            Err(e) => return Err(e),
        };
        let reference = status
            .get_item("application")?
            .get_item("saved_artifact")?
            .get_item("reference")?
            .get_item("document_id")?;
        let item = map!(py,"review_id"=>review,"reference_id"=>reference,"source_target"=>source.get_item("source_target")?);
        let id = sha(&item)?;
        item.del_item("source_target")?;
        item.set_item("choice_id", id)?;
        let gain = text(&package, "expected_gain")?;
        item.set_item(
            "label",
            if gain.is_empty() { "Beoordeelde bronverbetering" } else { clip(&gain, 240) },
        )?;
        item.set_item("state", "reviewed_saved")?;
        choices.push(item);
    }
    Ok(choices)
}

#[pyfunction]
fn household_handoff<'p>(
    config: &Obj<'p>,
    pointer: &Obj<'p>,
    state: &Obj<'p>,
    before: &Obj<'p>,
    after: &Obj<'p>,
    review: &Obj<'p>,
    source: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let pending = state.get_item("pending_change")?;
    let mut verified = [false; 4];
    for endpoint in [before, after] {
        let c = endpoint.get_item("configuration")?;
        verified[0] |= c.eq(config)?;
        verified[1] |= pointer.get_item("binding_sha256")?.eq(sha(&c)?)?;
        verified[2] |= review.eq(endpoint.get_item("review")?.call_method0("encode")?)?;
        verified[3] |= source.eq(endpoint.get_item("source")?.call_method0("encode")?)?;
    }
    if !verified.iter().all(|v| *v) {
        return Err(error("actual pending source handoff is outside its two retained endpoints"));
    }
    let out = pick(&pending, &["from_version", "to_version", "undo"])?;
    out.set_item("expected_revision", state.get_item("revision")?)?;
    out.set_item("binding_sha256", state.get_item("evidence")?.get_item("binding_sha256")?)?;
    out.set_item("needs_completion", true)?;
    out.set_item("in_flight_effects_not_replayed", true)?;
    Ok(out)
}

fn exact(d: &Obj<'_>, keys: &[&str]) -> PyResult<bool> {
    if d.len()? != keys.len() {
        return Ok(false);
    }
    for k in keys {
        if !d.contains(*k)? {
            return Ok(false);
        }
    }
    Ok(true)
}

#[pyfunction]
fn household_lineage(lineage: &Obj<'_>, reference: &Obj<'_>) -> PyResult<()> {
    let source = lineage.get_item("source_event_id")?.extract::<String>().ok();
    if !(exact(lineage, &["thread_id", "source_event_id", "context", "source_binding"])?
        || exact(lineage, &["thread_id", "source_event_id", "context", "source_binding", "configuration"])?)
        || source.is_none()
        || !lineage.get_item("thread_id")?.eq(format!("sensory:{}", source.unwrap_or_default()))?
        || lineage.get_item("thread_id")?.len()? > 240
        || !lineage.get_item("thread_id")?.eq(reference.get_item("thread_id")?)?
        || !lineage.get_item("source_event_id")?.eq(reference.get_item("source_event_id")?)?
        || !reference.get_item("source_context_sha256")?.eq(sha(&lineage.get_item("context")?)?)?
    {
        return Err(error("retained household lineage differs"));
    }
    Ok(())
}

#[pyfunction]
fn household_chain_rows<'p>(
    lineage: &Obj<'p>,
    scope: &Obj<'p>,
    checkpoint: &Obj<'p>,
    rows: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    let bad = || error("retained household chain hash or projection differs");
    let n = rows.len()?;
    if !(1..=64).contains(&n) || !checkpoint.get_item("revision")?.eq(n)? {
        return Err(bad());
    }
    let mut previous = None;
    let mut prepared = None;
    for (i, row) in rows.try_iter()?.enumerate() {
        let row = row?;
        let at = row.get_item("occurred_at")?;
        if !row.get_item("sequence")?.eq(i + 1)?
            || !row.get_item("thread_id")?.eq(lineage.get_item("thread_id")?)?
            || !row.get_item("tenant_id")?.eq(scope.getattr("tenant_id")?)?
            || !row.get_item("installation_id")?.eq(scope.getattr("installation_id")?)?
            || !valid_row(&row)?
        {
            return Err(bad());
        }
        if let Some(prior) = previous {
            if at.lt(prior)? {
                return Err(bad());
            }
        }
        previous = Some(at);
        if row.get_item("event_type")?.eq("PROACTIVE_EXPRESSION_PREPARED")? {
            prepared = Some(row);
        }
    }
    let origin = rows.get_item(0)?;
    if !origin.get_item("event_type")?.eq("SENSORY_EVENT_OBSERVED")?
        || !payload(&origin)?.get_item("source_event_id")?.eq(lineage.get_item("source_event_id")?)?
    {
        return Err(error("retained household origin differs"));
    }
    if let Some(selected) = &prepared {
        if lineage.contains("configuration")? {
            let expected = pick(lineage, &["context", "source_binding", "configuration"])?;
            expected.set_item("contract", "EvaHouseholdProcedureLineage/v1")?;
            if !get(&payload(selected)?, "household_procedure_lineage")?.eq(expected)? {
                return Err(error("selected lineage is not the original prepared evidence"));
            }
        }
    }
    Ok(prepared)
}

#[pyfunction]
fn household_bound<'p>(
    host: &Obj<'p>,
    chain: &Obj<'p>,
    evidence: &Obj<'p>,
    guard: &Obj<'p>,
    procedure: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = host.py();
    let lineage = chain.get_item(0)?;
    let data = payload(&chain.get_item(3)?)?;
    let context = lineage.get_item("context")?;
    let binding = lineage.get_item("source_binding")?;
    let expression = get(&data, "expression")?;
    if !expression.is_instance_of::<PyString>()
        || !(1..=600).contains(&expression.len()?)
        || !get(&data, "household_binding")?.eq(host.getattr("binding")?)?
        || !get(&data, "source_event_id")?.eq(lineage.get_item("source_event_id")?)?
        || !get(&data, "source_context_sha256")?.eq(sha(&context)?)?
        || !get(&context, "source_sha256")?.eq(evidence.get_item("source_sha256")?)?
        || !get(&context, "source_binding_sha256")?.eq(sha(&binding)?)?
    {
        return Err(error("retained context does not bind this source and household"));
    }
    let observation = context.get_item("observation")?;
    let parent = chain.get_item(4)?.getattr("payload")?.get_item("observation")?;
    let selection = PyDict::new(py);
    for k in ["parent_observation_sha256", "selected_observation_sha256"] {
        if context.contains(k)? {
            selection.set_item(k, context.get_item(k)?)?;
        }
    }
    if parent.get_item("event_type")?.eq("household_observation_batch")? {
        if selection.len() != 2
            || !context.get_item("parent_observation_sha256")?.eq(sha(&parent)?)?
            || !context.get_item("selected_observation_sha256")?.eq(sha(&observation)?)?
            || !parent.get_item("payload")?.get_item("observations")?.contains(&observation)?
        {
            return Err(error("retained original batch selection differs"));
        }
    } else if !observation.eq(parent)? || !selection.is_empty() {
        return Err(error("retained original observation differs"));
    }
    for k in ["source", "source_event_id", "occurred_at"] {
        if !binding.get_item(k)?.eq(observation.get_item(k)?)? {
            return Err(error("retained registry binding origin differs"));
        }
    }
    let config = get(&lineage, "configuration")?;
    let expression_guard = if config.is_none() {
        guard.clone()
    } else {
        let base = config.call_method0("copy")?;
        if base.contains("provision")? {
            base.del_item("provision")?;
        }
        if !guard.eq(sha(&base)?)? {
            return Err(error("retained configuration is not the current source and execution"));
        }
        PyString::new(py, &sha(&config)?).into_any()
    };
    let expected = procedure.call_method1("_proposal_guard", (expression_guard, binding, selection))?;
    if !get(&data, "expression_guard_sha256")?.eq(&expected)?
        || !get(&context, "binding_sha256")?.eq(expected)?
    {
        return Err(error("retained expression guard does not match current legacy version"));
    }
    Ok(data)
}

#[pyfunction]
fn household_trial_empty(
    state: &Obj<'_>,
    rows: &Obj<'_>,
    evidence: &Obj<'_>,
    version: &Obj<'_>,
) -> PyResult<Option<usize>> {
    if state.is_none()
        || !get(state, "pending_change")?.is_none()
        || state.get_item("pending_effects")?.is_truthy()?
        || !get(state, "current_version")?.eq(version)?
        || !state.get_item("evidence")?.eq(evidence)?
        || !matches!(required(state, "status")?.as_str(), "proposed" | "paused")
    {
        return Ok(None);
    }
    for i in (0..rows.len()?).rev() {
        let row = rows.get_item(i)?;
        match required(&row, "event_type")?.as_str() {
            "HOUSEHOLD_PROVISION_EFFECT_ADMITTED" => return Ok(None),
            "HOUSEHOLD_PROVISION_CHANGE_VERIFIED" => {
                let at = payload(&row)?.get_item("state")?;
                if at.get_item("current_version")?.eq(version)? && at.get_item("evidence")?.eq(evidence)? {
                    return Ok(Some(i));
                }
            }
            _ => {}
        }
    }
    Ok(None)
}

#[pyfunction]
fn household_trial_matches(
    cb: &Obj<'_>,
    trial: &Obj<'_>,
    evidence: &Obj<'_>,
    version: &Obj<'_>,
    guard: &Obj<'_>,
) -> PyResult<bool> {
    Ok(trial.get_item("owner_principal_id")?.eq(cb.getattr("owner")?.getattr("_owner")?.str()?)?
        && trial.get_item("binding_sha256")?.eq(evidence.get_item("binding_sha256")?)?
        && trial.get_item("version_id")?.eq(version)?
        && trial.get_item("household_binding_sha256")?.eq(sha(&cb.getattr("binding")?)?)?
        && trial.get_item("execution_guard_sha256")?.eq(guard)?
        && trial.get_item("claims")?.len()? <= 16)
}

#[pyfunction]
fn household_trial_proof<'p>(
    recorded: &Obj<'p>,
    rows: &Obj<'p>,
    authorized: &Obj<'p>,
    expires: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    let claim = recorded.get_item("claim")?;
    let mut prepared = None;
    let mut claimed = None;
    for row in rows.try_iter()? {
        let row = row?;
        match required(&row, "event_type")?.as_str() {
            "PROACTIVE_EXPRESSION_PREPARED" => prepared = Some(row),
            "PROACTIVE_EXPRESSION_CLAIMED"
                if claimed.is_none()
                    && row.get_item("sequence")?.eq(claim.get_item("revision")?)?
                    && row.get_item("operation_id")?.eq(claim.get_item("operation_id")?)? =>
            {
                claimed = Some(row)
            }
            _ => {}
        }
    }
    let (Some(first), Some(sent)) = (prepared, claimed) else {
        return Ok(None);
    };
    let last = rows.get_item(rows.len()? - 1)?;
    if sent.get_item("occurred_at")?.lt(authorized)?
        || last.get_item("occurred_at")?.call_method0("timestamp")?.ge(expires)?
        || !get(&payload(&last)?, "provider_message_id")?
            .eq(format!("ha-offered:{}", recorded.get_item("proof_sha256")?))?
    {
        return Ok(None);
    }
    let reference = pick(&claim, &["thread_id", "source_event_id"])?;
    reference.set_item("source_context_sha256", payload(&first)?.get_item("source_context_sha256")?)?;
    Ok(Some(reference))
}
