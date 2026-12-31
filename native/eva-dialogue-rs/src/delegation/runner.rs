//! Keep the model's live allowance separate from cumulative historical work.
//! Unknown counters cannot renew a measured budget or count as free capacity.
use super::*;
use pyo3::exceptions::PyAttributeError;
fn exhausted<T>(py: Python<'_>, msg: &str) -> PyResult<T> {
    failure(py, RUNNER, "_DigitalBudgetExceeded", msg)
}
pub(super) fn default_attr<'p>(value: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    match value.getattr(key) {
        Ok(v) => Ok(v),
        Err(e) if e.is_instance_of::<PyAttributeError>(value.py()) => {
            Ok(value.py().None().into_bound(value.py()))
        }
        Err(e) => Err(e),
    }
}
#[pyfunction]
fn delegation_limits<'p>(grant: &Obj<'p>, actual: &Obj<'p>, request: bool) -> PyResult<Option<Obj<'p>>> {
    let py = grant.py();
    if !request {
        for (used, max) in [
            ("model_attempts", "maximum_model_runs"),
            ("input_tokens", "maximum_input_tokens"),
            ("output_tokens", "maximum_output_tokens"),
        ] {
            let value = actual.getattr(used)?;
            if !value.is_none() && value.gt(grant.getattr(max)?)? {
                return exhausted(py, "background model budget exceeded");
            }
        }
        let n = actual.getattr("model_attempts")?;
        let responses = default_attr(grant, "maximum_completed_model_responses")?;
        let input = actual.getattr("input_tokens")?;
        let output = actual.getattr("output_tokens")?;
        let total = default_attr(grant, "maximum_total_tokens")?;
        if (!responses.is_none() && !n.is_none() && n.gt(responses)?)
            || (!total.is_none() && !input.is_none() && !output.is_none() && input.add(output)?.gt(total)?)
        {
            return exhausted(py, "background model budget exceeded");
        }
        return Ok(None);
    }
    let measurement = actual.getattr("measurement")?;
    let used = if measurement.eq("measured")? {
        actual.getattr("output_tokens")?
    } else {
        0_i64.into_pyobject(py)?.into_any()
    };
    if measurement.eq("partial")? || used.is_none() {
        return Err(PyErr::from_value(
            py.import(RUNNER)?.getattr("ConversationModelUsageError")?.call(
                ("background model output usage is incomplete",),
                Some(&dict!(py,"model_usage"=>actual)),
            )?,
        ));
    }
    let inputs = actual.getattr("input_tokens")?;
    if !inputs.is_none() && inputs.ge(grant.getattr("maximum_input_tokens")?)? {
        return exhausted(py, "background model input budget exhausted");
    }
    let attempts = actual.getattr("model_attempts")?;
    if !attempts.is_none()
        && (attempts.ge(grant.getattr("maximum_model_runs")?)?
            || at_capacity(grant, "maximum_completed_model_responses", &attempts)?)
    {
        return exhausted(py, "background model response budget exhausted");
    }
    let mut remaining = grant.getattr("maximum_output_tokens")?.sub(&used)?;
    let total = default_attr(grant, "maximum_total_tokens")?;
    if !total.is_none() && !inputs.is_none() {
        let shared = total.sub(inputs)?.sub(used)?;
        if shared.lt(&remaining)? {
            remaining = shared
        }
    }
    if remaining.le(0)? {
        return exhausted(py, "background model output budget exhausted");
    }
    Ok(Some(remaining))
}
#[pyfunction]
fn delegation_usage<'p>(actual: &Obj<'p>, tools: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = actual.py();
    let result = py
        .import("eva.contracts.delegated_work")?
        .getattr("DelegatedWorkUsage")?;
    if actual.getattr("measurement")?.eq("unmeasured")? {
        return result.call_method0("unmeasured");
    }
    let inputs = actual.getattr("input_tokens")?;
    let outputs = actual.getattr("output_tokens")?;
    result.call(
        (),
        Some(&dict!(py,"contract"=>"DelegatedWorkUsage/v1","schema_version"=>1,
        "measurement"=>"partial","completed_model_responses"=>actual.getattr("model_attempts")?,
        "tool_calls"=>tools,"input_tokens"=>&inputs,"output_tokens"=>&outputs,
        "total_tokens"=>inputs.add(&outputs)?,"cost_usd_micros"=>py.None())),
    )
}
#[pyfunction]
fn delegation_budget(grant: &Obj<'_>, actual: &Obj<'_>, args: &Obj<'_>) -> PyResult<String> {
    let py = grant.py();
    let measurement = actual.getattr("measurement")?;
    let measured = measurement.eq("measured")?;
    let limits = PyDict::new(py);
    let used = PyDict::new(py);
    let remaining = PyDict::new(py);
    for (field, key) in [
        ("model_runs", "model_attempts"),
        ("input_tokens", "input_tokens"),
        ("output_tokens", "output_tokens"),
    ] {
        let maximum = grant.getattr(format!("maximum_{field}"))?;
        let amount = actual.getattr(key)?;
        let left = if measured {
            Some(
                maximum
                    .extract::<i128>()?
                    .saturating_sub(amount.extract()?)
                    .max(0),
            )
        } else {
            None
        };
        limits.set_item(field, maximum)?;
        used.set_item(field, amount)?;
        remaining.set_item(field, left)?;
    }
    let tools = grant.getattr("maximum_tool_calls")?.extract::<i64>()?;
    let calls = args.get_item("calls")?.extract::<i64>()?;
    let dispatches = args.get_item("dispatches")?.extract::<i64>()?;
    limits.set_item("tool_calls", tools)?;
    for side in ["output", "input"] {
        limits.set_item(
            format!("{side}_tokens_per_response"),
            args.get_item(format!("response_{side}_tokens"))?,
        )?;
    }
    used.set_item("tool_calls", calls)?;
    used.set_item("tool_dispatches", dispatches)?;
    remaining.set_item("tool_calls", tools.saturating_sub(calls.max(dispatches)).max(0))?;
    let caps = default_attr(grant, "capability_ids")?;
    if !caps.is_none() && caps.contains("run_tool_program")? {
        let calls_left = tools.saturating_sub(calls).saturating_sub(1);
        let rounds_left = tools.saturating_sub(dispatches).saturating_sub(1) / 2;
        remaining.set_item("program_external_calls", calls_left.min(rounds_left).max(0))?;
    }
    remaining.set_item("wall_seconds", args.get_item("remaining_wall_seconds")?)?;
    let rounds = if measured {
        Some(
            grant
                .getattr("maximum_completed_model_responses")?
                .sub(actual.getattr("model_attempts")?)?,
        )
    } else {
        None
    };
    let headroom = rounds.unwrap_or_else(|| py.None().into_bound(py));
    let (projection, guidance) =
        crate::evidence::completion_capacity(&remaining, &args.get_item("receipts")?, &headroom)?;
    let context = dict!(py,"measurement"=>measurement,"limits"=>limits,"used"=>used,"remaining"=>remaining);
    context.call_method1("update", (projection,))?;
    let clock = args.get_item("observed_at")?;
    if !clock.is_none() {
        if !aware(&clock)? {
            return invalid("execution observation requires an aware host clock");
        }
        context.set_item("execution_observed_at_utc", stamp(&clock)?)?;
        context.set_item("source_message_timestamp_is_historical", true)?;
    }
    let body =
        py.import("json")?
            .call_method("dumps", (context,), Some(&dict!(py,"separators"=>(",",":"))))?;
    Ok(format!("Resterend budget van deze poging (null = onbekend, deelmeting is onvolledig): {body} {}Elke modelcall betaalt eerdere context en toolresultaten opnieuw. Haal alleen noodzakelijke gegevens op. Reserveer een call voor het eindantwoord. wall_seconds bij responsstart omvat denken, uitvoering, opslaan, teruglezen en opleveren. Rond af zodra het bewijs volstaat. Sla geen controle over. Past essentieel werk niet, bewaar de voortgang zonder voltooiing te claimen of mandaat, deadline of budget te verruimen.",guidance))
}
#[pyfunction]
fn delegation_memory_scope<'p>(source: &Obj<'p>) -> PyResult<Dict<'p>> {
    let py = source.py();
    let audience = source.getattr("audience")?;
    match audience.getattr("kind")?.extract::<String>()?.as_str() {
        "private_person" => {
            let value = dict!(py,"kind"=>"person","principal_id"=>source.getattr("principal_id")?);
            let project = source.getattr("project_id")?;
            if !project.is_none() {
                value.set_item("kind", "person_project")?;
                value.set_item("project_id", project)?
            }
            let observation = source.getattr("observation_binding")?;
            if !observation.is_none() {
                value.set_item(
                    "observation_binding_sha256",
                    observation.getattr("binding_sha256")?,
                )?
            }
            Ok(value)
        }
        "household" => Ok(dict!(py,"kind"=>"household","household_id"=>audience.getattr("household_id")?)),
        "telegram_group" => {
            Ok(dict!(py,"kind"=>"telegram_group","group_chat_id"=>audience.getattr("group_chat_id")?))
        }
        _ => conflict(py, "background memory audience is unsupported"),
    }
}
#[pyfunction]
fn delegation_query(memory: &Obj<'_>, query: &Obj<'_>) -> PyResult<String> {
    let py = memory.py();
    let source = memory.getattr("_source")?;
    let msg = "background memory query differs from its source";
    for k in [
        "tenant_id",
        "installation_id",
        "principal_id",
        "audience",
        "conversation_id",
        "project_id",
    ] {
        if query.getattr(k)?.ne(source.getattr(k)?)? {
            return conflict(py, msg);
        }
    }
    if query
        .getattr("subject_ids")?
        .ne((source.getattr("principal_id")?,))?
        || query.getattr("scope")?.ne(memory.getattr("_scope")?)?
        || query.getattr("query_purpose")?.ne("conversation_reply")?
    {
        return conflict(py, msg);
    }
    let task = memory.getattr("_task")?.extract::<String>()?;
    let bound = py
        .import("eva.application.background_execution")?
        .call_method1("independent_task", (&source,))?;
    let original = source.getattr("text")?;
    let raw = query.getattr("query_text")?;
    let mut text = if bound.is_truthy()? {
        raw.call_method1("replace", (&original, &bound))?
            .extract::<String>()?
    } else {
        raw.extract()?
    };
    // An independent request may already have replaced the whole query.
    if text != task {
        text.push_str("\nGebonden achtergrondopdracht: ");
        text.push_str(&task)
    }
    let correction = memory.getattr("_latest_correction")?;
    if correction.is_truthy()? {
        text.push_str("\nMeest recente bijsturing van de eigenaar: ");
        text.push_str(&correction.extract::<String>()?)
    }
    Ok(text)
}
#[pyfunction]
fn delegation_corrections<'p>(items: &Obj<'p>) -> PyResult<Bound<'p, PyTuple>> {
    let mut seen = HashSet::new();
    let mut result = Vec::new();
    for i in (0..items.len()?).rev() {
        let text = items.get_item(i)?.get_item("instruction")?.extract::<String>()?;
        if seen.insert(text.clone()) {
            result.push(format!("Bewaarde bijsturing van de eigenaar, in volgorde; latere correcties vervangen eerdere alleen waar ze botsen: {text}"))
        }
    }
    PyTuple::new(items.py(), result.into_iter().rev())
}
#[pyfunction]
fn delegation_proposal(receipts: &Obj<'_>) -> PyResult<bool> {
    for receipt in receipts.try_iter()? {
        let receipt = receipt?;
        let call = receipt.getattr("call")?;
        if call.getattr("name")?.ne("manage_own_runtime_repair")?
            || get(&call.getattr("arguments")?, "action")?.ne("submit")?
        {
            continue;
        }
        let output = receipt.getattr("output")?;
        let result = get(&output, "operation_result")?;
        if get(&output, "status")?.eq("verified")?
            && result.is_instance_of::<PyDict>()
            && get(&result, "state")?.eq("awaiting_independent_review")?
            && flag(&get(&result, "accepted")?, true)
            && flag(&get(&result, "installed")?, false)
            && flag(&get(&result, "requires_independent_review")?, true)
        {
            let sha = get(&result, "candidate_sha256")?;
            if sha.is_instance_of::<PyString>() && sha.len()? == 64 {
                return Ok(true);
            }
        }
    }
    Ok(false)
}
fn at_capacity(grant: &Obj<'_>, field: &str, current: &Obj<'_>) -> PyResult<bool> {
    let limit = default_attr(grant, field)?;
    Ok(!limit.is_none() && current.ge(limit)?)
}

