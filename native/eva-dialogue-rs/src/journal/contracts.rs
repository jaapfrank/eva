//! Public Python dataclasses retain their constructors and wire shape. This
//! module owns validation, token aggregation and the reply/receipt boundaries.
use super::*;

fn spaces(c: char) -> bool {
    c.is_whitespace() || matches!(c, '\u{1c}'..='\u{1f}')
}
fn valid(v: &Obj<'_>, limit: usize, bytes: bool) -> bool {
    v.extract::<&str>().is_ok_and(|s| {
        !s.trim_matches(spaces).is_empty()
            && if bytes { s.len() <= limit } else { s.chars().count() <= limit }
    })
}
fn clean_id(v: &Obj<'_>, limit: usize) -> bool {
    valid(v, limit, false) && v.extract::<&str>().is_ok_and(|s| !s.bytes().any(|b| b < 32))
}
fn valid_time(v: &Obj<'_>, msg: &'static str) -> PyResult<()> {
    let py = v.py();
    match py.import("datetime")?.getattr("datetime")?.call_method1("strptime", (v, "%Y-%m-%dT%H:%M:%SZ")) {
        Ok(_) => Ok(()),
        Err(e) if e.is_instance_of::<PyValueError>(py) || e.is_instance_of::<PyTypeError>(py) => {
            let err = PyValueError::new_err(msg);
            err.set_cause(py, Some(e));
            Err(err)
        }
        Err(e) => Err(e),
    }
}
fn turn(t: &Obj<'_>) -> PyResult<()> {
    for k in ["tenant_id", "installation_id", "principal_id", "conversation_id", "message_id"] {
        value(t.getattr(k)?.is_truthy()?, "conversation turn identifiers are required")?;
    }
    value(valid(&t.getattr("text")?, 65536, true), "conversation turn text is empty or too large")?;
    let audience = t.getattr("audience")?;
    value(same(&audience, t, &["principal_id"])?, "conversation turn audience principal differs")?;
    let channel = audience.getattr("kind")?;
    let private = channel.eq("private_person")?;
    let id = t.getattr("conversation_id")?;
    let message = t.getattr("message_id")?;
    let occurred = t.getattr("occurred_at")?;
    let media = t.getattr("media_context")?;
    let reply = t.getattr("reply_context")?;
    if !media.is_none() {
        value(
            private && media.getattr("source_ref")?.eq(&message)?,
            "media context is not bound to this private turn",
        )?;
    }
    for (context, key, msg) in [
        (&media, "media_context_sha256", "media context digest is invalid"),
        (&reply, "reply_context_sha256", "reply context digest is invalid"),
    ] {
        if key == "reply_context_sha256" && !context.is_none() {
            value(
                kind(context, "ConversationReplyContext")?
                    && private
                    && context
                        .getattr("source_ref")?
                        .extract::<&str>()?
                        .starts_with(&format!("{}:", id.extract::<&str>()?))
                    && context.getattr("source_ref")?.ne(&message)?
                    && context.getattr("occurred_at")?.le(&occurred)?,
                "reply context is not bound to this private conversation",
            )?;
        }
        let hash = t.getattr(key)?;
        if !hash.is_none() {
            value(
                private
                    && hash.extract::<&str>().is_ok_and(sha)
                    && (context.is_none() || context.getattr("context_sha256")?.eq(hash)?),
                msg,
            )?;
        }
    }
    let project = t.getattr("project_id")?;
    if channel.eq("household")? || channel.eq("telegram_group")? {
        let id = id.extract::<&str>()?;
        let scoped = message.extract::<&str>()?.starts_with(&format!("{id}:"))
            && project.is_none()
            && t.getattr("observation_binding")?.is_none();
        if channel.eq("household")? {
            let prefix = format!("household:{}:conversation:", audience.getattr("household_id")?);
            value(
                scoped && id.starts_with(&prefix) && id.len() > prefix.len(),
                "household turn is not bound to its audience",
            )?;
        } else {
            value(
                scoped
                    && !audience.getattr("group_chat_id")?.is_none()
                    && id == format!("telegram:{}", audience.getattr("group_chat_id")?),
                "Telegram group turn is not bound to its audience",
            )?;
        }
    }
    value(project.is_none() || valid(&project, 200, false), "conversation turn project ID is invalid")?;
    valid_time(&occurred, "conversation turn timestamp must be canonical UTC")
}
fn validate_json(v: &Obj<'_>) -> PyResult<()> {
    v.py().import("eva.contracts.base")?.call_method1("validate_json_value", (v,))?;
    Ok(())
}
fn descriptor(t: &Obj<'_>) -> PyResult<()> {
    let py = t.py();
    let name = t.getattr("name")?;
    let s = name.extract::<&str>()?;
    value(
        s.len() <= 64
            && s.starts_with(|c: char| c.is_ascii_alphabetic())
            && s.bytes().all(|b| b == b'_' || b.is_ascii_alphanumeric()),
        "conversation tool name is invalid",
    )?;
    value(valid(&t.getattr("description")?, 4096, true), "conversation tool description is invalid")?;
    value(
        t.getattr("completion_guidance")?.extract::<&str>()?.len() <= 4096,
        "conversation tool completion guidance is invalid",
    )?;
    let schema = t.getattr("input_schema")?;
    validate_json(&schema)?;
    let required = get(&schema, "required")?;
    let msg = "conversation tool input schema is invalid";
    value(
        get(&schema, "type")?.eq("object")?
            && get(&schema, "additionalProperties")?.is(PyBool::new(py, false))
            && get(&schema, "properties")?.is_instance_of::<PyDict>()
            && required.is_instance_of::<PyList>(),
        msg,
    )?;
    for v in required.try_iter()? {
        value(v?.is_instance_of::<PyString>(), msg)?;
    }
    let kw = PyDict::new(py);
    kw.set_item("ensure_ascii", false)?;
    value(
        py.import("json")?.call_method("dumps", (schema,), Some(&kw))?.call_method0("encode")?.len()?
            <= 16384,
        msg,
    )
}
fn preparation(t: &Obj<'_>) -> PyResult<()> {
    let py = t.py();
    let name = t.getattr("tool_name")?;
    value(valid(&name, 240, false), "prepared conversation tool name is invalid")?;
    for k in ["arguments", "expected_proof", "receipt_output"] {
        validate_json(&t.getattr(k)?)?;
    }
    let obs = t.getattr("observation_tool_name")?;
    let args = t.getattr("observation_arguments")?;
    value(obs.is_none() == args.is_none(), "prepared conversation observation command is incomplete")?;
    if !obs.is_none() {
        value(valid(&obs, 240, false), "prepared conversation observation tool is invalid")?;
        validate_json(&args)?;
    }
    let config = t.getattr("tool_configuration_sha256")?;
    value(
        config.is_none() || config.extract::<&str>().is_ok_and(sha),
        "prepared conversation tool configuration is invalid",
    )?;
    let out = t.getattr("receipt_output")?;
    for k in ["contract", "durable", "proof", "status"] {
        value(!out.contains(k)?, "prepared conversation receipt uses reserved fields")?;
    }
    let max =
        py.import("eva.contracts.tool_deadlines")?.call_method1("maximum_tool_execution_seconds", (name,))?;
    let seconds = t.getattr("execution_timeout_seconds")?;
    value(seconds.ge(1)? && seconds.le(max)?, "prepared conversation execution timeout is invalid")?;
    let verify = t.getattr("verification_timeout_seconds")?;
    value(verify.ge(1)? && verify.le(60)?, "prepared conversation verification timeout is invalid")?;
    let key = t.getattr("observation_output_key")?;
    value(
        key.is_none() || observation_key(&key, &out)?,
        "prepared conversation observation output is invalid",
    )
}

