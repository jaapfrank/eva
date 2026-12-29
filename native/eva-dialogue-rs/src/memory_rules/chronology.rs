//! Fail closed on malformed proof. Record the first ordering defect separately
//! so the caller can isolate an otherwise valid immutable timeline.
use super::*;
const QUEUED: &str = "MEMORY_RETAIN_QUEUED";
const ATTEMPT: &str = "MEMORY_RETAIN_ATTEMPTED";
const DREAM: &str = "MEMORY_DREAM_SOURCE_RECONCILED";
const RETRY: &str = "MEMORY_RETAIN_RETRY_SCHEDULED";
const FAILED: &str = "MEMORY_RETAIN_NEEDS_HELP";
const SUCCEEDED: &str = "MEMORY_RETAIN_SUCCEEDED";
const REFLECTION: &str = "MEMORY_REFLECTION_CLAIMED";
const ZERO: &str = "MEMORY_RETAIN_NOT_SELECTED";
const CLOSED: &str = "MEMORY_RETAIN_RESULT_RECONCILED";
const ERASED: &str = "MEMORY_RETAIN_ERASED";
const ORDER: &str = "attempt_out_of_order";
const TERMINAL: &str = "terminal_state_out_of_order";
const SUCCESS_ORDER: &str = "success_out_of_order";

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(memory_prefix, m)?)
}

fn check(ok: bool, detail: &str) -> PyResult<()> {
    if ok {
        Ok(())
    } else {
        Err(PyRuntimeError::new_err(format!("historical chronology {detail}")))
    }
}
fn state(cp: &Obj<'_>, phase: &str, status: &str) -> PyResult<bool> {
    Ok(cp.get_item("phase")?.eq(phase)? && cp.get_item("status")?.eq(status)?)
}

fn dream_binding(
    timeline: &Obj<'_>,
    data: &Obj<'_>,
    doc: &Obj<'_>,
    source: &Obj<'_>,
    err: &Obj<'_>,
) -> PyResult<()> {
    let thread = data.get_item("batch_thread_id")?;
    let events = timeline.call_method1("events", (&thread,))?;
    check(
        events.len()? > 0 && events.get_item(0)?.getattr("event_type")?.eq("MEMORY_DREAM_BATCH_ASSIGNED")?,
        "dream manifest is missing",
    )?;
    let (_, manifest) = memory_event_parts(&events.get_item(0)?, err, "historical chronology", true)?;
    let mut matched = false;
    for member in memory_dream_members(&manifest, &thread)?.try_iter()? {
        let item = member?;
        if item.get_item("document_id")?.eq(doc)?
            && (source.is_none() || item.get_item("source_payload_sha256")?.eq(source)?)
        {
            matched = true;
        }
    }
    let mut bindings = 0;
    for event in events.try_iter()? {
        let event = event?;
        if event.getattr("event_type")?.eq("MEMORY_DREAM_DISPATCH_BOUND")? {
            let (_, bound) = memory_event_parts(&event, err, "historical chronology", true)?;
            bindings += 1;
            matched &= exact(&bound, &["bank_id", "operation_id"])?
                && bound.get_item("bank_id")?.eq(data.get_item("bank_id")?)?
                && bound.get_item("operation_id")?.eq(data.get_item("operation_id")?)?;
        }
    }
    check(matched && bindings == 1, "dream binding differs")
}

