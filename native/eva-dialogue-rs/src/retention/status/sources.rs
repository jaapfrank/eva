//! Retention status and preferences both require original, authenticated evidence.
use super::*;
use crate::retention::learning::verify;
use pyo3::types::PySet;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(retention_status_source, m)?)?;
    m.add_function(wrap_pyfunction!(retention_event_data, m)?)?;
    m.add_function(wrap_pyfunction!(retention_preference_rows, m)?)?;
    m.add_function(wrap_pyfunction!(retention_preference_replies, m)?)
}

/// A closed-result diagnostic must prove the original source independently.
/// A normal overview may also accept a validated erasure receipt.
#[pyfunction]
fn retention_status_source<'p>(
    py: Python<'p>,
    owner: &Obj<'p>,
    state: &Obj<'p>,
    events: &Bound<'p, PyTuple>,
    diagnostic: bool,
) -> PyResult<Bound<'p, PyTuple>> {
    let first = events.get_item(0)?;
    let queued = owner.call_method1("_event_data", (&first,))?;
    let people = py.import(PEOPLE)?;
    let outbox = py.import(OUTBOX)?;
    let erased = get(&queued, "content_erasure")?;
    let (doc, erased_at) = if diagnostic || erased.is_none() {
        let doc = outbox.call_method1("conversation_memory_document_from_outbox_data", (&queued,))?;
        (doc, py.None().into_bound(py))
    } else {
        checked(erased.is_instance_of::<PyDict>(), py, "erased memory source proof differs")?;
        people.call_method1("_erased_memory_status_source", (&queued,))?.extract::<(Obj<'p>, Obj<'p>)>()?
    };
    let id = doc.getattr("document_id")?;
    let thread = state.getattr("thread_id")?;
    let malformed = "memory retention admission is malformed";
    checked(
        first.getattr("event_type")?.eq("MEMORY_RETAIN_QUEUED")?
            && doc.getattr("tenant_id")?.eq(owner.getattr("_tenant_id")?)?
            && doc.getattr("installation_id")?.eq(owner.getattr("_installation_id")?)?
            && thread.eq(outbox.getattr("PostgresMemoryOutbox")?.call_method1("_thread_id", (&id,))?)?
            && (diagnostic || thread.extract::<&str>()?.starts_with("memory-retain:")),
        py, malformed,
    )?;
    let uuid = py.import("uuid")?;
    let operation = uuid.call_method1("uuid5", (uuid.getattr("NAMESPACE_URL")?, &id))?.str()?;
    let mut closed = false;
    for (index, event) in events.iter().enumerate() {
        if diagnostic && index > 0 {
            owner.call_method1("_event_data", (&event,))?;
        }
        checked(event.getattr("operation_id")?.eq(&operation)?, py, malformed)?;
        closed |= event.getattr("event_type")?.eq(CLOSED)?;
    }
    let (hash, payload) = if doc.is_instance(&people.getattr("_ErasedMemoryStatusSource")?)? {
        (None, None)
    } else if doc.is_instance(&people.getattr("CompactedPrivateMemorySource")?)? {
        let compact = doc.getattr("content_compaction")?;
        (Some(compact.getattr("content_sha256")?), Some(compact.getattr("source_payload_sha256")?))
    } else {
        let payload = if diagnostic { None } else { Some(canonical(&queued)?) };
        (Some(sha(&doc.getattr("content")?)?), payload)
    };
    Ok((doc, queued, hash, payload, erased_at, closed).into_pyobject(py)?)
}

#[pyfunction]
fn retention_event_data<'p>(row: &Obj<'p>) -> PyResult<Option<Obj<'p>>> {
    if row.is_none() {
        return Ok(None);
    }
    evidence(row.py().import(PEOPLE)?.as_any(), row)
}

fn evidence<'p>(api: &Obj<'p>, row: &Obj<'p>) -> PyResult<Option<Obj<'p>>> {
    let payload = verify(api, row, "payload", "payload_sha256", "private preference evidence hash differs")?;
    let data = get(&payload, "data")?;
    if !data.is_instance_of::<PyDict>() || !data.is_truthy()?
        || data.contains("content_erasure")? || data.contains("content_compaction")?
    {
        return Ok(None);
    }
    Ok(Some(data))
}

fn direct<'p>(
    reader: &Obj<'p>, question: &Obj<'p>, queued: &Obj<'p>, at: &Obj<'p>, now: &Obj<'p>,
) -> PyResult<bool> {
    if !queued.contains("audience")? {
        return Ok(false);
    }
    for key in ["origin", "project_id", "observation_binding", "media_context_sha256", "reply_context_sha256"] {
        if !get(question, key)?.is_none() {
            return Ok(false);
        }
    }
    let py = reader.py();
    let doc = py.import(OUTBOX)?.call_method1("conversation_memory_document_from_outbox_data", (queued,))?;
    if !doc.is_instance(&py.import(PEOPLE)?.getattr("ConversationMemoryDocument")?)? {
        return Ok(false);
    }
    let person = doc.getattr("principal_id")?;
    let audience = doc.getattr("audience")?;
    let channel = doc.getattr("conversation_id")?;
    let source = doc.getattr("source_ref")?;
    let until = doc.getattr("retention_until")?;
    let date = py.import("datetime")?.getattr("datetime")?;
    let text = get(question, "text")?;
    Ok(doc.getattr("retention_mode")?.eq("dream")?
        && audience.getattr("kind")?.eq("private_person")?
        && audience.getattr("principal_id")?.eq(&person)?
        && doc.getattr("trust")?.eq("direct_user")?
        && doc.getattr("privacy_class")?.eq("internal")?
        && doc.getattr("project_id")?.is_none()
        && doc.getattr("tenant_id")?.eq(reader.getattr("_tenant")?)?
        && doc.getattr("installation_id")?.eq(reader.getattr("_installation")?)?
        && person.eq(question.get_item("principal_id")?)?
        && channel.eq(question.get_item("conversation_id")?)?
        && source.eq(question.get_item("message_id")?)?
        && doc.getattr("evidence_ref")?.eq(format!("conversation-reply:{source}"))?
        && doc.getattr("document_id")?.eq(format!("{channel}:exchange:{source}"))?
        && date.call_method1("fromisoformat", (doc.getattr("occurred_at")?,))?.eq(at)?
        && (!until.is_truthy()? || date.call_method1("fromisoformat", (&until,))?.gt(now)?)
        && text.is_instance_of::<PyString>() && text.call_method0("strip")?.is_truthy()?
        && doc.getattr("content")?.eq(format!("Gebruiker (directe bron): {text}"))?)
}

