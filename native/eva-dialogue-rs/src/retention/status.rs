//! Historical repair is never a successful retention by itself. Validate the
//! original scope, immutable history, explicit isolation and every later event.
use super::*;
mod sources;
use pyo3::types::{PyInt, PyTuple};
const PEOPLE: &str = "eva.adapters.postgres.people_memory_overview";
const OUTBOX: &str = "eva.adapters.postgres.memory_outbox";
const ISOLATED: &str = "MEMORY_RETAIN_CHRONOLOGY_ISOLATED";
const CONTRACT: &str = "EvaHistoricalChronologyIsolation/v1";
const CLOSED: &str = "MEMORY_RETAIN_RESULT_RECONCILED";
const FAILED: &str = "MEMORY_RETAIN_NEEDS_HELP";
const SUCCEEDED: &str = "MEMORY_RETAIN_SUCCEEDED";
const ZERO: &str = "MEMORY_RETAIN_NOT_SELECTED";
const CLAIM: &str = "MEMORY_REFLECTION_CLAIMED";

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    sources::register(m)?;
    m.add_function(wrap_pyfunction!(retention_history, m)?)?;
    m.add_function(wrap_pyfunction!(retention_closed, m)?)?;
    m.add_function(wrap_pyfunction!(retention_isolated, m)?)?;
    m.add_function(wrap_pyfunction!(retention_sharing, m)?)?;
    m.add_function(wrap_pyfunction!(retention_dynamic, m)?)
}

fn keys(data: &Obj<'_>, fields: &[&str]) -> PyResult<bool> {
    if data.len()? != fields.len() {
        return Ok(false);
    }
    for field in fields {
        if !data.contains(*field)? {
            return Ok(false);
        }
    }
    Ok(true)
}
fn data<'p>(event: &Obj<'p>) -> PyResult<Obj<'p>> {
    event.getattr("payload")?.get_item("data")
}
fn cp<'p>(event: &Obj<'p>) -> PyResult<Obj<'p>> {
    event.getattr("payload")?.get_item("checkpoint")
}
fn current(state: &Obj<'_>, phase: &str, status: &str) -> PyResult<bool> {
    Ok(state.getattr("phase")?.eq(phase)? && state.getattr("status")?.eq(status)?)
}

#[pyfunction]
pub(super) fn retention_history<'p>(
    py: Python<'p>,
    events: &Bound<'p, PyTuple>,
    queued: &Obj<'p>,
) -> PyResult<Bound<'p, pyo3::types::PyList>> {
    let compact = get(queued, "content_compaction")?;
    let original = if compact.is_instance_of::<PyDict>() {
        Some(get(&compact, "queued_payload_sha256")?).filter(|h| h.is_instance_of::<PyString>())
    } else {
        None
    };
    let records = pyo3::types::PyList::empty(py);
    for (i, event) in events.iter().enumerate() {
        let row = PyDict::new(py);
        row.set_item("event_id", event.getattr("event_id")?.str()?)?;
        row.set_item("sequence", event.getattr("sequence")?)?;
        row.set_item("event_type", event.getattr("event_type")?)?;
        row.set_item(
            "occurred_at",
            event.getattr("occurred_at")?.call_method1("strftime", ("%Y-%m-%dT%H:%M:%SZ",))?,
        )?;
        let hash = match (i, &original) {
            (0, Some(h)) => h.clone(),
            _ => event.getattr("payload_sha256")?,
        };
        row.set_item("payload_sha256", hash)?;
        records.append(row)?;
    }
    Ok(records)
}

