//! Resolve retained ancestry once. Accumulate model usage only after each row's
//! authority, stop status, accounting snapshot and request IDs have been checked.
use super::*;
use pyo3::types::PyTuple;
use std::collections::{HashMap, HashSet};

const ACTOR: [&str; 3] = ["tenant_id", "installation_id", "principal_id"];
fn identity<'p>(source: &Obj<'p>) -> PyResult<Obj<'p>> {
    let id = PyDict::new(source.py());
    for k in ACTOR {
        id.set_item(k, source.get_item(k)?)?
    }
    Ok(id.into_any())
}
fn follows(child: &Obj<'_>, parent: &Obj<'_>, spec: &Obj<'_>) -> PyResult<bool> {
    let new = get(child, "generation")?;
    let old = get(parent, "generation")?;
    if !new.is_exact_instance_of::<PyInt>() || !old.is_exact_instance_of::<PyInt>() || new.ne(old.add(1)?)?
    {
        return Ok(false);
    }
    for k in [
        "execution_id",
        "source",
        "source_ingress_sha256",
        "grant",
        "owner_principal_id",
        "principal_binding_id",
        "audience",
        "episode_id",
        "contract",
        "task",
    ] {
        let v = get(parent, k)?;
        if get(child, k)?.ne(&v)? || v.ne(get(spec, k)?)? {
            return Ok(false);
        }
    }
    Ok(true)
}
fn succeeded(row: &Obj<'_>) -> PyResult<bool> {
    let state = row.get_item("state")?;
    Ok(state.eq("succeeded")? || state.eq("verified")?)
}
#[pyfunction]
fn component_execution<'p>(
    rows: &Obj<'p>,
    task: &Obj<'p>,
    scope: &Obj<'p>,
    sha: &Obj<'p>,
    strict: bool,
) -> PyResult<(Vec<Obj<'p>>, &'static str)> {
    let py = rows.py();
    let by_id = PyDict::new(py);
    let children = PyDict::new(py);
    for row in rows.try_iter()? {
        let row = row?;
        by_id.set_item(row.get_item("work_id")?, row)?;
    }
    if by_id.len() != rows.len()? {
        return invalid("application continuation has duplicate work");
    }
    let Some(mut current) = by_id.get_item(task)? else {
        return invalid("application task is unavailable");
    };
    let spec = current.get_item("spec_payload")?;
    if sha.call1((identity(&spec.get_item("source")?)?,))?.ne(scope)? {
        return invalid("application source differs");
    }
    let visited = PySet::empty(py)?;
    loop {
        let child = current.get_item("spec_payload")?;
        let Some(parent) = by_id.get_item(get(&child, "parent_task_id")?)? else { break };
        let id = current.get_item("work_id")?;
        if visited.contains(&id)? {
            return invalid("application continuation cycle");
        }
        visited.add(id)?;
        if !follows(&child, &parent.get_item("spec_payload")?, &spec)? {
            return invalid("application continuation authority differs");
        }
        current = parent;
    }
    let generation = get(&current.get_item("spec_payload")?, "generation")?;
    if !generation.is_exact_instance_of::<PyInt>() || generation.ne(1)? {
        return invalid("application continuation root is missing");
    }
    visited.clear();
    let mut chain = Vec::new();
    loop {
        let id = current.get_item("work_id")?;
        if visited.contains(&id)? {
            return invalid("application continuation cycle");
        }
        visited.add(&id)?;
        chain.push(current.clone());
        if !current.get_item("stop_requested_at")?.is_none() || current.get_item("state")?.eq("stopped")? {
            return Ok((chain, "cancelled"));
        }
        // Build once, only after the root's stop check. Retain all branches:
        // a second eligible successor is a conflict, not a tie to resolve.
        if chain.len() == 1 {
            for (_, row) in by_id.iter() {
                let parent = get(&row.get_item("spec_payload")?, "parent_task_id")?;
                if !parent.is_instance_of::<PyString>() && !parent.is_none() {
                    continue;
                }
                let entry = children.call_method1("setdefault", (parent, PyList::empty(py)))?;
                entry.call_method1("append", (row,))?;
            }
        }
        let mut next = None;
        if let Some(items) = children.get_item(id)? {
            let parent = current.get_item("spec_payload")?;
            for row in items.try_iter()? {
                let row = row?;
                if follows(&row.get_item("spec_payload")?, &parent, &spec)? && next.replace(row).is_some() {
                    return invalid("application continuation is ambiguous");
                }
            }
        }
        let Some(child) = next else {
            if !visited.contains(task)? || (strict && visited.len() != by_id.len()) {
                return invalid("application continuation is not one validated chain");
            }
            return Ok((chain, if succeeded(&current)? { "ready" } else { "waiting" }));
        };
        current = child;
    }
}
#[pyfunction]
fn component_lifecycle_origin(
    origin: &Obj<'_>,
    spec: &Obj<'_>,
    turn: &Obj<'_>,
    scope: &Obj<'_>,
) -> PyResult<bool> {
    if !origin.is_instance_of::<PyDict>()
        || get(origin, "kind")?.ne("registered_lifecycle_technical_probe")?
        || get(origin, "stage")?.ne("construction")?
    {
        return Ok(false);
    }
    for k in ["ownerAuthoredText", "selfChosenInitiative", "foreground_contact_used"] {
        if !flag(&get(origin, k)?, false) {
            return Ok(false);
        }
    }
    for k in [
        "registration_sha256",
        "resources_sha256",
        "runtime_admission_sha256",
        "input_sha256",
        "scope_sha256",
    ] {
        if !hash(&get(origin, k)?) {
            return Ok(false);
        }
    }
    let src = spec.get_item("source")?;
    let actor = group(origin, "actor")?;
    let id = group(origin, "identity")?;
    if origin.get_item("scope_sha256")?.ne(scope)? || scope.ne(canonical(&identity(&src)?)?)? {
        return Ok(false);
    }
    for k in ACTOR {
        if get(&actor, k)?.ne(src.get_item(k)?)? {
            return Ok(false);
        }
    }
    if get(&actor, "principal_id")?.ne(spec.get_item("owner_principal_id")?)?
        || get(&actor, "principal_binding_id")?.ne(spec.get_item("principal_binding_id")?)?
        || get(&id, "task_id")?.ne(spec.get_item("work_id")?)?
        || get(&id, "conversation_id")?.ne(src.get_item("conversation_id")?)?
        || get(&id, "message_id")?.ne(src.get_item("message_id")?)?
        || get(&id, "source_ingress_sha256")?.ne(spec.get_item("source_ingress_sha256")?)?
        || get(origin, "spec_sha256")?.ne(canonical(spec)?)?
        || get(origin, "task_sha256")?
            .ne(source::digest(&spec.get_item("task")?.call_method0("encode")?)?)?
    {
        return Ok(false);
    }
    let project = turn.getattr("project_id")?;
    let reg = origin.get_item("registration_sha256")?.extract::<String>()?;
    Ok(get(origin, "project_id")?.eq(&project)?
        && (project.eq(format!("component-work-evaluation:{reg}:construction"))?
            || project.eq(format!("component-work-strategy:{reg}"))?))
}
fn bytes_hex<'p>(val: &Obj<'p>) -> PyResult<Obj<'p>> {
    val.py().import("builtins")?.call_method1("bytes", (val,))?.call_method0("hex")
}
fn counter(v: &Obj<'_>) -> PyResult<bool> {
    Ok(v.is_exact_instance_of::<PyInt>() && v.ge(0)?)
}
fn same_tokens(left: &Obj<'_>, right: &Obj<'_>) -> PyResult<bool> {
    Ok(left.getattr("input_tokens")?.eq(right.getattr("input_tokens")?)?
        && left.getattr("output_tokens")?.eq(right.getattr("output_tokens")?)?)
}
fn aggregate<'p>(class: &Obj<'p>, items: Vec<Obj<'p>>) -> PyResult<Obj<'p>> {
    class.call_method1("aggregate", (PyTuple::new(class.py(), items)?,))
}

