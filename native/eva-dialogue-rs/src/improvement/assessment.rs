use super::*;
use pyo3::types::PyFloat;

fn steps(draft: &Obj<'_>, evaluation: &Obj<'_>) -> PyResult<bool> {
    Ok(draft.is_exact_instance_of::<PyInt>()
        && evaluation.is_exact_instance_of::<PyInt>()
        && draft.ge(0)?
        && draft.lt(evaluation)?)
}
#[pyfunction]
fn component_binding<'p>(args: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = args.py();
    let draft = args.get_item("draft_step")?;
    let evaluation = args.get_item("evaluation_step")?;
    if !steps(&draft, &evaluation)? {
        return invalid("invalid scoped component evaluation steps");
    }
    for (key, n) in [("task_id", 256), ("evaluation_call_id", 256), ("path", 240)] {
        let value = args.get_item(key)?;
        if !text(&value, n)? || value.extract::<String>()?.chars().any(|c| c < ' ' || c.is_whitespace()) {
            return invalid("invalid scoped component evaluation locator");
        }
    }
    let thread = args.get_item("draft_thread_id")?;
    if !thread.extract::<String>().is_ok_and(|s| s.strip_prefix("component-draft:").is_some_and(hex)) {
        return invalid("invalid scoped component draft thread");
    }
    let locator = object!(py,"contract"=>"EvaScopedComponentEvaluationBinding/v1",
        "task_id"=>args.get_item("task_id")?,"draft_step"=>draft,"evaluation_step"=>evaluation,
        "evaluation_call_id"=>args.get_item("evaluation_call_id")?);
    let binding = object!(py,"binding"=>&locator,"draft_thread_id"=>thread,"path"=>args.get_item("path")?);
    for k in [
        "spec_sha256",
        "source_ingress_sha256",
        "draft_event_payload_sha256",
        "baseline_sha256",
        "candidate_sha256",
        "suite_sha256",
    ] {
        let v = args.get_item(k)?;
        if !hash(&v) {
            return invalid("invalid scoped component evaluation hash");
        }
        binding.set_item(k, v)?;
    }
    locator.set_item("execution_binding_ref", canonical(&binding)?)?;
    Ok(locator)
}
fn number(v: &Obj<'_>) -> bool {
    v.is_exact_instance_of::<PyInt>()
        || (v.is_exact_instance_of::<PyFloat>() && v.extract::<f64>().is_ok_and(f64::is_finite))
}
#[pyfunction]
fn development_criteria<'p>(c: &Obj<'p>) -> PyResult<Obj<'p>> {
    if !fields(c, &["id", "objective", "metrics", "hard_checks", "case_count_metric"])?
        || !text(&c.get_item("id")?, 128)?
        || !text(&c.get_item("objective")?, 2000)?
        || !text(&c.get_item("case_count_metric")?, usize::MAX)?
        || !c.get_item("hard_checks")?.is_instance_of::<PyDict>()
        || !c.get_item("hard_checks")?.is_truthy()?
        || !c.get_item("metrics")?.is_instance_of::<PyList>()
        || !(1..=16).contains(&c.get_item("metrics")?.len()?)
    {
        return invalid("invalid fixed development criteria");
    }
    let names = PySet::empty(c.py())?;
    let (mut resource, mut quality) = (false, false);
    for m in c.get_item("metrics")?.try_iter()? {
        let m = m?;
        if !fields(&m, &["name", "direction", "kind"])?
            || !text(&m.get_item("name")?, usize::MAX)?
            || names.contains(m.get_item("name")?)?
            || !matches!(
                m.get_item("direction")?.extract::<String>().as_deref(),
                Ok("maximize" | "minimize")
            )
            || !matches!(m.get_item("kind")?.extract::<String>().as_deref(), Ok("quality" | "resource"))
        {
            return invalid("invalid development metric");
        }
        names.add(m.get_item("name")?)?;
        if m.get_item("kind")?.eq("resource")? {
            resource = true
        } else if resource {
            return invalid("quality must precede resource metrics");
        } else {
            quality = true
        }
    }
    if !quality {
        return invalid("development criteria require result quality");
    }
    for (k, v) in c.get_item("hard_checks")?.cast::<PyDict>()?.iter() {
        if !text(&k, usize::MAX)? || !number(&v) {
            return invalid("invalid hard development check");
        }
    }
    Ok(c.clone())
}

