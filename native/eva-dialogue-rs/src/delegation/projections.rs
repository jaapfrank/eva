//! Private draft readback and outcome retention. The host owns transaction
//! locks and authority checks. Stored bytes, receipts and grants remain distinct.
use super::*;
use crate::chain_checks::digest as payload_digest;

const DRAFT: &str = "eva.adapters.postgres.private_work_draft";
const DRAFT_ACTION: &str = "save_private_draft";
const LABEL: &str = "Privéconcept · ";
const SAVED: &str = "EvaPrivateDraftSaved/v1";

#[pyfunction]
fn delegation_draft_admitted(
    spec: &Obj<'_>,
    guard: &Obj<'_>,
    turn: &Obj<'_>,
    source: &Obj<'_>,
    engine: &Obj<'_>,
) -> PyResult<bool> {
    let py = spec.py();
    if !spec.get_type().is(&py.import(CONTRACT)?.getattr("DelegatedInitiativeDigitalWorkSpec")?)
        || !guard.get_type().is(&py.import(DRAFT)?.getattr("NativeInitiativeGuard")?)
        || guard.getattr("work_spec")?.ne(spec)?
        || !guard.getattr("resume_work")?.is_none()
        || turn.ne(source)?
        || turn.ne(guard.getattr("turn")?)?
        || !guard.getattr("authority")?.getattr("owner")?.getattr("_engine")?.is(engine)
    {
        return Ok(false);
    }
    let ids = spec.getattr("grant")?.getattr("capability_ids")?;
    if !ids.contains(DRAFT_ACTION)? {
        return Ok(false);
    }
    for id in ids.try_iter()? {
        if !matches!(id?.extract::<&str>()?, DRAFT_ACTION | "save_work_progress") {
            return Ok(false);
        }
    }
    Ok(true)
}

fn render(call: &Obj<'_>) -> PyResult<String> {
    let py = call.py();
    let api = py.import(DRAFT)?;
    if !call.is_instance(&api.getattr("ConversationActionCall")?)?
        || call.getattr("name")?.ne(DRAFT_ACTION)?
    {
        return conflict(py, "private draft action differs");
    }
    let args = call.getattr("arguments")?;
    py.import("eva.application.schema_validation")?
        .call_method1("validate_schema_value", (&args, api.getattr("_SCHEMA")?, "private_draft"))?;
    let title = args.get_item("title")?;
    let body = args.get_item("content")?;
    let heading = title.call_method1("removeprefix", (LABEL,))?;
    let text = format!("# {LABEL}{}\n\n{}", heading.extract::<&str>()?, body.extract::<&str>()?);
    if !nonempty(&heading)?
        || !nonempty(&body)?
        || title.call_method0("splitlines")?.ne(PyList::new(py, [&title])?)?
        || text.contains('\0')
        || text.chars().count() > 5000
    {
        return conflict(py, "private draft title, content or size differs");
    }
    Ok(text)
}

fn output_hash(call: &Obj<'_>) -> PyResult<(String, String)> {
    let text = render(call)?;
    let hash = digest(PyString::new(call.py(), &text).as_any())?;
    Ok((text, hash))
}

fn binding(call: &Obj<'_>, output: &Obj<'_>) -> PyResult<String> {
    let data = dict!(call.py(), "action"=>call.getattr("name")?, "call_id"=>call.getattr("call_id")?,
        "arguments"=>call.getattr("arguments")?, "receipt"=>output);
    canonical(data.as_any())
}

fn saved<'p>(spec: &Obj<'p>, call: &Obj<'p>, step: &Obj<'p>) -> PyResult<Dict<'p>> {
    let (_, hash) = output_hash(call)?;
    let py = spec.py();
    let identity = dict!(py, "execution_id"=>spec.getattr("execution_id")?,
        "source"=>wire(&spec.getattr("source")?)?,
        "source_ingress_sha256"=>spec.getattr("source_ingress_sha256")?);
    Ok(dict!(py, "identity"=>identity, "work_id"=>spec.getattr("work_id")?, "step_index"=>step,
        "call_id"=>call.getattr("call_id")?, "arguments"=>call.getattr("arguments")?.call_method0("copy")?,
        "output_sha256"=>hash))
}

