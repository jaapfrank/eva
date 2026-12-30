//! One shared physical ledger. Missing measurement is never a zero-cost
//! attempt. Separately reserved stages must still fit the joint allowance.
use super::{
    decisions::{count, nonnegative},
    release::without,
    *,
};
const METERS: [&str; 4] = ["provider_attempts", "physical_tools", "input_tokens", "output_tokens"];
const TOKENS: [&str; 3] = ["input_tokens", "output_tokens", "total_tokens"];

#[pyfunction]
fn work_scope<'p>(value: &Obj<'p>, independent: bool) -> PyResult<Obj<'p>> {
    if independent {
        const BAD: &str = "independent component work binding differs";
        valid(
            exact(
                value,
                &[
                    "contract",
                    "task_id",
                    "review_id",
                    "registration_sha256",
                    "candidate_package_sha256",
                    "execution_binding_ref",
                ],
            )? && get(value, "contract")?.eq("EvaIndependentComponentWorkBinding/v1")?
                && bounded_text(&get(value, "task_id")?, 192)?
                && !value.get_item("task_id")?.contains("\0")?,
            BAD,
        )?;
        for k in ["review_id", "registration_sha256", "candidate_package_sha256", "execution_binding_ref"] {
            valid(is_hash(&value.get_item(k)?), BAD)?;
        }
        valid(
            value.get_item("review_id")?.eq(value.get_item("candidate_package_sha256")?)?
                && value
                    .get_item("execution_binding_ref")?
                    .eq(digest(&without(value, &["execution_binding_ref"])?)?)?,
            BAD,
        )?;
    } else {
        const BAD: &str = "invalid scoped component work binding";
        valid(
            exact(
                value,
                &[
                    "contract",
                    "task_id",
                    "draft_step",
                    "evaluation_step",
                    "evaluation_call_id",
                    "execution_binding_ref",
                ],
            )? && get(value, "contract")?.eq("EvaScopedComponentEvaluationBinding/v1")?,
            BAD,
        )?;
        for k in ["task_id", "evaluation_call_id"] {
            let v = value.get_item(k)?;
            valid(bounded_text(&v, 192)? && !v.contains(r"\x00")? && !v.contains("\0")?, BAD)?;
        }
        let draft = value.get_item("draft_step")?;
        let eval = value.get_item("evaluation_step")?;
        valid(
            nonnegative(&draft)?
                && eval.is_exact_instance_of::<PyInt>()
                && draft.lt(eval)?
                && is_hash(&value.get_item("execution_binding_ref")?),
            BAD,
        )?;
    }
    copy(value)
}

fn absent(usage: &Obj<'_>) -> PyResult<()> {
    valid(
        matches!(
            get(usage, "contact_disposition")?.extract::<&str>().ok(),
            Some("native_origin_without_foreground" | "registered_technical_origin_without_foreground")
        ),
        "original contact accounting absent",
    )
}

fn token_sum(d: &Obj<'_>) -> PyResult<bool> {
    d.get_item("total_tokens")?.eq(d.get_item("input_tokens")?.add(d.get_item("output_tokens")?)?)
}