fn checked(ok: bool, py: Python<'_>, why: &str) -> PyResult<()> {
    if ok {
        return Ok(());
    }
    Err(PyErr::from_value(py.import(PEOPLE)?.call_method1("PeopleMemoryOverviewError", (why,))?))
}
fn checkpoint(
    event: &Obj<'_>,
    phase: &str,
    status: &str,
    retries: &Obj<'_>,
    error: &Obj<'_>,
) -> PyResult<()> {
    let state = cp(event)?;
    checked(
        state.is_instance_of::<PyDict>()
            && get(&state, "phase")?.eq(phase)?
            && get(&state, "status")?.eq(status)?
            && get(&state, "retry_count")?.eq(retries)?
            && get(&state, "last_error_fingerprint")?.eq(error)?,
        event.py(),
        "people and memory event state is malformed",
    )
}
pub(super) fn failed_predecessor(previous: &Obj<'_>) -> PyResult<bool> {
    let kind = previous.getattr("event_type")?;
    let prev = get(&previous.getattr("payload")?, "data")?;
    let isolated = kind.eq(ISOLATED)?
        && prev.is_instance_of::<PyDict>()
        && get(&prev, "contract")?.eq(CONTRACT)?
        && get(&prev, "terminal_disposition")?.eq("needs_help")?;
    Ok(kind.eq(FAILED)? || kind.eq("MEMORY_RETAIN_RETRY_SCHEDULED")? || isolated)
}

#[pyfunction]
fn retention_closed<'p>(
    py: Python<'p>,
    owner: &Obj<'p>,
    doc: &Obj<'p>,
    source: &Obj<'p>,
    events: &Bound<'p, PyTuple>,
) -> PyResult<()> {
    let n = events.len();
    let api = py.import(PEOPLE)?;
    let bad = "memory closed-result reconciliation is malformed";
    checked(n >= 2, py, bad)?;
    let event = events.get_item(n - 1)?;
    let receipt = owner.call_method1("_event_data", (&event,))?;
    let previous = events.get_item(n - 2)?;
    checked(
        event.getattr("event_type")?.eq(CLOSED)?
            && failed_predecessor(&previous)?
            && keys(
                &receipt,
                &[
                    "document_id",
                    "bank_id",
                    "content_sha256",
                    "operation_id",
                    "selected_fact_count",
                    "disposition",
                    "proof_sha256",
                    "source_history_sha256",
                ],
            )?,
        py,
        bad,
    )?;
    let content = receipt.get_item("content_sha256")?;
    let count = receipt.get_item("selected_fact_count")?;
    let history = receipt.get_item("source_history_sha256")?;
    checked(
        receipt.get_item("document_id")?.eq(doc.getattr("document_id")?)?
            && hash(&content)
            && (source.is_none() || content.eq(source)?)
            && hash(&history)
            && count.is_exact_instance_of::<PyInt>()
            && count.eq(0)?
            && receipt.get_item("disposition")?.eq("not_selected")?
            && hash(&receipt.get_item("proof_sha256")?)
            && bounded(&receipt.get_item("bank_id")?, 512)
            && bounded(&receipt.get_item("operation_id")?, 512),
        py,
        bad,
    )?;
    // Erasure deliberately removed the input to the original hash.
    if !doc.is_instance(&api.getattr("_ErasedMemoryStatusSource")?)? {
        let first = data(&events.get_item(0)?)?;
        let records = retention_history(py, &events.get_slice(0, n - 1), &first)?;
        checked(history.eq(canonical(&records)?)?, py, bad)?;
    }
    let prior = cp(&previous)?;
    let status = prior.get_item("status")?;
    checked(
        status.eq("failed")? || status.eq("needs_help")?,
        py,
        "memory closed-result source is not failed",
    )?;
    checkpoint(
        &event,
        "memory_not_selected",
        "completed",
        &prior.get_item("retry_count")?,
        &prior.get_item("last_error_fingerprint")?,
    )
}