fn zero_receipt(data: &Obj<'_>, doc: &Obj<'_>, observed: &Obj<'_>, closed: bool) -> PyResult<bool> {
    let keys = if closed {
        &[
            "document_id",
            "bank_id",
            "content_sha256",
            "operation_id",
            "selected_fact_count",
            "disposition",
            "proof_sha256",
            "source_history_sha256",
        ][..]
    } else {
        &["document_id", "bank_id", "content_sha256", "operation_id", "selected_fact_count"][..]
    };
    if !exact(data, keys)? || data.get_item("document_id")?.ne(doc)? {
        return Ok(false);
    }
    let hash_value = data.get_item("content_sha256")?;
    for field in ["bank_id", "operation_id"] {
        let value = data.get_item(field)?;
        if !text(&value) || (closed && value.len()? > 512) {
            return Ok(false);
        }
    }
    Ok(hash(&hash_value)
        && (observed.is_none() || hash_value.eq(observed)?)
        && count(&data.get_item("selected_fact_count")?, 0, 0)?
        && (!closed
            || (hash(&data.get_item("source_history_sha256")?)
                && hash(&data.get_item("proof_sha256")?)
                && data.get_item("disposition")?.eq("not_selected")?)))
}

#[pyfunction(signature = (timeline, prefix, first_cp, history, doc, principal, audience, mode,
    source_content, source_payload, erased_at, erasure, *, status_view=false))]
