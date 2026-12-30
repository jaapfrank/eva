use super::*;
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(
        m,
        telegram_pairing,
        telegram_pair_code,
        telegram_consent,
        telegram_permits,
        telegram_consent_command,
        telegram_fit,
        telegram_stop_payload,
        telegram_stop_proof,
        telegram_fitted,
        telegram_local_report,
        telegram_feedback,
        telegram_contact_observe,
        telegram_bindings,
        telegram_admit,
        telegram_receipt_binding,
        telegram_member,
        telegram_source,
        telegram_quote,
        telegram_content,
        telegram_context_key,
        telegram_context_take,
        telegram_context_receipt
    );
    m.add_class::<TelegramStream>()
}

fn utc(value: &Obj<'_>, zone: &Obj<'_>) -> PyResult<bool> {
    Ok(!value.getattr("tzinfo")?.is_none()
        && value.call_method0("utcoffset")?.eq(zone.call_method1("utcoffset", (value,))?)?)
}

#[pyfunction]
fn telegram_pairing(entry: &Obj<'_>, pattern: &Obj<'_>, zone: &Obj<'_>) -> PyResult<()> {
    if !pattern.call_method1("fullmatch", (entry.getattr("code")?,))?.is_truthy()? {
        return Err(bad("Telegram pairing code is invalid"));
    }
    let uid = entry.getattr("requested_user_id")?;
    if !uid.is_exact_instance_of::<PyInt>()
        || uid.lt(1)?
        || !entry.getattr("requested_chat_id")?.eq(uid.str()?)?
    {
        return Err(bad("Telegram pairing must start in the requester's private chat"));
    }
    if !utc(&entry.getattr("expires_at")?, zone)? {
        return Err(bad("Telegram pairing expiry must be UTC"));
    }
    Ok(())
}

#[pyfunction]
fn telegram_pair_code(secret: &Obj<'_>, uid: &Obj<'_>, update: &Obj<'_>) -> PyResult<String> {
    if secret.len()? < 32
        || !uid.is_exact_instance_of::<PyInt>()
        || !update.is_exact_instance_of::<PyInt>()
        || uid.lt(1)?
        || update.lt(0)?
    {
        return Err(bad("Telegram pairing derivation input is invalid"));
    }
    let py = secret.py();
    let data = format!("eva2-telegram-pairing-v1:{uid}:{update}");
    let out =
        py.import("hmac")?.call_method1("digest", (secret, PyBytes::new(py, data.as_bytes()), "sha256"))?;
    let bytes = out.cast::<PyBytes>()?.as_bytes();
    if bytes.len() != 32 {
        return Err(fail("Telegram pairing code unavailable"));
    }
    let value = bytes[..9].iter().fold(0u128, |v, &b| (v << 8) | u128::from(b));
    let alphabet = b"ABCDEFGHJKLMNPQRSTUVWXYZ23456789";
    let mut code = String::with_capacity(16);
    code.push_str("EVA-");
    for i in 0..12 {
        code.push(alphabet[((value >> (i * 5)) & 31) as usize] as char);
    }
    Ok(code)
}

#[pyfunction]
fn telegram_consent(api: &Obj<'_>, entry: &Obj<'_>) -> PyResult<()> {
    for (pattern, key, msg) in [
        ("_GROUP", "group_chat_id", "Telegram group consent requires a group chat"),
        ("_PRINCIPAL", "principal_id", "Telegram group consent principal is invalid"),
    ] {
        if !api.get_item(pattern)?.call_method1("fullmatch", (entry.getattr(key)?,))?.is_truthy()? {
            return Err(bad(msg));
        }
    }
    let granted = entry.getattr("granted_at")?;
    let expires = entry.getattr("expires_at")?;
    let zone = api.get_item("UTC")?;
    for time in [&granted, &expires] {
        if !utc(time, &zone)? {
            return Err(bad("Telegram group consent time must be UTC"));
        }
        if time.getattr("microsecond")?.is_truthy()? {
            return Err(bad("Telegram group consent time must use whole seconds"));
        }
    }
    let duration = expires.sub(granted)?.call_method0("total_seconds")?;
    if duration.le(0)? || duration.gt(api.get_item("_MAXIMUM_DURATION_SECONDS")?)? {
        return Err(bad("Telegram group consent duration is outside 0..31 days"));
    }
    Ok(())
}
#[pyfunction]
fn telegram_permits(
    entry: &Obj<'_>,
    principal: &str,
    chat: &str,
    now: &Obj<'_>,
    zone: &Obj<'_>,
) -> PyResult<bool> {
    Ok(entry.getattr("principal_id")?.eq(principal)?
        && entry.getattr("group_chat_id")?.eq(chat)?
        && utc(now, zone)?
        && !now.getattr("microsecond")?.is_truthy()?
        && now.ge(entry.getattr("granted_at")?)?
        && now.le(entry.getattr("expires_at")?)?)
}

