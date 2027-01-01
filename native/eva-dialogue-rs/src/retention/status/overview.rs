//! Read-side status only. A reconciled but inconsistent history may explain
//! an alert, never establish successful retention.
use super::*;
use pyo3::types::PyList;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(retention_timeline, m)?)?;
    m.add_function(wrap_pyfunction!(retention_flow, m)?)
}

const INVALID: &str = "memory retention admission is malformed";

#[pyfunction]
fn retention_timeline<'p>(
    owner: &Obj<'p>,
    state: &Obj<'p>,
    events: &Bound<'p, PyTuple>,
    reconciled: bool,
) -> PyResult<&'static str> {
    let py = owner.py();
    let api = py.import(PEOPLE)?;
    let first = events.get_item(0)?;
    let queued = owner.call_method1("_event_data", (&first,))?;
    let erasure = get(&queued, "content_erasure")?;
    let erased = !erasure.is_none();
    let document = if erased {
        checked(
            erasure.is_instance_of::<PyDict>(),
            py,
            "erased memory source proof differs",
        )?;
        api.call_method1("_erased_memory_status_source", (&queued,))?
    } else {
        api.call_method1("conversation_memory_document_from_outbox_data", (&queued,))?
    };
    let id = document.getattr("document_id")?;
    let uuid = py.import("uuid")?;
    let operation = uuid
        .call_method1("uuid5", (uuid.getattr("NAMESPACE_URL")?, &id))?
        .str()?;
    let thread = if reconciled {
        py.import(OUTBOX)?
            .getattr("PostgresMemoryOutbox")?
            .call_method1("_thread_id", (&id,))?
    } else {
        format!("memory-retain:{}", sha(&id)?)
            .into_pyobject(py)?
            .into_any()
    };
    checked(
        first.getattr("event_type")?.eq("MEMORY_RETAIN_QUEUED")?
            && document.getattr("tenant_id")?.eq(owner.getattr("_tenant_id")?)?
            && document
                .getattr("installation_id")?
                .eq(owner.getattr("_installation_id")?)?
            && state.getattr("thread_id")?.eq(thread)?,
        py,
        INVALID,
    )?;
    let mut closed = Vec::new();
    for (index, event) in events.iter().enumerate() {
        checked(event.getattr("operation_id")?.eq(&operation)?, py, INVALID)?;
        if reconciled && index > 0 {
            owner.call_method1("_event_data", (&event,))?;
        }
        if event.getattr("event_type")?.eq(CLOSED)? {
            closed.push(index);
        }
    }
    let compact = document.is_instance(&api.getattr("CompactedPrivateMemorySource")?)?;
    let none = py.None().into_bound(py);
    let (content, payload) = if compact {
        let proof = document.getattr("content_compaction")?;
        (
            proof.getattr("content_sha256")?,
            proof.getattr("source_payload_sha256")?,
        )
    } else if erased {
        (none.clone(), none.clone())
    } else {
        (sha(&document.getattr("content")?)?, canonical(&queued)?)
    };
    if reconciled {
        checked(!erased && closed.last() == Some(&(events.len() - 1)), py, INVALID)?;
        retention_closed(py, owner, &document, &content, events)?;
        return Ok("historical_reconciled_attention");
    }
    checkpoint(
        &first,
        "memory_queued",
        "active",
        &0_i32.into_pyobject(py)?.into_any(),
        &none,
    )?;
    let records = if closed.is_empty() {
        PyList::empty(py)
    } else {
        retention_history(py, events, &queued)?
    };
    let erased_at = if erased {
        api.call_method1("_memory_status_timestamp", (erasure.get_item("erased_at")?,))?
    } else {
        none
    };
    let options = PyDict::new(py);
    options.set_item("status_view", true)?;
    let proof = match py.import("eva_dialogue_rs")?.call_method(
        "memory_prefix",
        (
            owner.getattr("_timeline")?,
            events,
            cp(&first)?,
            records,
            id,
            document.getattr("principal_id")?,
            document.getattr("audience")?,
            document.getattr("retention_mode")?,
            &content,
            payload,
            erased_at,
            erasure,
        ),
        Some(&options),
    ) {
        Ok(proof) => proof,
        Err(error) if error.is_instance_of::<pyo3::exceptions::PyRuntimeError>(py) => {
            return Err(PyErr::from_value(
                api.call_method1("PeopleMemoryOverviewError", (error.value(py).str()?,))?,
            ));
        }
        Err(error) => return Err(error),
    };
    let defect = proof.get_item("defect_code")?;
    if !defect.is_none() {
        let detail = match defect.extract::<&str>()? {
            "attempt_out_of_order" => "memory retention attempt is out of order",
            "success_out_of_order" => "memory retention success is out of order",
            "terminal_state_out_of_order" => "memory retention terminal state is out of order",
            "erased_not_terminal" => "erased memory source is not terminal",
            _ => "people and memory timeline time moved backwards",
        };
        checked(false, py, detail)?;
    }
    if erased {
        checked(
            state.getattr("status")?.eq("completed")?,
            py,
            "erased memory source is not terminal",
        )?;
        if compact {
            for index in closed {
                retention_closed(py, owner, &document, &content, &events.get_slice(0, index + 1))?;
            }
        }
        return Ok("no_signals");
    }
    Ok(
        match proof
            .get_item("terminal_disposition")?
            .extract::<Option<String>>()?
            .as_deref()
        {
            Some("retained" | "not_selected") => "up_to_date",
            Some("needs_help") => "needs_help",
            _ if events
                .get_item(events.len() - 1)?
                .getattr("event_type")?
                .eq("MEMORY_RETAIN_RETRY_SCHEDULED")? =>
            {
                "retrying"
            }
            _ => "processing",
        },
    )
}