const USAGE: &[&str] = &["measurement", "model_attempts", "tool_calls", "input_tokens", "output_tokens"];
const TIMING: &[&str] = &["first_content_ms", "completed_ms"];
fn numeric(v: &Obj<'_>) -> bool {
    v.is_instance_of::<PyInt>() && !v.is_instance_of::<PyBool>()
}
fn usage(item: &Obj<'_>) -> PyResult<()> {
    let mode = item.getattr("measurement")?;
    if mode.eq("unmeasured")? {
        return value(absent(item, &USAGE[1..])?, "unmeasured model usage cannot carry values");
    }
    value(mode.eq("measured")? || mode.eq("partial")?, "measured model usage is incomplete")?;
    let mut invalid = false;
    let mut nonzero = false;
    for &key in &USAGE[1..] {
        let v = item.getattr(key)?;
        value(!v.is_none(), "measured model usage is incomplete")?;
        invalid |= !numeric(&v) || v.lt(0)?;
        nonzero |= v.is_truthy()?;
    }
    value(
        !invalid && (!item.getattr("model_attempts")?.eq(0)? || (!nonzero && mode.eq("measured")?)),
        "measured model usage is invalid",
    )
}
#[pyfunction]
pub(super) fn journal_wire<'p>(cls: &Obj<'p>, raw: &Obj<'p>, timing: bool) -> PyResult<Obj<'p>> {
    if timing {
        value(fields(raw, TIMING)?, "model timing payload is invalid")?;
    } else {
        let msg = "model usage payload is invalid";
        value(
            fields(raw, USAGE)?
                && matches!(
                    raw.get_item("measurement")?.extract::<&str>(),
                    Ok("measured" | "partial" | "unmeasured")
                ),
            msg,
        )?;
        for &k in &USAGE[1..] {
            let v = raw.get_item(k)?;
            value(v.is_none() || numeric(&v), msg)?;
        }
    }
    cls.call((), Some(raw.cast::<PyDict>()?))
}
#[pyfunction]
pub(super) fn journal_totals<'p>(cls: &Obj<'p>, rows: &Obj<'p>, timing: bool) -> PyResult<Obj<'p>> {
    if !rows.is_truthy()? {
        return cls.call_method0("unmeasured");
    }
    let mut counts = [0u128; 4];
    let mut partial = false;
    let mut first = None;
    for row in rows.try_iter()? {
        let row = row?;
        if timing {
            let completed = row.getattr("completed_ms")?;
            if completed.is_none() {
                return cls.call_method0("unmeasured");
            }
            let start = row.getattr("first_content_ms")?;
            first = if start.is_none() {
                None
            } else {
                Some(
                    counts[0]
                        .checked_add(start.extract()?)
                        .ok_or_else(|| PyValueError::new_err("model timing overflow"))?,
                )
            };
            counts[0] = counts[0]
                .checked_add(completed.extract()?)
                .ok_or_else(|| PyValueError::new_err("model timing overflow"))?;
        } else {
            let mode = row.getattr("measurement")?;
            if mode.eq("unmeasured")? {
                return cls.call_method0("unmeasured");
            }
            partial |= mode.eq("partial")?;
            for (counter, &k) in counts.iter_mut().zip(&USAGE[1..]) {
                *counter = counter
                    .checked_add(row.getattr(k)?.extract()?)
                    .ok_or_else(|| PyValueError::new_err("model usage overflow"))?;
            }
        }
    }
    if timing {
        return cls.call1((first, counts[0]));
    }
    let [attempts, tools, input, output] = counts;
    cls.call1((if partial { "partial" } else { "measured" }, attempts, tools, input, output))
}

