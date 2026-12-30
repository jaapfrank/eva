//! Pin a repair to the host observation and immutable installed images.
//! The caller rechecks its mandate and the image pins after source acquisition.
use super::*;
use pyo3::types::PyBytes;
use std::collections::BTreeMap;

const ROLES: [&str; 2] = ["core", "delegated-work-worker"];
const V1: &str = "EvaRuntimeRepairTarget/v1";
const V2: &str = "EvaRuntimeRepairTarget/v2";
const NO_SOURCE: &str = "failure has no currently repairable source";
fn prefixed(v: &Obj<'_>, prefix: &str) -> bool {
    v.extract::<&str>()
        .ok()
        .and_then(|v| v.strip_prefix(prefix))
        .is_some_and(|s| s.len() == 64 && s.bytes().all(|c| c.is_ascii_digit() || matches!(c, b'a'..=b'f')))
}
fn sha(v: &Obj<'_>) -> PyResult<()> {
    valid(is_hash(v), "repair target hash differs")
}

#[pyfunction]
fn repair_binding<'p>(value: &Obj<'p>, observation: &Obj<'p>) -> PyResult<Obj<'p>> {
    valid(
        exact(
            value,
            &[
                "contract",
                "incident_id",
                "incident_event_sha256",
                "scope_sha256",
                "mandate_sha256",
                "source_sha256",
                "observation",
                "intent_id",
            ],
        )? && value.get_item("contract")?.eq("EvaCurrentRepairBinding/v1")?
            && prefixed(&value.get_item("incident_id")?, "self-repair:")
            && prefixed(&value.get_item("intent_id")?, "personal-interest:"),
        "current host repair binding differs",
    )?;
    for key in ["incident_event_sha256", "scope_sha256", "mandate_sha256", "source_sha256"] {
        sha(&value.get_item(key)?)?;
    }
    const BAD: &str = "current host repair observation differs";
    let raw = value.get_item("observation")?;
    valid(
        exact(&raw, &["error_type_sha256", "frames"])? && raw.get_item("frames")?.is_instance_of::<PyList>(),
        BAD,
    )?;
    let mut frames = Vec::new();
    for frame in raw.get_item("frames")?.try_iter()? {
        let f = frame?;
        valid(exact(&f, &["path", "function", "source_sha256"])?, BAD)?;
        frames.push((f.get_item("path")?, f.get_item("function")?, f.get_item("source_sha256")?));
    }
    let obs = observation.call1((raw.get_item("error_type_sha256")?, PyTuple::new(value.py(), frames)?))?;
    valid(obs.getattr("frames")?.is_truthy()?, "repair requires an observed Eva source frame")?;
    copy(value)
}

#[pyfunction]
pub(super) fn repair_roles<'p>(target: &Obj<'p>) -> PyResult<Bound<'p, PyTuple>> {
    let contract = get(target, "contract")?;
    if contract.eq(V1)? && !target.contains("repair_services")? {
        return PyTuple::new(target.py(), ROLES);
    }
    let roles = get(target, "repair_services")?;
    valid(
        contract.eq(V2)?
            && roles.is_instance_of::<PyList>()
            && roles.len()? == 1
            && roles.get_item(0)?.extract::<&str>().is_ok_and(|s| ROLES.contains(&s)),
        "runtime repair service scope differs",
    )?;
    PyTuple::new(target.py(), [roles.get_item(0)?])
}

#[pyfunction]
fn repair_installation(installation: &Obj<'_>) -> PyResult<()> {
    valid(exact(installation, &ROLES)?, "both actual runtime services are required")?;
    for role in ROLES {
        let v = installation.get_item(role)?;
        valid(
            exact(&v, &["image", "configuration_sha256"])? && prefixed(&v.get_item("image")?, "sha256:"),
            "installed repair runtime binding differs",
        )?;
        sha(&v.get_item("configuration_sha256")?)?;
    }
    Ok(())
}

