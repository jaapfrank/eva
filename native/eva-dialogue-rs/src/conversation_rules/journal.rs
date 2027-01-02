//! Durable conversation identity, replay and accounting. A missing terminal
//! measurement is an unknown attempt, never a measured zero-token response.
use super::*;
const CONV: &str = "eva.application.conversation";
const ID: &[&str] = &["conversation_id", "message_id", "principal_id"];

pub(super) fn wire<'p>(d: &Obj<'p>, key: &str, class: &str) -> PyResult<Obj<'p>> {
    let ty = d.py().import(CONV)?.getattr(class)?;
    if d.contains(key)? {
        ty.call_method1("from_wire", (d.get_item(key)?,))
    } else {
        ty.call_method0("unmeasured")
    }
}

#[pyfunction]
pub(super) fn conversation_compaction<'p>(data: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = data.py();
    let proof = checked(
        py,
        py.import("eva.application.memory_source_lifecycle")?
            .call_method1("compaction_proof_from_data", (get(data, "content_compaction")?,)),
        "conversation content compaction proof is invalid",
    )?;
    require(!data.contains("text")?, py, "conversation text and compaction proof coexist")?;
    let kind = get(data, "kind")?;
    if kind.eq("conversation_reply")? {
        require(
            get(data, "text_sha256")?.eq(proof.getattr("reply_text_sha256")?)?,
            py,
            "compacted conversation reply hash differs",
        )?;
    } else {
        require(
            kind.eq("conversation_ingress")? && !data.contains("text_sha256")?,
            py,
            "compacted conversation ingress fields differ",
        )?;
    }
    Ok(proof)
}

#[pyfunction]
pub(super) fn conversation_usage<'p>(rows: &Obj<'p>) -> PyResult<Obj<'p>> {
    use std::collections::HashMap;
    let py = rows.py();
    let mut requests = HashMap::<String, (bool, Option<Obj<'p>>)>::new();
    for row in rows.try_iter()? {
        let row = row?;
        let data = row.getattr("data")?;
        let id = get(&data, "request_id")?;
        require(string(&id)?, py, "model usage request identity is invalid")?;
        let (admitted, recorded) = requests.entry(id.extract()?).or_default();
        let kind = row.getattr("event_type")?;
        if kind.eq("CONVERSATION_MODEL_ADMITTED")? {
            require(!*admitted, py, "model usage has duplicate events")?;
            *admitted = true;
        } else if kind.eq("CONVERSATION_MODEL_RECORDED")? {
            require(recorded.is_none(), py, "model usage has duplicate events")?;
            *recorded = Some(data);
        } else {
            return fail(py, "model usage has unknown event");
        }
    }
    let ty = py.import(CONV)?.getattr("ConversationModelUsage")?;
    if requests.is_empty() {
        return ty.call_method0("unmeasured");
    }
    let mut partial = false;
    let mut totals = [0u128; 4];
    for (admitted, recorded) in requests.into_values() {
        require(admitted, py, "model usage has no admission")?;
        if let Some(record) = recorded {
            let usage = checked(
                py,
                ty.call_method1("from_wire", (get(&record, "usage")?,)),
                "model request usage is invalid",
            )?;
            let measurement = usage.getattr("measurement")?;
            if !measurement.eq("unmeasured")? {
                partial |= measurement.eq("partial")?;
                for (n, key) in
                    totals.iter_mut().zip(["model_attempts", "tool_calls", "input_tokens", "output_tokens"])
                {
                    *n = n
                        .checked_add(usage.getattr(key)?.extract::<u128>()?)
                        .ok_or_else(|| PyValueError::new_err("model usage overflow"))?;
                }
                continue;
            }
        }
        partial = true;
        totals[0] += 1;
    }
    let [attempts, tools, input, output] = totals;
    ty.call1((if partial { "partial" } else { "measured" }, attempts, tools, input, output))
}

