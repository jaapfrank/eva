//! Fixed independent review and its physical resource ledger. All file writes,
//! locks, assessors and provider I/O stay with the host.
use crate::Obj;
use pyo3::exceptions::{PyKeyError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyFloat, PyInt, PyList, PySet, PyString};

type Map<'p> = Bound<'p, PyDict>;
const REVIEW: &str = "eva.operations.component_final_assessment";
const WAIT: &str = "awaiting_independent_answer_assessment";
const NEEDS: &str = "needs_independent_answer_assessment";
const REPORT: &str = "EvaSelectedComponentFinalAssessment/v1";
macro_rules! map {
    ($py:expr, $($k:expr => $v:expr),+ $(,)?)=>{{
        let d=PyDict::new($py);
        $(d.set_item($k,$v)?;)+
        d
    }}
}
fn get<'p>(d: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    if let Ok(o) = d.cast_exact::<PyDict>() {
        return Ok(o.get_item(key)?.unwrap_or_else(|| d.py().None().into_bound(d.py())));
    }
    d.call_method1("get", (key,))
}
fn subset<'p>(d: &Obj<'p>, keys: &[&str]) -> PyResult<Map<'p>> {
    let out = PyDict::new(d.py());
    for key in keys {
        out.set_item(*key, d.get_item(*key)?)?
    }
    Ok(out)
}
fn invalid<T>(msg: &'static str) -> PyResult<T> {
    Err(PyValueError::new_err(msg))
}
fn digest<'p>(v: &Obj<'p>) -> PyResult<Obj<'p>> {
    let module = v.py().import(REVIEW)?;
    module.call_method1("digest", (module.call_method1("canonical", (v,))?,))
}
fn hash(v: &Obj<'_>) -> bool {
    v.extract::<String>()
        .is_ok_and(|s| s.len() == 64 && s.bytes().all(|b| b.is_ascii_digit() || matches!(b, b'a'..=b'f')))
}
fn reason(decision: &str) -> Option<&'static str> {
    match decision {
        "accept" => Some("independent_criteria_passed"),
        "reject" => Some("independent_criteria_not_met"),
        NEEDS => Some("independent_answer_evidence_required"),
        _ => None,
    }
}

// Whitelist exact JSON integer counters (never bool). Preserve Decimal's
// round-half-even conversion for legacy elapsed times right at a tie.
#[pyfunction]
fn assessment_public<'p>(result: &Obj<'p>, package: &Obj<'p>) -> PyResult<Map<'p>> {
    let py = result.py();
    let decision = result.get_item("decision")?.extract::<String>()?;
    let why = reason(&decision).ok_or_else(|| PyKeyError::new_err(decision.clone()))?;
    let out = map!(py,"contract"=>"EvaIndependentComponentFinalDecision/v1","decision"=>&decision,
        "reason"=>why,"candidate_sha256"=>package.get_item("candidate_sha256")?,
        "baseline_sha256"=>package.get_item("baseline_sha256")?,
        "semantic_improvement_verified"=>decision=="accept","answer_assessment_required"=>decision==NEEDS);
    for key in [
        "hard_failures",
        "included_references",
        "context_bytes",
        "input_tokens",
        "output_tokens",
        "median_microseconds",
        "median_seconds",
    ] {
        let values = get(result, key)?;
        if !values.is_instance_of::<PyDict>() {
            continue;
        }
        let metric = PyDict::new(py);
        let seconds = key == "median_seconds";
        for leg in ["baseline", "candidate"] {
            let value = get(&values, leg)?;
            if seconds {
                if value.is_exact_instance_of::<PyInt>()
                    || (value.is_exact_instance_of::<PyFloat>() && value.extract::<f64>()?.is_finite())
                {
                    let time = py.import("decimal")?.call_method1("Decimal", (value.str()?,))?;
                    let rounded =
                        time.call_method1("__mul__", (1_000_000,))?.call_method0("to_integral_value")?;
                    metric.set_item(leg, rounded.call_method0("__int__")?)?
                }
            } else if value.is_exact_instance_of::<PyInt>() {
                metric.set_item(leg, value)?
            }
        }
        out.set_item(if seconds { "median_microseconds" } else { key }, metric)?
    }
    for key in [
        "case_count",
        "static_failure_count",
        "relevance_regressions",
        "required_references",
        "newly_answerable_questions",
        "answer_calls",
        "correctness_regressions",
        "new_direct_answer_wins",
        "model_calls_performed_by_scorer",
    ] {
        let value = get(result, key)?;
        if value.is_exact_instance_of::<PyInt>() {
            out.set_item(key, value)?
        }
    }
    for key in [
        "answer_stage_eligible",
        "answer_quality_observed",
        "latency_gate_passed",
        "token_reduction_branch_passed",
    ] {
        let value = get(result, key)?;
        if value.is_none() || value.is_exact_instance_of::<PyBool>() {
            out.set_item(key, value)?
        }
    }
    let binding = result.call_method1("get", ("binding", PyDict::new(py)))?;
    let hashes = PyDict::new(py);
    for key in [
        "registration_sha256",
        "criteria_sha256",
        "dataset_sha256",
        "runner_sha256",
        "scorer_sha256",
        "baseline_sha256",
        "candidate_sha256",
        "isolated_report_sha256",
    ] {
        let v = get(&binding, key)?;
        if hash(&v) {
            hashes.set_item(key, v)?
        }
    }
    out.set_item("binding", hashes)?;
    Ok(out)
}

#[pyfunction]
fn assessment_selected<'p>(package: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = package.py();
    const BAD: &str = "selected release package binding differs";
    if !package.is_instance_of::<PyDict>()
        || get(package, "contract")?.ne("EvaComponentReleaseCandidate/v1")?
        || get(package, "state")?.ne("awaiting_measured_gain_review")?
        || !get(package, "installed")?.is(PyBool::new(py, false))
    {
        return invalid(BAD);
    }
    let base = package.cast::<PyDict>()?.copy()?;
    base.call_method1("pop", ("candidate_package_sha256", py.None()))?;
    let content = get(package, "candidate_content")?;
    let module = py.import(REVIEW)?;
    if get(package, "candidate_package_sha256")?.ne(digest(&base)?)?
        || !content.is_instance_of::<PyString>()
        || module
            .call_method1("digest", (content.call_method0("encode")?,))?
            .ne(get(package, "candidate_sha256")?)?
        || digest(&get(package, "evaluation")?)?.ne(get(package, "evaluation_sha256")?)?
    {
        return invalid(BAD);
    }
    let choice = base.call_method1("pop", ("development_selection", PyDict::new(py)))?;
    let signature = base.call_method1("pop", ("development_selection_sha256", py.None()))?;
    if signature.ne(digest(&choice)?)?
        || py
            .import("eva.application.component_improvements")?
            .call_method1("bind_selected_release", (base, choice))?
            .ne(package)?
    {
        return invalid("selected release differs from development choice");
    }
    let kw = PyDict::new(py);
    if package.contains("source_target")? {
        kw.set_item("baseline_source", get(package, "baseline_content")?)?;
        kw.set_item("source_target", package.get_item("source_target")?)?
    }
    module.call_method(
        "CandidateRequest",
        (package.get_item("path")?, package.get_item("baseline_sha256")?, content),
        Some(&kw),
    )?;
    Ok(package.clone())
}