#[pyfunction]
fn delegation_draft_output(receipt: &Obj<'_>) -> PyResult<Option<String>> {
    let py = receipt.py();
    if !receipt.get_type().is(&py.import(DRAFT)?.getattr("_Readback")?) {
        return Ok(None);
    }
    let call = receipt.getattr("call")?;
    let output = receipt.getattr("output")?;
    let (text, hash) = output_hash(&call)?;
    if get(&output, "status")?.eq("verified")?
        && get(&output, "contract")?.eq(SAVED)?
        && get(&output, "output_sha256")?.eq(hash)?
        && receipt.getattr("binding")?.eq(binding(&call, &output)?)?
    {
        return Ok(Some(text));
    }
    Ok(None)
}

// A resumed task can read only the earlier slots of its own admitted chain.
// The host has already checked the full guard before loading the events.
fn generations<'p>(spec: &Obj<'p>, ancestors: &Obj<'p>) -> PyResult<Dict<'p>> {
    let py = spec.py();
    let count = spec.getattr("generation")?.extract::<usize>()?;
    let mut id = spec.getattr("work_id")?;
    let result = dict!(py, &id=>count);
    if count > 1 {
        let mut hash = spec.getattr("sha256")?;
        for event in py.import("builtins")?.call_method1("reversed", (ancestors,))?.try_iter()? {
            let event = event?;
            if event.getattr("event_type")?.ne("PERSONAL_INITIATIVE_WORK_RESUMED")? {
                continue;
            }
            let data = event.getattr("payload")?.get_item("data")?;
            if data.get_item("work_id")?.eq(&id)? && data.get_item("spec_sha256")?.eq(&hash)? {
                id = data.get_item("previous_work_id")?;
                hash = data.get_item("previous_spec_sha256")?;
                result.set_item(&id, data.get_item("generation")?.sub(1)?)?;
            }
        }
        let root = spec.getattr("execution_id")?;
        if result.len() != count || result.call_method1("get", (root,))?.ne(1)? {
            return conflict(py, "private draft admission chain differs");
        }
    }
    Ok(result)
}

