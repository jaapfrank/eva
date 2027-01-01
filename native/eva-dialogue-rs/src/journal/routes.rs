//! Dispatch hooks are selected only from the registered provider for the call.
//! The database lock and any asynchronous execution stay in the Python adapter.
use super::*;

#[pyfunction]
pub(super) fn journal_hook<'p>(
    host: &Obj<'p>,
    turn: &Obj<'p>,
    value: &Obj<'p>,
    method: &str,
) -> PyResult<Obj<'p>> {
    let py = turn.py();
    let boolean =
        matches!(method, "silent_completion_allowed" | "contact_reply_allowed" | "can_continue_after");
    let fallback =
        if boolean { PyBool::new(py, false).to_owned().into_any() } else { py.None().into_bound(py) };
    let receipt = match method {
        "silent_completion_allowed" | "direct_voice_reply" => {
            if value.len()? != 1 {
                return Ok(fallback);
            }
            value.get_item(0)?
        }
        "discovered_read_result" => value.get_item(-1)?,
        "contact_reply_allowed" | "can_continue_after" | "explicit_command_result" => value.clone(),
        _ => return fail(py, "unknown conversation result hook"),
    };
    let name = receipt.getattr("call")?.getattr("name")?;
    let owner = host.getattr("_external_tool_by_action")?.call_method1("get", (name,))?;
    if let Some(hook) = owner.getattr_opt(method)?.filter(|v| v.is_callable()) {
        let answer = hook.call1((turn, value))?;
        if boolean {
            return Ok(PyBool::new(py, yes(&answer)).to_owned().into_any());
        }
        return Ok(answer);
    }
    Ok(fallback)
}

#[pyfunction]
pub(super) fn journal_guards<'p>(
    host: &Obj<'p>,
    turn: &Obj<'p>,
    receipts: &Obj<'p>,
) -> PyResult<Bound<'p, PyTuple>> {
    let providers = host.getattr("_external_tool_by_action")?;
    let mut visited = std::collections::HashSet::new();
    let guards = PyList::empty(turn.py());
    for r in receipts.try_iter()? {
        let name = r?.getattr("call")?.getattr("name")?;
        let owner = providers.call_method1("get", (name,))?;
        if !visited.insert(owner.as_ptr()) {
            continue;
        }
        if let Some(factory) = owner.getattr_opt("reply_guard")?.filter(|v| v.is_callable()) {
            let guard = factory.call1((turn, receipts))?;
            if !guard.is_none() {
                guards.append(guard)?;
            }
        }
    }
    Ok(guards.to_tuple())
}
#[pyfunction]
pub(super) fn journal_guidance<'p>(
    host: &Obj<'p>,
    turn: &Obj<'p>,
    available: &Obj<'p>,
) -> PyResult<Bound<'p, PyTuple>> {
    let py = turn.py();
    let owners = if turn.getattr("audience")?.getattr("kind")?.eq("private_person")?
        && host.getattr("_tool_scope")?.call_method0("get")?.is_none()
    {
        host.getattr("_external_tools")?
    } else {
        host.call_method1("_step_tools", (turn,))?
    };
    let distinct = PyDict::new(py);
    for owner in owners.try_iter()? {
        if let Some(hook) = owner?.getattr_opt("conversation_instructions")?.filter(|v| v.is_callable()) {
            for instruction in hook.call1((turn, available))?.try_iter()? {
                distinct.set_item(instruction?, py.None())?;
            }
        }
    }
    Ok(distinct.keys().to_tuple())
}
#[pyfunction]
pub(super) fn journal_search<'p>(
    host: &Obj<'p>,
    timeline: &Obj<'p>,
    states: &Obj<'p>,
    turn: &Obj<'p>,
    owner: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = timeline.py();
    let research = turn.is_none();
    let binding =
        if research { None } else { Some(turn.getattr("observation_binding")?.getattr("binding_sha256")?) };
    for state in states.try_iter()? {
        let events = timeline.call_method1("events", (state?.getattr("thread_id")?,))?;
        let n = events.len()?;
        if n == 0 {
            continue;
        }
        let first = events.get_item(0)?;
        if let Some(hash) = &binding {
            if n != 1 || first.getattr("event_type")?.ne("OBSERVATION_IDENTITY_CORRECTED")? {
                continue;
            }
            let d = host.call_method1("_event_data", (&first,))?;
            if get(&d, "binding_sha256")?.ne(hash)?
                || get(&d, "principal_id")?.ne(owner)?
                || get(&d, "project_id")?.ne(turn.getattr("project_id")?)?
            {
                continue;
            }
            let name = get(&d, "corrected_name")?;
            require(string(&name)?, py, "observation identity retrieval hint is malformed")?;
            return Ok(PyTuple::new(py, [name])?.into_any());
        }
        if get(&host.call_method1("_event_data", (&first,))?, "principal_id")?.ne(owner)? {
            continue;
        }
        for i in (0..n).rev() {
            let event = events.get_item(i)?;
            if event.getattr("event_type")?.eq("CURRENT_RESEARCH_COMPLETED")? {
                return host.call_method1("_research_artifact_from_event", (event,));
            }
        }
    }
    Ok(if research { py.None().into_bound(py) } else { PyTuple::empty(py).into_any() })
}

