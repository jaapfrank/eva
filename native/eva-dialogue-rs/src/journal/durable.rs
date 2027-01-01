//! Data-only journal decisions. The adapter holds the scope, lock and transaction.
use super::*;

fn data<'p>(events: &Obj<'p>, index: usize, typ: &str) -> PyResult<Option<Obj<'p>>> {
    if index >= events.len()? {
        return Ok(None);
    }
    let event = events.get_item(index)?;
    if event.getattr("event_type")?.ne(typ)? {
        return Ok(None);
    }
    let payload = event.getattr("payload")?;
    if !payload.is_instance_of::<PyDict>() {
        return Ok(None);
    }
    let d = get(&payload, "data")?;
    Ok(d.is_instance_of::<PyDict>().then_some(d))
}
#[pyfunction]
pub(super) fn journal_ingress(
    replay: &Obj<'_>,
    events: &Obj<'_>,
    expected: &Obj<'_>,
    at: &Obj<'_>,
) -> PyResult<()> {
    let py = events.py();
    let Some(stored) = data(events, 0, "INGRESS_COMMITTED")? else {
        return fail(py, "conversation replay has no durable ingress");
    };
    let first = events.get_item(0)?;
    let conflict = "conversation message identity was reused with different ingress";
    let same_time = first.getattr("occurred_at")?.eq(at)?;
    if stored.contains("content_compaction")? {
        let proof = replay.call_method1("_require_compacted_content", (&stored,))?;
        require(!stored.contains("content_erasure")?, py, "conversation ingress content was erased")?;
        let payload = first.getattr("payload")?.cast::<PyDict>()?.copy()?;
        payload.set_item("data", expected)?;
        require(digest(&payload)?.eq(proof.getattr("ingress_payload_sha256")?)? && same_time, py, conflict)?;
        return fail(py, "conversation ingress day text has expired; replay is unavailable");
    }
    require(stored.eq(expected)? && same_time, py, conflict)
}

#[pyfunction]
pub(super) fn journal_server(turn: &Obj<'_>, household: bool) -> PyResult<()> {
    let py = turn.py();
    let message = turn.getattr("message_id")?;
    let message = message.extract::<&str>()?;
    let channel = turn.getattr("audience")?.getattr("kind")?;
    let conv = turn.getattr("conversation_id")?;
    let bound = absent(turn, &["project_id", "observation_binding"])?;
    if household {
        return require(
            bound && channel.eq("household")? && message.starts_with(&format!("{conv}:request:")),
            py,
            "household work ingress is not server bound",
        );
    }
    let uuid = |s: &str| {
        s.len() == 36
            && s.bytes().enumerate().all(|(i, b)| {
                if matches!(i, 8 | 13 | 18 | 23) {
                    b == b'-'
                } else {
                    b.is_ascii_digit() || matches!(b, b'a'..=b'f')
                }
            })
    };
    let valid = match message.split(':').collect::<Vec<_>>().as_slice() {
        ["voice", session, request] => {
            uuid(session) && uuid(request) && conv.eq(format!("voice:{session}"))?
        }
        _ => false,
    };
    require(valid && bound && channel.eq("private_person")?, py, "voice ingress is not an owner session turn")
}
#[pyfunction]
pub(super) fn journal_limit<'p>(records: &Obj<'p>, limit: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = records.py();
    let mut ceiling = limit.clone();
    for record in records.try_iter()? {
        let record = record?;
        if record.contains("maximum_requests")? {
            let value = record.get_item("maximum_requests")?;
            require(
                value.is_exact_instance_of::<PyInt>() && value.ge(1)?,
                py,
                "durable model request limit is invalid",
            )?;
            if value.lt(&ceiling)? {
                ceiling = value;
            }
        }
    }
    if ceiling.le(records.len()?)? {
        return Err(PyErr::from_value(
            py.import(CONVERSATION)?
                .call_method1("ConversationExecutionLimitReached", ("conversation request limit reached",))?,
        ));
    }
    Ok(ceiling)
}
// A provider result and a style digest both belong to the same admitted
// request. Only the result requires exact equality apart from the budget.
fn model_admission<'p>(
    events: &Obj<'p>,
    source: &Obj<'p>,
    request: &Obj<'p>,
    strict: bool,
) -> PyResult<Dict<'p>> {
    let py = events.py();
    let msg = if strict {
        "model request admission differs"
    } else {
        "model memory context has no matching admission"
    };
    let Some(admission) = data(events, 0, "CONVERSATION_MODEL_ADMITTED")? else {
        return fail(py, msg);
    };
    let expected = if let Ok(identity) = source.cast::<PyDict>() {
        identity.copy()?
    } else {
        let identity = PyDict::new(py);
        attrs(&identity, source, &["principal_id", "conversation_id", "message_id"])?;
        identity
    };
    expected.set_item("request_id", request)?;
    if strict {
        let extra = admission.contains("maximum_requests")? as usize;
        require(admission.len()? == expected.len() + extra, py, msg)?;
    }
    for (key, value) in expected.iter() {
        require(admission.contains(&key)? && admission.get_item(key)?.eq(value)?, py, msg)?;
    }
    Ok(expected)
}

