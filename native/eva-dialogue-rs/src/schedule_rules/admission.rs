//! Durable native initiative admission. Every check uses the supplied history
//! and current mandate. No grant or claim survives a call in this module.
use super::policy::{denied, mandate_recovery, valid_hash};
use super::*;
use std::collections::{HashMap, HashSet};

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(
        m,
        mandate_admission,
        mandate_source,
        mandate_execution_binding,
        mandate_grant,
        mandate_capabilities,
        mandate_outcome
    )
}

fn recovery(
    data: &Obj<'_>,
    mandate: &Obj<'_>,
    previous: &Obj<'_>,
    previous_sha: &Obj<'_>,
    fingerprint: &Obj<'_>,
) -> PyResult<bool> {
    let py = data.py();
    let same = get(data, "previous_mandate_sha256")?.eq(mandate)?;
    match get(data, "recovery_kind")?.extract::<&str>() {
        Ok("explicit_private_owner_native_resume") => Ok(true),
        Ok("host_repair_rate_limit_recovery") => mandate_recovery(data, fingerprint),
        Ok("host_unstarted_profile_refresh") if same => {
            let proof = fields!(py, "work_id" => previous, "spec_sha256" => previous_sha,
                "claim_count" => 0, "call_id" => py.None(), "call_started_at" => py.None(),
                "error_code" => "unstarted_profile_superseded");
            get(data, "unstarted_evidence_sha256")?.eq(checksum(&proof)?)
        }
        Ok("host_certified_prepare_recovery") if same => {
            let proof = get(data, "preparation_evidence")?;
            Ok(
                super::evidence::mandate_certificate(&proof, previous, previous_sha)?
                    && get(data, "preparation_evidence_sha256")?.eq(checksum(&proof)?)?,
            )
        }
        _ => Ok(false),
    }
}

#[pyfunction]
fn mandate_admission<'p>(
    events: &Obj<'p>,
    spec: &Obj<'p>,
    fingerprint: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    let origin = spec.getattr("origin")?;
    let intent = origin.getattr("intent_id")?;
    let first_id = format!(
        "work:eva-initiative:{}",
        intent.call_method1("removeprefix", ("personal-interest:",))?
    );
    let initial = origin.getattr("mandate_sha256")?;
    let first_sequence = origin.getattr("claim_revision")?.add(1)?;
    let thread = origin.getattr("thread_id")?;
    let mut admitted: HashMap<(String, String), (Obj<'p>, u64, Obj<'p>)> = HashMap::new();
    for event in events.try_iter()? {
        let event = event?;
        let root = match event.getattr("event_type")?.extract::<&str>() {
            Ok("PERSONAL_INITIATIVE_WORK_ADMITTED") => true,
            Ok("PERSONAL_INITIATIVE_WORK_RESUMED") => false,
            _ => continue,
        };
        let payload = event.getattr("payload")?;
        let data = get(&payload, "data")?;
        if !data.is_instance_of::<PyDict>()
            || event.getattr("thread_id")?.ne(&thread)?
            || get(&data, "intent_id")?.ne(&intent)?
            || checksum(&payload)?.ne(event.getattr("payload_sha256")?)?
        {
            continue;
        }
        let mandate = get(&data, "mandate_sha256")?;
        let sha = get(&data, "spec_sha256")?;
        let Ok(id) = get(&data, "work_id")?.extract::<String>() else {
            continue;
        };
        if !valid_hash(&mandate) || !valid_hash(&sha) {
            continue;
        }
        let generation = if root {
            if event.getattr("sequence")?.ne(&first_sequence)? || mandate.ne(&initial)? || id != first_id {
                continue;
            }
            1
        } else {
            let previous = get(&data, "previous_work_id")?;
            let parent_hash = get(&data, "previous_spec_sha256")?;
            let (Ok(parent), Ok(parent_sha)) =
                (previous.extract::<String>(), parent_hash.extract::<String>())
            else {
                continue;
            };
            let Some((parent_event, prior, prior_mandate)) = admitted.get(&(parent, parent_sha)) else {
                continue;
            };
            let count = get(&data, "generation")?;
            if !count.is_exact_instance_of::<PyInt>()
                || count.ne(*prior + 1)?
                || event.getattr("sequence")?.le(parent_event.getattr("sequence")?)?
                || get(&data, "source_ingress_sha256")?.ne(spec.getattr("source_ingress_sha256")?)?
                || !valid_hash(&get(&data, "recovery_ingress_sha256")?)
                || !recovery(&data, &mandate, &previous, &parent_hash, fingerprint)?
            {
                continue;
            }
            // Legacy resumes had no previous revision field. They were only
            // valid when the original mandate still applied to both attempts.
            if data.contains("previous_mandate_sha256")? {
                if get(&data, "previous_mandate_sha256")?.ne(prior_mandate)? {
                    continue;
                }
            } else if mandate.ne(&initial)? || mandate.ne(prior_mandate)? {
                continue;
            }
            *prior + 1
        };
        admitted.insert((id, sha.extract()?), (event, generation, mandate));
    }
    let key = (
        spec.getattr("work_id")?.extract()?,
        spec.getattr("sha256")?.extract()?,
    );
    let Some((event, generation, _)) = admitted.remove(&key) else {
        return Ok(None);
    };
    if spec.getattr("generation")?.ne(generation)?
        || (generation > 1
            && get(&event.getattr("payload")?.get_item("data")?, "previous_work_id")?
                .ne(spec.getattr("parent_task_id")?)?)
    {
        return Ok(None);
    }
    Ok(Some(event))
}