#[pyfunction]
fn telegram_consent_command<'p>(
    api: &Obj<'p>,
    store: &Obj<'p>,
    text: &Obj<'p>,
    principal: &str,
    allowed: &Obj<'p>,
    operation: &str,
    now: &Obj<'p>,
) -> PyResult<Option<String>> {
    let py = api.py();
    let clean = text.call_method0("strip")?;
    for kind in ["_CONSENT_COMMAND", "_REVOKE_COMMAND"] {
        let cmd = api.get_item(kind)?.call_method1("fullmatch", (&clean,))?;
        if cmd.is_none() {
            continue;
        }
        let group = cmd.get_item(1)?;
        if !allowed.contains(&group)? {
            return Ok(Some("Die groep hoort niet bij jouw gekoppelde Telegram-account.".into()));
        }
        let kw = record!(py,"operation_id"=>operation);
        if kind == "_CONSENT_COMMAND" {
            let count = cmd.get_item(2)?;
            let days = if count.is_none() {
                7
            } else {
                py.import("builtins")?.call_method1("int", (count,))?.extract::<usize>()?
            };
            let expiry = now.add(api.get_item("timedelta")?.call1((days,))?)?;
            let grant = api.get_item("TelegramGroupConsent")?.call1((group, principal, now, expiry))?;
            let saved = store.call_method("grant", (grant,), Some(&kw))?;
            let date = saved.getattr("expires_at")?.call_method1("strftime", ("%Y-%m-%d %H:%M UTC",))?;
            return Ok(Some(format!("Ik gebruik jouw bijdragen in die groep tot {date}. Stoppen kan met /stop-sharing gevolgd door het groepsnummer.")));
        }
        kw.set_item("principal_id", principal)?;
        kw.set_item("group_chat_id", group)?;
        kw.set_item("now", now)?;
        return Ok(Some(
            if store.call_method("revoke", (), Some(&kw))?.is_truthy()? {
                "Delen met die groep is gestopt."
            } else {
                "Voor die groep staat geen actieve deeltoestemming aan."
            }
            .into(),
        ));
    }
    Ok(None)
}

const MAX: usize = 4096;
fn space(c: char) -> bool {
    c.is_whitespace() || matches!(c, '\u{1c}'..='\u{1f}')
}
#[pyfunction]
fn telegram_fit(text: &str) -> String {
    let raw = text.trim_matches(space);
    let mut chars = raw.char_indices();
    if let Some((cut, _)) = chars.nth(MAX - 1) {
        if chars.next().is_some() {
            return format!("{}…", &raw[..cut]);
        }
    }
    raw.to_owned()
}