fn append_threads<'p>(
    host: &Obj<'p>,
    turn: &Obj<'p>,
    names: &Obj<'p>,
    index: &Obj<'p>,
    candidates: &Bound<'p, PyList>,
) -> PyResult<()> {
    let shared = index.is_truthy()?;
    for name in names.try_iter()? {
        candidates.append(host.call_method1("_thread_id", (turn, name?, index))?)?;
        // Nonzero slots use one identity for every tool name.
        if shared {
            break;
        }
    }
    Ok(())
}

// Only the unmodified PostgreSQL adapter shares a location, scope and thread scheme.
// A provider override can have its own admission checks even on the same engine.
fn batch_engine<'p>(tool: &Obj<'p>, adapter: &Obj<'p>) -> PyResult<Option<Obj<'p>>> {
    if !tool.get_type().is(adapter) {
        return Ok(None);
    }
    let fields = tool.getattr("__dict__")?;
    for key in ["pending", "_thread_id", "_timeline", "supports_indexed_steps"] {
        if fields.contains(key)? {
            return Ok(None);
        }
    }
    Ok(Some(tool.getattr("_engine")?))
}

pub(crate) fn pending_providers<'p>(
    tools: &Bound<'p, PyTuple>,
    turn: &Obj<'p>,
    kw: Option<&Dict<'p>>,
) -> PyResult<Obj<'p>> {
    let py = turn.py();
    let adapter = if tools.len() > 1 {
        py.import("sys")?
            .getattr("modules")?
            .call_method1("get", (TOOLS,))?
            .getattr_opt("PostgresExternalConversationTools")?
    } else {
        None
    };
    let mut start = 0;
    while start < tools.len() {
        let first = tools.get_item(start)?;
        let mut end = start + 1;
        if let Some(class) = &adapter {
            if let Some(engine) = batch_engine(&first, class)? {
                while end < tools.len()
                    && batch_engine(&tools.get_item(end)?, class)?.is_some_and(|e| e.is(&engine))
                {
                    end += 1;
                }
            }
        }
        // A hit is never authority to resume. Keep the normal provider order, history
        // validation, lock and fresh read. Only a definitive empty group is skipped.
        if end > start + 1 {
            let timeline = first.call_method1("_timeline", (turn,))?;
            if let Some(probe) = timeline.getattr_opt("has_thread_events")?.filter(|f| f.is_callable()) {
                let index = match kw {
                    Some(args) => args.as_any().get_item("step_index")?,
                    None => 0i32.into_pyobject(py)?.into_any(),
                };
                let ids = PyList::empty(py);
                for i in start..end {
                    let tool = tools.get_item(i)?;
                    append_threads(&tool, turn, &tool.getattr("action_names")?, &index, &ids)?;
                    if kw.is_some() {
                        break;
                    }
                }
                if probe.call1((ids.to_tuple(),))?.is(PyBool::new(py, false)) {
                    start = end;
                    continue;
                }
            }
        }
        for i in start..end {
            let tool = tools.get_item(i)?;
            if kw.is_none() || super::super::actions::indexed(&tool)? {
                let receipt = tool.call_method("pending", (turn,), kw)?;
                if !receipt.is_none() {
                    return Ok(receipt);
                }
            }
        }
        start = end;
    }
    Ok(py.None().into_bound(py))
}