#[pyfunction]
pub(super) fn journal_model_memory<'p>(
    events: &Obj<'p>,
    turn: &Obj<'p>,
    request: &Obj<'p>,
    digest: &Obj<'p>,
) -> PyResult<Dict<'p>> {
    let expected = model_admission(events, turn, request, false)?;
    expected.set_item("style_mirror_sha256", digest)?;
    Ok(expected)
}

#[pyfunction]
pub(super) fn journal_result<'p>(
    events: &Obj<'p>,
    identity: &Obj<'p>,
    request: &Obj<'p>,
    usage: &Obj<'p>,
    outcome: &Obj<'p>,
    closed: &Obj<'p>,
) -> PyResult<Option<Dict<'p>>> {
    let py = events.py();
    let expected = model_admission(events, identity, request, true)?;
    expected.set_item("outcome", outcome)?;
    expected.set_item("usage", usage.call_method0("to_wire")?)?;
    if yes(closed) {
        expected.set_item("local_stream_closed", true)?;
    }
    if events.len()? == 1 {
        return Ok(Some(expected));
    }
    let msg = "model request result differs";
    let Some(result) = data(events, 1, "CONVERSATION_MODEL_RECORDED")? else { return fail(py, msg) };
    require(events.len()? == 2, py, msg)?;
    if result.contains("outcome")? {
        require(result.eq(&expected)?, py, msg)?;
    } else {
        // Only historical success records omitted the outcome.
        require(outcome.eq("succeeded")?, py, msg)?;
        expected.del_item("outcome")?;
        require(result.eq(&expected)?, py, msg)?;
    }
    Ok(None)
}
#[pyfunction]
pub(super) fn journal_targets<'p>(
    rows: &Obj<'p>,
    principal: &Obj<'p>,
    conversation: &Obj<'p>,
    request: &Obj<'p>,
    target: &Obj<'p>,
    exact: bool,
) -> PyResult<Obj<'p>> {
    let py = rows.py();
    let msg = if exact { "exact stop target snapshot differs" } else { "conversation stop snapshot differs" };
    let Some(d) = data(rows, 0, "CONVERSATION_STOP_TARGETS")? else { return fail(py, msg) };
    let targets = get(&d, "targets")?;
    require(
        rows.len()? == 1
            && get(&d, "principal_id")?.eq(principal)?
            && get(&d, "conversation_id")?.eq(conversation)?
            && get(&d, "request_message_id")?.eq(request)?
            && targets.is_instance_of::<PyList>()
            && (!exact || targets.len()? == 1),
        py,
        msg,
    )?;
    for item in targets.try_iter()? {
        let item = item?;
        require(string(&item)?, py, msg)?;
        require(
            target.is_none() || item.eq(target)?,
            py,
            "conversation stop target differs from the quoted message",
        )?;
    }
    Ok(targets)
}
#[pyfunction]
pub(super) fn journal_retention<'p>(
    turn: &Obj<'p>,
    document: &Obj<'p>,
    reason: &Obj<'p>,
) -> PyResult<Dict<'p>> {
    let py = turn.py();
    let d = PyDict::new(py);
    attrs(&d, turn, &["conversation_id", "message_id", "principal_id"])?;
    d.set_item("document_id", document)?;
    if reason.is_none() {
        d.set_item("kind", "memory_retain_queued")?;
    } else {
        require(
            matches!(
                reason.extract::<&str>(),
                Ok("person_record_limit_reached" | "person_byte_limit_reached")
            ),
            py,
            "memory retention refusal reason is invalid",
        )?;
        d.set_item("kind", "memory_retain_skipped")?;
        d.set_item("reason", reason)?;
    }
    if !turn.getattr("project_id")?.is_none() {
        d.set_item("project_id", turn.getattr("project_id")?)?;
    }
    Ok(d)
}

