//! Memory deletion leases are scoped to one admitted document. A provider ID
//! is never inferred from unverified model or sensor input. Retrying preserves
//! the original erasure principal, source and retry budget.
use super::budget::{corrupt, storage_retention};
use super::*;
const API: &str = "eva.adapters.postgres.runtime_resource_usage";
const PENDING: &str = "MEMORY_STORAGE_PENDING_ERASURE_CLAIMED";
const ERASE: &str = "MEMORY_STORAGE_ERASURE_CLAIMED";
const ADMISSION: &str = "EvaMemoryStorageAdmission/v2";
const ADDRESS: [&str; 5] = ["bank_id", "document_id", "document_sha256", "content_sha256", "retention_until"];

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(m, memory_keep, memory_erase, memory_expire, memory_tombstone, memory_pending)
}

fn verify_fields(d: &Dict<'_>, fields: &[&str]) -> PyResult<bool> {
    for name in fields {
        let text = get(d, name)?;
        if !text.is_instance_of::<PyString>() || !text.is_truthy()? {
            return Ok(false);
        }
    }
    Ok(true)
}

fn data<'p>(budget: &Obj<'p>, event: &Obj<'p>) -> PyResult<Dict<'p>> {
    Ok(budget.call_method1("_first_data", (event.getattr("payload")?,))?.cast_into::<PyDict>()?)
}
fn address<'p>(budget: &Obj<'p>, events: &Obj<'p>) -> PyResult<Dict<'p>> {
    for i in (0..events.len()?).rev() {
        let event = events.get_item(i)?;
        let name = event.getattr("event_type")?;
        let pending = name.eq(PENDING)?;
        if pending || name.eq("MEMORY_STORAGE_RETAINED")? {
            return storage_retention(budget, &data(budget, &event)?, pending);
        }
    }
    Err(corrupt(budget.py(), "memory storage deletion address is missing"))
}
fn explicit<'p>(budget: &Obj<'p>, events: &Obj<'p>) -> PyResult<(Obj<'p>, Obj<'p>)> {
    let py = budget.py();
    for i in (0..events.len()?).rev() {
        let event = events.get_item(i)?;
        let name = event.getattr("event_type")?;
        if !name.eq(PENDING)? && !name.eq(ERASE)? {
            continue;
        }
        let d = data(budget, &event)?;
        let principal = get(&d, "principal_sha256")?;
        let message = get(&d, "source_message_id")?;
        if name.eq(PENDING)? {
            storage_retention(budget, &d, true)?;
        } else {
            let mut keys = vec![
                "content_sha256",
                "contract",
                "document_sha256",
                "principal_sha256",
                "reason",
                "requested_at",
            ];
            if d.contains("source_message_id")? {
                keys.push("source_message_id");
            }
            if !exact(&d, &keys)?
                || !get(&d, "contract")?.eq("EvaMemoryStorageErasure/v1")?
                || !get(&d, "reason")?.eq("explicit_request")?
                || !principal.is_instance_of::<PyString>()
                || (!message.is_none() && (!message.is_instance_of::<PyString>() || !message.is_truthy()?))
            {
                return Err(corrupt(py, "memory erasure event is malformed"));
            }
        }
        return Ok((principal, message));
    }
    Ok((py.None().into_bound(py), py.None().into_bound(py)))
}