// Rebuild only the requested receipt. Other revisions must still pass every
// provenance check, but retaining their full private drafts serves no purpose.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn storage_draft_history<'p>(
    py: Python<'p>,
    events: &Obj<'p>,
    thread: &str,
    spec: &Obj<'p>,
    ancestors: &Obj<'p>,
    requested: &Obj<'p>,
    latest: bool,
    requested_call: &Obj<'p>,
) -> PyResult<(Option<Obj<'p>>, usize, Option<Dict<'p>>)> {
    let api = py.import(DRAFT)?;
    let limit = spec.getattr("grant")?.getattr("maximum_tool_calls")?.extract::<i64>()?;
    let bound = spec.getattr("generation")?.add(1)?.mul(limit)?;
    if !requested.is_exact_instance_of::<PyInt>() || requested.lt(0)? || requested.ge(&bound)? {
        return conflict(py, "private draft step differs");
    }
    let n = events.len()?;
    let proposed =
        if requested_call.is_none() { None } else { Some(saved(spec, requested_call, requested)?) };
    if n == 0 {
        return Ok((None, 0, proposed));
    }
    let generations = generations(spec, ancestors)?;
    let mut seen = HashSet::new();
    let mut previous = -1;
    let mut generation = 1;
    let mut receipt = None;
    for (i, event) in events.try_iter()?.enumerate() {
        let event = event?;
        let rev = i + 1;
        let payload = event.getattr("payload")?;
        let data = payload.call_method1("get", ("data",))?;
        if event.getattr("event_type")?.ne("PRIVATE_WORK_DRAFT_SAVED")?
            || event.getattr("sequence")?.ne(rev)?
            || event.getattr("thread_id")?.ne(thread)?
            || !data.is_instance_of::<PyDict>()
            || event.getattr("payload_sha256")?.ne(payload_digest(&payload)?)?
        {
            return conflict(py, "private draft event differs");
        }
        let get = |key: &str| data.call_method1("get", (key,));
        let bad = "private draft step binding differs";
        let step = get("step_index")?;
        let work = get("work_id")?;
        let identifier = get("call_id")?;
        let args = get("arguments")?;
        if !step.is_exact_instance_of::<PyInt>()
            || !work.is_instance_of::<PyString>()
            || !args.is_instance_of::<PyDict>()
        {
            return conflict(py, bad);
        }
        let Ok(step) = step.extract::<i64>() else {
            return conflict(py, bad);
        };
        let Ok(id) = identifier.extract::<String>() else {
            return conflict(py, bad);
        };
        let current = generations.call_method1("get", (&work, 0))?.extract::<i64>()?;
        if current < generation
            || step <= previous
            || step >= current.saturating_add(1).saturating_mul(limit)
            || event.getattr("checkpoint_id")?.ne(format!("{thread}:{step}"))?
            || !seen.insert(id)
        {
            return conflict(py, bad);
        }
        let action = api.call_method1("ConversationActionCall", (identifier, DRAFT_ACTION, args))?;
        // A replay of the same step already has a validated content hash.
        // Still check the complete stored payload and its original work ID.
        let expected = match &proposed {
            Some(data) if requested.eq(step)? && action.eq(requested_call)? => data.copy()?,
            _ => saved(spec, &action, &data.get_item("step_index")?)?,
        };
        expected.set_item("work_id", &work)?;
        if data.ne(&expected)? {
            return conflict(py, "private draft persisted content differs");
        }
        previous = step;
        generation = current;
        if if latest { rev == n } else { requested.eq(step)? } {
            let output = PyDict::new(py);
            output.set_item("status", "verified")?;
            output.set_item("contract", SAVED)?;
            output.set_item("revision", rev)?;
            output.set_item("step_index", step)?;
            output.set_item("work_id", work)?;
            output.set_item("output_sha256", expected.get_item("output_sha256")?)?;
            output.set_item("external_state_verified", false)?;
            let kw = PyDict::new(py);
            kw.set_item("binding", binding(&action, output.as_any())?)?;
            receipt = Some(api.call_method("_Readback", (action, output), Some(&kw))?);
        }
    }
    if let Some(append) = proposed {
        if let Some(existing) = receipt {
            if existing.getattr("call")?.ne(requested_call)? {
                return conflict(py, "private draft replay differs");
            }
            return Ok((Some(existing), n, None));
        }
        let id = requested_call.getattr("call_id")?;
        if requested.le(previous)? || seen.contains(id.extract::<&str>()?) {
            return conflict(py, "private draft cannot overwrite an existing call");
        }
        return Ok((None, n, Some(append)));
    }
    Ok((receipt, n, None))
}

#[pyfunction]
fn delegation_memory_admission(admission: &Obj<'_>) -> PyResult<(&'static str, &'static str)> {
    let admitted = admission.getattr_opt("admitted")?;
    match admitted {
        None => Ok(("queued", "queued")),
        Some(value) if value.is_instance_of::<PyBool>() => {
            if value.is_truthy()? {
                Ok(("queued", "queued"))
            } else {
                Ok(("budget_declined", "skipped"))
            }
        }
        _ => Err(pyo3::exceptions::PyRuntimeError::new_err("work memory admission is invalid")),
    }
}

register!(
    delegation_draft_admitted,
    delegation_draft_output,
    storage_draft_history,
    delegation_memory_admission
);