// Only keep the visible prefix. Once a later non-space character proves
// truncation the draft is final, even for an arbitrarily long model stream.
#[pyclass(module = "eva_dialogue_rs")]
#[derive(Default)]
struct TelegramStream {
    buffer: String,
    count: usize,
    visible: String,
    done: bool,
    seen: bool,
    raw: Option<String>,
}
#[pymethods]
impl TelegramStream {
    #[new]
    #[pyo3(signature=(strict=false))]
    fn new(strict: bool) -> Self {
        Self { raw: strict.then(String::new), ..Default::default() }
    }
    fn push(&mut self, chunk: &str) -> String {
        if chunk.is_empty() {
            return String::new();
        }
        self.seen = true;
        if let Some(raw) = self.raw.as_mut() {
            raw.push_str(chunk);
        }
        if self.done {
            return String::new();
        }
        for c in chunk.chars() {
            if self.count == 0 && space(c) {
                continue;
            }
            if self.count == MAX {
                if !space(c) {
                    self.done = true;
                    break;
                }
            } else {
                self.buffer.push(c);
                self.count += 1;
            }
        }
        let visible = if self.done {
            self.buffer.pop();
            self.buffer.push('…');
            &self.buffer[..]
        } else {
            let trimmed = self.buffer.trim_end_matches(space);
            if self.count == MAX && trimmed.len() == self.buffer.len() {
                &trimmed[..trimmed.char_indices().next_back().map(|(i, _)| i).unwrap_or_default()]
            } else {
                trimmed
            }
        };
        let delta = visible.strip_prefix(&self.visible).unwrap_or("").to_string();
        self.visible.push_str(&delta);
        delta
    }
    fn event(&mut self, decoded: &Obj<'_>, finished: bool, emit: &Obj<'_>) -> PyResult<bool> {
        if !dictionary(decoded) {
            return Err(fail("Living Core conversation stream is invalid"));
        }
        let contract = get(decoded, "contract")?;
        if contract.eq("EvaTextDelta/v1")? {
            let delta = get(decoded, "text")?;
            if decoded.len()? != 2 || !string(&delta) || !delta.is_truthy()? || finished {
                return Err(fail("Living Core conversation delta is invalid"));
            }
            let delta = self.push(delta.extract()?);
            if !delta.is_empty() {
                emit.call1((delta,))?;
            }
            Ok(false)
        } else if contract.eq("EvaInternalGroundedReply/v1")? {
            if finished {
                return Err(fail("Living Core conversation stream has two finals"));
            }
            Ok(true)
        } else if contract.eq("EvaTextStreamError/v1")? {
            Err(fail("Living Core conversation stream failed"))
        } else {
            Err(fail("Living Core conversation stream contract differs"))
        }
    }
    fn consume<'p>(
        &mut self,
        host: &Obj<'p>,
        response: &Obj<'p>,
        conversation: &str,
        id: &str,
        emit: &Obj<'p>,
    ) -> PyResult<Obj<'p>> {
        let py = host.py();
        if !response.getattr("headers")?.call_method0("get_content_type")?.eq("application/x-ndjson")? {
            return Err(fail("Living Core conversation stream type differs"));
        }
        let loads = py.import("json")?.getattr("loads")?;
        let mut size = 0;
        let mut reply = None;
        for index in 0..=1024 {
            let raw = response.call_method1("readline", (65537,))?;
            let n = raw.len()?;
            if n == 0 {
                break;
            }
            size += n;
            if n > 65536 || size > 131072 || index == 1024 {
                return Err(fail("Living Core conversation stream is too large"));
            }
            let decoded = loads.call1((raw,)).map_err(|e| {
                if !e.is_instance_of::<PyValueError>(py) {
                    return e;
                }
                let invalid = fail("Living Core conversation stream is invalid");
                invalid.set_cause(py, Some(e));
                invalid
            })?;
            if self.event(&decoded, reply.is_some(), emit)? {
                reply = Some(host.call_method1("_decode_reply", (decoded, conversation, id))?);
            }
        }
        reply.ok_or_else(|| fail("Living Core conversation stream has no final reply"))
    }
    fn verify(&self, text: &str, rendered: &str) -> PyResult<String> {
        if let Some(raw) = &self.raw {
            if self.seen {
                if raw.trim_matches(space) != text || !rendered.starts_with(&self.visible) {
                    return Err(fail("Living Core conversation stream final differs"));
                }
                if telegram_fit(text) != rendered {
                    return Err(fail("Living Core Telegram rendering differs"));
                }
            }
        }
        Ok(self.finish(rendered))
    }
    fn finish(&self, text: &str) -> String {
        if !self.seen {
            String::new()
        } else {
            text.strip_prefix(&self.visible).unwrap_or("").to_owned()
        }
    }
}

fn number(s: &str) -> bool {
    !s.is_empty() && !s.starts_with('0') && s.bytes().all(|b| b.is_ascii_digit())
}