#[pyfunction]
fn work_reservation(resources: &Obj<'_>, limits: &Obj<'_>) -> PyResult<()> {
    let stages = resources.get_item("prospective_reserved_stages")?;
    let joint = get(resources, "remaining_joint_allowance")?;
    valid(
        get(resources, "contract")?.eq("EvaWorkerStrategyProductionResources/v1")?
            && exact(
                &stages,
                &["development", "independent_final", "later", "parent_operator_assisted_carry_forward"],
            )?
            && joint.is_instance_of::<PyDict>(),
        "separate development reservation unavailable",
    )?;
    let mut allocations = stages.call_method0("values")?.try_iter()?.collect::<PyResult<Vec<_>>>()?;
    allocations.push(joint.clone());
    const FIELDS: [&str; 5] =
        ["input_tokens", "output_tokens", "total_tokens", "physical_tools", "provider_attempts"];
    const BAD: &str = "separate development reservation accounting differs";
    for row in &allocations {
        valid(row.is_instance_of::<PyDict>(), BAD)?;
        for k in FIELDS {
            valid(nonnegative(&get(row, k)?)?, BAD)?;
        }
        valid(token_sum(row)?, BAD)?;
    }
    allocations.pop();
    for k in FIELDS {
        let mut sum = allocations[0].get_item(k)?;
        for allocation in &allocations[1..] {
            sum = sum.add(allocation.get_item(k)?)?;
        }
        valid(sum.le(joint.get_item(k)?)?, "separate stage reservations exceed joint allowance")?;
    }
    let development = stages.get_item("development")?;
    for (local, key) in [
        ("total_tokens", "total_tokens"),
        ("total_tool_calls", "physical_tools"),
        ("total_provider_attempts", "provider_attempts"),
    ] {
        let v = get(limits, local)?;
        valid(
            v.is_exact_instance_of::<PyInt>() && v.ge(1)? && v.le(development.get_item(key)?)?,
            "child limits exceed separate development reservation",
        )?;
    }
    Ok(())
}

#[pyfunction]
fn work_remaining<'p>(
    settings: &Obj<'p>,
    usage: &Obj<'p>,
    resources: &Obj<'p>,
    parse: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let model = parse.call1((usage.get_item("model_usage")?,))?;
    valid(
        model.getattr("measurement")?.eq("measured")? && model.getattr("model_attempts")?.ge(1)?,
        "unmeasured construction prevents development work",
    )?;
    let mut counts = vec![model];
    let contact = get(usage, "contact_usage")?;
    if contact.is_none() {
        absent(usage)?;
    } else {
        let contact = parse.call1((contact,))?;
        valid(contact.getattr("measurement")?.eq("measured")?, "original contact accounting incomplete")?;
        counts.push(contact);
    }
    let result = copy(settings)?;
    let limits = result.get_item("limits")?;
    if !resources.is_none() && resources.contains("prospective_reserved_stages")? {
        work_reservation(resources, &limits)?;
    } else {
        for (limit, fields) in [("total_tool_calls", &["tool_calls"][..]), ("total_tokens", &TOKENS[..2])] {
            let mut left = limits.get_item(limit)?;
            for row in &counts {
                for k in fields {
                    left = left.sub(row.getattr(*k)?)?;
                }
            }
            valid(left.ge(1)?, "shared construction/development budget exhausted")?;
            limits.set_item(limit, left)?;
        }
    }
    Ok(result)
}

#[pyfunction]
fn work_ledger<'p>(value: &Obj<'p>, registration: &Obj<'p>, inflight: bool) -> PyResult<Map<'p>> {
    let py = value.py();
    let totals = PyDict::new(py);
    for name in METERS.into_iter().chain(["unknown_attempts", "retries"]) {
        totals.set_item(name, 0)?;
    }
    valid(value.is_instance_of::<PyDict>(), "registered physical accounting differs")?;
    let requests = get(value, "requests")?;
    let tools = get(value, "tools")?;
    valid(
        get(value, "registration_sha256")?.eq(registration)?
            && requests.is_instance_of::<PyList>()
            && tools.is_instance_of::<PyList>(),
        "registered physical accounting differs",
    )?;
    totals.set_item("provider_attempts", requests.len()?)?;
    totals.set_item("physical_tools", tools.len()?)?;
    let mut seen = HashSet::new();
    for row in requests.try_iter()? {
        let row = row?;
        let id = get(&row, "request_id")?;
        valid(
            id.is_instance_of::<PyString>() && id.is_truthy()? && seen.insert(id.extract::<String>()?),
            "physical accounting request identity differs",
        )?;
        let usage = get(&row, "usage")?;
        if usage.is_none() && inflight {
            count(totals.as_any(), "unknown_attempts", 1)?;
            valid(
                totals.as_any().get_item("unknown_attempts")?.le(1)?,
                "more than one unfinished physical request",
            )?;
            continue;
        }
        const BAD: &str = "unmeasured physical accounting prevents continuation";
        valid(exact(&usage, &TOKENS)?, BAD)?;
        for k in TOKENS {
            valid(nonnegative(&usage.get_item(k)?)?, BAD)?;
        }
        valid(token_sum(&usage)?, BAD)?;
        for k in ["input_tokens", "output_tokens"] {
            totals.set_item(k, totals.as_any().get_item(k)?.add(usage.get_item(k)?)?)?;
        }
    }
    Ok(totals)
}