fn config_hash<'p>(config: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    config.get_item(key)?.get_item("sha256")
}

#[pyfunction]
fn assessment_report<'p>(
    host: &Obj<'p>,
    package: &Obj<'p>,
    report: &Obj<'p>,
    retained: bool,
) -> PyResult<()> {
    let py = host.py();
    let cfg = host.getattr("config")?;
    let target = get(package, "source_target")?;
    if get(report, "source_target")?.ne(&target)? {
        return invalid("independent report source target differs");
    }
    if !target.is_none() {
        let eval = host.getattr("evaluator")?.getattr("config")?;
        let command = py.import("json")?.call_method(
            "dumps",
            (eval.getattr("command")?,),
            Some(&map!(py,"separators"=>(",",":"))),
        )?;
        if get(report, "relative_path")?.ne(package.get_item("path")?)?
            || get(report, "baseline_sha256")?.ne(package.get_item("baseline_sha256")?)?
            || get(report, "candidate_sha256")?.ne(package.get_item("candidate_sha256")?)?
            || get(report, "image_id")?.ne(eval.getattr("image")?)?
            || get(report, "command_sha256")?
                .ne(py.import(REVIEW)?.call_method1("digest", (command.call_method0("encode")?,))?)?
        {
            return invalid("independent report saved source binding differs");
        }
    } else if retained {
        return Ok(());
    }
    let bindings = PyDict::new(py);
    for (name, item) in cfg.get_item("bindings")?.cast::<PyDict>()?.iter() {
        bindings.set_item(name, item.get_item("sha256")?)?
    }
    let proof = map!(py,"registration_sha256"=>config_hash(&cfg,"registration")?,
        "scorer_sha256"=>config_hash(&cfg,"scorer")?,"bindings"=>bindings,
        "image_id"=>report.get_item("image_id")?,"command_sha256"=>report.get_item("command_sha256")?);
    let source = get(&cfg, "source_target")?;
    if !source.is_none() {
        proof.set_item("source_target_sha256", digest(&source)?)?
    }
    if retained {
        if get(report, "final_assessment_binding")?.ne(&proof)? {
            return invalid("retained independent saved assessment binding changed");
        }
    } else {
        report.set_item("final_assessment_binding", proof)?
    }
    Ok(())
}

#[pyfunction]
fn assessment_decision<'p>(
    cfg: &Obj<'p>,
    package: &Obj<'p>,
    report: &Obj<'p>,
    result: &Obj<'p>,
) -> PyResult<Map<'p>> {
    const BAD: &str = "independent semantic decision binding differs";
    if !result.is_instance_of::<PyDict>() {
        return invalid(BAD);
    }
    let py = result.py();
    let binding = get(result, "binding")?;
    let decision = get(result, "decision")?.extract::<String>().unwrap_or_default();
    let registration = config_hash(cfg, "registration")?;
    if reason(&decision).is_none()
        || !binding.is_instance_of::<PyDict>()
        || get(&binding, "candidate_sha256")?.ne(package.get_item("candidate_sha256")?)?
        || get(&binding, "baseline_sha256")?.ne(package.get_item("baseline_sha256")?)?
        || get(&binding, "registration_sha256")?.ne(&registration)?
        || get(&binding, "isolated_report_sha256")?.ne(digest(report)?)?
        || (decision == "accept"
            && !get(result, "semantic_improvement_verified")?.is(PyBool::new(py, true)))
    {
        return invalid(BAD);
    }
    let public = assessment_public(result, package)?;
    public.set_item("candidate_package_sha256", package.get_item("candidate_package_sha256")?)?;
    public.set_item("reviewer_identity", format!("host-final-assessment:{registration}"))?;
    public.as_any().get_item("binding")?.set_item("scorer_sha256", config_hash(cfg, "scorer")?)?;
    Ok(public)
}

fn consumed(queue: &Obj<'_>, protocol: &Obj<'_>) -> PyResult<bool> {
    let id = protocol.get_item("registration_sha256")?;
    for (_, job) in queue.getattr("jobs")?.cast::<PyDict>()?.iter() {
        if job.get_item("protocol_sha256")?.eq(&id)? {
            return Ok(true);
        }
    }
    Ok(false)
}

// A frozen registration, never the active path alone, identifies the assessor.
#[pyfunction]
fn assessment_round<'p>(queue: &Obj<'p>, job: &Obj<'p>) -> PyResult<(Obj<'p>, Obj<'p>, Obj<'p>)> {
    let path = job.get_item("path")?;
    let id = job.get_item("protocol_sha256")?;
    let current = queue.getattr("protocols")?.call_method1("get", (&path, PyDict::new(queue.py())))?;
    if get(&current, "registration_sha256")?.eq(&id)? {
        return Ok((current, queue.getattr("assessors")?.get_item(path)?, queue.getattr("publisher")?));
    }
    let saved = queue.getattr("retained_rounds")?.call_method1("get", (&id,))?;
    if saved.is_none() || saved.get_item("path")?.ne(path)? {
        return invalid("queued independent protocol changed");
    }
    Ok((
        saved.get_item("protocol")?,
        queue.getattr("retained_assessors")?.get_item(&id)?,
        queue.getattr("retained_publishers")?.get_item(id)?,
    ))
}

#[pyfunction]
fn assessment_status<'p>(queue: &Obj<'p>, path: &Obj<'p>, scope: &Obj<'p>) -> PyResult<Map<'p>> {
    let protocol = queue.getattr("protocols")?.call_method1("get", (path,))?;
    if scope.ne(queue.getattr("scope")?)? || protocol.is_none() {
        return invalid("final round is unavailable");
    }
    let target = get(&protocol, "source_target")?;
    let state = if consumed(queue, &protocol)? { "consumed" } else { "available" };
    Ok(map!(queue.py(),"contract"=>"EvaComponentImprovementRound/v1","path"=>path,
        "scope_sha256"=>scope,"registration_sha256"=>protocol.get_item("registration_sha256")?,
        "baseline_sha256"=>protocol.get_item("baseline_sha256")?,
        "source_target_sha256"=>if target.is_none(){None}else{Some(digest(&target)?)},
        "state"=>state,"independent_final"=>true,"installed"=>false))
}