// Keep Python integers exact, including values above 2^53. Strict greater-than
// preserves the baseline on ties and the first equally strong candidate.
struct Rules<'p> {
    metrics: Vec<(Obj<'p>, bool)>,
    checks: Bound<'p, PyDict>,
    count: Obj<'p>,
    baseline: Obj<'p>,
}
impl<'p> Rules<'p> {
    fn rank(&self, metrics: &Obj<'p>) -> PyResult<Obj<'p>> {
        if !metrics.is_instance_of::<PyDict>() {
            return invalid("development metrics missing");
        }
        let scores = PyList::empty(metrics.py());
        let missing = "development metric is missing or non-finite";
        for (name, maximize) in &self.metrics {
            let v = metrics.call_method1("get", (name,))?;
            if !number(&v) {
                return invalid(missing);
            }
            scores.append(if *maximize { v } else { v.neg()? })?;
        }
        let mut valid = true;
        for (k, v) in self.checks.iter() {
            let found = metrics.call_method1("get", (k,))?;
            if !number(&found) {
                return invalid(missing);
            }
            valid &= found.eq(v)?;
        }
        let count = metrics.call_method1("get", (&self.count,))?;
        if !number(&count) {
            return invalid(missing);
        }
        if !valid {
            return invalid("hard development condition failed");
        }
        if !count.is_exact_instance_of::<PyInt>()
            || count.le(0)?
            || count.ne(self.baseline.get_item(&self.count)?)?
        {
            return invalid("development case count differs");
        }
        Ok(scores.into_any())
    }
}
#[pyfunction]
fn development_comparison<'p>(entries: &Obj<'p>) -> PyResult<Obj<'p>> {
    if !entries.is_truthy()? {
        return invalid("development comparison requires recorded evaluations");
    }
    let py = entries.py();
    let first = entries.get_item(0)?.get_item("report")?;
    let assessment = group(&first, "development_assessment")?;
    let criteria = development_criteria(&get(&assessment, "criteria")?)?;
    let digest = canonical(&criteria)?;
    let path = first.get_item("relative_path")?;
    let baseline = first.get_item("baseline_sha256")?;
    let image = first.get_item("image_id")?;
    let command = first.get_item("command_sha256")?;
    let reference = get(&assessment, "assessment_sha256")?;
    let target = canonical(&get(&first, "source_target")?)?;
    if !hash(&reference) {
        return invalid("development assessment binding missing");
    }
    let mut metrics = Vec::new();
    for metric in criteria.get_item("metrics")?.try_iter()? {
        let m = metric?;
        metrics.push((m.get_item("name")?, m.get_item("direction")?.eq("maximize")?));
    }
    let rules = Rules {
        metrics,
        checks: criteria.get_item("hard_checks")?.cast_into::<PyDict>()?,
        count: criteria.get_item("case_count_metric")?,
        baseline: assessment.get_item("baseline")?.get_item("metrics")?,
    };
    let mut best = rules.rank(&rules.baseline)?;
    let mut winner = None;
    let ranked = PyList::empty(py);
    let seen_steps = PySet::empty(py)?;
    let seen_candidates = PySet::empty(py)?;
    for item in entries.try_iter()? {
        let entry = item?;
        let report = entry.get_item("report")?;
        let observed = group(&report, "development_assessment")?;
        if get(&report, "relative_path")?.ne(&path)?
            || get(&report, "baseline_sha256")?.ne(&baseline)?
            || get(&report, "image_id")?.ne(&image)?
            || get(&report, "command_sha256")?.ne(&command)?
            || get(&observed, "assessment_sha256")?.ne(&reference)?
            || canonical(&get(&observed, "criteria")?)? != digest
            || canonical(&get(&report, "source_target")?)? != target
            || get(&observed, "contract")?.ne("EvaComponentDevelopmentAssessment/v1")?
            || get(&report, "contract")?.ne("EvaIsolatedComponentEvaluation/v1")?
            || !uninstalled(&report)?
            || get(&group(&observed, "baseline")?, "metrics")?.ne(&rules.baseline)?
        {
            return invalid("development evaluation basis differs");
        }
        let step = entry.get_item("evaluation_step")?;
        let draft = entry.get_item("draft_step")?;
        if !steps(&draft, &step)? || seen_steps.contains(&step)? {
            return invalid("duplicate or invalid development step");
        }
        seen_steps.add(&step)?;
        let candidate = report.get_item("candidate_sha256")?;
        let row = object!(py,"evaluation_step"=>step,"draft_step"=>draft,"candidate_sha256"=>&candidate,
            "metrics"=>get(&group(&observed,"candidate")?,"metrics")?,
            "elapsed_ms"=>get(&group(&report,"candidate")?,"elapsed_ms")?,"error"=>py.None());
        let score = (|| -> PyResult<_> {
            for leg in ["baseline", "candidate"] {
                if !complete(&report.get_item(leg)?, false)?
                    || !flag(&get(&group(&observed, leg)?, "complete")?, true)
                {
                    return invalid("incomplete or failed development execution");
                }
            }
            let key = rules.rank(&row.get_item("metrics")?)?;
            if seen_candidates.contains(&candidate)? {
                return invalid("duplicate candidate; not additional evidence");
            }
            seen_candidates.add(candidate)?;
            Ok(key)
        })();
        match score {
            Ok(key) => {
                row.set_item("rank", &key)?;
                if key.gt(&best)? {
                    best = key;
                    winner = Some(row.clone())
                }
            }
            Err(e) if data_error(&e, py) => row.set_item("error", e.value(py).str()?)?,
            Err(e) => return Err(e),
        }
        ranked.append(row)?;
    }
    let result = object!(py,"contract"=>"EvaComponentDevelopmentSelection/v1",
        "state"=>if winner.is_some(){"candidate_selected"}else{"baseline_retained"},
        "path"=>path,"baseline_sha256"=>baseline,"assessment_sha256"=>reference,"criteria_sha256"=>digest,
        "criteria"=>criteria,"baseline_metrics"=>rules.baseline,"candidates"=>ranked,"installed"=>false,
        "semantic_improvement_verified"=>false,
        "guidance"=>"Ontwikkelkeuze, geen onafhankelijke eindbeoordeling of installatie. Bij gelijkspel of verlies blijft de bestaande versie staan.");
    for k in ["draft_step", "evaluation_step", "candidate_sha256"] {
        result.set_item(format!("selected_{k}"), winner.as_ref().map(|w| w.get_item(k)).transpose()?)?;
    }
    Ok(result)
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(component_binding, m)?)?;
    m.add_function(wrap_pyfunction!(development_criteria, m)?)?;
    m.add_function(wrap_pyfunction!(development_comparison, m)?)
}