#[pyfunction]
pub(super) fn journal_validate(t: &Obj<'_>, contract: &str) -> PyResult<()> {
    let attr = |k: &str| t.getattr(k);
    match contract {
        "ConversationModelUsage" => usage(t),
        "ConversationModelTiming" => {
            let first = attr("first_content_ms")?;
            let end = attr("completed_ms")?;
            for v in [&first, &end] {
                value(
                    v.is_none() || (v.is_exact_instance_of::<PyInt>() && v.ge(0)?),
                    "model timing is invalid",
                )?;
            }
            value(first.is_none() || (!end.is_none() && first.le(end)?), "first content timing is invalid")
        }
        "ConversationObservationBinding" => {
            value(clean_id(&attr("observation_id")?, 240), "observation binding ID is invalid")?;
            for k in ["media_sha256", "subject_region_sha256"] {
                value(attr(k)?.extract::<&str>().is_ok_and(sha), "observation binding hash is invalid")?;
            }
            value(
                matches!(
                    attr("media_type")?.extract::<&str>(),
                    Ok("image/heic" | "image/jpeg" | "image/png" | "image/webp")
                ),
                "observation binding media type is invalid",
            )?;
            value(clean_id(&attr("source_ref")?, 500), "observation binding source is invalid")
        }
        "ConversationMediaContext" => {
            value(valid(&attr("source_ref")?, 500, false), "media context source is invalid")?;
            value(attr("media_sha256")?.extract::<&str>().is_ok_and(sha), "media context hash is invalid")?;
            value(
                matches!(
                    attr("media_type")?.extract::<&str>(),
                    Ok("image/jpeg" | "image/png" | "image/webp" | "video/mp4")
                ),
                "media context type is unsupported",
            )?;
            value(
                valid(&attr("description")?, 12000, true),
                "media context description is empty or too large",
            )
        }
        "ConversationReplyContext" => {
            value(valid(&attr("source_ref")?, 500, false), "quoted message source is invalid")?;
            let text = attr("text")?;
            value(valid(&text, 16384, true), "quoted message text is empty or too large")?;
            let part = attr("selection")?;
            value(
                part.is_none() || (valid(&part, 16384, true) && text.contains(&part)?),
                "quoted selection is not part of the referenced message",
            )?;
            valid_time(&attr("occurred_at")?, "quoted message timestamp is invalid")
        }
        "IdentityProfile" => {
            value(
                attr("name")?.call_method0("strip")?.is_truthy()?
                    && attr("description")?.call_method0("strip")?.is_truthy()?,
                "identity name and description are required",
            )?;
            let principles = attr("principles")?;
            let msg = "identity requires non-empty principles";
            value(principles.is_truthy()?, msg)?;
            for p in principles.try_iter()? {
                value(p?.call_method0("strip")?.is_truthy()?, msg)?;
            }
            let n = attr("maximum_reply_words")?;
            value(n.ge(20)? && n.le(400)?, "identity reply limit must be between 20 and 400 words")?;
            let pack = attr("identity_pack")?;
            value(
                pack.is_none()
                    || (pack.getattr("state")?.eq("current")?
                        && pack.getattr("display_name")?.eq(attr("name")?)?),
                "current IdentityPack does not match the active identity",
            )
        }
        "ConversationTurn" => turn(t),
        "GroundedReply" => {
            value(
                matches!(attr("response_mode")?.extract::<&str>(), Ok("reply" | "silent")),
                "grounded reply response mode is invalid",
            )?;
            value(
                kind(&attr("model_usage")?, "ConversationModelUsage")?,
                "grounded reply model usage is invalid",
            )?;
            value(
                kind(&attr("model_timing")?, "ConversationModelTiming")?,
                "grounded reply model timing is invalid",
            )
        }
        "ConversationActionCall" => {
            value(valid(&attr("call_id")?, 240, false), "conversation action call ID is invalid")?;
            value(valid(&attr("name")?, 120, false), "conversation action name is invalid")?;
            validate_json(&attr("arguments")?)
        }
        "ConversationToolDescriptor" => descriptor(t),
        "ConversationToolPreparation" => preparation(t),
        "ConversationActionReceipt" => {
            validate_json(&attr("output")?)?;
            let model = attr("model_output")?;
            if !model.is_none() {
                validate_json(&model)?;
            }
            Ok(())
        }
        "ConversationModelResult" => {
            let text = attr("text")?;
            let call = attr("action_call")?;
            value(
                text.is_none() || text.call_method0("strip")?.is_truthy()?,
                "conversation model text cannot be blank",
            )?;
            value(
                attr("provider")?.call_method0("strip")?.is_truthy()?,
                "conversation model provider is required",
            )?;
            value(!text.is_none() || !call.is_none(), "conversation model returned neither text nor action")?;
            value(kind(&attr("usage")?, "ConversationModelUsage")?, "conversation model usage is invalid")?;
            value(
                kind(&attr("timing")?, "ConversationModelTiming")?,
                "conversation model timing is invalid",
            )?;
            value(
                attr("model_selected_memory")?.is_instance_of::<pyo3::types::PyBool>(),
                "invalid memory routing marker",
            )?;
            let phase = attr("text_phase")?;
            value(
                phase.is_none() || (phase.eq("commentary")? && !text.is_none() && !call.is_none()),
                "conversation model text phase is invalid",
            )
        }
        "RecentConversationMessage" => {
            value(attr("local_answer")?.is_instance_of::<pyo3::types::PyBool>(), "invalid local reply marker")?;
            let status = attr("private_task_status")?;
            let room = attr("room_measurement")?;
            value(
                room.is_instance_of::<pyo3::types::PyBool>()
                    && !(room.is_truthy()? && status.is_truthy()?),
                "invalid room lookup marker",
            )?;
            value(
                status.is_instance_of::<pyo3::types::PyBool>()
                    && !(status.is_truthy()? && attr("local_answer")?.is_truthy()?),
                "invalid private status reply marker",
            )?;
            let src = attr("source_turn_sha256")?;
            value(
                src.is_none() || src.extract::<&str>().is_ok_and(sha),
                "recent conversation source turn is invalid",
            )?;
            let playback = attr("playback_status")?;
            value(
                playback.is_none()
                    || matches!(playback.extract::<&str>(), Ok("completed" | "interrupted" | "unconfirmed")),
                "recent conversation playback status is invalid",
            )?;
            value(valid(&attr("role")?, 64, false), "recent conversation role is invalid")?;
            value(valid(&attr("text")?, 65536, true), "recent conversation text is invalid")?;
            valid_time(&attr("occurred_at")?, "recent conversation timestamp must be canonical UTC")
        }
        _ => Err(PyValueError::new_err("unknown conversation contract")),
    }
}
#[pyfunction]
pub(super) fn journal_first<'p>(call: &Obj<'p>, receipt: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = call.py();
    let msg = "conversation action returned another call";
    require(kind(receipt, "ConversationActionReceipt")?, py, msg)?;
    let actual = receipt.getattr("call")?;
    let name = call.getattr("name")?;
    require(actual.getattr("name")?.eq(&name)?, py, msg)?;
    if actual.getattr("call_id")?.eq(call.getattr("call_id")?)? {
        if actual.is(call) {
            return Ok(receipt.clone());
        }
        let args = call.getattr("arguments")?;
        let hash = digest(&actual.getattr("arguments")?)?;
        if hash.eq(digest(&args)?)? {
            return Ok(receipt.clone());
        }
        let strip: &[&str] = match name.extract::<&str>()? {
            "adopt_personal_interest" => &["title", "motivation", "next_exploration"],
            "record_observation_identity_correction" => &["corrected_name"],
            "research_current_options" => &["question", "title", "options"],
            "checkpoint_document_task" => &["title"],
            _ => &[],
        };
        if !strip.is_empty() {
            let expected = args.cast::<PyDict>()?.copy()?;
            for &k in strip {
                let Some(v) = expected.get_item(k)? else { continue };
                if v.is_instance_of::<PyString>() {
                    expected.set_item(k, v.call_method0("strip")?)?;
                } else if k == "options" && v.is_instance_of::<PyList>() {
                    let opts = PyList::empty(py);
                    for o in v.try_iter()? {
                        let o = o?;
                        opts.append(if o.is_instance_of::<PyString>() {
                            o.call_method0("strip")?
                        } else {
                            o
                        })?;
                    }
                    expected.set_item(k, opts)?;
                }
            }
            if hash.eq(digest(&expected)?)? {
                return Ok(receipt.clone());
            }
        }
    }
    let out = receipt.getattr("output")?;
    require(
        name.eq("adopt_personal_interest")?
            && get(&out, "contract")?.eq("EvaConversationActionReceipt/v1")?
            && yes(&get(&out, "durable")?)
            && get(&out, "disposition")?.eq("already_adopted")?
            && get(&out, "state")?.eq("active")?
            && string(&get(&out, "intent_id")?)?,
        py,
        msg,
    )?;
    Ok(receipt.clone())
}