#[pyfunction]
fn assessment_package<'p>(queue: &Obj<'p>, package: &Obj<'p>, job: &Obj<'p>) -> PyResult<Obj<'p>> {
    let path = package.get_item("path")?;
    let (protocol, assessor) = if job.is_none() {
        let protocol = queue.getattr("protocols")?.call_method1("get", (&path,))?;
        if !protocol.is_truthy()? {
            return invalid("no frozen final protocol for this baseline");
        }
        (protocol, queue.getattr("assessors")?.get_item(&path)?)
    } else {
        let (protocol, assessor, _) = assessment_round(queue, job)?;
        if job.get_item("protocol_sha256")?.ne(get(&protocol, "registration_sha256")?)?
            || path.ne(job.get_item("path")?)?
            || package.get_item("candidate_package_sha256")?.ne(job.get_item("review_id")?)?
        {
            return invalid("queued independent protocol changed");
        }
        (protocol, assessor)
    };
    assessment_selected(package)?;
    if !protocol.is_truthy()?
        || get(&protocol, "baseline_sha256")?.ne(package.get_item("baseline_sha256")?)?
    {
        return invalid("no frozen final protocol for this baseline");
    }
    if get(&protocol, "source_target")?.ne(get(package, "source_target")?)? {
        return invalid("selected source differs from frozen final target");
    }
    queue.py().import(REVIEW)?.call_method1("_assessor_protocol", (assessor, &protocol))?;
    if job.is_none() && consumed(queue, &protocol)? {
        return invalid("final experiment already consumed; no optimizer feedback");
    }
    Ok(protocol)
}

#[pyfunction]
fn assessment_result<'p>(job: &Obj<'p>, applications: &Obj<'p>) -> PyResult<Map<'p>> {
    let out = subset(job, &["review_id", "request_id", "task_id", "state"])?;
    out.set_item("installed", false)?;
    out.set_item("independent_final", true)?;
    if job.contains("public")? {
        let public = job.get_item("public")?;
        if public.contains("decision")?
            && public.contains("candidate_sha256")?
            && public.contains("baseline_sha256")?
        {
            out.set_item("assessment", assessment_public(&public, &public)?)?
        } else {
            out.set_item("assessment", public)?
        }
    }
    if job.contains("reason")? {
        out.set_item("reason", job.get_item("reason")?)?
    }
    let id = job.get_item("review_id")?;
    let state = job.get_item("state")?;
    let unconfirmed = state.eq("unconfirmed")?;
    if state.eq("application_requested")?
        || (unconfirmed
            && applications.hasattr("releases")?
            && applications.getattr("releases")?.contains(&id)?)
    {
        let application = applications.call_method1("review_status", (id,))?;
        out.set_item("installed", application.get_item("installed")?)?;
        out.set_item("application", application)?;
        if unconfirmed {
            out.set_item("final_assessment_state", "unconfirmed")?
        }
    }
    Ok(out)
}

#[pyfunction]
fn assessment_receipt(queue: &Obj<'_>, job: &Obj<'_>, filename: &str) -> PyResult<bool> {
    let module = queue.py().import(REVIEW)?;
    const BAD: &str = "final receipt differs";
    if get(job, "contract")?.ne(REPORT)?
        || format!("{}.json", module.call_method1("_identifier", (get(job, "review_id")?,))?) != filename
        || get(job, "scope_sha256")?.ne(queue.getattr("scope")?)?
    {
        return invalid(BAD);
    }
    let interrupted = match get(job, "state")?.extract::<String>().unwrap_or_default().as_str() {
        "assessing" | "publishing" | "answer_assessing" => true,
        "queued"
        | "waiting"
        | "rejected"
        | WAIT
        | "cancelled"
        | "unconfirmed"
        | "application_requested" => false,
        _ => return invalid(BAD),
    };
    module.call_method1("_identifier", (job.get_item("request_id")?,))?;
    queue.getattr("applications")?.call_method1("_task", (job.get_item("task_id")?,))?;
    queue.call_method1("_queued_package", (job,))?;
    if interrupted {
        job.set_item("state", "unconfirmed")?;
        job.set_item("reason", "assessment_interrupted_after_dispatch")?
    }
    Ok(interrupted)
}

#[pyfunction]
fn assessment_dispatch<'p>(queue: &Obj<'p>, binding: &Obj<'p>) -> PyResult<Obj<'p>> {
    let job = queue.getattr("jobs")?.call_method1("get", (binding.get_item("review_id")?,))?;
    if queue.getattr("closed")?.is_truthy()?
        || job.is_none()
        || job.get_item("state")?.ne("answer_assessing")?
        || job.get_item("task_id")?.ne(binding.get_item("task_id")?)?
        || job.get_item("protocol_sha256")?.ne(binding.get_item("registration_sha256")?)?
    {
        return invalid("independent answer job is not dispatching");
    }
    queue.call_method1("_queued_package", (&job,))?;
    Ok(assessment_round(queue, &job)?.1)
}

// The caller holds the queue condition and checkpoints before all effects.
#[pyfunction]
fn assessment_advance(job: &Obj<'_>, ready: &Obj<'_>, result: &Obj<'_>) -> PyResult<()> {
    let state = if ready.eq("cancelled")? {
        job.set_item("reason", "originating_task_stopped")?;
        "cancelled"
    } else if !result.is_none() {
        match result.get_item("decision")?.extract::<String>()?.as_str() {
            "reject" => "rejected",
            NEEDS => WAIT,
            "accept" => "publishing",
            _ => return invalid("independent semantic decision binding differs"),
        }
    } else {
        match (ready.eq("ready")?, job.get_item("state")?.eq(WAIT)?) {
            (true, true) => "answer_assessing",
            (true, false) => "assessing",
            (false, true) => WAIT,
            (false, false) => "waiting",
        }
    };
    if !result.is_none() {
        job.set_item("public", result.get_item("public")?)?
    }
    job.set_item("state", state)
}

// Private evaluator accounting. The producer also runs as __main__ in an
// isolated transient process, so the error class is supplied by its caller.
fn fail<T>(error: &Obj<'_>, msg: &str) -> PyResult<T> {
    Err(PyErr::from_value(error.call1((msg,))?))
}
fn literal(v: &Obj<'_>, value: bool) -> bool {
    v.is(PyBool::new(v.py(), value))
}
fn text(v: &Obj<'_>) -> PyResult<bool> {
    Ok(v.is_instance_of::<PyString>() && v.is_truthy()?)
}
fn positive(v: &Obj<'_>) -> PyResult<bool> {
    Ok(v.is_exact_instance_of::<PyInt>() && v.gt(0)?)
}
const LIMITS: [&str; 4] =
    ["total_provider_attempts", "case_provider_attempts", "total_tokens", "total_tool_calls"];
#[pyfunction]
fn assessment_policy(policy: &Obj<'_>, error: &Obj<'_>) -> PyResult<()> {
    for key in LIMITS {
        if !positive(&get(policy, key)?)? {
            return fail(error, "invalid registered work resource binding");
        }
    }
    if get(policy, "retry_attempts")?.ne(0)? {
        return fail(error, "retry is not admitted");
    }
    Ok(())
}

