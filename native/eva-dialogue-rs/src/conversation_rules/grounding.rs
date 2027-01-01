//! Historical context can suggest an authorized schema, never an old action.
//! These checks are independent of SQL ordering and its provider authorization.
use super::*;

fn key<'p>(utterance: &Obj<'p>, text: &Obj<'p>) -> PyResult<Option<Obj<'p>>> {
    if !text.is_instance_of::<PyString>() || utterance.call1((text,))?.ne(text)? {
        return Ok(None);
    }
    let words = text.call_method0("split")?;
    let joined = PyString::new(text.py(), " ").call_method1("join", (words,))?;
    Ok(Some(joined.call_method1("removesuffix", ("?",))?.call_method0("lower")?))
}

fn data<'p>(row: &Obj<'p>) -> PyResult<Obj<'p>> {
    row.get_item("payload")?.get_item("data")
}

#[pyfunction]
pub(super) fn conversation_repeat<'p>(
    turn: &Obj<'p>,
    by_message: &Dict<'p>,
    admitted: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    let py = turn.py();
    if turn.getattr("audience")?.getattr("kind")?.ne("private_person")?
        || py.import("eva.application.guest_conversation")?.call_method1("guest_turn", (turn,))?.is_truthy()?
        || !py.import("eva.application.voice_context")?.call_method0("current_voice_context")?.is_none()
    {
        return Ok(None);
    }
    let conversation = turn.getattr("conversation_id")?;
    let conv = conversation.extract::<&str>()?;
    let principal = turn.getattr("principal_id")?;
    if !(conv.starts_with("dashboard:") || conv.starts_with("telegram:"))
        || conv.starts_with("telegram:-")
        || (principal.extract::<&str>()?.starts_with("telegram:") && principal.ne(&conversation)?)
    {
        return Ok(None);
    }
    for attr in [
        "project_id",
        "observation_binding",
        "media_context",
        "media_context_sha256",
        "reply_context",
        "reply_context_sha256",
    ] {
        if turn.getattr(attr)?.is_truthy()? {
            return Ok(None);
        }
    }
    let text = turn.getattr("text")?;
    if !py
        .import("eva.application.background_execution")?
        .call_method1("background_execution_namespace", (turn,))?
        .is_none()
        || admitted.len()? >= 8
        || text.call_method1("split", (py.None(), 2))?.len()? < 3
    {
        return Ok(None);
    }
    let utterance = py.import("eva.application.direct_contact")?.getattr("current_utterance")?;
    let Some(want) = key(&utterance, &text)? else { return Ok(None) };
    let mut latest: Option<(Obj<'p>, Obj<'p>)> = None;
    for (message, row) in by_message.iter() {
        let Some(previous) = key(&utterance, &get(&data(&row)?, "text")?)? else { continue };
        if previous.ne(&want)? {
            continue;
        }
        let date = row.get_item("occurred_at")?;
        if let Some((_, time)) = &latest {
            if date.eq(time)? {
                return Ok(None);
            }
            break;
        }
        latest = Some((message, date));
    }
    let Some((message, _)) = latest else { return Ok(None) };
    let catalog = py.import("eva.application.outcome_learning")?.getattr("CATALOG")?;
    let mut candidate = None;
    for row in admitted.try_iter()? {
        let row = row?;
        let d = data(&row)?;
        if d.get_item("source_message_id")?.eq(&message)? && !catalog.contains(d.get_item("action_name")?)? {
            if candidate.is_some() {
                return Ok(None);
            }
            candidate = Some(row);
        }
    }
    if let Some(item) = &candidate {
        let date = item.get_item("occurred_at")?;
        let name = data(item)?.get_item("action_name")?;
        for row in admitted.try_iter()? {
            let row = row?;
            if !row.is(item)
                && row.get_item("occurred_at")?.ge(&date)?
                && data(&row)?.get_item("action_name")?.eq(&name)?
            {
                return Ok(None);
            }
        }
    }
    Ok(candidate)
}

#[pyfunction]
pub(super) fn conversation_hintable<'p>(
    route: &Obj<'p>,
    admission: &Obj<'p>,
    receipt: &Obj<'p>,
    observation: &Obj<'p>,
) -> PyResult<bool> {
    let py = route.py();
    let name = receipt.getattr("call")?.getattr("name")?;
    let mut config = route.getattr_opt("_configuration_sha256")?;
    if !config.as_ref().map(|v| v.is_truthy()).transpose()?.unwrap_or(false) {
        if let Some(planner) = route.getattr_opt("_planner")? {
            if let Some(specs) = planner.getattr_opt("_specs")? {
                if let Ok(specs) = specs.cast::<PyDict>() {
                    config = match specs.get_item(&name)? {
                        Some(spec) => spec.getattr_opt("configuration_sha256")?,
                        None => None,
                    };
                }
            }
        }
    }
    let Some(config) = config else { return Ok(false) };
    let out = receipt.getattr("output")?;
    let policy = py.import("eva.application.outcome_learning")?;
    let yes = PyBool::new(py, true);
    Ok(config.is_instance_of::<PyString>()
        && config.len()? == 64
        && config.eq(get(admission, "request_tool_configuration_sha256")?)?
        && name.eq(admission.get_item("action_name")?)?
        && !crate::work::only_discovery(receipt, &policy.getattr("CATALOG")?)?
        && get(&out, "status")?.eq("verified")?
        && get(&out, "durable")?.is(&yes)
        && !get(&out, "recoverable_read_error")?.is_truthy()?
        && !get(&out, "verification_conflict")?.is_truthy()?
        && !crate::work::service_fields(&out)?.is_some_and(|fields| !fields.is_empty())
        && crate::work::receipt_failures(receipt)?.is_empty()
        && observation.is_instance_of::<PyDict>()
        && !crate::work::service_fields(observation)?.is_some_and(|fields| !fields.is_empty())
        && !get(observation, "truncated")?.is_truthy()?
        && (get(observation, "ok")?.is(&yes) || get(observation, "success")?.is(&yes)))
}