#[pyfunction]
fn telegram_bindings<'p>(raw: &Obj<'p>, entry: &Obj<'p>, class: &Obj<'p>) -> PyResult<Obj<'p>> {
    let contract = || fail("Telegram principal bindings contract differs");
    let invalid = || fail("Telegram principal binding entry is invalid");
    if !dictionary(raw) || raw.len()? != 2 {
        return Err(contract());
    }
    let v2 = match get(raw, "contract")?.extract::<&str>() {
        Ok("EvaTelegramPrincipalBindings/v1") => false,
        Ok("EvaTelegramPrincipalBindings/v2") => true,
        _ => return Err(contract()),
    };
    let rows = get(raw, "bindings")?;
    let list = rows.cast::<PyList>().map_err(|_| contract())?;
    let mut entries = Vec::with_capacity(list.len());
    for row in list.iter() {
        if !dictionary(&row)
            || row.len()? != 3 + usize::from(v2)
            || v2 != row.contains("principal_binding_id")?
        {
            return Err(invalid());
        }
        let user = get(&row, "telegram_user_id")?;
        let principal = get(&row, "principal_id")?;
        let targets = get(&row, "allowed_chat_ids")?;
        let chats = targets.cast::<PyList>().map_err(|_| invalid())?;
        if !user.is_exact_instance_of::<PyInt>() || !string(&principal) || !chats.iter().all(|c| string(&c)) {
            return Err(invalid());
        }
        entries.push(entry.call1((
            user,
            principal,
            PyTuple::new(raw.py(), chats.iter())?,
            get(&row, "principal_binding_id")?,
        ))?);
    }
    class.call1((PyTuple::new(raw.py(), entries)?,))
}

#[pyfunction]
fn telegram_context_key<'p>(turn: &Obj<'p>) -> PyResult<Option<Bound<'p, PyTuple>>> {
    let audience = turn.getattr("audience")?;
    let principal = turn.getattr("principal_id")?;
    let conversation = turn.getattr("conversation_id")?;
    if !audience.getattr("kind")?.eq("private_person")?
        || !audience.getattr("principal_id")?.eq(&principal)?
        || !turn.getattr("project_id")?.is_none()
        || !conversation.extract::<&str>()?.strip_prefix("telegram:").is_some_and(number)
    {
        return Ok(None);
    }
    Ok(Some(PyTuple::new(
        turn.py(),
        [turn.getattr("tenant_id")?, turn.getattr("installation_id")?, conversation, principal],
    )?))
}
fn serial(s: &str) -> Option<u64> {
    s.rsplit(':').next()?.parse().ok()
}
#[pyfunction]
fn telegram_context_receipt(turn: &Obj<'_>, receipt: &str) -> PyResult<bool> {
    let Some(n) =
        receipt.strip_prefix(&format!("{}:", turn.getattr("conversation_id")?)).filter(|n| number(n))
    else {
        return Ok(false);
    };
    Ok(matches!((serial(n),serial(&attr(turn,"message_id")?)),(Some(new),Some(old)) if new>old))
}
#[pyfunction]
fn telegram_context_take(turn: &Obj<'_>, last: &Obj<'_>, dt: &Obj<'_>) -> PyResult<bool> {
    if last.is_none() {
        return Ok(false);
    }
    let now = dt.call_method1("fromisoformat", (turn.getattr("occurred_at")?,))?;
    let age = now.sub(last.getattr("sent")?)?.call_method0("total_seconds")?.extract::<f64>()?;
    if !(-2.0..=300.0).contains(&age) {
        return Ok(false);
    }
    let quote = turn.getattr("reply_context")?;
    let receipt = last.getattr("receipt")?;
    if !quote.is_none() {
        return Ok(quote.getattr("source_ref")?.eq(receipt)? && !quote.getattr("selection")?.is_truthy()?);
    }
    Ok(
        matches!((serial(&attr(turn,"message_id")?),serial(receipt.extract()?)),(Some(new),Some(old)) if new.checked_sub(1)==Some(old)),
    )
}