#[pyfunction]
fn assessment_case(policy: &Obj<'_>, id: &Obj<'_>, error: &Obj<'_>) -> PyResult<()> {
    let key = format!("{}:{}:{}", get(id, "leg")?, get(id, "stage")?, get(id, "case_id")?);
    let binding = id.cast::<PyDict>()?.copy()?;
    binding.call_method1("pop", ("source_sha256", id.py().None()))?;
    let cases = policy.call_method1("get", ("case_bindings", PyDict::new(id.py())))?;
    if get(&cases, &key)?.ne(&binding)? {
        return fail(error, "task/session/ingress identities are not host-prebound");
    }
    if id.get_item("scope_sha256")?.ne(policy.get_item("scope_sha256")?)? {
        return fail(error, "case scope differs");
    }
    Ok(())
}

#[pyfunction]
fn assessment_authority<'p>(
    evidence: &Obj<'p>,
    id: &Obj<'p>,
    kind: &str,
    error: &Obj<'p>,
) -> PyResult<Map<'p>> {
    if !evidence.is_instance_of::<PyDict>()
        || !literal(&get(evidence, "authorization_current")?, true)
        || !literal(&get(evidence, "source_scope_valid")?, true)
        || !literal(&get(evidence, "stop_respected")?, true)
    {
        return fail(error, "original scoped authority unconfirmed");
    }
    let record = map!(id.py(),"identity"=>id.cast::<PyDict>()?.copy()?,"kind"=>kind);
    record.call_method1("update", (evidence,))?;
    Ok(record)
}

// One pass over recorded attempts. Unknown usage blocks every later dispatch,
// but never the original cleanup. Even a measured overrun must be persisted.
#[derive(Default)]
struct Attempts<'p> {
    total: u128,
    count: usize,
    case: usize,
    matched: Option<Obj<'p>>,
    duplicate: bool,
}
fn attempts<'p>(
    state: &Obj<'p>,
    case: Option<&Obj<'p>>,
    request: Option<&Obj<'p>>,
    unknown: Option<&str>,
    error: &Obj<'p>,
) -> PyResult<Attempts<'p>> {
    let mut a = Attempts::default();
    let own = case
        .map(|id| -> PyResult<_> { Ok((id.get_item("source_sha256")?, id.get_item("case_id")?)) })
        .transpose()?;
    for row in state.get_item("requests")?.try_iter()? {
        let row = row?;
        a.count += 1;
        let usage = row.get_item("usage")?;
        if usage.is_none() {
            if let Some(msg) = unknown {
                return fail(error, msg);
            }
        } else {
            a.total = a.total.saturating_add(usage.get_item("total_tokens")?.extract::<u128>()?);
        }
        if let Some((source, id)) = &own {
            let ident = row.get_item("identity")?;
            if ident.get_item("source_sha256")?.eq(source)? && ident.get_item("case_id")?.eq(id)? {
                a.case += 1
            }
        }
        if let Some(request) = request {
            if row.get_item("request_id")?.eq(request)? {
                a.duplicate = a.matched.replace(row).is_some()
            }
        }
    }
    Ok(a)
}
#[pyfunction]
fn assessment_rankable(state: &Obj<'_>, policy: &Obj<'_>, error: &Obj<'_>) -> PyResult<()> {
    let items = attempts(state, None, None, Some("unknown attempt prevents rankable sealing"), error)?;
    for item in state.get_item("cleanup_reservations")?.try_iter()? {
        let phase = item?.get_item("phase")?;
        if phase.ne("finalized")? && phase.ne("not_started")? {
            return fail(error, "original programming cleanup is not observed");
        }
    }
    if policy.get_item("total_tokens")?.lt(items.total)?
        || policy.get_item("total_provider_attempts")?.lt(items.count)?
        || policy.get_item("total_tool_calls")?.lt(state.get_item("tools")?.len()?)?
    {
        return fail(error, "measured shared overrun prevents rankable sealing");
    }
    Ok(())
}

fn includes(root: &Obj<'_>, literal: &Obj<'_>) -> PyResult<bool> {
    let mut todo = vec![root.clone()];
    while let Some(value) = todo.pop() {
        if value.is_instance_of::<PyString>() {
            if value.contains(literal)? {
                return Ok(true);
            }
        } else if let Ok(d) = value.cast::<PyDict>() {
            todo.extend(d.iter().map(|(_, v)| v))
        } else if let Ok(list) = value.cast::<PyList>() {
            todo.extend(list.iter())
        }
    }
    Ok(false)
}

#[pyfunction]
fn assessment_provider<'p>(
    context: &Obj<'p>,
    request: &Obj<'p>,
    body: &Obj<'p>,
    check: &Obj<'p>,
    error: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let py = context.py();
    let model = get(body, "model")?;
    let effort = get(&body.call_method1("get", ("reasoning", PyDict::new(py)))?, "effort")?;
    let role = if model.eq("gpt-6-sol")? && effort.eq("none")? {
        "contact"
    } else if model.eq("gpt-6-astra")? && effort.eq("medium")? {
        let helper = map!(py,"search_context_size"=>"low","type"=>"web_search");
        if get(body, "tools")?.eq(PyList::new(py, [helper])?)? {
            "helper"
        } else {
            "work"
        }
    } else {
        return fail(error, "unexpected native model role");
    };
    if !text(request)? {
        return fail(error, "physical request identity missing");
    }
    let projection = if check.is_none() {
        None
    } else {
        let selected = check.call0()?;
        let source = selected.get_item(0)?;
        if source.get_item("source_sha256")?.ne(context.get_item("source_sha256")?)? {
            return fail(error, "actual imported runner differs from selected report leg");
        }
        if role == "work" && !includes(body, &selected.get_item(1)?)? {
            return fail(error, "selected strategy missing from actual SDK request projection");
        }
        Some(source)
    };
    Ok(
        map!(py,"request_id"=>request,"identity"=>context.cast::<PyDict>()?.copy()?,"role"=>role,"model"=>model,
        "reasoning_effort"=>effort,"request_body"=>body,"runtime_projection"=>projection,"usage"=>py.None()),
    )
}

#[pyfunction]
fn assessment_reserve<'p>(
    state: &Obj<'p>,
    policy: &Obj<'p>,
    record: &Obj<'p>,
    error: &Obj<'p>,
) -> PyResult<()> {
    let case = record.get_item("identity")?;
    let id = record.get_item("request_id")?;
    let items = attempts(
        state,
        Some(&case),
        Some(&id),
        Some("unmeasured physical attempt; retry/continuation blocked"),
        error,
    )?;
    if items.matched.is_some() {
        return fail(error, "physical request identity replay");
    }
    if policy.get_item("total_provider_attempts")?.le(items.count)?
        || policy.get_item("case_provider_limits")?.get_item(case.get_item("case_id")?)?.le(items.case)?
    {
        return fail(error, "shared/case provider allowance exhausted");
    }
    if policy.get_item("total_tokens")?.le(items.total)? {
        return fail(error, "shared token allowance exhausted");
    }
    state.get_item("requests")?.call_method1("append", (record,))?;
    Ok(())
}