/// Keep the original order, including gaps. A random thread id cannot order
/// two messages in the same channel at the same second.
#[pyfunction]
fn retention_preference_rows<'p>(
    py: Python<'p>, reader: &Obj<'p>, rows: &Obj<'p>, now: &Obj<'p>, load_memories: &Obj<'p>,
) -> PyResult<Bound<'p, PyDict>> {
    let api = py.import(PEOPLE)?;
    let thread_id = py.import(OUTBOX)?.getattr("PostgresMemoryOutbox")?.getattr("_thread_id")?;
    let unique = PyDict::new(py);
    let ambiguous = PySet::empty(py)?;
    for item in rows.try_iter()? {
        let row = item?;
        let slot = (row.getattr("channel")?, row.getattr("occurred_at")?).into_pyobject(py)?;
        if unique.contains(&slot)? {
            ambiguous.add(&slot)?;
        } else {
            unique.set_item(&slot, row)?;
        }
    }
    let candidates = PyDict::new(py);
    for (slot, row) in unique.iter() {
        if ambiguous.contains(&slot)? {
            continue;
        }
        let Some(question) = evidence(api.as_any(), &row)? else { continue };
        let doc = format!("{}:exchange:{}", row.getattr("channel")?, row.getattr("message_id")?);
        candidates.set_item(thread_id.call1((doc,))?, (row.getattr("thread_id")?, question, slot.get_item(1)?))?;
    }
    let admitted = PyDict::new(py);
    if candidates.is_empty() {
        return Ok(admitted);
    }
    // Consume each outbox proof once. Do not retain a second map of payloads.
    let memories = load_memories.call1((candidates.keys(),))?;
    for item in memories.try_iter()? {
        let row = item?;
        let Some((thread, question, at)) = candidates.get_item(row.getattr("thread_id")?)?
            .map(|pair| pair.extract::<(Obj<'p>, Obj<'p>, Obj<'p>)>()).transpose()? else {
            continue;
        };
        let Some(queued) = evidence(api.as_any(), &row)? else { continue };
        if row.getattr("occurred_at")?.eq(&at)? && direct(reader, &question, &queued, &at, now)? {
            admitted.set_item(thread, question)?;
        }
    }
    Ok(admitted)
}

fn answer<'p>(
    api: &Obj<'p>, row: &Obj<'p>, question: &Obj<'p>, at: &Obj<'p>, cutoff: &Obj<'p>,
) -> PyResult<Option<(Obj<'p>, Obj<'p>)>> {
    let Some(reply) = evidence(api, row)? else { return Ok(None) };
    let replied_at = row.getattr("occurred_at")?;
    if !get(&reply, "kind")?.eq("conversation_reply")?
        || (reply.contains("response_mode")? && !reply.get_item("response_mode")?.eq("reply")?)
        || replied_at.lt(at)? || replied_at.ge(cutoff)?
    {
        return Ok(None);
    }
    for key in ["principal_id", "conversation_id", "message_id", "project_id"] {
        if get(&reply, key)?.ne(get(question, key)?)? {
            return Ok(None);
        }
    }
    let text = get(&reply, "text")?;
    if !text.is_instance_of::<PyString>() || !text.call_method0("strip")?.is_truthy()?
        || get(&reply, "text_sha256")?.ne(sha(&text)?)?
    {
        return Ok(None);
    }
    Ok(Some((text, replied_at)))
}

#[pyfunction]
fn retention_preference_replies<'p>(
    py: Python<'p>, chronological: &Obj<'p>, admitted: &Bound<'p, PyDict>,
    replies: &Bound<'p, PyDict>, cutoff: &Obj<'p>,
) -> PyResult<Bound<'p, PyTuple>> {
    let api = py.import(PEOPLE)?;
    let exchange = py.import("eva.application.preference_feedback")?.getattr("PreferenceExchange")?;
    let mut result = Vec::new();
    for item in chronological.try_iter()? {
        let row = item?;
        let thread = row.getattr("thread_id")?;
        let at = row.getattr("occurred_at")?;
        let question = admitted.get_item(&thread)?;
        let reply = match (&question, replies.get_item(&thread)?) {
            (Some(q), Some(r)) => answer(api.as_any(), &r, q, &at, cutoff)?,
            _ => None,
        };
        let (reply, replied_at) = reply.unzip();
        let text = question.map(|q| q.get_item("text")).transpose()?;
        result.push(exchange.call1((
            row.getattr("message_id")?, row.getattr("channel")?, text, reply,
            at, replied_at, row.getattr("principal_id")?,
        ))?);
    }
    PyTuple::new(py, result)
}