#[pyfunction]
fn telegram_member(context: &Obj<'_>, principal: &str, owner: &str) -> PyResult<Option<&'static str>> {
    let ok = get(context, "allowed")?;
    if !ok.is_instance_of::<PyBool>()
        || !ok.is_truthy()?
        || !get(context, "person_principal_id")?.eq(principal)?
        || !matches!(get(context, "speaker_role")?.extract::<&str>(), Ok("gezinshoofd" | "gezin"))
    {
        return Ok(None);
    }
    Ok(Some(if principal == owner { "owner" } else { "household-shared" }))
}

#[pyfunction]
fn telegram_admit<'p>(
    host: &Obj<'p>,
    message: &Obj<'p>,
    owner: &Obj<'p>,
    audience: &Obj<'p>,
) -> PyResult<(Obj<'p>, Obj<'p>, Option<Obj<'p>>)> {
    let py = host.py();
    let kw = record!(py,"principal_id"=>owner,"audience"=>audience);
    let turn = host.call_method("_build_turn", (message,), Some(&kw))?;
    let runtime = host.getattr("_runtime")?;
    runtime.call_method1("admit_turn_audience", (&turn,))?;
    let previous = host.getattr("_local_context")?.call_method1("take", (&turn,))?;
    let report = host.call_method1("_local_report", (&turn, &previous))?;
    if !report.is_none() {
        return Ok((turn, previous, Some(report)));
    }
    let chat = message.getattr("chat_id")?;
    if number(chat.extract()?) {
        let delegated = py
            .import("builtins")?
            .call_method1("getattr", (&runtime, "respond_telegram_delegated_work", py.None()))?;
        if delegated.is_callable() {
            let kw = record!(py,"telegram_user_id"=>py.import("builtins")?.call_method1("int",(&chat,))?,"chat_id"=>chat);
            let delegated = delegated.call((&turn,), Some(&kw))?;
            if !delegated.is_none() {
                let reply = host.call_method(
                    "_finish_reply",
                    (&turn, delegated),
                    Some(&record!(py,"run_after"=>false)),
                )?;
                return Ok((turn, previous, Some(reply)));
            }
        }
    }
    Ok((turn, previous, None))
}

#[pyfunction]
fn telegram_quote<'p>(
    api: &Obj<'p>,
    msg: &Obj<'p>,
    source: &Obj<'p>,
    bot: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    if source.is_none() {
        return Ok(None);
    }
    let py = msg.py();
    let author = source.get_item("from")?.get_item("is_bot")?.is_truthy()?;
    let photo = get(source, "photo")?;
    let quote = get(msg, "quote")?;
    let text = if photo.is_truthy()? {
        if !author || !bot.is_truthy()? || !photo.is_instance_of::<PyList>() || quote.is_truthy()? {
            return Ok(None);
        }
        py.import("eva.operations.camera_photo_receipts")?.call_method1("photo_reference", (source, bot))?
    } else {
        get(source, "text")?
    };
    let safe = api.get_item("safe_quotation")?;
    if !nonempty(&text)? || text.len()? > MAX || !safe.call1((&text,))?.is_truthy()? {
        return Ok(None);
    }
    let selected = if !quote.is_none() {
        if !dictionary(&quote) {
            return Ok(None);
        }
        let part = get(&quote, "text")?;
        if !nonempty(&part)? || !text.contains(&part)? || !safe.call1((&part,))?.is_truthy()? {
            return Ok(None);
        }
        Some(part)
    } else {
        None
    };
    if author && text.extract::<&str>()?.starts_with("Somtoday  ·  ") {
        let Some(part) = &selected else { return Ok(None) };
        if !text.call_method1("partition", ("RESULTATEN PER VAK",))?.get_item(0)?.contains(part)? {
            return Ok(None);
        }
    }
    let sender = msg.get_item("from")?.get_item("id")?;
    let id = source.get_item("message_id")?;
    let time = api
        .get_item("datetime")?
        .call_method1("fromtimestamp", (source.get_item("date")?, api.get_item("UTC")?))?
        .call_method1("strftime", ("%Y-%m-%dT%H:%M:%SZ",))?;
    let kwargs = record!(py,"selection"=>selected.as_ref());
    Ok(Some(
        api.get_item("ConversationReplyContext")?
            .call((format!("telegram:{sender}:{id}"), selected.unwrap_or(text), time), Some(&kwargs))?,
    ))
}