#[pyfunction]
pub(super) fn conversation_journal_data<'p>(turn: &Obj<'p>, reply: &Obj<'p>) -> PyResult<Dict<'p>> {
    let py = turn.py();
    let out = PyDict::new(py);
    attrs(&out, turn, ID)?;
    let project = turn.getattr("project_id")?;
    if !project.is_none() {
        out.set_item("project_id", project)?;
    }
    if !reply.is_none() {
        out.set_item("kind", "conversation_reply")?;
        attrs(&out, reply, &["provider", "text", "text_sha256"])?;
        out.set_item(
            "evidence_memory_ids",
            py.import("builtins")?.call_method1("list", (reply.getattr("evidence_memory_ids")?,))?,
        )?;
        for key in ["model_usage", "model_timing"] {
            out.set_item(key, reply.getattr(key)?.call_method0("to_wire")?)?;
        }
        let mode = reply.getattr("response_mode")?;
        if mode.ne("reply")? {
            out.set_item("response_mode", mode)?;
        }
    } else {
        out.set_item("kind", "conversation_ingress")?;
        out.set_item("text", turn.getattr("text")?)?;
        for (attr, key) in [("media_context", "media_context_sha256"), ("reply_context", "reply_context_sha256")] {
            let context = turn.getattr(attr)?;
            let digest = if context.is_none() { turn.getattr(key)? } else { context.getattr("context_sha256")? };
            if !digest.is_none() {
                out.set_item(key, digest)?;
            }
        }
        if turn.getattr("conversation_id")?.extract::<&str>()?.starts_with("initiative-task:") {
            out.set_item("origin", "eva_initiative")?;
        }
        let binding = turn.getattr("observation_binding")?;
        if !binding.is_none() {
            let b = PyDict::new(py);
            attrs(
                &b,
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
            out.set_item("observation_binding", b)?;
        }
    }
    Ok(out)
}

#[pyfunction]
pub(super) fn conversation_committed<'p>(turn: &Obj<'p>, events: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = turn.py();
    for i in (0..events.len()?).rev() {
        let event = events.get_item(i)?;
        if event.getattr("event_type")?.ne("REPLY_COMMITTED")? {
            continue;
        }
        let payload = event.getattr("payload")?;
        let bad = "durable conversation reply is malformed";
        require(payload.is_instance_of::<PyDict>(), py, bad)?;
        let d = get(&payload, "data")?;
        require(d.is_instance_of::<PyDict>() && get(&d, "kind")?.eq("conversation_reply")?, py, bad)?;
        require(
            same(&d, turn, ID)? && same(&d, turn, &["project_id"])?,
            py,
            "durable conversation reply scope differs",
        )?;
        let text = get(&d, "text")?;
        if text.is_none() && get(&d, "content_erasure")?.is_instance_of::<PyDict>() {
            return fail(py, "conversation reply content was erased");
        }
        if d.contains("content_compaction")? {
            conversation_compaction(&d)?;
            return fail(py, "conversation reply day text has expired; replay is unavailable");
        }
        let evidence = get(&d, "evidence_memory_ids")?;
        let mode = d.call_method1("get", ("response_mode", "reply"))?;
        let msg = "durable conversation reply fields are invalid";
        require(
            evidence.is_instance_of::<PyList>()
                && string(&text)?
                && string(&get(&d, "provider")?)?
                && (mode.eq("reply")? || mode.eq("silent")?),
            py,
            msg,
        )?;
        let ids = evidence.cast::<PyList>()?;
        require(ids.iter().all(|v| v.is_instance_of::<PyString>()), py, msg)?;
        let args = PyDict::new(py);
        copy(&args, &d, &["conversation_id", "message_id", "text", "provider"])?;
        let bad = "durable conversation reply usage is invalid";
        for (key, class) in
            [("model_usage", "ConversationModelUsage"), ("model_timing", "ConversationModelTiming")]
        {
            args.set_item(key, checked(py, wire(&d, key, class), bad)?)?;
        }
        args.set_item("response_mode", mode)?;
        args.set_item("evidence_memory_ids", ids.to_tuple())?;
        args.set_item(
            "generated_at",
            event.getattr("occurred_at")?.call_method1("strftime", ("%Y-%m-%dT%H:%M:%SZ",))?,
        )?;
        let reply = py.import(CONV)?.getattr("GroundedReply")?.call((), Some(&args))?;
        require(
            get(&d, "text_sha256")?.eq(reply.getattr("text_sha256")?)?,
            py,
            "durable conversation reply hash differs",
        )?;
        return Ok(reply);
    }
    Ok(py.None().into_bound(py))
}

fn digest_id(s: &str) -> bool {
    s.len() == 32 && s.bytes().all(|b| b.is_ascii_digit() || matches!(b, b'a'..=b'f'))
}