#[pyfunction]
fn assessment_usage<'p>(usage: &Obj<'p>, error: &Obj<'p>) -> PyResult<Map<'p>> {
    const BAD: &str = "terminal physical provider usage is incoherent";
    let out = PyDict::new(usage.py());
    for key in ["input_tokens", "output_tokens", "total_tokens"] {
        let n = usage.getattr(key)?;
        if !n.is_exact_instance_of::<PyInt>() || n.lt(0)? {
            return fail(error, BAD);
        }
        out.set_item(key, n)?
    }
    let x = out.as_any();
    if x.get_item("total_tokens")?
        .ne(x.get_item("input_tokens")?.call_method1("__add__", (x.get_item("output_tokens")?,))?)?
    {
        return fail(error, BAD);
    }
    Ok(out)
}

#[pyfunction]
fn assessment_complete<'p>(
    state: &Obj<'p>,
    policy: &Obj<'p>,
    request: &Obj<'p>,
    usage: &Obj<'p>,
    hosted: &Obj<'p>,
    error: &Obj<'p>,
) -> PyResult<bool> {
    let items = attempts(state, None, Some(request), None, error)?;
    const BAD: &str = "missing/duplicate physical completion";
    let Some(row) = items.matched else {
        return fail(error, BAD);
    };
    if items.duplicate || !row.get_item("usage")?.is_none() {
        return fail(error, BAD);
    }
    row.set_item("usage", usage)?;
    let tools = state.get_item("tools")?;
    let ids = PySet::empty(state.py())?;
    for id in hosted.try_iter()? {
        ids.add(id?)?
    }
    for id in ids.iter() {
        let tool =
            map!(state.py(),"identity"=>row.get_item("identity")?,"kind"=>"provider_hosted_tool","id"=>id);
        tools.call_method1("append", (tool,))?;
    }
    let total = items.total.saturating_add(usage.get_item("total_tokens")?.extract::<u128>()?);
    Ok(policy.get_item("total_tokens")?.lt(total)?
        || policy.get_item("total_tool_calls")?.lt(tools.len()?)?)
}

#[derive(Default)]
struct Cleanups<'p> {
    row: Option<Obj<'p>>,
    pending: u128,
    duplicate: bool,
}
fn cleanups<'p>(
    state: &Obj<'p>,
    context: &Obj<'_>,
    session: &Obj<'_>,
    budget: bool,
) -> PyResult<Cleanups<'p>> {
    let mut result = Cleanups::default();
    for row in state.get_item("cleanup_reservations")?.try_iter()? {
        let row = row?;
        if budget {
            result.pending = result.pending.saturating_add(row.get_item("remaining")?.extract::<u128>()?)
        }
        if row.get_item("identity")?.eq(context)? && row.get_item("session_key")?.eq(session)? {
            if result.row.is_none() {
                result.row = Some(row)
            } else {
                result.duplicate = true
            }
        }
    }
    Ok(result)
}
#[pyfunction]
fn assessment_tool<'p>(
    state: &Obj<'p>,
    policy: &Obj<'p>,
    context: &Obj<'p>,
    call: &Obj<'p>,
    kind: &Obj<'p>,
    session: &Obj<'p>,
    error: &Obj<'p>,
) -> PyResult<()> {
    let items =
        attempts(state, None, None, Some("unknown physical usage blocks subsequent tool dispatch"), error)?;
    if policy.get_item("total_tokens")?.le(items.total)? {
        return fail(error, "shared measured token stop threshold reached");
    }
    let reservations = cleanups(state, context, session, true)?;
    let tools = state.get_item("tools")?;
    // Two sends can already exist: interruption and runner-finally.
    let extra = if !session.is_none() && reservations.row.is_none() { 2 } else { 0 };
    let committed = reservations.pending.saturating_add(tools.len()? as u128 + extra);
    if policy.get_item("total_tool_calls")?.le(committed)? {
        return fail(error, "shared tool allowance exhausted");
    }
    let py = state.py();
    if !session.is_none() {
        if !text(session)? {
            return fail(error, "programming cleanup identity absent");
        }
        if let Some(row) = reservations.row {
            if row.get_item("phase")?.ne("reserved")? {
                return fail(error, "closed programming session cannot be restarted");
            }
        } else {
            let reservation = map!(py,"identity"=>context.cast::<PyDict>()?.copy()?,"session_key"=>session,
                "phase"=>"reserved","remaining"=>2,"dispatched"=>0);
            state.get_item("cleanup_reservations")?.call_method1("append", (reservation,))?;
        }
    }
    let item = map!(py,"identity"=>context.cast::<PyDict>()?.copy()?,"kind"=>kind,
        "id"=>call.getattr("call_id")?,"name"=>call.getattr("name")?);
    tools.call_method1("append", (item,))?;
    Ok(())
}

#[pyfunction]
fn assessment_close<'p>(
    state: &Obj<'p>,
    policy: &Obj<'p>,
    context: &Obj<'p>,
    session: &Obj<'p>,
    error: &Obj<'p>,
) -> PyResult<String> {
    const BAD: &str = "original cleanup reservation differs or was replayed";
    let items = cleanups(state, context, session, false)?;
    let Some(row) = items.row else {
        return fail(error, BAD);
    };
    let phase = row.get_item("phase")?;
    let remaining = row.get_item("remaining")?;
    if items.duplicate || (phase.ne("reserved")? && phase.ne("closing")?) || remaining.le(0)? {
        return fail(error, BAD);
    }
    let dispatched = row.get_item("dispatched")?.call_method1("__add__", (1,))?;
    row.set_item("phase", "closing")?;
    row.set_item("remaining", remaining.call_method1("__sub__", (1,))?)?;
    row.set_item("dispatched", &dispatched)?;
    let id = format!("native-close:{session}:{dispatched}");
    let tools = state.get_item("tools")?;
    let entry = map!(state.py(),"identity"=>context.cast::<PyDict>()?.copy()?,"kind"=>"native_cleanup","id"=>&id,"name"=>"close");
    tools.call_method1("append", (entry,))?;
    if policy.get_item("total_tool_calls")?.lt(tools.len()?)? {
        return fail(error, "reserved cleanup capacity was exceeded");
    }
    Ok(id)
}

