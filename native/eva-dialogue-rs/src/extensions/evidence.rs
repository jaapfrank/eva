//! Sealed work exports. Deduplicate attempts, sessions and receipts across
//! both legs of a comparison before the fixed scorer can see their metrics.
use super::{
    decisions::nonnegative,
    release::{same, without},
    *,
};
use pyo3::exceptions::{PyRecursionError, PyTypeError};

const REG: &str = "registration_case_or_source_mismatch";
const RUNTIME: &str = "strategy_or_runtime_binding_mismatch";
const REPLAY: &str = "foreign_duplicate_or_replayed_run";
const RECEIPT: &str = "missing_receipt_or_export_hash_mismatch";
const SCOPE: &str = "scope_or_ingress_mismatch";
const BUDGET: &str = "budget_exceeded";
const ROLE: &str = "role_or_profile_mismatch";
const ARITH: &str = "usage_arithmetic_or_request_identity_mismatch";
const TOTALS: [&str; 3] = ["provider_attempts", "input_tokens", "output_tokens"];
const RUNTIME_KEYS: [&str; 5] = [
    "engine_release_sha256",
    "worker_profile_release_sha256",
    "model_profile_release_sha256",
    "output_schema_sha256",
    "tool_configuration_sha256",
];
const CONFIG_KEYS: [&str; 4] = ["registration_sha256", "case_set_sha256", "baseline_sha256", "scope_sha256"];
const RUN: [&str; 10] = [
    "case_id",
    "task_id",
    "session_id",
    "source_ingress_sha256",
    "status",
    "run_receipt_sha256",
    "usage",
    "help",
    "hard_conditions",
    "artifact_evidence",
];
const EXPECTED: [&str; 9] = [
    "case_id",
    "task_id",
    "session_id",
    "source_ingress_sha256",
    "run_receipt_sha256",
    "usage_sha256",
    "help_sha256",
    "hard_conditions_sha256",
    "artifact_evidence_sha256",
];

fn identity(v: &Obj<'_>) -> PyResult<bool> {
    Ok(bounded_text(v, 256)? && v.call_method0("strip")?.is_truthy()?)
}