#[pyfunction]
fn repair_scope<'p>(
    failure: &Obj<'p>,
    installation: &Map<'p>,
    reader: &Obj<'p>,
    allowed: &Obj<'p>,
    max_bytes: usize,
    max_total: usize,
    superseded: bool,
) -> PyResult<Option<Map<'p>>> {
    let py = failure.py();
    let mut seen = HashSet::new();
    let mut excluded = Vec::new();
    let mut replaced = Vec::new();
    let mut observed = Vec::new();
    let mut exclusive = HashSet::new();
    let mut shared = 0;
    let frames = failure.get_item("observation")?.get_item("frames")?;
    for frame in py.import("builtins")?.call_method1("reversed", (frames,))?.try_iter()? {
        let frame = frame?;
        let path = frame.get_item("path")?.extract::<String>()?;
        if !seen.insert(path.clone()) {
            continue;
        }
        if !allowed.call1((&path,))?.is_truthy()? || (exclusive.is_empty() && shared >= 8) {
            excluded.push(path);
            continue;
        }
        let mut versions = Vec::new();
        for (role, runtime) in installation.iter() {
            let raw = reader.call1((runtime.get_item("image")?, &path))?;
            if raw.is_none() {
                continue;
            } // Only explicit absence from a trusted image reader.
            valid(
                raw.is_instance_of::<PyBytes>() && (1..=max_bytes).contains(&raw.len()?),
                "bounded installed repair source required",
            )?;
            raw.call_method1("decode", ("utf-8",))?;
            versions.push((role.extract::<String>()?, hash_bytes(&raw)?.extract::<String>()?, raw.len()?));
        }
        if versions.len() == 2 && versions[0].1 != versions[1].1 {
            if superseded {
                return Ok(None);
            }
            excluded.push(path);
            continue;
        }
        if versions.is_empty() || !frame.get_item("source_sha256")?.eq(&versions[0].1)? {
            if superseded {
                replaced.push(path);
                continue;
            }
            return Err(PyValueError::new_err(NO_SOURCE));
        }
        let role = if versions.len() == 1 {
            exclusive.insert(versions[0].0.clone());
            Some(versions[0].0.clone())
        } else {
            shared += 1;
            None
        };
        let (_, hash, size) = versions.swap_remove(0);
        observed.push((path, role, hash, size));
    }
    if superseded {
        if replaced.is_empty() {
            return Ok(None);
        }
        excluded.sort();
        replaced.sort();
        return Ok(Some(
            record!(py,"incident_id"=>failure.get_item("incident_id")?,"superseded_paths"=>replaced,"excluded_paths"=>excluded),
        ));
    }
    valid(exclusive.len() <= 1, "failure spans incompatible role-exclusive repair sources")?;
    let role = exclusive.into_iter().next();
    let mut selected = BTreeMap::new();
    let mut total = 0;
    for (path, bound, hash, size) in observed {
        if role != bound || selected.len() >= 8 {
            excluded.push(path);
            continue;
        }
        total += size;
        valid(total <= max_total, "repair source scope exceeds bound")?;
        selected.insert(path, hash);
    }
    valid(!selected.is_empty(), NO_SOURCE)?;
    excluded.sort();
    let scope = record!(py,"contract"=>if role.is_some(){V2}else{V1},"failure"=>failure,"installation"=>installation,
        "sources"=>selected,"excluded_paths"=>excluded);
    if let Some(role) = role {
        scope.set_item("repair_services", vec![role])?;
    }
    let id = digest(scope.as_any())?;
    scope.set_item("target_id", id)?;
    scope.set_item("installed", false)?;
    Ok(Some(scope))
}

fn clean<'p>(v: &Obj<'p>, canonical: &Obj<'p>) -> PyResult<Obj<'p>> {
    v.py().import("json")?.call_method1("loads", (canonical.call1((v,))?,))
}

#[pyfunction]
fn repair_candidate<'p>(
    target: &Obj<'p>,
    value: &Obj<'p>,
    allowed: &Obj<'p>,
    canonical: &Obj<'p>,
    max_bytes: usize,
    max_total: usize,
) -> PyResult<Obj<'p>> {
    valid(
        exact(value, &["contract", "target_id", "files", "diagnosis"])?
            && value.get_item("contract")?.eq("EvaRuntimeRepairCandidate/v1")?
            && value.get_item("target_id")?.eq(target.get_item("target_id")?)?
            && bounded_text(&value.get_item("diagnosis")?, 4000)?
            && value.get_item("files")?.is_instance_of::<PyList>()
            && (1..=8).contains(&value.get_item("files")?.len()?),
        "runtime repair candidate binding differs",
    )?;
    const OUT: &str = "repair file is outside the current host target";
    let mut seen = HashSet::new();
    let mut total = 0;
    let sources = target.get_item("sources")?;
    let py = target.py();
    for file in value.get_item("files")?.try_iter()? {
        let file = file?;
        valid(exact(&file, &["path", "baseline_sha256", "candidate_sha256", "candidate_content"])?, OUT)?;
        let path = file.get_item("path")?;
        let code = file.get_item("candidate_content")?;
        let baseline = file.get_item("baseline_sha256")?;
        valid(
            path.is_instance_of::<PyString>()
                && seen.insert(path.extract::<String>()?)
                && sources.contains(&path)?
                && baseline.eq(sources.get_item(&path)?)?
                && code.is_instance_of::<PyString>(),
            OUT,
        )?;
        valid(allowed.call1((&path,))?.is_truthy()?, "repair file affects a protected component")?;
        let raw = code.call_method1("encode", ("utf-8",))?;
        let hash = file.get_item("candidate_sha256")?;
        valid(
            (1..=max_bytes).contains(&raw.len()?) && hash_bytes(&raw)?.eq(&hash)? && !hash.eq(baseline)?,
            "repair candidate bytes differ or make no change",
        )?;
        py.import("ast")?.call_method1("parse", (&raw, path))?;
        total += raw.len()?;
    }
    valid(total <= max_total, "repair candidate exceeds source bound")?;
    clean(value, canonical)
}