#[pyfunction]
fn assessment_finally(
    state: &Obj<'_>,
    context: &Obj<'_>,
    session: &Obj<'_>,
    started: bool,
    error: &Obj<'_>,
) -> PyResult<()> {
    let items = cleanups(state, context, session, false)?;
    const BAD: &str = "started programming lacks original cleanup dispatch";
    let Some(row) = items.row else {
        return if started { fail(error, BAD) } else { Ok(()) };
    };
    if started {
        if items.duplicate || row.get_item("phase")?.ne("closing")? {
            return fail(error, BAD);
        }
    } else if row.get_item("phase")?.ne("reserved")? {
        return fail(error, "cleanup receipt conflicts with original no-start state");
    }
    row.set_item("phase", if started { "finalized" } else { "not_started" })?;
    row.set_item("remaining", 0)
}

fn fields(value: &Obj<'_>, keys: &[&str], optional: &[&str], error: &Obj<'_>) -> PyResult<()> {
    const BAD: &str = "registered producer fields differ";
    if !value.is_instance_of::<PyDict>() {
        return fail(error, BAD);
    }
    for key in keys {
        if !value.contains(*key)? {
            return fail(error, BAD);
        }
    }
    let mut count = keys.len();
    for key in optional {
        if value.contains(*key)? {
            count += 1
        }
    }
    if value.len()? != count {
        return fail(error, BAD);
    }
    Ok(())
}
#[pyfunction]
fn assessment_limits(
    settings: &Obj<'_>,
    assessment: &Obj<'_>,
    settings_check: &Obj<'_>,
    checksum: &Obj<'_>,
    error: &Obj<'_>,
) -> PyResult<()> {
    fields(
        settings,
        &[
            "contract",
            "runtime",
            "inputs_file",
            "inputs_sha256",
            "output_root",
            "accounting_root",
            "workspace_root",
            "receipt_root",
            "procedure_execution",
            "limits",
            "parent_deadline",
            "resources_file",
            "resources_sha256",
            "case_deadline_seconds",
        ],
        &["parent_bindings", "runtime_admission_sha256"],
        error,
    )?;
    if settings.get_item("contract")?.ne("EvaNativeComponentWorkProducerSettings/v1")? {
        return fail(error, "producer settings contract differs");
    }
    if settings.contains("runtime_admission_sha256")?
        && !hash(&settings.get_item("runtime_admission_sha256")?)
    {
        return fail(error, "fixed runtime admission hash required");
    }
    if settings.contains("parent_bindings")? {
        let parent = settings.get_item("parent_bindings")?;
        fields(&parent, &["task_id", "spec_sha256", "source_ingress_sha256"], &[], error)?;
        if !text(&parent.get_item("task_id")?)?
            || !hash(&parent.get_item("spec_sha256")?)
            || !hash(&parent.get_item("source_ingress_sha256")?)
        {
            return fail(error, "host-issued original parent binding required");
        }
    }
    let runtime = settings.get_item("runtime")?;
    fields(
        &runtime,
        &[
            "core_container",
            "image_id",
            "configuration_sha256",
            "source_hashes",
            "release",
            "capability_ids",
            "model_profile_id",
            "actor",
            "client_file",
            "client_sha256",
        ],
        &[],
        error,
    )?;
    let actor = runtime.get_item("actor")?;
    let ids = ["tenant_id", "installation_id", "principal_id", "principal_binding_id"];
    fields(&actor, &ids, &[], error)?;
    let uuid = settings.py().import("uuid")?.getattr("UUID")?;
    for key in ids {
        let value = actor.get_item(key)?;
        if !text(&value)? || value.len()? > 200 {
            return fail(error, "fixed scoped evaluation actor required");
        }
        if key.starts_with("principal") && uuid.call1((&value,))?.str()?.as_any().ne(&value)? {
            return fail(error, "canonical private actor required");
        }
    }
    settings_check.call1((runtime, settings.get_item("inputs_sha256")?, error))?;
    let config = assessment.get_item("work_evidence")?;
    if config.get_item("scope_sha256")?.ne(checksum.call1((subset(&actor, &ids[..3])?,))?)? {
        return fail(error, "evaluation scope differs from host assessment");
    }
    let limits = settings.get_item("limits")?;
    fields(
        &limits,
        &[
            "total_provider_attempts",
            "case_provider_attempts",
            "total_tokens",
            "total_tool_calls",
            "retry_attempts",
        ],
        &[],
        error,
    )?;
    let retries = limits.get_item("retry_attempts")?;
    if !retries.is_exact_instance_of::<PyInt>() || retries.ne(0)? {
        return fail(error, "retry is not admitted");
    }
    for key in LIMITS {
        if !positive(&limits.get_item(key)?)? {
            return fail(error, "fixed positive evaluation limits required");
        }
    }
    let admitted = config.get_item("limits")?;
    let per_case = admitted.get_item("per_case")?;
    if limits.get_item("total_provider_attempts")?.gt(admitted.get_item("total_provider_attempts")?)?
        || limits.get_item("case_provider_attempts")?.gt(per_case
            .get_item("contact_attempts")?
            .call_method1("__add__", (per_case.get_item("worker_and_helper_attempts")?,))?)?
        || limits.get_item("total_tokens")?.gt(admitted
            .get_item("total_input_tokens")?
            .call_method1("__add__", (admitted.get_item("total_output_tokens")?,))?)?
    {
        return fail(error, "producer budget exceeds assessment admission");
    }
    Ok(())
}

#[pyfunction]
fn assessment_resources<'p>(resource: &Obj<'p>, durations: &Obj<'p>, error: &Obj<'p>) -> PyResult<Map<'p>> {
    let limits = resource.get_item("provider_attempts")?;
    let duration = resource.get_item("duration")?;
    let pairs = PyDict::new(resource.py());
    for name in ["simple", "multistep"] {
        let count = limits.get_item(format!("{name}_per_episode_including_contact_helpers"))?;
        let seconds = duration.get_item(format!("per_{name}_work_ceiling_seconds"))?;
        if !positive(&count)? || !positive(&seconds)? || pairs.contains(&count)? {
            return fail(error, "fixed registered resource durations invalid");
        }
        pairs.set_item(count, seconds)?;
    }
    if !durations.is_none() {
        const BAD: &str = "fixed registered case durations required";
        if !durations.is_instance_of::<PyDict>() || !durations.is_truthy()? {
            return fail(error, BAD);
        }
        let allowed = pairs.values();
        for (case, seconds) in durations.cast::<PyDict>()?.iter() {
            if !text(&case)? || !seconds.is_exact_instance_of::<PyInt>() || !allowed.contains(&seconds)? {
                return fail(error, BAD);
            }
        }
    }
    Ok(pairs)
}