#[pyfunction]
fn telegram_content<'p>(
    api: &Obj<'p>,
    msg: &Obj<'p>,
    bot: &Obj<'p>,
    plain: bool,
) -> PyResult<(Option<Obj<'p>>, Obj<'p>, Obj<'p>, bool)> {
    let py = msg.py();
    let photo = api.get_item("private_print")?.call1((msg,))?;
    let mut text =
        if photo.is_truthy()? { msg.get_item("caption")?.call_method0("strip")? } else { get(msg, "text")? };
    let mut quote = api.get_item("_private_quotation")?.call1((msg, bot))?;
    if string(&text)
        && !plain
        && (api.get_item("_CODEX_EXPLICIT")?.call_method1("match", (&text,))?.is_truthy()?
            || (quote.is_none()
                && api.get_item("_CODEX_MENTION")?.call_method1("search", (&text,))?.is_truthy()?))
    {
        text = PyString::new(py, "/codex").into_any();
        quote = py.None().into_bound(py);
    }
    let unresolved = quote.is_none()
        && string(&text)
        && api.get_item("STOP_COMMANDS")?.contains(text.call_method0("strip")?.call_method0("casefold")?)?
        && (!get(msg, "reply_to_message")?.is_none()
            || !get(msg, "external_reply")?.is_none()
            || !get(msg, "quote")?.is_none());
    Ok((string(&text).then_some(text), quote, photo, unresolved))
}

#[pyfunction]
fn telegram_source<'p>(turn: &Obj<'p>) -> PyResult<Bound<'p, PyDict>> {
    let source =
        tagged(turn, &["tenant_id", "installation_id", "principal_id", "conversation_id", "message_id"])?;
    source.set_item("audience", tagged(&turn.getattr("audience")?, &["kind", "principal_id"])?)?;
    Ok(source)
}

#[pyfunction]
fn telegram_receipt_binding<'p>(host: &Obj<'p>, command: &Obj<'p>) -> PyResult<Obj<'p>> {
    let name = command.getattr("tool_name")?;
    let args = command.getattr("arguments")?;
    if !host.getattr("action_names")?.contains(&name)?
        || !command.getattr("tool_configuration_sha256")?.eq(host.getattr("configuration_sha256")?)?
        || args.len()? != 2
        || !args.contains("source")?
        || !args.contains("request")?
        || !command.getattr("observation_tool_name")?.eq(&name)?
        || !command.getattr("observation_arguments")?.eq(&args)?
        || !command
            .getattr("expected_proof")?
            .eq(record!(host.py(),"request_sha256"=>digest(&args)?,"tool"=>&name))?
    {
        return Err(conflict(host.py(), "Telegram contact request binding differs")?);
    }
    let source = args.get_item("source")?;
    let turn = host.call_method1("load_source", (&source,))?;
    host.call_method1("authorize_turn", (&turn,))?;
    if !telegram_source(&turn)?.as_any().eq(source)? {
        return Err(conflict(host.py(), "Telegram contact source differs")?);
    }
    host.call_method1("_validate", (&turn, name, args.get_item("request")?))?;
    Ok(turn)
}