#[pyfunction]
fn repair_oracle<'p>(
    target: &Obj<'p>,
    value: &Obj<'p>,
    driver: &Obj<'p>,
    canonical: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    valid(
        exact(value, &["contract", "target_id", "original_case_id", "cases"])?
            && value.get_item("contract")?.eq("EvaIndependentRuntimeRepairCases/v1")?
            && value.get_item("target_id")?.eq(target.get_item("target_id")?)?
            && value.get_item("cases")?.is_instance_of::<PyList>()
            && (2..=16).contains(&value.get_item("cases")?.len()?),
        "independent repair cases differ",
    )?;
    let mut seen = HashSet::new();
    let mut original = None;
    let original_id = value.get_item("original_case_id")?;
    for case in value.get_item("cases")?.try_iter()? {
        let case = case?;
        const BAD: &str = "bounded independent repair case required";
        valid(exact(&case, &["id", "driver_source", "expected"])?, BAD)?;
        let id = case.get_item("id")?.extract::<String>().map_err(|_| PyValueError::new_err(BAD))?;
        let source = case.get_item("driver_source")?;
        valid(
            (1..=64).contains(&id.len())
                && id.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'_')
                && seen.insert(id.clone())
                && source.is_instance_of::<PyString>()
                && (1..=8192).contains(&source.extract::<&str>()?.len()),
            BAD,
        )?;
        driver.call1((source, target.get_item("sources")?))?;
        let expected = case.get_item("expected")?;
        valid(
            expected.is_instance_of::<PyDict>()
                && matches!(get(&expected, "kind")?.extract::<&str>().ok(), Some("value" | "error")),
            "independent expected outcome differs",
        )?;
        if expected.get_item("kind")?.eq("value")? {
            valid(
                exact(&expected, &["kind", "value"])? && canonical.call1((&expected,))?.len()? <= 16384,
                "bounded independent expected value required",
            )?;
        } else {
            valid(
                exact(&expected, &["kind", "error_type_sha256"])?
                    && is_hash(&expected.get_item("error_type_sha256")?),
                "independent expected exception differs",
            )?;
        }
        if original_id.is_instance_of::<PyString>() && original_id.eq(&id)? {
            original = Some(expected);
        }
    }
    let expected =
        original.ok_or_else(|| PyValueError::new_err("independent original failure case missing"))?;
    valid(
        !expected.get_item("kind")?.eq("error")?
            || !expected
                .get_item("error_type_sha256")?
                .eq(target.get_item("failure")?.get_item("observation")?.get_item("error_type_sha256")?)?,
        "independent original case cannot retain the observed failure",
    )?;
    clean(value, canonical)
}

#[pyfunction]
fn repair_case<'p>(
    result: &Obj<'p>,
    target: &Obj<'p>,
    criteria: &Obj<'p>,
    id: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    const INCOMPLETE: &str = "isolated runtime repair comparison is incomplete";
    const BAD: &str = "isolated runtime repair evidence differs";
    valid(result.get_item("exit_code")?.eq(0)?, INCOMPLETE)?;
    for key in ["timed_out", "stdout_truncated", "stderr_truncated"] {
        valid(literal(&result.get_item(key)?, false), INCOMPLETE)?;
    }
    let v = result.py().import("json")?.call_method1("loads", (result.get_item("stdout")?,))?;
    valid(
        exact(&v, &["contract", "target_id", "criteria_sha256", "case_id", "outcome", "executed_sources"])?
            && v.get_item("contract")?.eq("EvaRuntimeRepairCaseResult/v1")?
            && v.get_item("target_id")?.eq(target.get_item("target_id")?)?
            && v.get_item("case_id")?.eq(id)?
            && v.get_item("criteria_sha256")?.eq(criteria)?
            && v.get_item("outcome")?.is_instance_of::<PyDict>()
            && v.get_item("executed_sources")?.is_instance_of::<PyDict>(),
        BAD,
    )?;
    let sources = target.get_item("sources")?;
    for key in v.get_item("executed_sources")?.try_iter()? {
        valid(sources.contains(key?)?, BAD)?;
    }
    Ok(v)
}