// Only mark a committed, same-owner dashboard exchange. Speaker labels may
// break continuity, never establish it. Typed input has no speaker label.
fn private_pair(
    turn: &Obj<'_>, ingress: &Obj<'_>, reply: &Obj<'_>, bind_topic: bool,
) -> PyResult<bool> {
    if !turn.getattr("conversation_id")?.extract::<&str>()?.starts_with("dashboard:")
        || !crate::authority::private_text(turn)?
        || !turn.getattr("reply_context")?.is_none() || !turn.getattr("reply_context_sha256")?.is_none()
        || !same(reply, turn, SCOPE)? || !get(reply, "kind")?.eq("conversation_reply")?
        || (reply.contains("response_mode")? && !get(reply, "response_mode")?.eq("reply")?)
        || !ingress.getattr("event_type")?.eq("INGRESS_COMMITTED")?
    {
        return Ok(false);
    }
    let payload = ingress.getattr("payload")?;
    if !payload.is_instance_of::<PyDict>() {
        return Ok(false);
    }
    let prior = get(&payload, "data")?;
    if !prior.is_instance_of::<PyDict>() || !same(&prior, turn, SCOPE)?
        || !get(&prior, "kind")?.eq("conversation_ingress")?
        || prior.contains("reply_context_sha256")? || prior.contains("media_context_sha256")?
        || prior.contains("observation_binding")?
        || !string(&get(reply, "message_id")?)? || !get(&prior, "message_id")?.eq(get(reply, "message_id")?)?
        || prior.contains("content_erasure")? || prior.contains("content_compaction")?
        || !string(&get(&prior, "text")?)?
    {
        return Ok(false);
    }
    let py = turn.py();
    let digest = py.import("hashlib")?.call_method1("sha256", (get(reply, "text")?.call_method0("encode")?,))?
        .call_method0("hexdigest")?;
    if !get(reply, "text_sha256")?.eq(digest)? {
        return Ok(false);
    }
    let direct = py.import("eva.application.direct_contact")?;
    let previous = get(&prior, "text")?;
    let current = turn.getattr("text")?;
    if direct.call_method1("after_unbound_turn", (&previous,))?.is_truthy()?
        || direct.call_method1("after_unbound_turn", (&current,))?.is_truthy()? {
        return Ok(false);
    }
    let label = |raw: &Obj<'_>| -> PyResult<Option<String>> {
        let rest = direct.call_method1("split_device", (raw,))?.get_item(1)?;
        let speaker = direct.getattr("_SPEAKER")?.call_method1("match", (&rest,))?;
        if speaker.is_none() {
            return Ok(None);
        }
        let prefix = speaker.get_item(0)?.extract::<String>()?;
        Ok(prefix.rsplit_once(" (").map(|(name, _)| name.to_owned()))
    };
    let owner = label(&previous)?;
    // Only the admitted dashboard ingress can represent typed input.
    // Allow its device prefix, never an unlabelled wall/speaker frame.
    let plain = |raw: &Obj<'_>| -> PyResult<bool> {
        Ok(!direct.call_method1("split_device", (raw,))?.get_item(1)?.extract::<&str>()?
            .trim_start().starts_with('['))
    };
    if owner.is_none() && (!get(&prior, "message_id")?.extract::<&str>()?.starts_with("dashboard:")
        || !plain(&previous)?) {
        return Ok(false);
    }
    Ok(match label(&current)? {
        Some(speaker) => owner.as_ref() == Some(&speaker),
        // Omitting a completed exchange from an unrelated prompt may cross
        // modalities. Carrying its subject into a new private read may not.
        None if bind_topic => owner.is_none() && plain(&current)?
            && turn.getattr("message_id")?.extract::<&str>()?.starts_with("dashboard:")
            && !py.import("eva.application.private_voice_effects")?
                .call_method0("in_private_voice_scope")?.is_truthy()?,
        None => plain(&current)?,
    })
}