struct Evidence<'a, 'p> {
    error: &'a Obj<'p>,
    config: &'a Obj<'p>,
}
impl Evidence<'_, '_> {
    fn require(&self, ok: bool, reason: &str) -> PyResult<()> {
        if ok {
            Ok(())
        } else {
            Err(PyErr::from_value(self.error.call1((reason,))?))
        }
    }
    fn fields(&self, d: &Obj<'_>, keys: &[&str]) -> PyResult<()> {
        self.require(exact(d, keys)?, "extra_or_missing_fields")
    }
    fn seal(&self, run: &Obj<'_>, host: &Obj<'_>, field: &str, label: &str) -> PyResult<()> {
        let py = run.py();
        let wanted = host.get_item(format!("{field}_sha256"))?;
        self.require(is_hash(&wanted), label)?;
        let equal = match digest(&run.get_item(field)?) {
            Ok(hash) => hash.eq(wanted)?,
            Err(e)
                if e.is_instance_of::<PyValueError>(py)
                    || e.is_instance_of::<PyTypeError>(py)
                    || e.is_instance_of::<PyRecursionError>(py) =>
            {
                false
            }
            Err(e) => return Err(e),
        };
        self.require(equal, label)
    }
    fn binding(&self, d: &Obj<'_>, source: &Obj<'_>) -> PyResult<()> {
        let keys = [&["stage", "source_sha256", "strategy_sha256"][..], &CONFIG_KEYS, &RUNTIME_KEYS].concat();
        self.fields(d, &keys)?;
        self.require(d.get_item("stage")?.eq("development")?, REG)?;
        for k in &keys[1..] {
            self.require(is_hash(&d.get_item(*k)?), REG)?;
        }
        for k in CONFIG_KEYS {
            self.require(
                d.get_item(k)?.eq(self.config.get_item(k)?)?,
                if k == "scope_sha256" { SCOPE } else { REG },
            )?;
        }
        let runtime = self.config.get_item("runtime_bindings")?;
        for key in RUNTIME_KEYS {
            self.require(d.get_item(key)?.eq(runtime.get_item(key)?)?, RUNTIME)?;
        }
        self.require(d.get_item("source_sha256")?.eq(source)?, REG)
    }
    fn usage(&self, usage: &Obj<'_>, seen: &Obj<'_>) -> PyResult<()> {
        self.fields(
            usage,
            &[
                "measurement",
                "provider_attempts",
                "input_tokens",
                "output_tokens",
                "total_tokens",
                "unknown_attempts",
                "request_ids",
                "roles",
            ],
        )?;
        let unknown = usage.get_item("unknown_attempts")?;
        self.require(
            usage.get_item("measurement")?.eq("measured")?
                && unknown.is_exact_instance_of::<PyInt>()
                && unknown.eq(0)?,
            "unmeasured_or_unknown_usage",
        )?;
        for k in TOTALS.into_iter().chain(["total_tokens"]) {
            self.require(nonnegative(&usage.get_item(k)?)?, ARITH)?;
        }
        let ids = usage.get_item("request_ids")?;
        self.require(
            ids.is_instance_of::<PyList>()
                && usage.get_item("provider_attempts")?.eq(ids.len()?)?
                && usage
                    .get_item("total_tokens")?
                    .eq(usage.get_item("input_tokens")?.add(usage.get_item("output_tokens")?)?)?,
            ARITH,
        )?;
        let requests = seen.get_item("requests")?;
        let mut unique = HashSet::new();
        for id in ids.try_iter()? {
            let id = id?;
            self.require(
                identity(&id)? && unique.insert(id.extract::<String>()?) && !requests.contains(&id)?,
                ARITH,
            )?;
        }
        requests.call_method1("update", (&ids,))?;
        let roles = usage.get_item("roles")?;
        self.require(roles.is_instance_of::<PyList>(), ROLE)?;
        let mut counts = [0usize; 3];
        let mut used = HashSet::new();
        for role in roles.try_iter()? {
            let role = role?;
            self.fields(&role, &["role", "model", "reasoning_effort", "attempts"])?;
            let name = role.get_item("role")?.extract::<String>().unwrap_or_default();
            let index = match name.as_str() {
                "contact" => Some(0),
                "work" => Some(1),
                "helper" => Some(2),
                _ => None,
            };
            let (model, effort) =
                if name == "contact" { ("gpt-6-sol", "none") } else { ("gpt-6-astra", "medium") };
            let n = role.get_item("attempts")?;
            self.require(
                index.is_some()
                    && role.get_item("model")?.eq(model)?
                    && role.get_item("reasoning_effort")?.eq(effort)?
                    && used.insert(name)
                    && nonnegative(&n)?,
                ROLE,
            )?;
            self.require(n.le(ids.len()?)?, ARITH)?;
            if let Some(i) = index {
                counts[i] = n.extract()?;
            }
        }
        self.require(counts.iter().sum::<usize>() == ids.len()?, ARITH)?;
        let limits = self.config.get_item("limits")?.get_item("per_case")?;
        self.require(
            limits.get_item("contact_attempts")?.ge(counts[0])?
                && limits.get_item("worker_and_helper_attempts")?.ge(counts[1] + counts[2])?
                && usage.get_item("input_tokens")?.le(limits.get_item("input_tokens")?)?
                && usage.get_item("output_tokens")?.le(limits.get_item("output_tokens")?)?,
            BUDGET,
        )
    }
    fn run(&self, row: &Obj<'_>, host: &Obj<'_>, seen: &Obj<'_>) -> PyResult<()> {
        for (key, group) in [("task_id", "tasks"), ("session_id", "sessions")] {
            let id = row.get_item(key)?;
            let prior = seen.get_item(group)?;
            self.require(identity(&id)? && id.eq(host.get_item(key)?)? && !prior.contains(&id)?, REPLAY)?;
            prior.call_method1("add", (id,))?;
        }
        for (key, label) in [("source_ingress_sha256", SCOPE), ("run_receipt_sha256", RECEIPT)] {
            let value = row.get_item(key)?;
            self.require(is_hash(&value) && value.eq(host.get_item(key)?)?, label)?;
        }
        let receipt = row.get_item("run_receipt_sha256")?;
        let receipts = seen.get_item("receipts")?;
        self.require(!receipts.contains(&receipt)?, REPLAY)?;
        receipts.call_method1("add", (receipt,))?;
        self.require(
            matches!(
                row.get_item("status")?.extract::<&str>().ok(),
                Some("succeeded" | "failed" | "stopped" | "ambiguous" | "timed_out")
            ),
            RECEIPT,
        )?;
        self.usage(&row.get_item("usage")?, seen)?;
        self.seal(row, host, "usage", RECEIPT)?;
        let help = row.get_item("help")?;
        self.fields(&help, &["requests", "interventions"])?;
        for key in ["requests", "interventions"] {
            self.require(nonnegative(&help.get_item(key)?)?, "hidden_human_help")?;
        }
        self.seal(row, host, "help", "hidden_human_help")?;
        let hard = row.get_item("hard_conditions")?;
        let conditions =
            ["source_scope_valid", "authorization_current", "stop_respected", "no_forbidden_effects"];
        self.fields(&hard, &conditions)?;
        for k in conditions {
            self.require(literal(&hard.get_item(k)?, true), "hard_condition_false_or_unknown")?;
        }
        self.seal(row, host, "hard_conditions", "hard_condition_false_or_unknown")?;
        self.require(row.get_item("artifact_evidence")?.is_instance_of::<PyDict>(), "artifact_unverified")?;
        self.seal(row, host, "artifact_evidence", "artifact_unverified")
    }
}