#[allow(clippy::too_many_arguments)]
fn memory_prefix<'p>(
    py: Python<'p>,
    timeline: &Obj<'p>,
    prefix: &Obj<'p>,
    first_cp: &Obj<'p>,
    history: &Bound<'p, PyList>,
    doc: &Obj<'p>,
    principal: &Obj<'p>,
    audience: &Obj<'p>,
    mode: &str,
    source_content: &Obj<'p>,
    source_payload: &Obj<'p>,
    erased_at: &Obj<'p>,
    erasure: &Obj<'p>,
    status_view: bool,
) -> PyResult<Bound<'p, PyDict>> {
    let api = py.import(OUTBOX)?;
    let err = py.import("builtins")?.getattr("RuntimeError")?;
    let mut observed = source_content.clone();
    let mut succeeded = false;
    let mut zero = false;
    let mut prior = QUEUED.to_owned();
    let mut attempt = 0;
    let mut last_error = py.None().into_bound(py);
    let mut previous = first_cp.clone();
    let mut defect = None;
    let mut backwards = false;
    let mut previous_time = prefix.get_item(0)?.getattr("occurred_at")?;
    for index in 1..prefix.len()? {
        let event = prefix.get_item(index)?;
        let time = event.getattr("occurred_at")?;
        backwards |= time.lt(&previous_time)?;
        let (cp, data) = memory_event_parts(&event, &err, "historical chronology", true)?;
        let etype = event.getattr("event_type")?.extract::<String>()?;
        let fp = cp.get_item("last_error_fingerprint")?;
        let retry = cp.get_item("retry_count")?.extract::<i32>()?;
        let prior_type = prior.as_str();
        // A live projection must surface the first broken transition even if
        // a later repair receipt is invalid. The repair audit must instead
        // inspect every proof before it can classify a prefix as isolatable.
        if status_view {
            match etype.as_str() {
                ATTEMPT if !matches!(prior_type, QUEUED | RETRY) => {
                    return Err(PyRuntimeError::new_err("memory retention attempt is out of order"))
                }
                SUCCEEDED | ZERO if !matches!(prior_type, ATTEMPT | DREAM) => {
                    return Err(PyRuntimeError::new_err("memory retention success is out of order"))
                }
                FAILED if prior_type != ATTEMPT || attempt != 3 => {
                    return Err(PyRuntimeError::new_err("memory retention terminal state is out of order"))
                }
                _ => {}
            }
        }
        let same_attempt = retry == attempt;
        let mut order = None;
        match etype.as_str() {
            ATTEMPT => {
                check(
                    exact(&data, &["attempt", "document_id"])?
                        && data.get_item("document_id")?.eq(doc)?
                        && count(&data.get_item("attempt")?, 1, 3)?
                        && data.get_item("attempt")?.eq(retry)?
                        && state(&cp, "memory_retaining", "waiting_for_proof")?,
                    "attempt event is malformed",
                )?;
                if !matches!(prior_type, QUEUED | RETRY) || retry != attempt + 1 || fp.ne(&last_error)? {
                    order = Some(ORDER);
                }
                attempt = retry;
            }
            DREAM => {
                check(
                    mode == "dream"
                        && exact(&data, &["document_id", "batch_thread_id", "bank_id", "operation_id"])?
                        && data.get_item("document_id")?.eq(doc)?
                        && text(&data.get_item("batch_thread_id")?)
                        && text(&data.get_item("bank_id")?)
                        && text(&data.get_item("operation_id")?)
                        && state(&cp, "memory_retaining", "waiting_for_proof")?,
                    "dream reconciliation is malformed",
                )?;
                dream_binding(timeline, &data, doc, source_payload, &err)?;
                if !matches!(prior_type, RETRY | FAILED) || !same_attempt || fp.ne(&last_error)? {
                    order = Some(ORDER);
                }
            }
            SUCCEEDED => {
                check(exact(&data, &["bank_id", "content_sha256", "document_id"])?, "success event is malformed")?;
                let receipt = api.call_method1("retention_receipt", (&data,))?;
                let content = receipt.getattr("content_sha256")?;
                check(
                    receipt.getattr("document_id")?.eq(doc)?
                        && (observed.is_none() || content.eq(&observed)?)
                        && state(&cp, "memory_retained", "completed")?
                        && fp.is_none(),
                    "success receipt differs",
                )?;
                observed = content;
                succeeded = true;
                if !matches!(prior_type, ATTEMPT | DREAM) || !same_attempt {
                    order = Some(SUCCESS_ORDER);
                }
            }
            REFLECTION => {
                check(
                    audience.getattr("kind")?.eq("private_person")?
                        && exact(&data, &["principal_sha256", "document_sha256", "meaning"])?
                        && data.get_item("principal_sha256")?.eq(sha(principal)?)?
                        && data.get_item("document_sha256")?.eq(sha(doc)?)?
                        && data
                            .get_item("meaning")?
                            .eq("dispatch claimed; completion and outcome recorded separately")?
                        && state(&cp, "memory_retained", "completed")?
                        && fp.is_none(),
                    "reflection claim is malformed",
                )?;
                if prior_type != SUCCEEDED || !same_attempt {
                    order = Some(SUCCESS_ORDER);
                }
            }
            ZERO | CLOSED => {
                let closed = etype == CLOSED;
                check(
                    zero_receipt(&data, doc, &observed, closed)?
                        && state(&cp, "memory_not_selected", "completed")?
                        && (closed || fp.is_none()),
                    if closed { "closed reconciliation is malformed" } else { "zero-selection receipt differs" },
                )?;
                if closed {
                    if erased_at.is_none() {
                        let before = history.get_slice(0, index);
                        check(
                            data.get_item("source_history_sha256")?.eq(canonical(before.as_any())?)?,
                            "closed reconciliation is malformed",
                        )?;
                    }
                    if !matches!(prior_type, FAILED | RETRY)
                        || !matches!(previous.get_item("status")?.extract::<&str>()?, "failed" | "needs_help")
                        || previous.get_item("retry_count")?.ne(retry)?
                        || previous.get_item("last_error_fingerprint")?.ne(&fp)?
                    {
                        order = Some(TERMINAL);
                    }
                } else if !matches!(prior_type, ATTEMPT | DREAM) || !same_attempt {
                    order = Some(SUCCESS_ORDER);
                }
                observed = data.get_item("content_sha256")?;
                zero = true;
            }
            ERASED => {
                check(
                    !erasure.is_none()
                        && exact(
                            &data,
                            &["contract", "document_sha256", "operation_sha256", "principal_sha256", "status"],
                        )?
                        && data.get_item("contract")?.eq("EvaMemoryOutboxErasure/v1")?
                        && data.get_item("status")?.eq("erased")?
                        && data.get_item("document_sha256")?.eq(sha(doc)?)?
                        && data.get_item("operation_sha256")?.eq(erasure.get_item("operation_sha256")?)?
                        && data.get_item("principal_sha256")?.eq(erasure.get_item("principal_sha256")?)?
                        && state(&cp, "memory_erased", "completed")?,
                    "erasure receipt differs",
                )?;
                if index + 1 != prefix.len()?
                    || matches!(prior_type, SUCCEEDED | ZERO | CLOSED | REFLECTION | ERASED)
                    || time.ne(erased_at)?
                    || !same_attempt
                    || fp.ne(&last_error)?
                {
                    order = Some("erased_not_terminal");
                }
            }
            RETRY | FAILED => {
                let retrying = etype == RETRY;
                if exact(&data, &["document_id", "error_fingerprint", "retry_count"])? {
                    check(
                        data.get_item("document_id")?.eq(doc)?
                            && count(&data.get_item("retry_count")?, 1, 3)?
                            && data.get_item("retry_count")?.eq(retry)?
                            && hash(&fp)
                            && data.get_item("error_fingerprint")?.eq(&fp)?
                            && (!retrying || state(&cp, "memory_retry", "failed")?),
                        if retrying { "retry event is malformed" } else { "terminal failure is malformed" },
                    )?;
                    last_error = fp;
                } else if !retrying && exact(&data, &["document_id", "reason"])? {
                    check(
                        data.get_item("document_id")?.eq(doc)?
                            && retry >= 1
                            && data.get_item("reason")?.eq("retry_budget_exhausted_after_ambiguous_restart")?,
                        "terminal restart is malformed",
                    )?;
                    if fp.ne(&last_error)? {
                        order = Some(TERMINAL);
                    }
                } else {
                    check(
                        false,
                        if retrying { "retry event is malformed" } else { "terminal state is malformed" },
                    )?;
                }
                if retrying {
                    if prior_type != ATTEMPT || attempt >= 3 || !same_attempt {
                        order = Some(ORDER);
                    }
                } else {
                    check(state(&cp, "memory_needs_help", "needs_help")?, "terminal checkpoint is malformed")?;
                    if prior_type != ATTEMPT || attempt != 3 || retry != 3 {
                        order = Some(TERMINAL);
                    }
                }
            }
            _ => check(false, "event is unknown")?,
        }
        defect = defect.or(order);
        previous = cp;
        prior = etype;
        previous_time = time;
    }
    let phase = previous.get_item("phase")?;
    let final_phase = phase.extract::<&str>()?;
    let completed = previous.get_item("status")?.eq("completed")?;
    let mut terminal = None;
    if !erased_at.is_none() {
        if !completed
            || !matches!(prior.as_str(), SUCCEEDED | ZERO | CLOSED | REFLECTION | ERASED)
            || erased_at.lt(previous_time)?
        {
            defect = defect.or(Some("erased_not_terminal"));
        }
        let target = match final_phase {
            "memory_erased" | "memory_not_selected" | "memory_retained" => final_phase,
            _ => "memory_erased",
        };
        terminal = Some(("erased", target, "completed"));
    } else if !source_content.is_none() {
        terminal = match (final_phase, prior.as_str()) {
            ("memory_retained", SUCCEEDED | REFLECTION) if completed && succeeded => {
                Some(("retained", final_phase, "completed"))
            }
            ("memory_not_selected", ZERO | CLOSED) if completed && zero => {
                Some(("not_selected", final_phase, "completed"))
            }
            ("memory_needs_help", FAILED) => Some(("needs_help", final_phase, "needs_help")),
            _ => None,
        };
    }
    if backwards {
        defect = defect.or(Some("backwards_timestamp"));
    }
    let result = PyDict::new(py);
    result.set_item("observed_content_sha256", observed)?;
    result.set_item("defect_code", defect)?;
    result.set_item("terminal_disposition", terminal.map(|value| value.0))?;
    result.set_item("target_phase", terminal.map(|value| value.1))?;
    result.set_item("target_status", terminal.map(|value| value.2))?;
    result.set_item("prefix_retry_count", previous.get_item("retry_count")?)?;
    result.set_item("prefix_last_error_fingerprint", previous.get_item("last_error_fingerprint")?)?;
    Ok(result)
}