// Unlike the presentation window, a reference may never skip a hidden,
// erased or invalid row to find an older, apparently suitable subject.
#[pyfunction]
pub(super) fn conversation_previous_task(turn: &Obj<'_>, rows: &Obj<'_>) -> PyResult<Option<String>> {
    if rows.len()? != 2 {
        return Ok(None);
    }
    let py = turn.py();
    let timeline = py.import("eva.adapters.postgres.operational_timeline")?;
    let event_type = timeline.getattr("TimelineEvent")?;
    let reply = rows.get_item(0)?;
    let ingress = rows.get_item(1)?;
    for (row, kind, phase) in [
        (&reply, "REPLY_COMMITTED", "reply_committed"),
        (&ingress, "INGRESS_COMMITTED", "admitted"),
    ] {
        if !row.is_instance(&event_type)? || row.getattr("event_type")?.ne(kind)? {
            return Ok(None);
        }
        let payload = row.getattr("payload")?;
        if !payload.is_instance_of::<PyDict>() || !get(&payload, "data")?.is_instance_of::<PyDict>()
            || timeline.call_method1("canonical_sha256", (&payload,))?.ne(row.getattr("payload_sha256")?)?
        {
            return Ok(None);
        }
        let checkpoint = match timeline.call_method1("_state_from_event", (row,)) {
            Ok(value) => value,
            Err(err) if err.is_instance(py, &timeline.getattr("OperationalTimelineError")?) => return Ok(None),
            Err(err) => return Err(err),
        };
        if checkpoint.getattr("phase")?.ne(phase)?
            || checkpoint.getattr("updated_at")?.ne(row.getattr("occurred_at")?)? {
            return Ok(None);
        }
    }
    let data = get(&reply.getattr("payload")?, "data")?;
    if get(&data, "provider")?.ne("core:private-task")?
        || data.contains("content_erasure")? || data.contains("content_compaction")?
        || !string(&get(&data, "text")?)?
        || !private_pair(turn, &ingress, &data, true)? {
        return Ok(None);
    }
    let message = get(&data, "message_id")?;
    let thread = format!("conversation:{}", message.extract::<&str>()?);
    let at = ingress.getattr("occurred_at")?;
    let answered = reply.getattr("occurred_at")?;
    let now = py.import("eva.contracts.timestamps")?
        .call_method1("parse_utc_timestamp", (turn.getattr("occurred_at")?,))?;
    if message.eq(turn.getattr("message_id")?)?
        || ingress.getattr("thread_id")?.ne(&thread)? || reply.getattr("thread_id")?.ne(&thread)?
        || ingress.getattr("sequence")?.ne(1)? || reply.getattr("sequence")?.le(1)?
        || at.gt(&answered)? || answered.ge(&now)?
        || now.call_method1("__sub__", (&at,))?.call_method0("total_seconds")?.gt(300)? {
        return Ok(None);
    }
    let answer = get(&data, "text")?.extract::<String>()?;
    if answer.trim().is_empty() || answer.contains('?') || answer.contains("[Fragment;")
        || py.import("eva.application.work_result_presentation")?.getattr("UNCONFIRMED_WORK")?.eq(answer.trim())? {
        return Ok(None);
    }
    let prior = get(&ingress.getattr("payload")?, "data")?;
    let previous = get(&prior, "text")?;
    let current = turn.getattr("text")?;
    for raw in [&previous, &current] {
        if raw.len()? > 400 || raw.extract::<&str>()?.contains(['\n', '\r']) {
            return Ok(None);
        }
    }
    let direct = py.import("eva.application.direct_contact")?;
    let text = py.import("eva.adapters.local_tokenizer")?.call_method0("native_text")?;
    let question = direct.call_method1("routing_text", (current,))?;
    if !text.call_method1("previous_task_status", (question,))?.is_truthy()? {
        return Ok(None);
    }
    let source = direct.call_method1("routing_text", (previous,))?;
    text.call_method1("named_task_topic", (source,))?.extract()
}