fn cache_key<'p>(state: &Obj<'p>, events: &Bound<'p, PyTuple>) -> PyResult<Bound<'p, PyTuple>> {
    let py = state.py();
    let mut rows = Vec::with_capacity(events.len());
    for event in events.iter() {
        rows.push(
            (
                event.getattr("event_id")?,
                event.getattr("sequence")?,
                event.getattr("checkpoint_id")?,
                event.getattr("operation_id")?,
                event.getattr("event_type")?,
                event.getattr("payload_sha256")?,
                event.getattr("occurred_at")?,
            )
                .into_pyobject(py)?,
        );
    }
    (state, PyTuple::new(py, rows)?).into_pyobject(py)
}

#[pyfunction]
fn retention_flow<'p>(
    owner: &Obj<'p>,
    threads: &Obj<'p>,
    cache: &Bound<'p, PyDict>,
) -> PyResult<(&'static str, Option<&'static str>)> {
    let py = owner.py();
    let error_type = py.import(PEOPLE)?.getattr("PeopleMemoryOverviewError")?;
    let priorities = ["needs_help", "retrying", "processing", "up_to_date", "no_signals"];
    let rank = |flow: &Obj<'p>| -> PyResult<usize> {
        let value = flow.extract::<&str>()?;
        Ok(priorities
            .iter()
            .position(|v| *v == value)
            .unwrap_or(priorities.len() - 1))
    };
    let mut primary = priorities.len() - 1;
    for row in threads.try_iter()? {
        let (state, events) = row?.extract::<(Obj<'p>, Bound<'p, PyTuple>)>()?;
        let thread = state.getattr("thread_id")?;
        let previous = cache.get_item(&thread)?;
        // One proof per thread, bounded even on the first scan. Keep checking
        // all histories after a high-priority result to surface corruption.
        let key = if events.len() <= 32 && (previous.is_some() || cache.len() < 8192) {
            Some(cache_key(&state, &events)?)
        } else {
            None
        };
        if let (Some(key), Some(cached)) = (&key, previous) {
            if cached.get_item(0)?.eq(key)? {
                let flow = cached.get_item(1)?;
                primary = primary.min(rank(&flow)?);
                continue;
            }
        }
        let flow = match owner.call_method1("_validate_memory_timeline", (&state, &events)) {
            Ok(valid) => valid,
            Err(error) if error.value(py).is_instance(&error_type)? => {
                let isolated = owner.call_method1("_isolated_historical_chronology", (&state, &events))?;
                if isolated.is_none() {
                    if owner
                        .call_method1("_bound_reconciled_history", (&state, &events))?
                        .is_truthy()?
                    {
                        return Ok(("unavailable", Some("historical_reconciled_attention")));
                    }
                    if matches!(
                        error.value(py).str()?.to_str()?,
                        "memory retention attempt is out of order"
                            | "memory retention success is out of order"
                            | "memory retention terminal state is out of order"
                            | "erased memory source is not terminal"
                    ) {
                        return Ok(("unavailable", Some("historical_protocol_attention")));
                    }
                    return Err(error);
                }
                isolated
            }
            Err(error) => return Err(error),
        };
        if let Some(key) = key {
            cache.set_item(thread, (key, &flow))?;
        }
        primary = primary.min(rank(&flow)?);
    }
    Ok((priorities[primary], None))
}