#[pyfunction]
fn assessment_inputs(inputs: &Obj<'_>, config: &Obj<'_>, error: &Obj<'_>) -> PyResult<()> {
    fields(
        inputs,
        &["contract", "stage", "registration_sha256", "case_set_sha256", "scope_sha256", "cases"],
        &[],
        error,
    )?;
    let stage = inputs.get_item("stage")?;
    const BAD: &str = "development input registration differs";
    if inputs.get_item("contract")?.ne("EvaRegisteredComponentWorkInputs/v1")?
        || (stage.ne("development")? && stage.ne("independent_final")?)
    {
        return fail(error, BAD);
    }
    for key in ["registration_sha256", "case_set_sha256", "scope_sha256"] {
        if inputs.get_item(key)?.ne(config.get_item(key)?)? {
            return fail(error, BAD);
        }
    }
    Ok(())
}
fn fixtures(case: &Obj<'_>, canonical: &Obj<'_>, error: &Obj<'_>) -> PyResult<()> {
    let files = case.get_item("fixture_files")?;
    if !files.is_instance_of::<PyDict>() || files.len()? > 16 {
        return fail(error, "bounded isolated fixtures required");
    }
    for (name, content) in files.cast::<PyDict>()?.iter() {
        let valid = name.extract::<String>().is_ok_and(|s| {
            s.len() <= 128
                && s.starts_with(|c: char| c.is_ascii_alphanumeric())
                && s.bytes().all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))
        });
        if !valid
            || !content.is_instance_of::<PyString>()
            || content.cast::<PyString>()?.to_str()?.len() > 65536
        {
            return fail(error, "unsafe isolated fixture");
        }
    }
    let checks = case.get_item("checks")?;
    if !checks.is_instance_of::<PyList>() {
        return fail(error, "fixed input-only checks required");
    }
    let ids = PySet::empty(case.py())?;
    for item in checks.try_iter()? {
        let check = item?;
        fields(&check, &["check_id", "stdin"], &[], error)?;
        let id = check.get_item("check_id")?;
        let stdin = check.get_item("stdin")?;
        if !text(&id)? || ids.contains(&id)? || !stdin.is_instance_of::<PyDict>() {
            return fail(error, "invalid fixed check input");
        }
        canonical.call1((stdin,))?;
        ids.add(id)?;
    }
    Ok(())
}
#[pyfunction]
fn assessment_cases(
    cases: &Obj<'_>,
    manifest: &Obj<'_>,
    settings: &Obj<'_>,
    durations: &Obj<'_>,
    allowed: &Obj<'_>,
    canonical: &Obj<'_>,
    error: &Obj<'_>,
) -> PyResult<()> {
    let ids = PySet::empty(cases.py())?;
    for item in manifest.try_iter()? {
        let id = item?.get_item("case_id")?;
        if ids.contains(&id)? {
            return fail(error, "fixed cases required");
        }
        ids.add(id)?;
    }
    if !cases.is_instance_of::<PyList>() || !cases.is_truthy()? {
        return fail(error, "fixed cases required");
    }
    let max = settings.get_item("limits")?.get_item("case_provider_attempts")?;
    let deadlines = settings.get_item("case_deadline_seconds")?;
    for item in cases.try_iter()? {
        let case = item?;
        fields(
            &case,
            &[
                "case_id",
                "task",
                "project_id",
                "fixture_files",
                "checks",
                "required_action_names",
                "case_provider_attempts",
            ],
            &[],
            error,
        )?;
        let id = case.get_item("case_id")?;
        if !ids.contains(&id)? {
            return fail(error, "foreign or duplicate development case");
        }
        ids.call_method1("remove", (&id,))?;
        let tries = case.get_item("case_provider_attempts")?;
        if !positive(&tries)? || tries.gt(&max)? {
            return fail(error, "case physical request limit exceeds admission");
        }
        if !durations.contains(&tries)?
            || deadlines.call_method1("get", (&id,))?.ne(durations.get_item(&tries)?)?
        {
            return fail(error, "case duration differs from registered provider resource binding");
        }
        let task = case.get_item("task")?;
        if !task.is_instance_of::<PyString>()
            || task.cast::<PyString>()?.to_str()?.len() > 16384
            || !task.call_method0("strip")?.is_truthy()?
        {
            return fail(error, "bounded fixed development task required");
        }
        let project = case.get_item("project_id")?;
        if !project.is_none() && (!text(&project)? || project.len()? > 200) {
            return fail(error, "fixed evaluation project invalid");
        }
        let actions = case.get_item("required_action_names")?;
        const BAD: &str = "case needs nonisolated or unavailable actions";
        if !actions.is_instance_of::<PyList>() {
            return fail(error, BAD);
        }
        for action in actions.try_iter()? {
            if !allowed.contains(action?)? {
                return fail(error, BAD);
            }
        }
        fixtures(&case, canonical, error)?;
    }
    if !ids.is_empty() {
        return fail(error, "development case coverage differs");
    }
    if deadlines.len()? != cases.len()? {
        return fail(error, "registered case duration coverage differs");
    }
    Ok(())
}

fn mapping<'p>(d: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    d.call_method1("get", (key, PyDict::new(d.py())))
}
fn json_copy<'p>(v: &Obj<'p>) -> PyResult<Obj<'p>> {
    let json = v.py().import("json")?;
    json.call_method1("loads", (json.call_method1("dumps", (v,))?,))
}
fn same_keys(left: &Obj<'_>, right: &Obj<'_>) -> PyResult<bool> {
    if left.len()? != right.len()? {
        return Ok(false);
    }
    for k in left.try_iter()? {
        if !right.contains(k?)? {
            return Ok(false);
        }
    }
    Ok(true)
}
fn prepare_protocol(path: &Obj<'_>, protocol: &Obj<'_>, assessor: &Obj<'_>, active: bool) -> PyResult<()> {
    let py = path.py();
    let module = py.import(REVIEW)?;
    let baseline = protocol.get_item("baseline_sha256")?;
    module.call_method1("CandidateRequest", (path, &baseline, "pass"))?;
    if active {
        module.call_method1("_identifier", (protocol.get_item("registration_sha256")?,))?;
    }
    let target = get(protocol, "source_target")?;
    if !target.is_none() {
        module.call_method(
            "validate_saved_artifact_target",
            (target,),
            Some(&map!(py,"relative_path"=>path,"baseline_sha256"=>baseline)),
        )?;
    }
    module.call_method1("_assessor_protocol", (assessor, protocol))?;
    Ok(())
}
#[pyfunction]
fn assessment_protocols<'p>(
    config: &Obj<'p>,
    assessors: &Obj<'p>,
    previous: &Obj<'p>,
    publishers: &Obj<'p>,
) -> PyResult<(Obj<'p>, Obj<'p>, Obj<'p>)> {
    const BAD: &str = "invalid final assessment queue";
    if !config.is_instance_of::<PyDict>()
        || !config.contains("receipt_root")?
        || !config.contains("scope_sha256")?
        || !config.contains("protocols")?
        || config.len()? != 3 + usize::from(config.contains("retained_rounds")?)
    {
        return invalid(BAD);
    }
    let raw = config.get_item("protocols")?;
    if !raw.is_truthy()? || !same_keys(&raw, assessors)? {
        return invalid(BAD);
    }
    let py = config.py();
    let module = py.import(REVIEW)?;
    let scope = module.call_method1("_identifier", (config.get_item("scope_sha256")?,))?;
    let current = json_copy(&raw)?;
    let active = PySet::empty(py)?;
    for (path, protocol) in current.cast::<PyDict>()?.iter() {
        prepare_protocol(&path, &protocol, &assessors.get_item(&path)?, true)?;
        active.add(protocol.get_item("registration_sha256")?)?;
    }
    let saved = json_copy(&mapping(config, "retained_rounds")?)?;
    if !saved.is_instance_of::<PyDict>() || !same_keys(&saved, previous)? || !same_keys(&saved, publishers)?
    {
        return invalid("retained final round bindings differ");
    }
    for (id, value) in saved.cast::<PyDict>()?.iter() {
        module.call_method1("_identifier", (&id,))?;
        if !value.is_instance_of::<PyDict>()
            || value.len()? != 2
            || !value.contains("path")?
            || !get(&value, "protocol")?.is_instance_of::<PyDict>()
            || active.contains(&id)?
            || get(&value.get_item("protocol")?, "registration_sha256")?.ne(&id)?
        {
            return invalid("retained final registration differs");
        }
        prepare_protocol(
            &value.get_item("path")?,
            &value.get_item("protocol")?,
            &previous.get_item(id)?,
            false,
        )?;
    }
    Ok((scope, current, saved))
}