#[pyfunction]
fn mandate_source(spec: &Obj<'_>, turn: &Obj<'_>, claim: &Obj<'_>, ingress: &Obj<'_>) -> PyResult<bool> {
    let py = turn.py();
    let expected = PyDict::new(py);
    for key in [
        "tenant_id",
        "installation_id",
        "principal_id",
        "conversation_id",
        "message_id",
    ] {
        expected.set_item(key, turn.getattr(key)?)?;
    }
    expected.set_item(
        "audience",
        fields!(py, "kind"=>"private_person", "principal_id"=>turn.getattr("principal_id")?),
    )?;
    let options = fields!(py, "mode"=>"json");
    Ok(spec
        .getattr("origin")?
        .getattr("intent_id")?
        .eq(claim.getattr("intent_id")?)?
        && spec
            .getattr("source")?
            .call_method("model_dump", (), Some(&options))?
            .eq(&expected)?
        && checksum(ingress)?.eq(spec.getattr("source_ingress_sha256")?)?)
}

#[pyfunction]
fn mandate_execution_binding<'p>(
    claim: &Obj<'p>,
    turn: &Obj<'p>,
    mandate: &Obj<'p>,
) -> PyResult<(String, Dict<'p>)> {
    let py = turn.py();
    let identity = PyDict::new(py);
    for key in [
        "principal_id",
        "conversation_id",
        "message_id",
        "text",
        "occurred_at",
    ] {
        identity.set_item(key, turn.getattr(key)?)?;
    }
    let intent = claim.getattr("intent_id")?;
    let thread = format!(
        "initiative-execution:{}",
        intent.call_method1("removeprefix", ("personal-interest:",))?
    );
    let data = fields!(py,"intent_id"=>intent, "origin"=>"eva_initiative",
        "mandate_sha256"=>mandate, "turn_sha256"=>checksum(&identity)?);
    Ok((thread, data))
}

fn allowed(policy: &Obj<'_>, digital: &Obj<'_>, release: &Obj<'_>) -> PyResult<Option<HashSet<String>>> {
    if digital.is_none() || digital.get_item("worker_profile_release_sha256")?.ne(release)? {
        return Ok(None);
    }
    let mut names = HashSet::new();
    for value in digital.get_item("capability_ids")?.try_iter()? {
        names.insert(value?.extract::<String>()?);
    }
    for cap in policy.get_item("capabilities")?.try_iter()? {
        names.insert(cap?.get_item("action_name")?.extract::<String>()?);
    }
    Ok(Some(names))
}