#[pyfunction]
fn telegram_contact_observe<'p>(
    host: &Obj<'p>,
    api: &Obj<'p>,
    turn: &Obj<'p>,
    command: &Obj<'p>,
    dispatch: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = api.py();
    let proof = api.get_item("ToolProofObservation")?;
    let mismatch = || proof.call1(("conflict", PyDict::new(py), PyDict::new(py)));
    if dispatch.is_none() {
        return proof.call1((
            "conflict",
            PyDict::new(py),
            record!(py,"reason"=>"telegram_acceptance_not_recorded"),
        ));
    }
    let result = get(&dispatch.getattr("details")?, "result")?;
    if !dispatch.getattr("accepted")?.is_truthy()? || !dictionary(&result) {
        return mismatch();
    }
    if command.getattr("tool_name")?.eq(api.get_item("SEND")?)? {
        let args = command.getattr("arguments")?.get_item("request")?;
        let reference = args.get_item("contact_ref")?;
        let identity = host.call_method0("_contacts")?.call_method1("get", (&reference,))?;
        if identity.is_none() {
            return mismatch();
        }
        let text = args.get_item("text")?;
        let content = if api.get_item("_shared_voice")?.call1((turn,))?.is_truthy()? {
            !result.contains("text")? && get(&result, "text_sha256")?.eq(digest(&text)?)?
        } else {
            get(&result, "text")?.eq(text)?
        };
        let receipt = get(&result, "receipt")?;
        if !get(&result, "contact_ref")?.eq(reference)?
            || !content
            || !super::super::dispatch_rules::dispatch_proof(
                identity.get_item("chat_id")?.extract()?,
                &receipt,
            )
            || !dispatch.getattr("provider_ref")?.eq(receipt)?
            || !get(&result, "delivery")?.eq("telegram_accepted")?
        {
            return mismatch();
        }
    }
    let observed =
        record!(py,"source"=>"telegram_bot_api","observation_sha256"=>digest(&result)?,"observation"=>result);
    proof.call1(("verified", command.getattr("expected_proof")?, observed))
}

// The same Unicode fit and digest bind a local report, ordinary model answer
// and rate-limit notice to the exact turn before preparing a durable reply.
#[pyfunction]
fn telegram_fitted<'p>(
    api: &Obj<'p>,
    turn: &Obj<'p>,
    text: &str,
    options: &Bound<'p, PyDict>,
) -> PyResult<Obj<'p>> {
    let fitted = PyString::new(turn.py(), &telegram_fit(text));
    api.get_item("TelegramCoreReply")?.call(
        (turn.getattr("conversation_id")?, turn.getattr("message_id")?, &fitted, sha(fitted.as_any())?),
        Some(options),
    )
}
#[pyfunction]
fn telegram_local_report<'p>(
    api: &Obj<'p>,
    host: &Obj<'p>,
    turn: &Obj<'p>,
    last: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    let py = api.py();
    let mut report = py
        .import("eva.bootstrap.school_day")?
        .call_method1("private_report", (host.getattr("_runtime")?, turn))?;
    let mut topic = "Ik gaf een privéoverzicht over school. De gegevens zijn hier afgeschermd.";
    let mut offer = py.None().into_bound(py);
    if report.is_none() {
        topic = "Ik reageerde op een naam of correctie bij een camerafoto.";
        let pending = if last.is_none() { py.None().into_bound(py) } else { last.getattr("offer")? };
        let answer = turn.getattr("text")?.call_method0("casefold")?.call_method0("split")?;
        let text = PyString::new(py, " ")
            .as_any()
            .call_method1("join", (answer,))?
            .call_method1("strip", (" .!,",))?;
        let text = text.extract::<&str>()?;
        if pending.is_truthy()? && matches!(text, "nee" | "nee bedankt" | "liever niet") {
            report = PyString::new(py, "Prima, ik laat het bij de naam op die foto.").into_any();
        } else {
            let approved = if matches!(text, "ja" | "ja graag" | "ja doe maar" | "ja, doe maar") {
                pending
            } else {
                py.None().into_bound(py)
            };
            let correction = host.call_method1("_camera_correction", (turn, approved))?;
            report = correction.get_item(0)?;
            offer = correction.get_item(1)?;
            if !offer.is_none() {
                topic = "Ik vroeg of ik iemand op een camerafoto lokaal als bekende mag leren herkennen.";
            }
        }
    }
    if report.is_none() {
        return Ok(None);
    }
    let callback = host.getattr("_local_context")?.call_method1("after_delivery", (turn, topic, offer))?;
    let options = record!(py,"ephemeral"=>true,"on_delivered"=>callback);
    Ok(Some(telegram_fitted(api, turn, report.extract::<&str>()?, &options)?))
}
#[pyfunction]
fn telegram_feedback<'p>(
    database: &Obj<'p>,
    tenant: &str,
    installation: &str,
    owner: &Obj<'p>,
    msg: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = msg.py();
    let feedback = py.import("eva.adapters.postgres.proactive_feedback")?;
    let scope = || {
        feedback.call_method(
            "FeedbackScope",
            (),
            Some(&record!(py,"tenant_id"=>tenant,"installation_id"=>installation)),
        )
    };
    let data = py.import("builtins")?.call_method1("getattr", (msg, "callback_data", py.None()))?;
    let parsed =
        py.import("eva.application.calm_escalation")?.call_method1("parse_callback_data", (data,))?;
    if parsed.is_truthy()?
        && parsed.get_item(0)?.eq("snooze")?
        && parsed.get_item(1)?.extract::<&str>()?.starts_with("pft_")
    {
        return py
            .import("eva.bootstrap.personal_day")?
            .call_method1("postpone_telegram", (database, scope()?, owner, msg, parsed.get_item(1)?));
    }
    let dispatcher = py
        .import("eva.bootstrap.calm_escalation_runtime")?
        .call_method0("get_active_escalation_dispatcher")?;
    if !dispatcher.is_none() {
        return dispatcher.call_method0("make_telegram_callback_handler")?.call1((owner, msg));
    }
    if parsed.is_none() {
        return Ok(PyString::new(py, "Onbekende knop.").into_any());
    }
    let action = parsed.get_item(0)?;
    let store = feedback.call_method(
        "PostgresProactiveFeedbackStore",
        (database,),
        Some(&record!(py,"scope"=>scope()?)),
    )?;
    let updated = store.call_method(
        "record_action",
        (parsed.get_item(1)?,),
        Some(&record!(py,"principal_id"=>owner,"action"=>&action)),
    )?;
    let response = if updated.is_none() {
        "Melding niet gevonden of behoort toe aan iemand anders."
    } else {
        match action.extract::<&str>()? {
            "execute" => "Uitgevoerd.",
            "snooze" => "Prima, ik stel dit even uit.",
            "dismiss" => "Melding weggehaald.",
            "mute" => "Begrepen, ik meld dit niet meer.",
            _ => "Opgeslagen.",
        }
    };
    Ok(PyString::new(py, response).into_any())
}

