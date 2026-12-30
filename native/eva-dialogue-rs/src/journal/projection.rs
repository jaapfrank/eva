//! Model projections keep receipt identity and original evidence. Stored
//! connector selections never invoke the external provider during replay.
use super::*;
const CAPTURE: &str = "eva.adapters.postgres.connector_results";
const LOCAL: &str = "stored_connector_result";

fn capture<'p>(host: &Obj<'p>, turn: &Obj<'p>, timeline: &Obj<'p>, guard: &str) -> PyResult<Obj<'p>> {
    turn.py().import(CAPTURE)?.call_method1("ConnectorResults", (timeline, turn, host.getattr(guard)?))
}
fn confirmed(events: &Obj<'_>) -> PyResult<bool> {
    Ok(events.is_truthy()? && events.get_item(-1)?.getattr("event_type")?.eq("STATE_VERIFIED")?)
}
fn configured(host: &Obj<'_>, admission: &Obj<'_>) -> PyResult<bool> {
    let config = host.getattr("_configuration_sha256")?;
    Ok(config.is_none() || config.eq(get(admission, "request_tool_configuration_sha256")?)?)
}
fn proof<'p>(host: &Obj<'p>, turn: &Obj<'p>, events: &Obj<'p>) -> PyResult<Obj<'p>> {
    let kw = PyDict::new(turn.py());
    kw.set_item("project", false)?;
    host.call_method("_receipt", (turn, events), Some(&kw))
}
#[pyfunction]
pub(super) fn journal_reusable<'p>(
    host: &Obj<'p>,
    turn: &Obj<'p>,
    source: &Obj<'p>,
    thread: &Obj<'p>,
    admission: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    if !same(source, turn, &["tenant_id", "installation_id", "principal_id", "audience", "project_id"])?
        || thread.ne(host.call_method1("_thread_id", (source, get(admission, "action_name")?))?)?
    {
        return Ok(None);
    }
    let events = host.call_method1("_timeline", (turn,))?.call_method1("events", (thread,))?;
    if !confirmed(&events)?
        || get(&events.get_item(0)?.getattr("payload")?, "data")?.ne(admission)?
        || !configured(host, admission)?
    {
        return Ok(None);
    }
    host.call_method1("_ensure_running", (turn,))?;
    proof(host, source, &events).map(Some)
}
#[pyfunction]
pub(super) fn journal_permit<'p>(
    host: &Obj<'p>,
    turn: &Obj<'p>,
    receipt: &Obj<'p>,
    silent: bool,
) -> PyResult<bool> {
    let method = if silent { "silent_completion_allowed" } else { "contact_reply_allowed" };
    let Some(eligible) = host.getattr("_planner")?.getattr_opt(method)? else {
        return Ok(false);
    };
    let receipt = if silent {
        if receipt.len()? != 1 {
            return Ok(false);
        }
        receipt.get_item(0)?
    } else {
        receipt.clone()
    };
    let name = receipt.getattr("call")?.getattr("name")?;
    if !host.getattr("action_names")?.contains(&name)? || !eligible.is_callable() {
        return Ok(false);
    }
    if !silent {
        host.call_method1("_authorize", (turn,))?;
        return Ok(yes(&eligible.call1((turn, receipt))?));
    }
    host.call_method1("_ensure_running", (turn,))?;
    let thread = host.call_method1("_thread_id", (turn, name))?;
    let events = host.call_method1("_timeline", (turn,))?.call_method1("events", (thread,))?;
    if !confirmed(&events)? {
        return Ok(false);
    }
    let admission = host.call_method1("_event_data", (events.get_item(0)?,))?;
    require(configured(host, &admission)?, turn.py(), "silent completion configuration changed")?;
    require(proof(host, turn, &events)?.eq(&receipt)?, turn.py(), "silent completion receipt changed")?;
    let allowed = yes(&eligible.call1((turn, receipt))?);
    host.call_method1("_ensure_running", (turn,))?;
    Ok(allowed)
}
#[pyfunction]
pub(super) fn journal_projection<'p>(
    host: &Obj<'p>,
    turn: &Obj<'p>,
    receipt: &Obj<'p>,
    index: &Obj<'p>,
    key: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = turn.py();
    let api = py.import(CAPTURE)?;
    let call = receipt.getattr("call")?;
    let name = call.getattr("name")?;
    let out = receipt.getattr("output")?;
    let mut result = receipt.clone();
    let large = |v: &Obj<'p>| -> PyResult<bool> {
        api.getattr("MODEL_INLINE_BOUND")?.lt(api.call_method1("_encoded", (v,))?.len()?)
    };
    let project = |r: &Obj<'p>, observation: bool| -> PyResult<Obj<'p>> {
        host.call_method1("_ensure_running", (turn,))?;
        let source = capture(host, turn, &host.call_method1("_timeline", (turn,))?, "_ensure_running")?;
        let kw = PyDict::new(py);
        kw.set_item("step_index", index)?;
        let method = if observation {
            kw.set_item("observation_key", key)?;
            "retained_model_view"
        } else {
            "retained_body_model_view"
        };
        let thread = host.call_method1("_thread_id", (turn, &name, index))?;
        let view = source.call_method(method, (r, thread), Some(&kw))?;
        let props = PyDict::new(py);
        if observation {
            props.set_item("model_output", view)?;
        } else {
            let model = PyDict::new(py);
            let previous = r.getattr("model_output")?;
            if previous.is_truthy()? {
                model.call_method1("update", (previous,))?;
            }
            model.set_item("ancestor_model_projection", view)?;
            props.set_item("model_output", model)?;
        }
        py.import(CONVERSATION)?.call_method("ConversationActionReceipt", (&call, &out), Some(&props))
    };
    if !key.is_none() {
        let value = out.call_method1("get", (key,))?;
        if value.is_instance_of::<PyDict>() && large(&value)? {
            result = project(receipt, true)?;
        }
    }
    if get(&out, "status")?.ne("verified")?
        || !py
            .import("eva.providers.receipt_policies")?
            .call_method1("retains_action_body", (&name,))?
            .is_truthy()?
    {
        return Ok(result);
    }
    // Even a small page must remain navigable when a later turn is compacted.
    let local = if name.eq("use_connector_tool")? && get(&out, "source")?.eq(LOCAL)? {
        let id = get(&call.getattr("arguments")?, "tool_id")?;
        id.is_instance_of::<PyString>()
            && id.call_method1("startswith", (api.getattr("READER_PREFIX")?,))?.is_truthy()?
    } else {
        false
    };
    if local || large(&api.call_method1("retained_action_body", (&result,))?)? {
        return project(&result, false);
    }
    Ok(result)
}
#[pyfunction]
pub(super) fn journal_selection<'p>(
    host: &Obj<'p>,
    turn: &Obj<'p>,
    call: &Obj<'p>,
    index: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = turn.py();
    let api = py.import(CAPTURE)?;
    host.call_method1("_authorize", (turn,))?;
    let pair = py.import("eva.providers.mcp_discovery")?.call_method1("_arguments", (call,))?;
    let reader = pair.get_item(0)?;
    require(
        reader.call_method1("startswith", (api.getattr("READER_PREFIX")?,))?.is_truthy()?,
        py,
        "stored connector action differs",
    )?;
    let timeline = host.call_method1("_timeline", (turn,))?;
    let source = capture(host, turn, &timeline, "_authorize")?;
    let name = call.getattr("name")?;
    let thread = host.call_method1("_thread_id", (turn, &name, index))?;
    let admission = PyDict::new(py);
    admission.set_item("action_call_id", call.getattr("call_id")?)?;
    admission.set_item("action_name", &name)?;
    admission.set_item("action_arguments", call.getattr("arguments")?)?;
    admission.set_item("step_index", index)?;
    admission.set_item("owner", source.getattr("owner")?)?;
    let events = timeline.call_method1("events", (&thread,))?;
    let show = |out: &Obj<'p>| -> PyResult<Obj<'p>> {
        let receipt = py.import(CONVERSATION)?.call_method1("ConversationActionReceipt", (call, out))?;
        host.call_method1("_body_presentation", (turn, receipt, index))
    };
    let save = |completed: bool, data: &Dict<'p>| -> PyResult<()> {
        let kw = PyDict::new(py);
        let suffix = if completed { "completed" } else { "admitted" };
        kw.set_item("thread_id", &thread)?;
        kw.set_item("checkpoint_id", format!("{thread}:selection-{suffix}"))?;
        kw.set_item("occurred_at", host.call_method1("_timestamp", (turn,))?)?;
        kw.set_item("data", data)?;
        kw.set_item("event_type", format!("CONNECTOR_SELECTION_{}", suffix.to_uppercase()))?;
        kw.set_item("phase", format!("selection_{suffix}"))?;
        kw.set_item("operation_id", host.call_method1("_operation_id", (turn, &name, index))?)?;
        let method = if completed {
            kw.set_item("expected_revision", 1)?;
            kw.set_item("status", "completed")?;
            "transition"
        } else {
            "create_thread"
        };
        timeline.call_method(method, (), Some(&kw))?;
        Ok(())
    };
    if events.is_truthy()? {
        let first = events.get_item(0)?;
        require(
            first.getattr("event_type")?.eq("CONNECTOR_SELECTION_ADMITTED")?
                && host.call_method1("_event_data", (first,))?.eq(&admission)?,
            py,
            "external tool replay differs",
        )?;
        let last = events.get_item(-1)?;
        if last.getattr("event_type")?.eq("CONNECTOR_SELECTION_COMPLETED")? {
            let stored = get(&host.call_method1("_event_data", (last,))?, "receipt_output")?;
            require(stored.is_instance_of::<PyDict>(), py, "stored connector receipt is malformed")?;
            return show(&stored);
        }
        require(events.len()? == 1, py, "stored connector selection history differs")?;
    } else {
        host.call_method1("_ensure_running", (turn,))?;
        save(false, &admission)?;
    }
    host.call_method1("_ensure_running", (turn,))?;
    py.import("eva.application.background_execution")?
        .call_method1("authorize_background_dispatch", (turn,))?;
    let output = PyDict::new(py);
    output.set_item("source", LOCAL)?;
    output.set_item("external_state_verified", false)?;
    match source.call_method1("read_recorded", (reader, pair.get_item(1)?, call.getattr("call_id")?)) {
        Ok(result) => {
            output.set_item("status", "verified")?;
            output.set_item("result", result)?;
        }
        Err(e) if e.matches(py, api.getattr("ConnectorSelectionError")?)? => {
            output.set_item("status", "selection_invalid")?;
            output.set_item("error", e.value(py).str()?)?;
            output.set_item("arguments_schema", api.call_method0("selection_schema")?)?;
            output.set_item("guidance","Correct the local selection and read the same stored tool_id. No external connector was invoked; the task budget still applies.")?;
        }
        Err(e) => return Err(e),
    }
    host.call_method1("_authorize", (turn,))?;
    let data = PyDict::new(py);
    data.set_item("receipt_output", &output)?;
    save(true, &data)?;
    show(&output)
}