#[pyfunction]
pub(super) fn journal_pending<'p>(
    host: &Obj<'p>,
    turn: &Obj<'p>,
    index: &Obj<'p>,
) -> PyResult<Option<(Obj<'p>, Obj<'p>)>> {
    use pyo3::types::PyFrozenSet;
    step(index)?;
    let names = host.getattr("action_names")?;
    if !names.is_truthy()? {
        return Ok(None);
    }
    let timeline = host.call_method1("_timeline", (turn,))?;
    let candidates = PyList::empty(turn.py());
    append_threads(host, turn, &names, index, &candidates)?;
    let existing = if candidates.len() > 1 {
        if let Some(batch) = timeline.getattr_opt("existing_threads")?.filter(|f| f.is_callable()) {
            let present = batch.call1((candidates.to_tuple(),))?;
            present.is_instance_of::<PyFrozenSet>().then_some(present)
        } else {
            None
        }
    } else {
        None
    };
    for id in candidates.iter() {
        if let Some(present) = &existing {
            if !present.contains(&id)? {
                continue;
            }
        }
        if timeline.call_method1("events", (&id,))?.is_truthy()? {
            return Ok(Some((timeline, id)));
        }
    }
    Ok(None)
}
#[pyfunction]
pub(super) fn journal_resume<'p>(
    host: &Obj<'p>,
    turn: &Obj<'p>,
    timeline: &Obj<'p>,
    id: &Obj<'p>,
    index: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = turn.py();
    let events = timeline.call_method1("events", (id,))?;
    require(events.is_truthy()?, py, "external tool admission is missing")?;
    let first = events.get_item(0)?;
    let d = host.call_method1("_event_data", (&first,))?;
    let name = get(&d, "action_name")?;
    if !host.getattr("action_names")?.contains(&name)? {
        return Ok(py.None().into_bound(py));
    }
    if first.getattr("event_type")?.eq("CONNECTOR_SELECTION_ADMITTED")? {
        if !host
            .getattr("_provider")?
            .getattr_opt("supports_stored_results")?
            .map(|v| v.is_truthy())
            .transpose()?
            .unwrap_or(false)
        {
            return Ok(py.None().into_bound(py));
        }
        let call_id = get(&d, "action_call_id")?;
        let arguments = get(&d, "action_arguments")?;
        require(
            name.is_instance_of::<PyString>()
                && call_id.is_instance_of::<PyString>()
                && arguments.is_instance_of::<PyDict>(),
            py,
            "stored connector action is malformed",
        )?;
        let call =
            py.import(CONVERSATION)?.call_method1("ConversationActionCall", (call_id, name, arguments))?;
        return host.call_method1("_execute_selection", (turn, call, index));
    }
    host.call_method1("_authorize", (turn,))?;
    host.call_method1("_resume_receipt", (turn, timeline, id, events, name.str()?, index))
}
#[pyfunction]
pub(super) fn journal_archive<'p>(
    host: &Obj<'p>,
    turn: &Obj<'p>,
    index: &Obj<'p>,
) -> PyResult<(Obj<'p>, Obj<'p>)> {
    let py = turn.py();
    require(
        host.getattr("action_names")?.contains("use_connector_tool")?
            && host
                .getattr("_provider")?
                .getattr_opt("supports_stored_results")?
                .map(|v| v.is_truthy())
                .transpose()?
                .unwrap_or(false),
        py,
        "historical context reader is unavailable",
    )?;
    let cp = get(index, "saved_work_progress")?;
    require(
        matches!(
            get(index, "contract")?.extract::<&str>(),
            Ok("EvaDeferredLocalReadsModelIndex/v1" | "EvaDeferredLocalReadsModelIndex/v2")
        ) && cp.is_instance_of::<PyDict>()
            && string(&get(&cp, "call_id")?)?
            && get(&cp, "revision")?.is_exact_instance_of::<PyInt>()
            && get(&cp, "revision")?.ge(1)?,
        py,
        "historical context checkpoint is invalid",
    )?;
    host.call_method1("_ensure_running", (turn,))?;
    let hash = digest(index)?;
    let cmd = py.import("types")?.getattr("SimpleNamespace")?.call0()?;
    cmd.setattr("operation_id", format!("model-context-index:{hash}"))?;
    cmd.setattr("tool_configuration_sha256", host.getattr("_configuration_sha256")?)?;
    cmd.setattr("tool_name", "host_historical_context_index")?;
    let args = PyDict::new(py);
    args.set_item("checkpoint", cp)?;
    args.set_item("index_sha256", &hash)?;
    cmd.setattr("arguments", args)?;
    Ok((hash, cmd))
}