#[pyfunction]
fn mandate_capabilities(policy: &Obj<'_>, digital: &Obj<'_>, spec: &Obj<'_>) -> PyResult<bool> {
    let Some(names) = allowed(policy, digital, &spec.getattr("worker_profile_release_sha256")?)? else {
        return Ok(false);
    };
    for id in spec.getattr("grant")?.getattr("capability_ids")?.try_iter()? {
        if !names.contains(id?.extract::<&str>()?) {
            return Ok(false);
        }
    }
    Ok(true)
}

#[pyfunction]
fn mandate_grant<'p>(
    policy: &Obj<'p>,
    digital: &Obj<'p>,
    profile: &Obj<'p>,
    repair: bool,
) -> PyResult<Obj<'p>> {
    let py = policy.py();
    let repair_policy = get(policy, "self_repair")?;
    if repair {
        let enabled = repair_policy.is_instance_of::<PyDict>()
            && get(&repair_policy, "enabled")?.extract::<bool>().unwrap_or(false);
        if !enabled {
            return Err(denied(py, "automatic repair is disabled"));
        }
    }
    let release = profile
        .getattr("release")?
        .getattr("worker_profile_release_sha256")?;
    let names = allowed(policy, digital, &release)?
        .ok_or_else(|| denied(py, "digital initiative host profile is not admitted"))?;
    let grant = profile.call_method0("grant")?.call_method0("to_payload")?;
    let selected = PyList::empty(py);
    let mut unique = HashSet::new();
    for name in grant.get_item("capability_ids")?.try_iter()? {
        let name = name?.extract::<String>()?;
        if names.contains(&name) {
            selected.append(&name)?;
            unique.insert(name);
        }
    }
    if repair && get(&repair_policy, "digital_work")?.is_truthy()? && unique != names {
        return Err(denied(
            py,
            "installed repair tools differ from the separate grant",
        ));
    }
    if selected.is_empty() {
        return Err(denied(
            py,
            "digital initiative has no installed admitted capability",
        ));
    }
    grant.set_item("capability_ids", selected)?;
    Ok(grant)
}

#[pyfunction]
fn mandate_outcome<'p>(
    spec: &Obj<'p>,
    state: &Obj<'p>,
    result: &Obj<'p>,
    usage: &Obj<'p>,
    complete: bool,
    reason: &Obj<'p>,
) -> PyResult<(String, Dict<'p>)> {
    let py = spec.py();
    let origin = spec.getattr("origin")?;
    let work = spec.getattr("work_id")?;
    let mut checkpoint = format!("{}:digital-outcome", origin.getattr("thread_id")?);
    if spec.getattr("generation")?.ne(1)? {
        checkpoint.push(':');
        checkpoint.push_str(work.extract::<&str>()?);
    }
    let data = fields!(py, "intent_id"=>origin.getattr("intent_id")?, "origin"=>"eva_initiative",
        "work_id"=>work, "spec_sha256"=>spec.getattr("sha256")?, "work_state"=>state);
    if complete {
        let source = spec.getattr("source")?;
        data.set_item("content", result.getattr("output")?)?;
        data.set_item("content_sha256", result.getattr("output_sha256")?)?;
        data.set_item("filename", "initiatief-resultaat.md")?;
        data.set_item("provider", "eva:delegated-digital-work")?;
        data.set_item("conversation_id", source.getattr("conversation_id")?)?;
        data.set_item("message_id", source.getattr("message_id")?)?;
        data.set_item("call_id", result.getattr("call_id")?)?;
        data.set_item("result_sha256", checksum(&result.call_method0("to_payload")?)?)?;
        data.set_item("semantic_verification", false)?;
    } else {
        data.set_item("reason", reason)?;
    }
    if !complete && usage.is_none() {
        data.set_item("delegated_usage", py.None())?;
    } else {
        data.set_item("delegated_usage", usage.call_method0("to_payload")?)?;
    }
    Ok((checkpoint, data))
}