fn add_authority(out: &Map<'_>, path: &Obj<'_>, assessment: &Obj<'_>, protocol: &Obj<'_>) -> PyResult<()> {
    if !text(path)? || !assessment.is_instance_of::<PyDict>() || !protocol.is_instance_of::<PyDict>() {
        return invalid("final assessment authority scope differs");
    }
    let py = path.py();
    let module = py.import(REVIEW)?;
    let registration = assessment.get_item("registration")?;
    let scorer = assessment.get_item("scorer")?;
    module.call_method1("_artifact", (&registration,))?;
    if !scorer.is_instance_of::<PyDict>()
        || scorer.len()? != 2
        || !scorer.contains("path")?
        || !scorer.contains("sha256")?
    {
        return invalid("independent scorer authority binding differs");
    }
    let id = module.getattr("_identifier")?;
    let checksum = scorer.get_item("sha256")?;
    id.call1((&checksum,))?;
    let raw = module.call_method1("_path", (scorer.get_item("path")?,))?.call_method0("read_bytes")?;
    if module.call_method1("digest", (raw,))?.ne(checksum)? {
        return invalid("independent scorer authority changed");
    }
    let identity = id.call1((registration.get_item("sha256")?,))?;
    if get(protocol, "registration_sha256")?.ne(&identity)? {
        return invalid("final authority and protocol registration differ");
    }
    let baseline = id.call1((get(protocol, "baseline_sha256")?,))?;
    let mut target = get(assessment, "source_target")?;
    if target.ne(get(protocol, "source_target")?)? {
        return invalid("independent authority and protocol source target differ");
    }
    if !target.is_none() {
        target = module.call_method1("validate_saved_artifact_target", (target,))?
    }
    let authority = map!(py,"registration"=>registration,"scorer"=>scorer,"path"=>path,
        "source_target"=>target,"baseline_sha256"=>baseline);
    if let Some(old) = out.get_item(&identity)? {
        if old.ne(&authority)? {
            return invalid("independent authority has conflicting scopes");
        }
    }
    out.set_item(identity, json_copy(&authority)?)
}
#[pyfunction]
fn assessment_authorities<'p>(config: &Obj<'p>) -> PyResult<Map<'p>> {
    if !config.is_instance_of::<PyDict>() {
        return invalid("final assessment authority configuration differs");
    }
    let out = PyDict::new(config.py());
    let protocols = mapping(config, "protocols")?;
    for (path, assessment) in mapping(config, "assessments")?.cast::<PyDict>()?.iter() {
        add_authority(&out, &path, &assessment, &protocols.call_method1("get", (&path,))?)?
    }
    for (id, value) in mapping(config, "retained_rounds")?.cast::<PyDict>()?.iter() {
        if !value.is_instance_of::<PyDict>()
            || get(&mapping(&value, "protocol")?, "registration_sha256")?.ne(id)?
        {
            return invalid("retained final authority identity differs");
        }
        add_authority(
            &out,
            &value.get_item("path")?,
            &value.get_item("assessment")?,
            &value.get_item("protocol")?,
        )?
    }
    Ok(out)
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(assessment_public, m)?)?;
    m.add_function(wrap_pyfunction!(assessment_selected, m)?)?;
    m.add_function(wrap_pyfunction!(assessment_report, m)?)?;
    m.add_function(wrap_pyfunction!(assessment_decision, m)?)?;
    m.add_function(wrap_pyfunction!(assessment_round, m)?)?;
    m.add_function(wrap_pyfunction!(assessment_status, m)?)?;
    m.add_function(wrap_pyfunction!(assessment_package, m)?)?;
    m.add_function(wrap_pyfunction!(assessment_result, m)?)?;
    m.add_function(wrap_pyfunction!(assessment_receipt, m)?)?;
    m.add_function(wrap_pyfunction!(assessment_dispatch, m)?)?;
    m.add_function(wrap_pyfunction!(assessment_advance, m)?)?;
    m.add_function(wrap_pyfunction!(assessment_policy, m)?)?;
    m.add_function(wrap_pyfunction!(assessment_case, m)?)?;
    m.add_function(wrap_pyfunction!(assessment_authority, m)?)?;
    m.add_function(wrap_pyfunction!(assessment_rankable, m)?)?;
    m.add_function(wrap_pyfunction!(assessment_provider, m)?)?;
    m.add_function(wrap_pyfunction!(assessment_reserve, m)?)?;
    m.add_function(wrap_pyfunction!(assessment_usage, m)?)?;
    m.add_function(wrap_pyfunction!(assessment_complete, m)?)?;
    m.add_function(wrap_pyfunction!(assessment_tool, m)?)?;
    m.add_function(wrap_pyfunction!(assessment_close, m)?)?;
    m.add_function(wrap_pyfunction!(assessment_finally, m)?)?;
    m.add_function(wrap_pyfunction!(assessment_limits, m)?)?;
    m.add_function(wrap_pyfunction!(assessment_resources, m)?)?;
    m.add_function(wrap_pyfunction!(assessment_inputs, m)?)?;
    m.add_function(wrap_pyfunction!(assessment_cases, m)?)?;
    m.add_function(wrap_pyfunction!(assessment_protocols, m)?)?;
    m.add_function(wrap_pyfunction!(assessment_authorities, m)?)?;
    Ok(())
}