#[pyfunction]
fn work_shared(child: &Obj<'_>, parent: &Obj<'_>, resources: &Obj<'_>, unfinished: bool) -> PyResult<()> {
    let mut input = child.get_item("input_tokens")?;
    let mut output = child.get_item("output_tokens")?;
    let mut tools = child.get_item("physical_tools")?;
    for stage in [parent.get_item("model_usage")?, get(parent, "contact_usage")?] {
        if !stage.is_none() {
            input = input.add(stage.get_item("input_tokens")?)?;
            output = output.add(stage.get_item("output_tokens")?)?;
            tools = tools.add(stage.get_item("tool_calls")?)?;
        }
    }
    const BAD: &str = "registered construction and child budget exceeded";
    let total = input.add(&output)?;
    for (key, n) in [("shared_input", input), ("shared_output", output), ("shared_combined", total)] {
        let limit = resources.get_item("tokens")?.get_item(key)?;
        valid(if unfinished { n.lt(limit)? } else { n.le(limit)? }, BAD)?;
    }
    valid(tools.le(resources.get_item("tools")?.get_item("shared_physical_total")?)?, BAD)
}

#[pyfunction]
fn work_totals<'p>(
    parent: &Obj<'p>,
    development: &Obj<'p>,
    last: &Obj<'p>,
    dev_ref: &Obj<'p>,
    last_ref: &Obj<'p>,
    budget: &Obj<'p>,
    registration: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let py = parent.py();
    let model = parent.get_item("model_usage")?;
    let terminal = parent.get_item("terminal_usage")?;
    valid(
        model.get_item("measurement")?.eq("measured")?
            && !terminal.get_item("measurement")?.eq("unmeasured")?,
        "unmeasured construction prevents final work",
    )?;
    let tools = py
        .import("builtins")?
        .call_method1("max", (model.get_item("tool_calls")?, terminal.get_item("tool_calls")?))?;
    let start = record!(py,"provider_attempts"=>model.get_item("model_attempts")?,"physical_tools"=>tools,
        "input_tokens"=>model.get_item("input_tokens")?,"output_tokens"=>model.get_item("output_tokens")?,
        "unknown_attempts"=>0,"retries"=>0);
    for k in METERS {
        valid(nonnegative(&start.as_any().get_item(k)?)?, "construction accounting incomplete")?;
    }
    let contact = get(parent, "contact_usage")?;
    if contact.is_none() {
        absent(parent)?;
    } else {
        const BAD: &str = "original contact usage is incomplete";
        valid(get(&contact, "measurement")?.eq("measured")?, BAD)?;
        for (k, name) in
            METERS.into_iter().zip(["model_attempts", "tool_calls", "input_tokens", "output_tokens"])
        {
            let v = get(&contact, name)?;
            valid(nonnegative(&v)?, BAD)?;
            start.set_item(k, start.as_any().get_item(k)?.add(v)?)?;
        }
    }
    valid(
        start.as_any().get_item("provider_attempts")?.le(budget.get_item("construction_attempts")?)?,
        "registered construction allowance exceeded",
    )?;
    let total = PyDict::new(py);
    for k in development.try_iter()? {
        let k = k?;
        total.set_item(
            &k,
            development.get_item(&k)?.add(start.as_any().get_item(&k)?)?.add(last.get_item(&k)?)?,
        )?;
    }
    const BAD: &str = "registered cross-stage budget exceeded";
    for k in METERS {
        valid(total.as_any().get_item(k)?.le(budget.get_item(k)?)?, BAD)?;
    }
    valid(last.get_item("provider_attempts")?.le(budget.get_item("final_attempts")?)?, BAD)?;
    Ok(record!(py,"contract"=>"EvaComponentWorkSharedAccounting/v1","registration_sha256"=>registration,
        "construction"=>start,"development"=>development,"independent_final"=>last,"total"=>total,
        "development_receipt"=>dev_ref,"final_receipt"=>last_ref,"parent_usage_sha256"=>digest(parent)?,"limits"=>copy(budget)?))
}