#[pyfunction]
pub(super) fn journal_retained(events: &Obj<'_>, expected: &Dict<'_>, event_type: &str, raced: bool) -> PyResult<bool> {
    for index in (0..events.len()?).rev() {
        let event = events.get_item(index)?;
        if event.getattr("event_type")?.ne(event_type)? {
            continue;
        }
        let payload = event.getattr("payload")?;
        if payload.is_instance_of::<PyDict>() && get(&payload, "data")?.eq(expected)? {
            return Ok(true);
        }
        // Only a concurrent write can require a second search for an exact receipt.
        if !raced {
            let msg = if event_type == "MEMORY_RETAIN_QUEUED" {
                "memory retention replay differs"
            } else {
                "memory retention refusal replay differs"
            };
            return fail(events.py(), msg);
        }
    }
    Ok(false)
}

#[pyfunction]
pub(super) fn journal_reply_replay<'p>(
    durable: &Obj<'p>,
    candidate: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = durable.py();
    require(!durable.is_none(), py, "conversation reply commit raced without a durable reply")?;
    require(
        durable.eq(candidate)?,
        py,
        "conversation replay produced a different reply than the durable result",
    )?;
    Ok(durable.clone())
}

#[pyfunction]
pub(super) fn journal_redact<'p>(
    host: &Obj<'p>,
    rows: &Obj<'p>,
    proof: &Obj<'p>,
) -> PyResult<(Bound<'p, PyList>, Obj<'p>)> {
    let py = rows.py();
    let changes = PyList::empty(py);
    let mut prior = py.None().into_bound(py);
    let mut found = false;
    let principal = proof.get_item("principal_sha256")?;
    let hash = py.import("hashlib")?.getattr("sha256")?;
    for row in rows.try_iter()? {
        let row = row?;
        let payload = row.getattr("payload")?;
        if !payload.is_instance_of::<PyDict>() {
            continue;
        }
        let d = get(&payload, "data")?;
        if !d.is_instance_of::<PyDict>() {
            continue;
        }
        let owner = get(&d, "principal_id")?;
        if !owner.is_instance_of::<PyString>()
            || hash.call1((owner.call_method0("encode")?,))?.call_method0("hexdigest")?.ne(&principal)?
        {
            continue;
        }
        found = true;
        let old = get(&d, "content_erasure")?;
        if !d.contains("text")? {
            if old.is_instance_of::<PyDict>() {
                require(
                    prior.is_none() || prior.eq(&old)?,
                    py,
                    "conversation erasure proofs differ within one exchange",
                )?;
                prior = old;
                continue;
            }
            require(
                d.contains("content_compaction")?,
                py,
                "conversation content disappeared without an erasure proof",
            )?;
            host.call_method1("_require_compacted_content", (&d,))?;
            require(
                digest(&payload)?.eq(hex(&row, "payload_sha256")?)?,
                py,
                "compacted conversation payload hash differs",
            )?;
        }
        require(old.is_none(), py, "conversation text and erasure proof coexist")?;
        let redacted = d.cast::<PyDict>()?.copy()?;
        for key in ["text", "text_sha256"] {
            if redacted.contains(key)? {
                redacted.del_item(key)?;
            }
        }
        redacted.set_item("content_erasure", proof)?;
        changes.append((row, payload.cast::<PyDict>()?.copy()?, redacted))?;
    }
    require(found, py, "conversation erasure target does not exist")?;
    require(!changes.is_empty() || !prior.is_none(), py, "conversation erasure proof is missing")?;
    Ok((changes, prior))
}