fn removed(d: &Obj<'_>) -> PyResult<bool> {
    Ok(get(d, "content_erasure")?.is_truthy()? || get(d, "content_compaction")?.is_truthy()?)
}

#[pyfunction]
pub(super) fn conversation_source<'p>(
    timeline: &Obj<'p>,
    current: &Obj<'p>,
    ingress: &Obj<'p>,
    now: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    let py = current.py();
    let message = get(ingress, "message_id")?;
    let user = get(ingress, "text")?;
    if !message.is_instance_of::<PyString>()
        || message.eq(current.getattr("message_id")?)?
        || !same(ingress, current, SCOPE)?
        || removed(ingress)?
        || !user.is_instance_of::<PyString>()
    {
        return Ok(None);
    }
    for k in ["observation_binding", "media_context_sha256", "reply_context_sha256"] {
        if get(ingress, k)?.is_truthy()? {
            return Ok(None);
        }
    }
    let id = message.extract::<&str>()?;
    let journal = timeline.call_method1("events", (format!("conversation:{id}"),))?;
    if !journal.is_truthy()? {
        return Ok(None);
    }
    let first = journal.get_item(0)?;
    if first.getattr("event_type")?.ne("INGRESS_COMMITTED")?
        || get(&first.getattr("payload")?, "data")?.ne(ingress)?
    {
        return Ok(None);
    }
    let mut replied = false;
    for e in journal.try_iter()? {
        let e = e?;
        if e.getattr("event_type")?.eq("REPLY_COMMITTED")? && !removed(&conversation_event(&e)?)? {
            replied = true;
            break;
        }
    }
    if !replied {
        return Ok(None);
    }
    let outbox = py.import("eva.adapters.postgres.memory_outbox")?.getattr("PostgresMemoryOutbox")?;
    let doc_id = format!("{}:exchange:{id}", current.getattr("conversation_id")?.extract::<&str>()?);
    let thread = outbox.call_method1("_thread_id", (&doc_id,))?;
    let retained = timeline.call_method1("events", (thread,))?;
    if !retained.is_truthy()? || retained.get_item(0)?.getattr("event_type")?.ne("MEMORY_RETAIN_QUEUED")? {
        return Ok(None);
    }
    for e in retained.try_iter()? {
        if e?.getattr("event_type")?.extract::<&str>()?.contains("ERAS") {
            return Ok(None);
        }
    }
    let value = conversation_event(&retained.get_item(0)?)?;
    if removed(&value)? {
        return Ok(None);
    }
    let doc = outbox.call_method1("_document_from_data", (value,))?;
    if !doc.is_instance(&py.import("eva.application.memory")?.getattr("ConversationMemoryDocument")?)?
        || doc.getattr("document_id")?.ne(doc_id)?
        || doc.getattr("source_ref")?.ne(&message)?
        || doc.getattr("trust")?.ne("direct_user")?
        || doc.getattr("content")?.ne(format!("Gebruiker (directe bron): {}", user.extract::<&str>()?))?
        || doc
            .getattr("occurred_at")?
            .ne(first.getattr("occurred_at")?.call_method1("strftime", ("%Y-%m-%dT%H:%M:%SZ",))?)?
    {
        return Ok(None);
    }
    let kw = PyDict::new(py);
    for k in ["audience", "tenant_id", "installation_id", "principal_id", "conversation_id", "project_id"] {
        let attr = doc.getattr(k)?;
        if attr.ne(current.getattr(k)?)? {
            return Ok(None);
        }
        kw.set_item(k, attr)?;
    }
    let until = doc.getattr("retention_until")?;
    if !until.is_none() {
        let date = until.call_method1("replace", ("Z", "+00:00"))?;
        if py.import("datetime")?.getattr("datetime")?.call_method1("fromisoformat", (date,))?.le(now)? {
            return Ok(None);
        }
    }
    kw.set_item("message_id", message)?;
    kw.set_item("text", user)?;
    kw.set_item("occurred_at", doc.getattr("occurred_at")?)?;
    Ok(Some(py.import("eva.application.conversation")?.getattr("ConversationTurn")?.call((), Some(&kw))?))
}