#[pyfunction]
pub(super) fn journal_action_id(turn: &Obj<'_>, kind: &str, prefix: &str, scope: &str) -> PyResult<String> {
    let d = PyDict::new(turn.py());
    attrs(&d, turn, &["installation_id", "tenant_id"])?;
    d.set_item("kind", kind)?;
    let names: &[&str] = match scope {
        "document" => &["conversation_id", "principal_id", "project_id"],
        "document_task" => &["conversation_id", "message_id", "principal_id", "project_id"],
        "message" => &["message_id"],
        "person" => &["message_id", "principal_id"],
        "project" => &["message_id", "principal_id", "project_id"],
        _ => return Err(PyKeyError::new_err(scope.to_owned())),
    };
    attrs(&d, turn, names)?;
    let namespace = turn
        .py()
        .import("eva.application.background_execution")?
        .call_method1("background_execution_namespace", (turn,))?;
    if !namespace.is_none() {
        d.set_item("execution_namespace", namespace)?;
    }
    let hash = digest(&d)?;
    Ok(format!("{prefix}{}", &hash.extract::<&str>()?[..32]))
}
#[pyfunction]
pub(super) fn journal_action_data<'p>(
    turn: &Obj<'p>,
    call: &Obj<'p>,
    mode: &str,
    args: &Obj<'p>,
    record: &Obj<'p>,
) -> PyResult<Dict<'p>> {
    let py = turn.py();
    let d = PyDict::new(py);
    d.set_item("action_call_id", call.getattr("call_id")?)?;
    d.set_item("action_name", call.getattr("name")?)?;
    d.set_item("source_message_id", turn.getattr("message_id")?)?;
    attrs(&d, turn, &["conversation_id", "principal_id"])?;
    if !matches!(mode, "personal" | "research") {
        attrs(&d, turn, &["project_id"])?;
    }
    match mode {
        "personal" => {
            d.set_item("kind", "personal_interest")?;
            d.set_item("intent_id", record)?;
            for k in ["title", "motivation", "next_exploration"] {
                d.set_item(k, args.get_item(k)?)?;
            }
        }
        "correction" => {
            let binding = turn.getattr("observation_binding")?;
            attrs(
                &d,
                &binding,
                &[
                    "binding_sha256",
                    "media_sha256",
                    "media_type",
                    "observation_id",
                    "source_ref",
                    "subject_region_sha256",
                ],
            )?;
            let raw = format!(
                "{}\0{}\0{}\0{}\0{}",
                turn.getattr("tenant_id")?,
                turn.getattr("installation_id")?,
                turn.getattr("principal_id")?,
                get(&d, "binding_sha256")?,
                turn.getattr("message_id")?
            );
            let hash = py
                .import("hashlib")?
                .call_method1("sha256", (pyo3::types::PyBytes::new(py, raw.as_bytes()),))?
                .call_method0("hexdigest")?;
            d.set_item("correction_id", format!("observation-identity:{hash}"))?;
            d.set_item("corrected_name", args.get_item("corrected_name")?)?;
            d.set_item("kind", "observation_identity_correction")?;
        }
        "edit_plan" | "batch" | "snapshot" => {
            let wire = super::super::conversation_rules::conversation_record(mode, record, false)?;
            if mode == "snapshot" {
                d.set_item("snapshot", wire)?;
            } else {
                for (key, value) in wire.cast::<PyDict>()?.iter() {
                    d.set_item(key, value)?;
                }
                if mode == "edit_plan" {
                    d.set_item("arguments", args)?;
                }
            }
        }
        "research" => d.set_item("arguments", args)?,
        _ => return fail(py, "unknown conversation admission"),
    }
    Ok(d)
}