#[pyfunction]
fn memory_keep<'p>(
    budget: &Obj<'p>,
    document: &Obj<'p>,
    receipt: &Obj<'p>,
    now: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = budget.py();
    let timeline = budget.getattr("_timeline")?;
    let id = document.getattr("document_id")?;
    let sha = budget.call_method1("_document_sha256", (&id,))?;
    let thread = format!("memory-storage:{}", sha.str()?);
    let state = timeline.call_method1("load", (&thread,))?;
    let phase = state.getattr("phase")?;
    let saved = phase.eq("memory_storage_retained")?;
    let content = hash(py, document.getattr("content")?.extract::<String>()?.as_bytes())?;
    if saved || phase.eq("memory_storage_removing")? {
        let events = timeline.call_method1("events", (&thread,))?;
        let record = if saved {
            storage_retention(budget, &data(budget, &events.get_item(-1)?)?, false)?
        } else {
            address(budget, &events)?
        };
        if !get(&record, "document_id")?.eq(&id)?
            || !receipt.getattr("document_id")?.eq(&id)?
            || !receipt.getattr("content_sha256")?.eq(&content)?
            || !get(&record, "content_sha256")?.eq(&content)?
            || !get(&record, "bank_id")?.eq(receipt.getattr("bank_id")?)?
        {
            return Err(corrupt(py, "memory retention replay differs"));
        }
        return Ok(state);
    }
    if phase.eq("memory_storage_removed")? {
        return Err(corrupt(py, "removed memory cannot be retained again"));
    }
    let due = state.getattr("deadline")?;
    if !phase.eq("memory_storage_reserved")? || due.is_none() {
        return Err(corrupt(py, "memory was not admitted for retention"));
    }
    if !receipt.getattr("document_id")?.eq(&id)? || !receipt.getattr("content_sha256")?.eq(&content)? {
        return Err(corrupt(py, "memory retention receipt differs"));
    }
    let record = fields!(py,"bank_id"=>receipt.getattr("bank_id")?,"content_sha256"=>content,
        "contract"=>"EvaMemoryStorageRetention/v1","document_id"=>id,"document_sha256"=>sha,"retention_until"=>budget.call_method1("_timestamp",(&due,))?);
    let at = state.getattr("updated_at")?;
    let opts = fields!(py,"thread_id"=>&thread,"expected_revision"=>state.getattr("revision")?,"checkpoint_id"=>format!("{thread}:retained"),
        "phase"=>"memory_storage_retained","status"=>"active","event_type"=>"MEMORY_STORAGE_RETAINED",
        "occurred_at"=>if at.ge(now)?{at}else{now.clone()},"deadline"=>due,"data"=>record);
    timeline.call_method("transition", (), Some(&opts))
}

// Journal mutation and lease creation share one path for immediate erasure,
// unfinished outbox rows and expiry retries. No provider call under this lock.
fn lease<'p>(
    budget: &Obj<'p>,
    conn: &Obj<'p>,
    state: &Obj<'p>,
    now: &Obj<'p>,
    record: &Dict<'p>,
    principal: &Obj<'p>,
    message: &Obj<'p>,
    request: Option<(&str, &Dict<'p>)>,
) -> PyResult<Option<Obj<'p>>> {
    let py = budget.py();
    let api = py.import(API)?;
    let id = state.getattr("thread_id")?.extract::<String>()?;
    let retry = if request.is_some() { 1 } else { state.getattr("retry_count")?.extract::<i64>()? + 1 };
    let exhausted = retry > 3;
    let (key, event, body) = if let Some((kind, body)) = request {
        ("erase:1".to_owned(), kind, body.clone())
    } else {
        let removal = first(record, &["content_sha256", "document_sha256"])?;
        removal.set_item("contract", "EvaMemoryStorageRemoval/v1")?;
        if exhausted {
            removal.set_item("reason", "retry_budget_exhausted")?;
            ("remove-needs-help".to_owned(), "MEMORY_STORAGE_REMOVAL_NEEDS_HELP", removal)
        } else {
            removal.set_item("retention_until", get(record, "retention_until")?)?;
            (format!("remove:{retry}"), "MEMORY_STORAGE_REMOVAL_CLAIMED", removal)
        }
    };
    let opts = fields!(py,"thread_id"=>&id,"expected_revision"=>state.getattr("revision")?,
        "checkpoint_id"=>format!("{id}:{key}"),"phase"=>if exhausted{"memory_storage_remove_needs_help"}else{"memory_storage_removing"},
        "status"=>if exhausted{"needs_help"}else{"waiting_for_proof"},"event_type"=>event,"occurred_at"=>now,
        "retry_count"=>retry.min(3),"data"=>body);
    if !exhausted {
        let seconds = budget.getattr("_removal_lease_seconds")?;
        opts.set_item("deadline", now.add(py.import("datetime")?.call_method1("timedelta", (0, seconds))?)?)?;
        if !verify_fields(record, &ADDRESS)? {
            return Err(corrupt(py, "memory storage retention deletion address is malformed"));
        }
    }
    let leased =
        api.call_method("transition_timeline_thread", (conn, budget.getattr("_scope_value")?), Some(&opts))?;
    if exhausted {
        return Ok(None);
    }
    let job = first(record, &ADDRESS)?;
    job.set_item("state", leased)?;
    job.set_item("principal_sha256", principal)?;
    job.set_item("source_message_id", message)?;
    Ok(Some(api.call_method("MemoryExpiryJob", (), Some(&job))?))
}