#[pyfunction]
fn retention_isolated<'p>(
    py: Python<'p>,
    owner: &Obj<'p>,
    state: &Obj<'p>,
    events: &Bound<'p, PyTuple>,
) -> PyResult<Option<&'static str>> {
    let mut index = None;
    let n = events.len();
    for (i, event) in events.iter().enumerate() {
        if event.getattr("event_type")?.eq(ISOLATED)? {
            if index.is_some() || i == 0 {
                return Ok(None);
            }
            index = Some(i);
        }
    }
    let Some(i) = index else { return Ok(None) };
    if n > i + 2 {
        return Ok(None);
    }
    for (j, event) in events.iter().enumerate() {
        owner.call_method1("_event_data", (&event,))?;
        if event.getattr("sequence")?.ne(j + 1)? {
            return Ok(None);
        }
    }
    let prefix = events.get_slice(0, i);
    let params = PyDict::new(py);
    params.set_item("tenant_id", owner.getattr("_tenant_id")?)?;
    params.set_item("installation_id", owner.getattr("_installation_id")?)?;
    params.set_item("thread_id", state.getattr("thread_id")?)?;
    params.set_item("prefix", &prefix)?;
    let valid = py.import(OUTBOX)?.call_method(
        "validate_historical_retain_prefix",
        (owner.getattr("_timeline")?,),
        Some(&params),
    )?;
    if valid.getattr("defect_code")?.is_none() {
        return Ok(None);
    }
    let doc = valid.getattr("document_id")?;
    let uuid = py.import("uuid")?;
    let operation = uuid.call_method1("uuid5", (uuid.getattr("NAMESPACE_URL")?, &doc))?.str()?;
    let isolated = events.get_item(i)?;
    let when = isolated.getattr("occurred_at")?;
    for (j, event) in events.iter().enumerate() {
        let time = event.getattr("occurred_at")?;
        if event.getattr("operation_id")?.ne(&operation)?
            || (j < i && time.gt(&when)?)
            || (j > i && time.lt(&when)?)
        {
            return Ok(None);
        }
    }
    let queued = data(&events.get_item(0)?)?;
    let api = py.import(PEOPLE)?;
    let document = if !get(&queued, "content_erasure")?.is_none() {
        api.call_method1("_erased_memory_status_source", (&queued,))?.get_item(0)?
    } else {
        api.call_method1("conversation_memory_document_from_outbox_data", (&queued,))?
    };
    let proof = data(&isolated)?;
    if !keys(
        &proof,
        &[
            "contract",
            "document_id",
            "content_sha256",
            "terminal_disposition",
            "source_history_sha256",
            "tail_history_sha256",
            "proof_sha256",
        ],
    )? || proof.get_item("contract")?.ne(CONTRACT)?
        || proof.get_item("document_id")?.ne(&doc)?
    {
        return Ok(None);
    }
    for k in ["proof_sha256", "source_history_sha256", "tail_history_sha256"] {
        if !hash(&proof.get_item(k)?) {
            return Ok(None);
        }
    }
    let tail = retention_history(py, &prefix.get_slice(1, i), &PyDict::new(py))?;
    let erased = valid.getattr("erased_at")?;
    if proof.get_item("tail_history_sha256")?.ne(canonical(&tail)?)?
        || (erased.is_none()
            && proof.get_item("source_history_sha256")?.ne(valid.getattr("source_history_sha256")?)?)
    {
        return Ok(None);
    }
    let result = proof.get_item("terminal_disposition")?;
    let content = proof.get_item("content_sha256")?;
    let retries = valid.getattr("prefix_retry_count")?;
    let error = valid.getattr("prefix_last_error_fingerprint")?;
    let last = events.get_item(n - 1)?;
    let post = n > i + 1;
    let previous = events.get_item(i - 1)?.getattr("event_type")?;
    let finished = |event: &Obj<'_>, phase: &str| checkpoint(event, phase, "completed", &retries, &error);
    if result.eq("erased")? {
        let phase = cp(&isolated)?.get_item("phase")?;
        let phase = phase.extract::<&str>()?;
        if erased.is_none()
            || content.ne("erased")?
            || post
            || !matches!(phase, "memory_erased" | "memory_not_selected" | "memory_retained")
            || !current(state, phase, "completed")?
        {
            return Ok(None);
        }
        finished(&isolated, phase)?;
        return Ok(Some("no_signals"));
    }
    let observed = valid.getattr("observed_content_sha256")?;
    let source = valid.getattr("source_content_sha256")?;
    if !hash(&content)
        || (!observed.is_none() && content.ne(&observed)?)
        || (erased.is_none() && content.ne(&source)?)
    {
        return Ok(None);
    }
    let mut phase = "memory_not_selected";
    if result.eq("needs_help")? {
        if previous.ne(FAILED)? {
            return Ok(None);
        }
        checkpoint(&isolated, "memory_needs_help", "needs_help", &retries, &error)?;
        if !post {
            return Ok((erased.is_none() && current(state, "memory_needs_help", "needs_help")?)
                .then_some("needs_help"));
        }
        let kind = last.getattr("event_type")?;
        if kind.eq("MEMORY_RETAIN_ERASED")? {
            let proof = valid.getattr("erasure")?;
            if erased.is_none()
                || proof.is_none()
                || last.getattr("occurred_at")?.ne(&erased)?
                || !current(state, "memory_erased", "completed")?
            {
                return Ok(None);
            }
            let expected = PyDict::new(py);
            expected.set_item("contract", "EvaMemoryOutboxErasure/v1")?;
            expected.set_item("document_sha256", sha(&doc)?)?;
            for key in ["operation_sha256", "principal_sha256"] {
                expected.set_item(key, proof.get_item(key)?)?;
            }
            expected.set_item("status", "erased")?;
            if data(&last)?.ne(&expected)? {
                return Ok(None);
            }
            finished(&last, "memory_erased")?;
            return Ok(Some("no_signals"));
        }
        if kind.ne(CLOSED)? {
            return Ok(None);
        }
        let digest = if erased.is_none() { source } else { py.None().into_bound(py) };
        retention_closed(py, owner, &document, &digest, events)?;
    } else {
        let retained = result.eq("retained")?;
        if retained {
            phase = "memory_retained";
            if previous.ne(SUCCEEDED)? && previous.ne(CLAIM)? {
                return Ok(None);
            }
        } else if result.ne("not_selected")? || post || (previous.ne(ZERO)? && previous.ne(CLOSED)?) {
            return Ok(None);
        }
        let mut matched = false;
        for item in prefix.iter().skip(1) {
            let kind = item.getattr("event_type")?;
            if post && kind.eq(CLAIM)? {
                return Ok(None);
            }
            if if retained { kind.eq(SUCCEEDED)? } else { kind.eq(ZERO)? || kind.eq(CLOSED)? } {
                let evidence = data(&item)?;
                matched |= get(&evidence, "document_id")?.eq(&doc)?
                    && get(&evidence, "content_sha256")?.eq(&content)?
                    && (retained || get(&evidence, "selected_fact_count")?.eq(0)?);
            }
        }
        if !matched {
            return Ok(None);
        }
        finished(&isolated, phase)?;
        if post {
            if last.getattr("event_type")?.ne(CLAIM)?
                || valid.getattr("audience")?.getattr("kind")?.ne("private_person")?
            {
                return Ok(None);
            }
            let expected = PyDict::new(py);
            expected.set_item("principal_sha256", sha(&valid.getattr("principal_id")?)?)?;
            expected.set_item("document_sha256", sha(&doc)?)?;
            expected.set_item("meaning", "dispatch claimed; completion and outcome recorded separately")?;
            if data(&last)?.ne(&expected)? {
                return Ok(None);
            }
            checkpoint(&last, phase, "completed", &retries, &py.None().into_bound(py))?;
        }
    }
    if !current(state, phase, "completed")? {
        return Ok(None);
    }
    if erased.is_none() {
        return Ok(Some("up_to_date"));
    }
    Ok(erased.ge(last.getattr("occurred_at")?)?.then_some("no_signals"))
}