// A completed reply is valid exactly at its ceiling. Reserve room only when
// the worker needs another round, using the current journal, not prompt text.
#[pyfunction]
fn delegation_continuation_budget(
    grant: &Obj<'_>,
    actual: &Obj<'_>,
    actions: &Obj<'_>,
    kind: &str,
) -> PyResult<bool> {
    let py = grant.py();
    let attempts = actual.getattr("model_attempts")?;
    let input = actual.getattr("input_tokens")?;
    let output = actual.getattr("output_tokens")?;
    let blocked = kind == "blocked";
    if actual.getattr("measurement")?.ne("measured")?
        || attempts.is_none()
        || input.is_none()
        || output.is_none()
    {
        if blocked {
            return Ok(false);
        }
        return failure(
            py,
            RUNNER,
            "_UnfinishedWorkPlan",
            "remaining attempt usage is not measured",
        );
    }
    let (rounds, tools, msg) = match kind {
        "blocked" => (3, 2, "task plan contains a recorded blocker"),
        "website" => (1, 0, "remaining attempt budget cannot recover hidden answer"),
        "rejection" => (1, 1, "remaining attempt budget cannot recover invalid tool call"),
        "continue" => (1, 1, "remaining attempt budget cannot continue the plan"),
        _ => return invalid("unknown continuation budget"),
    };
    let before_last = attempts.add(rounds - 1)?;
    let exhausted_tools = tools > 0
        && actions
            .getattr("calls")?
            .extract::<u64>()?
            .max(actions.getattr("dispatches")?.extract::<u64>()?)
            .saturating_add(tools)
            > grant.getattr("maximum_tool_calls")?.extract::<u64>()?;
    if exhausted_tools
        || before_last.ge(grant.getattr("maximum_model_runs")?)?
        || at_capacity(grant, "maximum_completed_model_responses", &before_last)?
        || input.ge(grant.getattr("maximum_input_tokens")?)?
        || output.ge(grant.getattr("maximum_output_tokens")?)?
        || at_capacity(grant, "maximum_total_tokens", &input.add(output)?)?
    {
        if blocked {
            return Ok(false);
        }
        return exhausted(py, msg);
    }
    Ok(true)
}
register!(
    delegation_continuation_budget,
    delegation_limits,
    delegation_usage,
    delegation_budget,
    delegation_memory_scope,
    delegation_query,
    delegation_corrections,
    delegation_proposal
);