#[pyfunction]
pub(super) fn journal_context<'p>(host: &Obj<'p>, turn: &Obj<'p>) -> PyResult<Bound<'p, PyTuple>> {
    let py = turn.py();
    let channel = turn.getattr("audience")?.getattr("kind")?;
    if channel.eq("telegram_group")? || !host.getattr("_tool_scope")?.call_method0("get")?.is_none() {
        return Ok(PyTuple::empty(py));
    }
    let group = channel.eq("household")?;
    if !group
        && !py
            .import("eva.application.initiative_execution")?
            .call_method1("require_initiative_context", (turn,))?
            .is_none()
    {
        return Ok(PyTuple::empty(py));
    }
    let context = PyList::empty(py);
    let providers = if group {
        host.call_method1("_step_tools", (turn,))?
    } else {
        let timeline = host.call_method1("_timeline", (turn,))?;
        let thread = host.call_method1("_document_episode_thread_id", (turn,))?;
        let doc =
            host.call_method1("_current_document_task", (timeline.call_method1("events", (thread,))?,))?;
        let kw = PyDict::new(py);
        kw.set_item("thread_prefix", "intent:personal-interest:")?;
        kw.set_item("statuses", ("active", "waiting_for_proof", "completed", "failed"))?;
        kw.set_item("updated_before", host.call_method1("_timestamp", (turn,))?)?;
        kw.set_item("limit", 8)?;
        let states = timeline.call_method("list_checkpoints", (), Some(&kw))?;
        if !doc.is_none() {
            let raw = doc.get_item("content")?.str()?;
            let mut content = raw.to_str()?.chars().take(8000).collect::<String>();
            if raw.as_any().len()? > 8000 {
                content.push_str("\n[checkpointcontext begrensd]");
            }
            context.append(format!("Direct actieve documenttaak in dit gesprek: ‘{}’, bestand {}, laatst geverifieerde SHA-256 {}. Ga bij een deiktisch vervolg uitsluitend hiermee door, niet met een ouder project. Laatste volledige checkpoint:\n{content}",doc.get_item("title")?,doc.get_item("filename")?,doc.get_item("content_sha256")?))?;
        }
        if states.is_truthy()? {
            let interests = py
                .import("eva_dialogue_rs")?
                .call_method1("action_interests", (host, turn, timeline, states, 2 - context.len()))?;
            context.call_method1("extend", (interests,))?;
        }
        host.getattr("_external_tools")?
    };
    let active = py
        .import("eva.application.provider_context")?
        .call_method1("collect_provider_context", (providers, turn))?;
    context.call_method1("extend", (active,))?;
    let history = py
        .import("eva.adapters.postgres.conversation_grounding")?
        .call_method1("recent_tool_context", (host, turn))?;
    context.call_method1("extend", (history,))?;
    if !group && !host.getattr("_durable_goal_provider")?.is_none() {
        let kw = PyDict::new(py);
        kw.set_item("observed_before", host.call_method1("_timestamp", (turn,))?)?;
        kw.set_item("limit", 32)?;
        let goals =
            host.call_method1("_durable_goal_store", (turn,))?.call_method("waiting", (), Some(&kw))?;
        let mut own = Vec::new();
        for goal in goals.try_iter()? {
            let goal = goal?;
            if goal.getattr("owner_id")?.eq(turn.getattr("principal_id")?)? {
                own.push(goal);
            }
        }
        if !own.is_empty() {
            // Keep each condition with its own deadline. One instruction covers
            // all visible goals, even when their descriptions contain newlines.
            let rows = PyList::empty(py);
            for goal in &own[own.len().saturating_sub(3)..] {
                let wake = goal.getattr("wake")?;
                let deadline = wake
                    .getattr("deadline")?
                    .call_method0("isoformat")?
                    .call_method1("replace", ("+00:00", "Z"))?;
                rows.append((
                    goal.getattr("description")?,
                    deadline,
                    wake.getattr("provider")?,
                    wake.getattr("resource")?,
                    wake.getattr("field")?,
                    wake.getattr("expected_value")?,
                ))?;
            }
            let options = PyDict::new(py);
            options.set_item("ensure_ascii", false)?;
            options.set_item("separators", (",", ":"))?;
            let data = py.import("json")?.call_method("dumps", (rows,), Some(&options))?;
            context.append(format!(
                "Duurzame afspraken lopen door. \
                 Beantwoord een losse tussenvraag normaal. Geen afspraak is daardoor afgerond of geannuleerd. \
                 Omschrijving, deadline UTC, aanbieder, bron, veld, verwachte waarde: {data}"
            ))?;
        }
    }
    Ok(context.to_tuple())
}
#[pyfunction]
pub(super) fn journal_exploration<'p>(
    claim: &Obj<'p>,
    events: &Obj<'p>,
    revision: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = events.py();
    let api = py.import(super::super::actions::API)?;
    for index in (0..events.len()?).rev() {
        let event = events.get_item(index)?;
        if event.getattr("event_type")?.ne("PERSONAL_EXPLORATION_COMPLETED")? {
            continue;
        }
        let d = api.getattr("PostgresConversationActions")?.call_method1("_event_data", (event,))?;
        let text = get(&d, "exploration_text")?;
        let provider = get(&d, "provider")?;
        let msg = "completed exploration result differs";
        require(text.is_instance_of::<PyString>() && provider.is_instance_of::<PyString>(), py, msg)?;
        let hash = py
            .import("hashlib")?
            .call_method1("sha256", (text.call_method0("encode")?,))?
            .call_method0("hexdigest")?;
        require(hash.eq(get(&d, "exploration_sha256")?)?, py, msg)?;
        let result = api.call_method1("PersonalInterestExploration", (text, provider))?;
        return api.call_method1("CompletedPersonalExploration", (claim, result, revision));
    }
    fail(py, "completed exploration has no result event")
}