#[pyfunction]
fn repair_failure(target: &Obj<'_>, outcome: &Obj<'_>) -> PyResult<bool> {
    let observed = target.get_item("failure")?.get_item("observation")?;
    if !get(outcome, "kind")?.eq("error")?
        || !get(outcome, "error_type_sha256")?.eq(observed.get_item("error_type_sha256")?)?
    {
        return Ok(false);
    }
    let single = get(target, "contract")?.eq(V2)?;
    let frames = outcome.call_method1("get", ("frames", PyTuple::empty(outcome.py())))?;
    for frame in observed.get_item("frames")?.try_iter()? {
        let frame = frame?;
        let path = frame.get_item("path")?;
        if single
            && !target
                .get_item("sources")?
                .call_method1("get", (&path,))?
                .eq(frame.get_item("source_sha256")?)?
        {
            continue;
        }
        if frames.contains(record!(target.py(),"path"=>path,"function"=>frame.get_item("function")?))? {
            return Ok(true);
        }
    }
    Ok(false)
}

#[pyfunction]
fn repair_review<'p>(
    target: &Obj<'p>,
    candidate: &Obj<'p>,
    comparison: &Obj<'p>,
    review: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    const BAD: &str = "exact independent semantic repair review required";
    valid(
        exact(
            review,
            &[
                "contract",
                "target_id",
                "candidate_sha256",
                "comparison_sha256",
                "decision",
                "behavioral_reason",
                "findings",
            ],
        )? && review.get_item("contract")?.eq("EvaIndependentRuntimeRepairReview/v1")?
            && review.get_item("target_id")?.eq(target.get_item("target_id")?)?
            && review.get_item("candidate_sha256")?.eq(digest(candidate)?)?
            && review.get_item("comparison_sha256")?.eq(digest(comparison)?)?
            && matches!(review.get_item("decision")?.extract::<&str>().ok(), Some("accept" | "reject"))
            && bounded_text(&review.get_item("behavioral_reason")?, 8000)?
            && review.get_item("findings")?.is_instance_of::<PyList>()
            && review.get_item("findings")?.len()? <= 64,
        BAD,
    )?;
    for finding in review.get_item("findings")?.try_iter()? {
        valid(bounded_text(&finding?, 2000)?, BAD)?;
    }
    valid(
        !review.get_item("decision")?.eq("accept")?
            || comparison.get_item("state")?.eq("awaiting_independent_review")?,
        "independent review cannot accept a failed comparison",
    )?;
    copy(review)
}

#[pyfunction]
fn repair_assessment(job: &Obj<'_>, role: &str, meta: &Obj<'_>, target: &Obj<'_>) -> PyResult<()> {
    valid(
        !job.is_none() && get(meta, "target_id")?.eq(target)?,
        "independent assessment belongs to another repair target",
    )?;
    if role == "original_behavior_oracle" {
        valid(
            get(meta, "candidate_sha256")?.is_none() && get(meta, "comparison_sha256")?.is_none(),
            "original behavior assessment must be candidate-blind",
        )
    } else {
        valid(
            role == "independent_review"
                && get(meta, "candidate_sha256")?.eq(job.get_item("candidate_sha256")?)?
                && get(meta, "comparison_sha256")?.eq(get(job, "comparison_sha256")?)?,
            "independent review belongs to another snapshot",
        )
    }
}

#[pyfunction]
fn repair_criteria(target: &Obj<'_>, id: &Obj<'_>, criteria: &Obj<'_>) -> PyResult<()> {
    valid(
        exact(criteria, &["contract", "target_id", "original_failure_sha256", "oracle", "independent_work"])?
            && criteria.get_item("contract")?.eq("EvaIndependentRuntimeRepairCriteria/v1")?
            && criteria.get_item("target_id")?.eq(id)?
            && criteria
                .get_item("original_failure_sha256")?
                .eq(target.get_item("failure")?.get_item("incident_event_sha256")?)?,
        "independent repair criterion does not bind this failure",
    )
}