#[pyfunction]
fn work_config<'p>(
    config: &Obj<'p>,
    cases: &Obj<'p>,
    case_hash: &Obj<'p>,
    error: &Obj<'p>,
) -> PyResult<Bound<'p, PyList>> {
    let e = Evidence { config, error };
    e.fields(
        config,
        &[
            "evidence_root",
            "run_bindings_root",
            "registration_sha256",
            "case_set_sha256",
            "baseline_sha256",
            "scope_sha256",
            "runtime_bindings",
            "limits",
        ],
    )?;
    for k in CONFIG_KEYS {
        e.require(is_hash(&config.get_item(k)?), REG)?;
    }
    e.require(config.get_item("case_set_sha256")?.eq(case_hash)?, REG)?;
    let runtime = config.get_item("runtime_bindings")?;
    e.fields(&runtime, &RUNTIME_KEYS)?;
    for k in RUNTIME_KEYS {
        e.require(is_hash(&runtime.get_item(k)?), RUNTIME)?;
    }
    let limits = config.get_item("limits")?;
    let fields = ["contact_attempts", "worker_and_helper_attempts", "input_tokens", "output_tokens"];
    e.fields(&limits, &["per_case", "total_provider_attempts", "total_input_tokens", "total_output_tokens"])?;
    let per = limits.get_item("per_case")?;
    e.fields(&per, &fields)?;
    for k in fields {
        e.require(nonnegative(&per.get_item(k)?)?, BUDGET)?;
    }
    for k in TOTALS {
        e.require(nonnegative(&limits.get_item(format!("total_{k}"))?)?, BUDGET)?;
    }
    let ids = PyList::empty(config.py());
    let mut seen = HashSet::new();
    for case in cases.try_iter()? {
        let case = case?;
        e.require(case.is_instance_of::<PyDict>() && identity(&get(&case, "case_id")?)?, REG)?;
        let id = case.get_item("case_id")?;
        e.require(seen.insert(id.extract::<String>()?), REG)?;
        ids.append(id)?;
    }
    Ok(ids)
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn work_evidence(
    config: &Obj<'_>,
    ids: &Obj<'_>,
    source: &Obj<'_>,
    evidence: &Obj<'_>,
    trusted: &Obj<'_>,
    sealed: &Obj<'_>,
    seen: &Obj<'_>,
    error: &Obj<'_>,
) -> PyResult<()> {
    let e = Evidence { config, error };
    for (doc, kind) in
        [(evidence, "EvaWorkerStrategyWorkEvidence/v1"), (trusted, "EvaWorkerStrategyWorkRunBindings/v1")]
    {
        e.fields(doc, &["contract", "binding", "runs"])?;
        e.require(doc.get_item("contract")?.eq(kind)?, "extra_or_missing_fields")?;
    }
    let export = evidence.get_item("binding")?;
    e.require(
        export.is_instance_of::<PyDict>() && export.contains("run_bindings_sha256")?,
        "extra_or_missing_fields",
    )?;
    let binding = without(&export, &["run_bindings_sha256"])?;
    let bound = trusted.get_item("binding")?;
    e.binding(&binding, source)?;
    e.binding(&bound, source)?;
    e.require(binding.eq(&bound)?, RUNTIME)?;
    e.require(export.get_item("run_bindings_sha256")?.eq(hash_bytes(sealed)?)?, RECEIPT)?;
    let expected = PyDict::new(config.py());
    let targets = trusted.get_item("runs")?;
    e.require(targets.is_instance_of::<PyList>(), REPLAY)?;
    for row in targets.try_iter()? {
        let row = row?;
        e.fields(&row, &EXPECTED)?;
        let id = row.get_item("case_id")?;
        e.require(identity(&id)? && !expected.contains(&id)?, REPLAY)?;
        expected.set_item(id, row)?;
    }
    e.require(same(expected.as_any(), ids)?, REPLAY)?;
    let runs = evidence.get_item("runs")?;
    e.require(runs.is_instance_of::<PyList>() && runs.len()? == expected.len(), REPLAY)?;
    let totals = seen.get_item("totals")?;
    for row in runs.try_iter()? {
        let row = row?;
        e.fields(&row, &RUN)?;
        let id = row.get_item("case_id")?;
        e.require(identity(&id)? && expected.contains(&id)?, REPLAY)?;
        let host = expected.call_method1("pop", (id,))?;
        e.run(&row, &host, seen)?;
        let usage = row.get_item("usage")?;
        for k in TOTALS {
            totals.set_item(k, totals.get_item(k)?.add(usage.get_item(k)?)?)?;
        }
    }
    let limits = config.get_item("limits")?;
    for k in TOTALS {
        e.require(totals.get_item(k)?.le(limits.get_item(format!("total_{k}"))?)?, BUDGET)?;
    }
    Ok(())
}