#[pyfunction]
fn telegram_stop_payload<'p>(
    native: &Obj<'p>,
    host: &Obj<'p>,
    message: &Obj<'p>,
    stop: &Obj<'p>,
    owner: &Obj<'p>,
    audience: &Obj<'p>,
    wire: &Obj<'p>,
) -> PyResult<(Obj<'p>, Obj<'p>, String)> {
    let py = host.py();
    let payload = native.call_method1("dispatch_payload", (host, message, owner, audience, wire))?;
    if !stop.getattr("chat_id")?.eq(message.getattr("chat_id")?)?
        || !stop.getattr("sender_id")?.eq(message.getattr("sender_id")?)?
    {
        return Err(bad("stop sender differs"));
    }
    // Same sender, audience and conversation. Only the stop ID differs.
    let conversation = payload.get_item(1)?;
    let id = format!("{conversation}:{}", stop.getattr("message_id")?);
    let body = payload.get_item(0)?;
    body.set_item("stop_request_message_id", &id)?;
    let json = py.import("json")?.call_method("dumps", (body,), Some(&record!(py,"allow_nan"=>false)))?;
    Ok((json.call_method0("encode")?, conversation, id))
}
#[pyfunction]
fn telegram_stop_proof(raw: &[u8], conversation: &str, stop: &str, py: Python<'_>) -> PyResult<()> {
    let invalid = || bad("stop receipt differs");
    if raw.len() > 2048 {
        return Err(invalid());
    }
    let data = py.import("json")?.call_method1("loads", (PyBytes::new(py, raw),))?;
    if !dictionary(&data)
        || data.len()? != 4
        || !get(&data, "contract")?.eq("EvaTurnStop/v1")?
        || !get(&data, "conversation_id")?.eq(conversation)?
        || !get(&data, "stop_request_message_id")?.eq(stop)?
    {
        return Err(invalid());
    }
    let id = get(&data, "message_id")?;
    if !string(&id) || id.len()? > 240 || !id.extract::<&str>()?.starts_with(&format!("{conversation}:")) {
        return Err(invalid());
    }
    Ok(())
}