#[pyfunction]
fn memory_erase<'p>(
    budget: &Obj<'p>,
    conn: &Obj<'p>,
    state: &Obj<'p>,
    events: &Obj<'p>,
    principal: &Obj<'p>,
    doc: &Obj<'p>,
    hash: &Obj<'p>,
    message: &Obj<'p>,
    now: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    let py = budget.py();
    let admission = data(budget, &events.get_item(0)?)?;
    if !get(&admission, "contract")?.eq(ADMISSION)?
        || !get(&admission, "document_sha256")?.eq(hash)?
        || !get(&admission, "principal_sha256")?.eq(principal)?
    {
        return Err(corrupt(py, "memory erasure scope differs"));
    }
    let phase = state.getattr("phase")?;
    if phase.eq("memory_storage_removing")? || phase.eq("memory_storage_removed")? {
        return Ok(None);
    }
    if !phase.eq("memory_storage_retained")? {
        return Err(corrupt(py, "memory erasure target is not durably retained"));
    }
    let record = address(budget, events)?;
    if !get(&record, "contract")?.eq("EvaMemoryStorageRetention/v1")? {
        return Err(corrupt(py, "memory storage retention event is malformed"));
    }
    if !verify_fields(&record, &ADDRESS)?
        || !get(&record, "document_id")?.eq(doc)?
        || !get(&record, "document_sha256")?.eq(hash)?
    {
        return Err(corrupt(py, "memory erasure deletion address is malformed"));
    }
    let body = fields!(py,"content_sha256"=>get(&record,"content_sha256")?,"contract"=>"EvaMemoryStorageErasure/v1",
        "document_sha256"=>hash,"principal_sha256"=>principal,"reason"=>"explicit_request","requested_at"=>budget.call_method1("_timestamp",(now,))?);
    if !message.is_none() {
        body.set_item("source_message_id", message)?;
    }
    lease(budget, conn, state, now, &record, principal, message, Some((ERASE, &body)))
}

#[pyfunction]
fn memory_pending<'p>(
    budget: &Obj<'p>,
    conn: &Obj<'p>,
    state: &Obj<'p>,
    events: &Obj<'p>,
    document: &Obj<'p>,
    bank: &Obj<'p>,
    source: &Obj<'p>,
    now: &Obj<'p>,
    expected: &Dict<'p>,
) -> PyResult<(bool, Option<Obj<'p>>)> {
    let py = budget.py();
    let admission = data(budget, &events.get_item(0)?)?;
    let until = document.getattr("retention_until")?;
    let principal = get(expected, "principal_sha256")?;
    let bad = || corrupt(py, "memory pending erasure differs from its admission");
    if !get(&admission, "contract")?.eq(ADMISSION)?
        || !get(&admission, "admitted")?.is(PyBool::new(py, true))
        || !get(&admission, "content_bytes")?.is_exact_instance_of::<PyInt>()
        || until.is_none()
        || !get(&admission, "retention_until")?.eq(&until)?
    {
        return Err(bad());
    }
    for key in [
        "document_sha256",
        "principal_sha256",
        "content_sha256",
        "content_bytes",
        "audience_kind",
        "group_sha256",
        "project_sha256",
    ] {
        if !get(&admission, key)?.eq(get(expected, key)?)? {
            return Err(bad());
        }
    }
    budget.call_method(
        "_parse_timestamp",
        (&until,),
        Some(&fields!(py,"label"=>"pending erasure retention")),
    )?;
    let phase = state.getattr("phase")?;
    let retained = phase.eq("memory_storage_retained")?;
    if retained || phase.eq("memory_storage_removing")? || phase.eq("memory_storage_removed")? {
        let addr = address(budget, events)?;
        if !get(&addr, "bank_id")?.eq(bank)?
            || !get(&addr, "document_id")?.eq(document.getattr("document_id")?)?
            || !get(&addr, "content_sha256")?.eq(get(expected, "content_sha256")?)?
            || !get(&addr, "retention_until")?.eq(&until)?
        {
            return Err(corrupt(py, "memory pending erasure deletion address differs"));
        }
        if !retained {
            let (who, msg) = explicit(budget, events)?;
            if !who.is_none() && (!who.eq(&principal)? || !msg.eq(source)?) {
                return Err(corrupt(py, "memory pending erasure replay differs"));
            }
        }
        return Ok((retained, None));
    }
    if !phase.eq("memory_storage_reserved")? {
        return Err(corrupt(py, "memory pending erasure is not admitted or removable"));
    }
    let sha = get(expected, "document_sha256")?;
    if !budget.call_method1("_queued_source_matches", (conn, &sha, document))?.is_truthy()? {
        return Err(corrupt(py, "memory pending erasure differs from its queued source"));
    }
    let body = fields!(py,"bank_id"=>bank,"document_id"=>document.getattr("document_id")?,"document_sha256"=>sha,
        "content_sha256"=>get(expected,"content_sha256")?,"retention_until"=>until,"principal_sha256"=>&principal,
        "source_message_id"=>source,"reason"=>"explicit_request","requested_at"=>budget.call_method1("_timestamp",(now,))?,
        "contract"=>"EvaMemoryStoragePendingErasure/v1");
    storage_retention(budget, &body, true)?;
    Ok((false, lease(budget, conn, state, now, &body, &principal, source, Some((PENDING, &body)))?))
}