// Validate each authority before following its references. The artifact
// reader verifies the private file and digest at each hop.
#[pyfunction]
fn work_selection<'p>(
    owner: &Obj<'p>,
    package: &Obj<'p>,
    task: &Obj<'p>,
    review: &Obj<'p>,
    path: &Obj<'p>,
    snapshot: &Obj<'p>,
    artifact: &Obj<'p>,
) -> PyResult<(Obj<'p>, Obj<'p>, Obj<'p>)> {
    let baseline = owner
        .getattr("config")?
        .get_item("assessment")?
        .get_item("work_evidence")?
        .get_item("baseline_sha256")?;
    let candidate = package.get_item("candidate_package_sha256")?;
    valid(
        package.get_item("path")?.eq(path)?
            && get(package, "source_target")?.is_none()
            && candidate.eq(review)?
            && package.get_item("baseline_sha256")?.eq(baseline)?
            && owner.getattr("active")?.is_none(),
        "independent package is not a fresh registered selection",
    )?;
    let job = artifact.call1((snapshot,))?.get_item(1)?;
    let registration = owner.getattr("registration_sha256")?;
    valid(
        get(&job, "state")?.eq("answer_assessing")?
            && get(&job, "task_id")?.eq(task)?
            && get(&job, "review_id")?.eq(review)?
            && get(&job, "protocol_sha256")?.eq(&registration)?
            && get(&job, "path")?.eq(path)?,
        "original independent job binding differs",
    )?;
    let queued = artifact.call1((job.get_item("package")?,))?.get_item(1)?;
    valid(queued.eq(package)?, "independent job package differs")?;
    let original = owner.getattr("runtime")?.call_method1("reviewed_work_binding", (task,))?;
    valid(original.get_item("state")?.eq("ready")?, "original work is not completed and current")?;
    let reference = get(&package.get_item("evaluation")?, "execution_binding_ref")?;
    valid(is_hash(&reference), "selected development accounting binding absent")?;
    let binding = record!(owner.py(),"contract"=>"EvaIndependentComponentWorkBinding/v1","task_id"=>task,
        "review_id"=>review,"registration_sha256"=>registration,"candidate_package_sha256"=>candidate);
    binding.set_item("execution_binding_ref", digest(binding.as_any())?)?;
    Ok((original, reference, work_scope(binding.as_any(), true)?))
}

#[pyfunction]
fn work_final_limits<'p>(config: &Obj<'p>, usage: &Obj<'p>) -> PyResult<Obj<'p>> {
    valid(
        usage.get_item("independent_final")?.get_item("provider_attempts")?.eq(0)?,
        "independent stage was already consumed",
    )?;
    let total = usage.get_item("total")?;
    let budget = config.get_item("shared_budget")?;
    let left = |k: &str| budget.get_item(k)?.sub(total.get_item(k)?);
    let remaining = left("provider_attempts")?.sub(budget.get_item("later_attempts")?)?;
    let tools = left("physical_tools")?;
    let tokens = left("input_tokens")?.add(left("output_tokens")?)?;
    valid(
        remaining.ge(1)? && tools.ge(1)? && tokens.ge(1)?,
        "registered shared resources exhausted before final",
    )?;
    let cap = budget.get_item("final_attempts")?;
    let limits =
        config.get_item("producer")?.get_item("settings")?.get_item("limits")?.call_method0("copy")?;
    limits.set_item("total_provider_attempts", if remaining.le(&cap)? { remaining } else { cap })?;
    limits.set_item("total_tool_calls", tools)?;
    limits.set_item("total_tokens", tokens)?;
    Ok(limits)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(
        m,
        work_scope,
        work_reservation,
        work_remaining,
        work_ledger,
        work_shared,
        work_totals,
        work_selection,
        work_final_limits
    );
    Ok(())
}