fn clean_checkpoint(event: &Obj<'_>, phase: &str, status: &str) -> PyResult<()> {
    let py = event.py();
    checkpoint(event, phase, status, &0i32.into_pyobject(py)?.into_any(), &py.None().into_bound(py))
}

#[pyfunction]
fn retention_dynamic(py: Python<'_>, threads: &Obj<'_>) -> PyResult<&'static str> {
    let mut linked = false;
    for thread in threads.try_iter()? {
        let thread = thread?;
        let state = thread.get_item(0)?;
        let events = thread.get_item(1)?;
        let first = events.get_item(0)?;
        let body = data(&first)?;
        let user = body.get_item("telegram_user_id")?;
        let principal = body.get_item("principal_id")?;
        if !user.is_instance_of::<PyInt>() || !principal.is_instance_of::<PyString>() {
            return Ok("unavailable");
        }
        let binding = py
            .import("eva.application.telegram_pairing")?
            .call_method1("TelegramDynamicBinding", (user, principal))?;
        let operation = format!("telegram-dynamic-binding:{}", binding.getattr("telegram_user_id")?);
        if events.len()? != 1
            || !current(&state, "bound", "completed")?
            || first.getattr("event_type")?.ne("TELEGRAM_DYNAMIC_BINDING_CREATED")?
            || body.len()? != 2
            || state.getattr("thread_id")?.ne(&operation)?
            || state.getattr("operation_id")?.ne(&operation)?
            || first.getattr("operation_id")?.ne(&operation)?
        {
            return Ok("unavailable");
        }
        clean_checkpoint(&first, "bound", "completed")?;
        linked = true;
    }
    Ok(if linked { "extra_account_linked" } else { "no_extra_account" })
}