#[pyfunction]
pub(super) fn journal_memory<'p>(turn: &Obj<'p>, memory: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = turn.py();
    let binding = turn.getattr("observation_binding")?;
    let prefix = "observation-binding:";
    let wanted = if binding.is_none() {
        None
    } else {
        Some(format!("{prefix}{}", binding.getattr("binding_sha256")?))
    };
    let facts = memory.getattr("confirmed_facts")?;
    let kept = PyList::empty(py);
    let ids = pyo3::types::PySet::empty(py)?;
    for item in facts.try_iter()? {
        let item = item?;
        let source = item.getattr("evidence_ref")?;
        let source = source.extract::<&str>()?;
        if !source.starts_with(prefix) || Some(source) == wanted.as_deref() {
            ids.add(item.getattr("fact_id")?)?;
            kept.append(item)?;
        }
    }
    if kept.len() == facts.len()? {
        return Ok(memory.clone());
    }
    let recall = memory.getattr("recall")?;
    let excluded = py.import("builtins")?.call_method1("dict", (recall.getattr("excluded_reasons")?,))?;
    let selected = PyList::empty(py);
    let update = |v: &Obj<'p>, d: &Dict<'p>| {
        let kw = PyDict::new(py);
        kw.set_item("update", d)?;
        v.call_method("model_copy", (), Some(&kw))
    };
    for item in recall.getattr("selected")?.try_iter()? {
        let item = item?;
        let id = item.getattr("fact_id")?;
        if ids.contains(&id)? {
            let d = PyDict::new(py);
            d.set_item("rank", selected.len() + 1)?;
            selected.append(update(&item, &d)?)?;
        } else {
            excluded.set_item(id, "observation_binding_mismatch")?;
        }
    }
    let data = PyDict::new(py);
    data.set_item("excluded_reasons", excluded)?;
    data.set_item("selected", selected)?;
    py.import(CONVERSATION)?.call_method1(
        "PresenceMemory",
        (update(&recall, &data)?, kept.to_tuple(), memory.getattr("style_mirror")?),
    )
}