#[pyfunction]
fn repair_comparison<'p>(
    target: &Obj<'p>,
    id: &Obj<'p>,
    candidate: &Obj<'p>,
    independent: &Obj<'p>,
    raw: &Obj<'p>,
) -> PyResult<Map<'p>> {
    valid(
        get(independent, "contract")?.eq("EvaIndependentRepairWorkReceipt/v1")?
            && get(independent, "target_id")?.eq(id)?
            && get(independent, "role")?.eq("original_behavior_oracle")?
            && literal(&get(independent, "candidate_seen")?, false)
            && get(independent, "oracle_sha256")?.eq(hash_bytes(raw)?)?
            && literal(&get(independent, "source_verified")?, true)
            && literal(&get(independent, "work_succeeded")?, true)
            && literal(&get(independent, "usage_measured")?, true),
        "separate original behavior work was not confirmed",
    )?;
    Ok(record!(target.py(),"contract"=>"EvaRuntimeRepairComparison/v1","target_id"=>id,
        "candidate_sha256"=>digest(candidate)?,"criteria_sha256"=>target.get_item("criteria")?.get_item("sha256")?,
        "services"=>PyDict::new(target.py()),"installed"=>false,"semantic_improvement_verified"=>false,
        "expected_outcomes_outside_candidate"=>true))
}

#[pyfunction]
fn repair_sources<'p>(target: &Obj<'p>, candidate: &Obj<'p>, proposed: bool) -> PyResult<Obj<'p>> {
    let sources = target.get_item("sources")?.call_method0("copy")?;
    if proposed {
        for entry in candidate.get_item("files")?.try_iter()? {
            let entry = entry?;
            sources.set_item(entry.get_item("path")?, entry.get_item("candidate_sha256")?)?;
        }
    }
    Ok(sources)
}

fn matched(outcome: &Obj<'_>, raw: &Obj<'_>, expected: &Obj<'_>) -> PyResult<bool> {
    if get(outcome, "kind")?.eq("error")? && outcome.contains("frames")? {
        let short = outcome.call_method0("copy")?;
        short.del_item("frames")?;
        digest(&short)?.eq(expected)
    } else {
        raw.eq(expected)
    }
}

#[pyfunction]
fn repair_matches(outcome: &Obj<'_>, expected: &Obj<'_>) -> PyResult<bool> {
    matched(outcome, &digest(outcome)?, &digest(expected)?)
}

// Same evidence comparison before installation and during installed-image
// verification. Expected values are compared here, never mounted in a worker.
#[pyfunction]
fn repair_leg<'p>(
    target: &Obj<'p>,
    candidate: &Obj<'p>,
    oracle: &Obj<'p>,
    results: &Obj<'p>,
    proposed: bool,
    installed: bool,
) -> PyResult<(Map<'p>, bool)> {
    let py = target.py();
    let cases = oracle.get_item("cases")?;
    valid(results.len()? == cases.len()?, "isolated runtime repair comparison is incomplete")?;
    let rows = PyList::empty(py);
    let mut executed = HashSet::new();
    let mut passed = true;
    for (i, case) in cases.try_iter()?.enumerate() {
        let case = case?;
        let result = results.get_item(i)?;
        let outcome = result.get_item("outcome")?;
        let id = case.get_item("id")?;
        valid(result.get_item("case_id")?.eq(&id)?, "isolated runtime repair evidence differs")?;
        let sources = result.get_item("executed_sources")?;
        for key in sources.try_iter()? {
            executed.insert(key?.extract::<String>()?);
        }
        let original = id.eq(oracle.get_item("original_case_id")?)?;
        let reproduced = repair_failure(target, &outcome)?;
        let raw = digest(&outcome)?;
        let expected = digest(&case.get_item("expected")?)?;
        let matched = matched(&outcome, &raw, &expected)?;
        let success = if original && !proposed { reproduced } else { matched };
        let row = record!(py,"passed"=>success,"outcome_sha256"=>raw);
        if installed {
            row.set_item("case_id", id)?;
        } else {
            row.set_item("id", id)?;
            row.set_item("original_failure", original)?;
            row.set_item("original_error_reproduced", reproduced)?;
            row.set_item("expected_outcome_matched", matched)?;
            row.set_item("expected_sha256", expected)?;
            row.set_item("executed_sources", sources)?;
        }
        passed &= success;
        rows.append(row)?;
    }
    let mut covered = true;
    for file in candidate.get_item("files")?.try_iter()? {
        covered &= executed.contains(file?.get_item("path")?.extract::<&str>()?);
    }
    Ok((record!(py,"cases"=>rows,"changed_sources_executed"=>covered), passed && covered))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(
        m,
        repair_binding,
        repair_roles,
        repair_installation,
        repair_scope,
        repair_candidate,
        repair_oracle,
        repair_case,
        repair_failure,
        repair_review,
        repair_assessment,
        repair_criteria,
        repair_comparison,
        repair_sources,
        repair_leg,
        repair_matches
    );
    Ok(())
}