#[pyfunction]
fn retention_sharing<'p>(
    py: Python<'p>,
    owner: &Obj<'p>,
    threads: &Obj<'p>,
    now: &Obj<'p>,
) -> PyResult<&'static str> {
    let mut result = "private_only";
    let warning = py.import(PEOPLE)?.getattr("_EXPIRY_WARNING")?;
    let reference = py.import("eva.application.memory_audience")?.getattr("TelegramGroupConsentReference")?;
    let consent = py.import("eva.application.telegram_group_consent")?.getattr("TelegramGroupConsent")?;
    for thread in threads.try_iter()? {
        let thread = thread?;
        let state = thread.get_item(0)?;
        let events = thread.get_item(1)?;
        let first = data(&events.get_item(0)?)?;
        let person = first.get_item("principal_id")?;
        let group = first.get_item("group_chat_id")?;
        if !person.is_instance_of::<PyString>()
            || !group.is_instance_of::<PyString>()
            || state.getattr("thread_id")?.ne(format!("telegram-group-consent:{person}:{group}"))?
        {
            return Ok("unavailable");
        }
        let args = PyDict::new(py);
        args.set_item("principal_id", &person)?;
        args.set_item("group_chat_id", &group)?;
        let mut active = None;
        for (i, event) in events.try_iter()?.enumerate() {
            let event = event?;
            let body = data(&event)?;
            let operation = event.getattr("operation_id")?;
            if !operation.is_instance_of::<PyString>()
                || body.get_item("principal_id")?.ne(&person)?
                || body.get_item("group_chat_id")?.ne(&group)?
            {
                return Ok("unavailable");
            }
            args.set_item("operation_id", operation)?;
            reference.call((), Some(&args))?;
            let kind = event.getattr("event_type")?;
            if kind.eq("TELEGRAM_GROUP_CONSENT_GRANTED")? != (i == 0) {
                return Ok("unavailable");
            }
            if i == 0 || kind.eq("TELEGRAM_GROUP_CONSENT_RENEWED")? {
                if body.len()? != 4 {
                    return Ok("unavailable");
                }
                let date = |key: &str| owner.call_method1("_parse_timestamp", (body.get_item(key)?,));
                active = Some(consent.call1((&group, &person, date("granted_at")?, date("expires_at")?))?);
                clean_checkpoint(&event, "group_memory_shared", "active")?;
            } else if kind.eq("TELEGRAM_GROUP_CONSENT_REVOKED")? && body.len()? == 2 {
                active = None;
                clean_checkpoint(&event, "group_memory_not_shared", "completed")?;
            } else {
                return Ok("unavailable");
            }
        }
        if let Some(grant) = active {
            args.del_item("operation_id")?;
            args.set_item("now", now)?;
            if grant.call_method("permits", (), Some(&args))?.is_truthy()? {
                if grant.getattr("expires_at")?.call_method1("__sub__", (now,))?.le(&warning)? {
                    result = "expires_soon";
                } else if result == "private_only" {
                    result = "group_active";
                }
            }
        }
    }
    Ok(result)
}