#[pyfunction]
fn memory_expire<'p>(
    budget: &Obj<'p>,
    conn: &Obj<'p>,
    states: &Obj<'p>,
    histories: &Obj<'p>,
    now: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = budget.py();
    let mut jobs = Vec::new();
    for state in states.try_iter()? {
        let state = state?;
        let events = histories.get_item(state.getattr("thread_id")?)?;
        let record = address(budget, &events)?;
        let (who, msg) = explicit(budget, &events)?;
        let admission = data(budget, &events.get_item(0)?)?;
        let principal = get(&admission, "principal_sha256")?;
        if get(&record, "contract")?.eq("EvaMemoryStoragePendingErasure/v1")? {
            for key in ["document_sha256", "content_sha256", "retention_until", "principal_sha256"] {
                if !get(&admission, key)?.eq(get(&record, key)?)? {
                    return Err(corrupt(py, "memory pending erasure admission binding differs"));
                }
            }
        }
        if !get(&admission, "contract")?.eq(ADMISSION)?
            || !principal.extract::<String>().is_ok_and(|s| digest(&s))
            || (!who.is_none() && !who.eq(&principal)?)
        {
            return Err(corrupt(py, "memory storage erasure principal binding is malformed"));
        }
        budget.call_method(
            "_parse_timestamp",
            (get(&record, "retention_until")?,),
            Some(&fields!(py,"label"=>"retention deadline")),
        )?;
        if let Some(job) = lease(budget, conn, &state, now, &record, &principal, &msg, None)? {
            jobs.push(job);
        }
    }
    Ok(pyo3::types::PyTuple::new(py, jobs)?.into_any())
}

#[pyfunction]
fn memory_tombstone<'p>(budget: &Obj<'p>, job: &Obj<'p>, now: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = budget.py();
    let timeline = budget.getattr("_timeline")?;
    let state = job.getattr("state")?;
    let id = state.getattr("thread_id")?.extract::<String>()?;
    // One authenticated ordered read, not three unrelated point-in-time reads.
    let events = timeline.call_method1("events", (&id,))?;
    let record = address(budget, &events)?;
    let admission = data(budget, &events.get_item(0)?)?;
    let (principal, source) = explicit(budget, &events)?;
    let bad = || corrupt(py, "memory removal job differs from its deletion address");
    if id
        != format!(
            "memory-storage:{}",
            budget.call_method1("_document_sha256", (job.getattr("document_id")?,))?.str()?
        )
        || !get(&admission, "principal_sha256")?.eq(job.getattr("principal_sha256")?)?
        || (!principal.is_none()
            && (!principal.eq(job.getattr("principal_sha256")?)?
                || !source.eq(job.getattr("source_message_id")?)?))
    {
        return Err(bad());
    }
    for key in ADDRESS {
        if !get(&record, key)?.eq(job.getattr(key)?)? {
            return Err(bad());
        }
    }
    let body = fields!(py,"content_sha256"=>job.getattr("content_sha256")?,"contract"=>"EvaMemoryStorageTombstone/v1",
        "document_sha256"=>job.getattr("document_sha256")?,"removed_at"=>budget.call_method1("_timestamp",(now,))?);
    let opts = fields!(py,"thread_id"=>&id,"expected_revision"=>state.getattr("revision")?,"checkpoint_id"=>format!("{id}:removed"),
        "phase"=>"memory_storage_removed","status"=>"completed","event_type"=>"MEMORY_STORAGE_REMOVED","occurred_at"=>now,"data"=>body);
    match timeline.call_method("transition", (), Some(&opts)) {
        Err(e) if e.is_instance(py, &py.import(API)?.getattr("CheckpointConflict")?) => {
            let current = timeline.call_method1("load", (&id,))?;
            if current.getattr("phase")?.eq("memory_storage_removed")? {
                Ok(current)
            } else {
                Err(e)
            }
        }
        other => other,
    }
}