// Preserve the exact Python paragraph/sentence preference while counting words,
// brackets and code fences only once across all candidate boundaries.
#[pyfunction]
pub(super) fn journal_bound(text: &str, maximum: i64) -> String {
    let notice = "Dit antwoord is ingekort; de toelichting is onvolledig.";
    let available = maximum.saturating_sub(notice.split_whitespace().count() as i64);
    let mut paragraph = None;
    let mut sentence = None;
    let (mut words, mut square, mut round, mut back, mut tilde) = (0i64, 0i64, 0i64, 0usize, 0usize);
    let mut last = None;
    let mut separator = None;
    let mut newlines = 0usize;
    let (mut back_run, mut tilde_run) = (0, 0);
    for (i, c) in text.char_indices().chain(std::iter::once((text.len(), '\0'))) {
        if spaces(c) {
            if c == '\n' {
                newlines += 1;
            }
            if separator.is_none() {
                separator = Some(i);
            }
            back_run = 0;
            tilde_run = 0;
            continue;
        }
        let begins = i == 0 || separator.is_some();
        if let Some(start) = separator.take() {
            let balanced = square == 0 && round == 0 && back % 2 == 0 && tilde % 2 == 0;
            if newlines > 1 {
                if paragraph.is_none() {
                    paragraph = Some(0);
                }
                if words <= available && balanced {
                    paragraph = Some(start);
                }
            } else if matches!(last, Some('.' | '!' | '?')) && words <= available && balanced {
                sentence = Some(start);
            }
            newlines = 0;
        }
        if i == text.len() {
            break;
        }
        if begins {
            words += 1;
        }
        back_run = if c == '`' { back_run + 1 } else { 0 };
        tilde_run = if c == '~' { tilde_run + 1 } else { 0 };
        if back_run == 3 {
            back += 1;
            back_run = 0;
        }
        if tilde_run == 3 {
            tilde += 1;
            tilde_run = 0;
        }
        if c == '[' {
            square += 1;
        } else if c == ']' {
            square -= 1;
        } else if c == '(' {
            round += 1;
        } else if c == ')' {
            round -= 1;
        }
        last = Some(c);
    }
    if words <= maximum {
        return text.to_owned();
    }
    match paragraph.or(sentence) {
        Some(i) if i > 0 => format!("{notice}\n\n{}", &text[..i]),
        _ => notice.to_owned(),
    }
}