const REQUEST_SET: &str = "physical usage request set differs";
const REQUEST_MAPPING: &str = "physical usage request mapping invalid";
const REQUEST_BINDING: &str = "physical usage request binding differs";
struct EventPair<'p> {
    events: HashMap<String, Obj<'p>>,
    tools: Obj<'p>,
}
fn requests<'p>(events: &Obj<'p>, supplement: &Obj<'p>) -> PyResult<HashMap<String, EventPair<'p>>> {
    let mut grouped: HashMap<String, HashMap<String, Obj<'p>>> = HashMap::new();
    for ev in events.try_iter()? {
        let ev = ev?;
        let data = ev.get_item("data")?;
        let id = get(&data, "request_id")?;
        if !text(&id, usize::MAX)? {
            return invalid("physical usage journal identity invalid");
        }
        let pair = grouped.entry(id.extract()?).or_default();
        if pair.insert(ev.get_item("event_type")?.extract()?, data).is_some() {
            return invalid("physical usage journal duplicate");
        }
    }
    let bindings = supplement.get_item("request_bindings")?;
    if !bindings.is_instance_of::<PyList>() {
        return invalid(REQUEST_MAPPING);
    }
    let mut mapped = HashMap::new();
    for binding in bindings.try_iter()? {
        let b = binding?;
        if !fields(&b, &["journal_request_id", "physical_request_id", "response_tool_calls"])?
            || !text(&b.get_item("journal_request_id")?, usize::MAX)?
            || !text(&b.get_item("physical_request_id")?, usize::MAX)?
            || !counter(&b.get_item("response_tool_calls")?)?
        {
            return invalid(REQUEST_MAPPING);
        }
        let journal: String = b.get_item("journal_request_id")?.extract()?;
        let Some(events) = grouped.remove(&journal) else { return invalid(REQUEST_SET) };
        let pair = EventPair { events, tools: b.get_item("response_tool_calls")? };
        if mapped.insert(b.get_item("physical_request_id")?.extract()?, pair).is_some() {
            return invalid(REQUEST_SET);
        }
    }
    let mut seen = HashSet::new();
    for r in supplement.get_item("requests")?.try_iter()? {
        let Ok(id) = r?.get_item("request_id")?.extract::<String>() else { return invalid(REQUEST_SET) };
        if !mapped.contains_key(&id) || !seen.insert(id) {
            return invalid(REQUEST_SET);
        }
    }
    if !grouped.is_empty() || seen.len() != mapped.len() {
        return invalid(REQUEST_SET);
    }
    Ok(mapped)
}
#[pyfunction]
fn component_ancestor_usage<'p>(
    row: &Obj<'p>,
    usage: &Obj<'p>,
    events: &Obj<'p>,
    supplement: &Obj<'p>,
) -> PyResult<(Obj<'p>, Obj<'p>)> {
    let py = row.py();
    let model_type = py.import("eva.application.conversation")?.getattr("ConversationModelUsage")?;
    let work_type = py.import("eva.contracts.delegated_work")?.getattr("DelegatedWorkUsage")?;
    let spec = row.get_item("spec_payload")?;
    let payload = row.get_item("usage_payload")?;
    let digest = bytes_hex(&row.get_item("usage_sha256")?)?;
    let state = row.get_item("state")?;
    let work = row.get_item("work_id")?;
    let snapshot = object!(py,"work_id"=>&work,"state"=>&state,"call_id"=>row.get_item("call_id")?,
        "usage_payload"=>&payload,"spec_sha256"=>canonical(&spec)?,"usage_sha256"=>&digest);
    if (!state.eq("failed")? && !state.eq("ambiguous")?)
        || !row.get_item("call_id")?.is_truthy()?
        || !row.get_item("stop_requested_at")?.is_none()
        || usage.getattr("measurement")?.ne("partial")?
        || supplement.get_item("work_id")?.ne(&work)?
        || supplement.get_item("snapshot_sha256")?.ne(canonical(&snapshot)?)?
        || supplement.get_item("journal_sha256")?.ne(canonical(events)?)?
        || digest.ne(canonical(&payload)?)?
    {
        return invalid("physical usage ancestor snapshot differs");
    }
    let physical = supplement.get_item("requests")?;
    let mut mapped = requests(events, supplement)?;
    let source = spec.get_item("source")?;
    let scope = canonical(&identity(&source)?)?;
    let mut known = Vec::new();
    let mut measured = Vec::new();
    let mut missing = false;
    for item in physical.try_iter()? {
        let item = item?;
        let id = item.get_item("identity")?;
        let raw = item.get_item("usage")?;
        let request: String = item.get_item("request_id")?.extract()?;
        let Some(pair) = mapped.remove(&request) else { return invalid(REQUEST_SET) };
        let Some(recorded) = pair.events.get("CONVERSATION_MODEL_RECORDED") else {
            return invalid(REQUEST_BINDING);
        };
        if !pair.events.contains_key("CONVERSATION_MODEL_ADMITTED")
            || recorded.is_none()
            || get(&id, "task_id")?.ne(&work)?
            || get(&id, "scope_sha256")?.ne(&scope)?
            || get(&id, "source_ingress_sha256")?.ne(spec.get_item("source_ingress_sha256")?)?
            || get(&id, "conversation_id")?.ne(source.get_item("conversation_id")?)?
            || get(&id, "message_id")?.ne(source.get_item("message_id")?)?
            || item
                .get_item("runtime_projection")?
                .get_item("release")?
                .get_item("model_profile_release_sha256")?
                .ne(spec.get_item("model_profile_release_sha256")?)?
            || item.get_item("model")?.ne(supplement.get_item("model")?)?
            || item.get_item("role")?.ne(supplement.get_item("role")?)?
            || item.get_item("reasoning_effort")?.ne(supplement.get_item("reasoning_effort")?)?
            || item.get_item("role")?.ne("work")?
        {
            return invalid(REQUEST_BINDING);
        }
        let native = model_type.call_method1("from_wire", (recorded.get_item("usage")?,))?;
        let counts = "physical usage counters invalid";
        if !fields(&raw, &["input_tokens", "output_tokens", "total_tokens"])? {
            return invalid(counts);
        }
        let inputs = raw.get_item("input_tokens")?;
        let outputs = raw.get_item("output_tokens")?;
        let total = raw.get_item("total_tokens")?;
        if !counter(&inputs)?
            || !counter(&outputs)?
            || !counter(&total)?
            || total.ne(inputs.add(&outputs)?)?
        {
            return invalid(counts);
        }
        let measurement = native.getattr("measurement")?;
        if measurement.eq("measured")? {
            if native.getattr("model_attempts")?.ne(1)?
                || native.getattr("tool_calls")?.ne(&pair.tools)?
                || native.getattr("input_tokens")?.ne(&inputs)?
                || native.getattr("output_tokens")?.ne(&outputs)?
            {
                return invalid("physical usage known request differs");
            }
            known.push(native.clone());
            measured.push(native);
        } else if measurement.eq("unmeasured")?
            && get(recorded, "outcome")?.eq("failed")?
            && flag(&get(recorded, "local_stream_closed")?, true)
            && pair.tools.eq(0)?
        {
            missing = true;
            measured.push(model_type.call1(("measured", 1, 0, inputs, outputs))?);
        } else {
            return invalid("physical usage is not a closed failed request");
        }
    }
    let original = work_type.call_method1("model_validate", (payload,))?;
    let prior = aggregate(&model_type, known)?;
    let n = physical.len()?;
    if !missing
        || original.getattr("measurement")?.eq("unmeasured")?
        || !same_tokens(&original, &prior)?
        || original.getattr("completed_model_responses")?.ne(n)?
        || original.getattr("tool_calls")?.is_none()
        || usage.getattr("model_attempts")?.ne(n)?
        || !same_tokens(usage, &prior)?
    {
        return invalid("physical usage retained known totals differ");
    }
    let model = aggregate(&model_type, measured)?;
    let inputs = model.getattr("input_tokens")?;
    let outputs = model.getattr("output_tokens")?;
    let update = object!(py,"measurement"=>"partial","completed_model_responses"=>n,
        "input_tokens"=>&inputs,"output_tokens"=>&outputs,"total_tokens"=>inputs.add(&outputs)?,"cost_usd_micros"=>py.None());
    let kwargs = PyDict::new(py);
    kwargs.set_item("update", update)?;
    let terminal = original.call_method("model_copy", (), Some(&kwargs))?;
    Ok((model, terminal))
}
const TOTALS: [&str; 6] = [
    "completed_model_responses",
    "tool_calls",
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cost_usd_micros",
];
#[pyfunction]
fn component_usage_summary<'p>(
    chain: &Obj<'p>,
    reader: &Obj<'p>,
    active: bool,
    physical: &Obj<'p>,
) -> PyResult<(Obj<'p>, Option<Obj<'p>>)> {
    let py = chain.py();
    let model_type = py.import("eva.application.conversation")?.getattr("ConversationModelUsage")?;
    let work_type = py.import("eva.contracts.delegated_work")?.getattr("DelegatedWorkUsage")?;
    let supplied = PyDict::new(py);
    for item in physical.try_iter()? {
        let item = item?;
        supplied.set_item(item.get_item("work_id")?, item)?;
    }
    if supplied.len() != physical.len()? {
        return invalid("duplicate physical usage ancestor");
    }
    let n = chain.len()?;
    if !supplied.is_empty() {
        for (i, row) in chain.try_iter()?.enumerate() {
            if supplied.contains(row?.get_item("work_id")?)?
                && (active || i + 1 == n || !succeeded(&chain.get_item(n - 1)?)?)
            {
                return invalid("physical usage requires a genuinely completed successor");
            }
        }
    }
    let mut usages = Vec::new();
    let mut terminal = Vec::new();
    for (index, row) in chain.try_iter()?.enumerate() {
        let row = row?;
        let work = row.get_item("work_id")?;
        let supplement = supplied.get_item(&work)?;
        let observed = reader.call1((work, supplement.is_some()))?;
        let usage = observed.get_item(0)?;
        if let Some(extra) = supplement {
            let (model, retained) = component_ancestor_usage(&row, &usage, &observed.get_item(1)?, &extra)?;
            usages.push(model);
            terminal.push(retained);
            continue;
        }
        if usage.getattr("measurement")?.ne("measured")? {
            return invalid("execution journal usage is incomplete");
        }
        usages.push(usage.clone());
        if active && index + 1 == n {
            continue;
        }
        let payload = row.get_item("usage_payload")?;
        let digest = row.get_item("usage_sha256")?;
        if payload.is_none() || digest.is_none() || bytes_hex(&digest)?.ne(canonical(&payload)?)? {
            return invalid("execution terminal usage is not retained");
        }
        let retained = work_type.call_method1("model_validate", (payload,))?;
        let failure = "execution terminal usage is incomplete or differs";
        if retained.getattr("measurement")?.eq("unmeasured")? || !same_tokens(&retained, &usage)? {
            return invalid(failure);
        }
        for &k in &TOTALS[..5] {
            if retained.getattr(k)?.is_none() {
                return invalid(failure);
            }
        }
        terminal.push(retained);
    }
    let model = aggregate(&model_type, usages)?;
    if active {
        return Ok((model, None));
    }
    let totals = PyDict::new(py);
    let mut level = "measured";
    for value in &terminal {
        if value.getattr("measurement")?.ne("measured")? {
            level = "partial"
        }
    }
    for k in TOTALS {
        let mut total = 0_i64.into_pyobject(py)?.into_any();
        for value in &terminal {
            let amount = value.getattr(k)?;
            if amount.is_none() {
                total = amount;
                break;
            }
            total = total.add(amount)?;
        }
        totals.set_item(k, total)?;
    }
    totals.set_item("contract", "DelegatedWorkUsage/v1")?;
    totals.set_item("schema_version", 1)?;
    totals.set_item("measurement", level)?;
    let options = PyDict::new(py);
    options.set_item("mode", "json")?;
    let retained = work_type.call((), Some(&totals))?.call_method("model_dump", (), Some(&options))?;
    Ok((model, Some(retained)))
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(component_execution, m)?)?;
    m.add_function(wrap_pyfunction!(component_lifecycle_origin, m)?)?;
    m.add_function(wrap_pyfunction!(component_ancestor_usage, m)?)?;
    m.add_function(wrap_pyfunction!(component_usage_summary, m)?)
}