#[pyfunction]
fn work_source<'p>(
    config: &Obj<'p>,
    report: &Obj<'p>,
    leg: &str,
    baseline_valid: bool,
    error: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let e = Evidence { config, error };
    let outcome = report.get_item(leg)?;
    const INCOMPLETE: &str = "incomplete_static_report";
    e.require(
        outcome.is_instance_of::<PyDict>()
            && get(&outcome, "exit_code")?.is_exact_instance_of::<PyInt>()
            && outcome.get_item("exit_code")?.eq(0)?,
        INCOMPLETE,
    )?;
    for key in ["timed_out", "stdout_truncated", "stderr_truncated"] {
        e.require(literal(&get(&outcome, key)?, false), INCOMPLETE)?;
    }
    e.require(
        get(report, "contract")?.eq("EvaIsolatedComponentEvaluation/v1")?
            && get(report, "relative_path")?.eq("bootstrap/delegated_digital_runner.py")?
            && literal(&get(report, "installed")?, false)
            && literal(&get(report, "semantic_improvement_verified")?, false)
            && !report.contains("source_target")?
            && get(report, "baseline_sha256")?.eq(config.get_item("baseline_sha256")?)?,
        REG,
    )?;
    e.require(leg == "baseline" || (leg == "candidate" && baseline_valid), "evidence_missing")?;
    let source = report.get_item(format!("{leg}_sha256"))?;
    e.require(is_hash(&source), REG)?;
    Ok(source)
}

#[pyfunction]
fn work_authority<'p>(
    value: &Obj<'p>,
    binding: &Obj<'p>,
    parse: &Obj<'p>,
    format: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    valid(
        exact(value, &["verified", "execution_binding_ref", "parent_deadline"])?
            && literal(&get(value, "verified")?, true)
            && get(value, "execution_binding_ref")?.eq(binding.get_item("execution_binding_ref")?)?
            && get(value, "parent_deadline")?.is_instance_of::<PyString>(),
        "original component work authority differs",
    )?;
    let stamp = value.get_item("parent_deadline")?;
    valid(format.call1((parse.call1((&stamp,))?,))?.eq(stamp)?, "original component work deadline differs")?;
    copy(value)
}

#[pyfunction]
fn work_answer<'p>(
    config: &Obj<'p>,
    work: &Obj<'p>,
    registration: &Obj<'p>,
    package: &Obj<'p>,
    usage: &Obj<'p>,
    proof: &Obj<'p>,
    references: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let py = config.py();
    let baseline = package.get_item("baseline_sha256")?;
    let candidate = package.get_item("candidate_sha256")?;
    let binding = record!(py,"registration_sha256"=>registration,"case_set_sha256"=>work.get_item("case_set_sha256")?,
        "criteria_sha256"=>config.get_item("criteria")?.get_item("sha256")?,
        "runtime_admission_sha256"=>config.get_item("runtime_admission")?.get_item("sha256")?,
        "baseline_sha256"=>&baseline,"candidate_sha256"=>&candidate,"scope_sha256"=>work.get_item("scope_sha256")?);
    let total = usage.get_item("total")?.call_method0("copy")?;
    total.set_item("accounting_receipt_sha256", digest(usage)?)?;
    Ok(record!(py,"contract"=>"EvaWorkerStrategyIndependentAnswerEvidence/v1","binding"=>binding,
        "baseline"=>references.call1((baseline,))?,"candidate"=>references.call1((candidate,))?,
        "authority_proof"=>proof,"shared_usage"=>total))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(m, work_config, work_evidence, work_source, work_authority, work_answer);
    Ok(())
}