// Caller provides rows in reverse chronological order. Excluding a silent
// completion must not turn it into apparent speech in later context.
#[pyfunction]
pub(super) fn conversation_recent<'p>(
    engine: &Obj<'p>,
    turn: &Obj<'p>,
    rows: &Obj<'p>,
    limit: usize,
    exclude: &Obj<'p>,
) -> PyResult<Bound<'p, PyTuple>> {
    let py = turn.py();
    let audience = turn.getattr("audience")?;
    let household = !audience.is_none() && audience.getattr("kind")?.eq("household")?;
    let principal = turn.getattr("principal_id")?;
    let device =
        principal.extract::<&str>()?.strip_prefix("household-device:").filter(|s| household && digest_id(s));
    let voice = if let Some(id) = device {
        let kw = PyDict::new(py);
        attrs(&kw, turn, &["tenant_id", "installation_id"])?;
        let ty = py.import("eva.adapters.postgres.voice_requests")?.getattr("PostgresVoiceRequests")?;
        Some((ty.call((engine,), Some(&kw))?, id))
    } else {
        None
    };
    let conv = turn.getattr("conversation_id")?;
    let prefix = format!("{}:request:", conv.extract::<&str>()?);
    let canonical = py.import("eva.contracts.canonical_json")?.getattr("canonical_sha256")?;
    let ty = py.import(CONV)?.getattr("RecentConversationMessage")?;
    let out = PyList::empty(py);
    for i in (0..rows.len()?).rev() {
        let row = rows.get_item(i)?;
        let payload = row.getattr("payload")?;
        if !payload.is_instance_of::<PyDict>() {
            continue;
        }
        let d = get(&payload, "data")?;
        if !d.is_instance_of::<PyDict>() || d.contains("content_compaction")? || d.contains("content_erasure")? {
            continue;
        }
        let message = get(&d, "message_id")?;
        if exclude.is_truthy()? && message.eq(exclude)? {
            continue;
        }
        let kind = row.getattr("event_type")?;
        let reply = kind.eq("REPLY_COMMITTED")?;
        if reply && get(&d, "response_mode")?.eq("silent")? {
            continue;
        }
        let text = get(&d, "text")?;
        if !string(&text)? {
            continue;
        }
        let kw = PyDict::new(py);
        kw.set_item(
            "role",
            if kind.eq("INGRESS_COMMITTED")? {
                if household {
                    "Onbekende spreker"
                } else {
                    "Gebruiker"
                }
            } else {
                "Eva"
            },
        )?;
        kw.set_item("text", &text)?;
        let at = row.getattr("occurred_at")?.call_method1("strftime", ("%Y-%m-%dT%H:%M:%SZ",))?;
        kw.set_item("occurred_at", &at)?;
        if reply {
            match get(&d, "provider")?.extract::<&str>() {
                Ok("core:room-measurement" | "core:room-unavailable") => {
                    kw.set_item("local_answer", true)?;
                    if !audience.is_none() && i + 1 < rows.len()?
                        && at.le(turn.getattr("occurred_at")?)? {
                        let ingress = rows.get_item(i + 1)?;
                        let uninterrupted = match row.getattr_opt("room_after")? {
                            Some(boundary) if !boundary.is_none() => ingress.getattr("occurred_at")?.gt(boundary)?,
                            _ => true,
                        };
                        if uninterrupted && private_pair(turn, &ingress, &d, true)? {
                            kw.set_item("room_measurement", true)?;
                        }
                    }
                }
                Ok("core:public-computation" | "eva:direct-command") => {
                    kw.set_item("local_answer", true)?;
                }
                Ok("core:private-task") if !audience.is_none() && i + 1 < rows.len()?
                    && at.le(turn.getattr("occurred_at")?)?
                    && private_pair(turn, &rows.get_item(i + 1)?, &d, false)? => {
                    kw.set_item("private_task_status", true)?;
                }
                _ => (),
            }
        }
        kw.set_item("playback_status", py.None())?;
        if household && reply {
            kw.set_item("playback_status", "unconfirmed")?;
            if let Some((store, device_id)) = &voice {
                if let Some(id) = message
                    .extract::<&str>()
                    .ok()
                    .and_then(|s| s.strip_prefix(prefix.as_str()))
                    .filter(|s| digest_id(s))
                {
                    let digest = py
                        .import("hashlib")?
                        .call_method1("sha256", (text.call_method0("encode")?,))?
                        .call_method0("hexdigest")?;
                    if get(&d, "text_sha256")?.eq(&digest)? {
                        let ids = PyDict::new(py);
                        ids.set_item("device_id", *device_id)?;
                        ids.set_item("request_id", id)?;
                        ids.set_item("reply_sha256", digest)?;
                        let status = store.call_method("playback_status", (), Some(&ids))?;
                        if !matches!(status.extract::<&str>(), Ok("completed" | "interrupted" | "unconfirmed")) {
                            return Err(PyValueError::new_err("recent conversation playback status is invalid"));
                        }
                        kw.set_item("playback_status", status)?;
                    }
                }
            }
        }
        if string(&message)? {
            let source = PyDict::new(py);
            source.set_item("conversation_id", &conv)?;
            source.set_item("message_id", message)?;
            kw.set_item("source_turn_sha256", canonical.call1((source,))?)?;
        } else {
            kw.set_item("source_turn_sha256", py.None())?;
        }
        out.append(ty.call((), Some(&kw))?)?;
    }
    Ok(out.get_slice(out.len().saturating_sub(limit), out.len()).to_tuple())
}
