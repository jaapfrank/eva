//! Only a verified read supplies a reply address. The reviewed envelope and
//! legacy literal bodies remain distinct even if their bytes are identical.
use super::*;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(
        m,
        draft_source,
        draft_options,
        draft_attachment,
        draft_encode,
        draft_restore,
        draft_preview,
        draft_status,
        draft_create,
        draft_approve
    );
    Ok(())
}

#[pyfunction]
fn draft_source<'p>(
    api: &Obj<'p>,
    source: &Obj<'p>,
    inbox: &Obj<'p>,
    read: bool,
) -> PyResult<Bound<'p, PyDict>> {
    let py = source.py();
    let mut call = None;
    let mut data = None;
    let message = if read {
        if source.is_none() || !source.getattr("call")?.getattr("name")?.eq("read_email_message")? {
            return Err(bad("Read the message before replying"));
        }
        let out = source.getattr("output")?;
        let message = get(&out, "message")?;
        call = Some(source.getattr("call")?);
        data = Some(out);
        message
    } else {
        source.clone()
    };
    let invalid = || bad("Invalid source message");
    if !dictionary(&message) || !get(&message, "contract")?.eq("EvaMailMessage/v1")? {
        return Err(invalid());
    }
    let summary = get(&message, "summary")?;
    if !dictionary(&summary) || !inbox::inbox_id(&get(&summary, "message_id")?) {
        return Err(invalid());
    }
    let fields = PyDict::new(py);
    for k in ["thread_id", "subject", "timestamp"] {
        let value = get(&summary, k)?;
        if !string(&value)
            || value.len()? > 512
            || !value.call_method0("isprintable")?.is_truthy()?
            || (k != "subject" && !value.is_truthy()?)
        {
            return Err(bad("Invalid source metadata"));
        }
        fields.set_item(k, value)?;
    }
    let mailbox = api.get_item("_mailbox")?;
    let sender = mailbox.call1((get(&summary, "sender")?,))?;
    let folded = inbox.call_method0("casefold")?;
    let recipients = get(&summary, "recipients")?;
    let mut received = false;
    if !sender.call_method0("casefold")?.eq(&folded)? && recipients.is_instance_of::<PyList>() {
        for addr in recipients.try_iter()? {
            if mailbox.call1((addr?,))?.call_method0("casefold")?.eq(&folded)? {
                received = true;
                break;
            }
        }
    }
    if !received {
        return Err(bad("Source was not sent to Eva"));
    }
    let id = summary.get_item("message_id")?;
    let hash = digest(&message)?;
    fields.set_item("sender", sender)?;
    fields.set_item("message_id", &id)?;
    fields.set_item("sha256", &hash)?;
    if let (Some(call), Some(data)) = (call, data) {
        let expected =
            record!(py,"operation"=>"get_message","message_id"=>&id,"inbox_id_sha256"=>sha(inbox)?);
        let evidence =
            record!(py,"source"=>"external_email_read","observation"=>message,"observation_sha256"=>hash);
        let proof = get(&data, "proof")?;
        let durable = get(&data, "durable")?;
        if !call.getattr("arguments")?.eq(record!(py,"message_id"=>&id))?
            || !durable.is_instance_of::<PyBool>()
            || !durable.is_truthy()?
            || !get(&data, "status")?.eq("verified")?
            || !get(&data, "message_id")?.eq(&id)?
            || !get(&data, "operation")?.eq("get_message")?
            || !dictionary(&proof)
            || !get(&proof, "expected")?.eq(&expected)?
            || !get(&proof, "observed")?.eq(&expected)?
            || !get(&proof, "evidence")?.eq(evidence)?
        {
            return Err(bad("Source read is unverified"));
        }
    }
    Ok(fields)
}

fn requests_file(api: &Obj<'_>, text: &Obj<'_>) -> PyResult<bool> {
    let source = api.get_item("_SOURCE")?;
    let file = api.get_item("_FILE")?;
    for part in api.get_item("_CLAUSE")?.call_method1("split", (text,))?.try_iter()? {
        let clause = part?.call_method0("strip")?;
        if api.get_item("_DIRECT_FILE")?.call_method1("match", (&clause,))?.is_truthy()? {
            return Ok(true);
        }
        let send = api.get_item("_SEND")?.call_method1("match", (&clause,))?;
        let start = if !send.is_none() {
            send.call_method0("end")?.extract::<usize>()?
        } else if api.get_item("_FILE_REQUEST")?.call_method1("match", (&clause,))?.is_truthy()? {
            0
        } else {
            continue;
        };
        if file.call_method1("search", (&clause, start))?.is_truthy()?
            && !source.call_method1("search", (&clause, start))?.is_truthy()?
        {
            return Ok(true);
        }
    }
    Ok(false)
}

#[pyfunction]
fn draft_options<'p>(
    api: &Obj<'p>,
    quote: &Obj<'p>,
    text: &Obj<'p>,
    reply: &Obj<'p>,
    files: &Obj<'p>,
) -> PyResult<Bound<'p, PyTuple>> {
    if !reply.is_instance_of::<PyBool>() || !files.is_instance_of::<PyList>() || files.len()? > 5 {
        return Err(bad("Invalid draft options"));
    }
    let reply = reply.is_truthy()?;
    let attach = files.is_truthy()?;
    if reply || attach {
        let mut request = api.get_item("_REQUEST")?.call_method1("split", (text, 1))?.get_item(0)?;
        if attach {
            request = api.get_item("_LITERAL")?.call_method1("split", (request, 1))?.get_item(0)?;
        }
        let verb = api.get_item("_REPLY")?;
        if api.get_item("_NEGATIVE")?.call_method1("search", (&request,))?.is_truthy()?
            || (reply
                && !(verb.call_method1("search", (quote,))?.is_truthy()?
                    && verb.call_method1("search", (&request,))?.is_truthy()?))
            || (attach && !(requests_file(api, quote)? && requests_file(api, &request)?))
        {
            return Err(bad("Explicit reply or attachment request required"));
        }
    }
    attachments(api, files)
}

fn attachments<'p>(api: &Obj<'p>, files: &Obj<'p>) -> PyResult<Bound<'p, PyTuple>> {
    let class = api.get_item("OutboundAttachment")?;
    let items =
        files.try_iter()?.map(|file| draft_attachment(&file?, &class)).collect::<PyResult<Vec<_>>>()?;
    PyTuple::new(api.py(), items)
}

#[pyfunction]
fn draft_attachment<'p>(item: &Obj<'p>, class: &Obj<'p>) -> PyResult<Obj<'p>> {
    let invalid = || bad("Invalid text attachment");
    if !dictionary(item) || item.len()? != 2 {
        return Err(invalid());
    }
    let name = get(item, "filename")?;
    let text = get(item, "text")?;
    if !string(&name) || !nonempty(&text)? || text.len()? > 16_000 {
        return Err(invalid());
    }
    let mime = if name.extract::<&str>()?.to_ascii_lowercase().ends_with(".md") {
        "text/markdown"
    } else {
        "text/plain"
    };
    class.call1((name, mime, text.call_method0("encode")?))
}

fn files<'p>(draft: &Obj<'p>, preview: bool) -> PyResult<Bound<'p, PyList>> {
    let list = PyList::empty(draft.py());
    for file in draft.getattr("attachments")?.try_iter()? {
        let file = file?;
        let data = file.getattr("content")?;
        let row =
            record!(draft.py(),"filename"=>file.getattr("filename")?,"text"=>data.call_method0("decode")?);
        if preview {
            row.set_item("content_type", file.getattr("content_type")?)?;
            row.set_item("size", data.len()?)?;
        }
        list.append(row)?;
    }
    Ok(list)
}

#[pyfunction]
fn draft_preview<'p>(draft: &Obj<'p>) -> PyResult<Bound<'p, PyDict>> {
    let out = tagged(draft, &["text", "subject", "reply"])?;
    out.set_item("attachments", files(draft, true)?)?;
    Ok(out)
}

#[pyfunction]
fn draft_encode<'p>(
    api: &Obj<'p>,
    draft: &Obj<'p>,
    turn: &Obj<'p>,
    binding: &Obj<'p>,
) -> PyResult<(Obj<'p>, Obj<'p>)> {
    let reply = draft.getattr("reply")?;
    let has_reply = reply.is_truthy()?;
    if has_reply {
        draft.call_method1("outbound", (reply.get_item("sender")?,))?;
    } else {
        draft.call_method1("outbound", ("placeholder@example.invalid",))?;
    }
    if !has_reply && !draft.getattr("attachments")?.is_truthy()? {
        return Ok((api.get_item("_legacy_id")?.call1((turn,))?, draft.getattr("text")?));
    }
    let doc = tagged(draft, &["text", "reply"])?;
    doc.set_item("files", files(draft, false)?)?;
    let kw = record!(api.py(),"ensure_ascii"=>false,"separators"=>(",",":"));
    let encoded = api.get_item("json")?.call_method("dumps", (doc,), Some(&kw))?;
    let body = api.get_item("_PREFIX")?.add(encoded)?;
    let id = api.get_item("_content_id")?.call1((turn, binding, draft.getattr("subject")?, &body))?;
    Ok((id, body))
}

#[pyfunction]
fn draft_restore<'p>(api: &Obj<'p>, class: &Obj<'p>, row: &Obj<'p>) -> PyResult<Obj<'p>> {
    let key = row.get_item("draft_id")?;
    let turn = row.get_item("turn_sha256")?;
    let subject = row.get_item("subject")?;
    let body = row.get_item("body_text")?;
    if key.eq(api.get_item("_legacy_id")?.call1((&turn,))?)? {
        return class.call1((subject, body));
    }
    let prefix = api.get_item("_PREFIX")?;
    let binding = row.get_item("binding_sha256")?;
    if !string(&body)
        || !body.call_method1("startswith", (&prefix,))?.is_truthy()?
        || !key.eq(api.get_item("_content_id")?.call1((&turn, &binding, &subject, &body))?)?
    {
        return Err(bad("Draft content binding differs"));
    }
    let data =
        api.get_item("json")?.call_method1("loads", (body.call_method1("removeprefix", (prefix,))?,))?;
    let draft = class.call1((
        subject,
        data.get_item("text")?,
        attachments(api, &data.get_item("files")?)?,
        data.get_item("reply")?,
    ))?;
    let (id, canonical) = draft_encode(api, &draft, &turn, &binding)?;
    if !key.eq(id)? || !body.eq(canonical)? {
        return Err(bad("Invalid draft envelope"));
    }
    Ok(draft)
}

fn draft_request<'p>(
    turn: &Obj<'p>,
    call: &Obj<'p>,
    step: &Obj<'p>,
    name: &str,
) -> PyResult<(Obj<'p>, Obj<'p>, Obj<'p>, String)> {
    let args = call.getattr("arguments")?;
    let quote = get(&args, "request_quote")?;
    let subject = get(&args, "subject")?;
    let text = get(&args, "text")?;
    let mut valid = call.getattr("name")?.eq(name)?
        && step.is_exact_instance_of::<PyInt>()
        && step.ge(0)?
        && nonempty(&quote)?
        && turn.getattr("text")?.contains(&quote)?
        && string(&subject)
        && string(&text);
    for key in args.try_iter()? {
        valid &= matches!(
            key?.extract::<&str>()?,
            "request_quote" | "subject" | "text" | "reply_to_read_message" | "attachments"
        );
    }
    if !valid {
        return Err(conflict(turn.py(), "Invalid e-mail draft or missing current request")?);
    }
    let id = PyList::empty(turn.py());
    for key in ["tenant_id", "installation_id", "principal_id", "conversation_id", "message_id"] {
        id.append(turn.getattr(key)?)?;
    }
    Ok((quote, subject, text, digest(&id)?))
}

fn draft_stage<'p>(
    api: &Obj<'p>,
    row: &Obj<'p>,
    id: &Obj<'p>,
    binding: &Obj<'p>,
    draft: &Obj<'p>,
    call: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let open = row.get_item("state")?.eq("draft")?;
    if !row.get_item("draft_id")?.eq(id)?
        || !row.get_item("binding_sha256")?.eq(binding)?
        || (open && !api.get_item("Draft")?.call_method1("from_row", (row,))?.eq(draft)?)
    {
        return Err(conflict(api.py(), "A different draft already exists for this turn")?);
    }
    let out = record!(api.py(),"status"=>if open{"draft_ready"}else{"draft_not_open"},"sent"=>false,
        "review_path"=>format!("{}{id}",api.get_item("MAIL_REVIEW_PATH")?));
    api.get_item("ConversationActionReceipt")?.call1((call, out))
}

fn draft_authorized(row: &Obj<'_>, binding: &Obj<'_>, review: &Obj<'_>) -> PyResult<bool> {
    Ok(row.is_truthy()?
        && row.get_item("state")?.eq("draft")?
        && row.get_item("binding_sha256")?.eq(binding)?
        && review.is_truthy()?
        && row.get_item("review_id")?.eq(review)?)
}

#[pyfunction]
fn draft_status<'p>(
    row: &Obj<'p>,
    id: &Obj<'p>,
    binding: &Obj<'p>,
    class: &Obj<'p>,
) -> PyResult<Bound<'p, PyDict>> {
    if !row.is_truthy()? || !row.get_item("binding_sha256")?.eq(binding)? {
        return Ok(record!(row.py(),"state"=>"unavailable"));
    }
    let state = row.get_item("state")?;
    let out = record!(row.py(),"state"=>&state,"draft_id"=>id.str()?);
    if state.eq("draft")? {
        for k in ["sender", "recipient"] {
            out.set_item(k, row.get_item(k)?)?;
        }
        let review = row.get_item("review_id")?;
        out.set_item("review_id", if review.is_truthy()? { Some(review.str()?) } else { None })?;
        out.call_method1("update", (class.call_method1("from_row", (row,))?.call_method0("preview")?,))?;
    } else if state.eq("accepted")? {
        out.set_item("message_id", row.get_item("provider_message_id")?)?;
    }
    Ok(out)
}

#[pyfunction]
fn draft_create<'p>(
    api: &Obj<'p>,
    host: &Obj<'p>,
    turn: &Obj<'p>,
    call: &Obj<'p>,
    step: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = host.py();
    host.call_method1("_authorize", (turn,))?;
    let (quote, mut subject, text, hash) =
        draft_request(turn, call, step, api.get_item("DRAFT_ACTION")?.extract::<&str>()?)?;
    let config = host.getattr("config")?;
    let binding = api.get_item("sender_binding")?.call1((&config,))?;
    let prepare = || -> PyResult<(Obj<'p>, Obj<'p>, Obj<'p>, Obj<'p>)> {
        let args = call.getattr("arguments")?;
        let reply = args.call_method1("get", ("reply_to_read_message", false))?;
        let files = api.get_item("requested_options")?.call1((
            quote,
            turn.getattr("text")?,
            &reply,
            args.call_method1("get", ("attachments", PyList::empty(py)))?,
        ))?;
        let mut source = py.None().into_bound(py);
        if reply.is_truthy()? {
            let read = host.getattr("read_receipt")?;
            if !step.is_truthy()? || read.is_none() {
                return Err(bad("Verified read required"));
            }
            let prior =
                read.call((turn,), Some(&record!(py,"step_index"=>step.call_method1("__sub__",(1,))?)))?;
            source = api.get_item("verified_reply_source")?.call1((prior, config.getattr("inbox_id")?))?;
            subject = source.get_item("subject")?;
            if !subject.is_truthy()? {
                subject = PyString::new(py, "(zonder onderwerp)").into_any();
            }
        }
        let draft = api.get_item("Draft")?.call1((&subject, text, files, source))?;
        let encoded = draft.call_method1("encode", (&hash, &binding))?;
        Ok((draft, encoded.get_item(0)?, encoded.get_item(1)?, subject))
    };
    let (draft, id, body, title) = match prepare() {
        Err(e)
            if e.is_instance_of::<PyValueError>(py)
                || e.is_instance_of::<pyo3::exceptions::PyTypeError>(py) =>
        {
            return Err(conflict(py, "Invalid draft, attachment request or reply source")?)
        }
        result => result?,
    };
    let row = host.getattr("ledger")?.call_method(
        "stage",
        (),
        Some(&record!(py,
        "draft_id"=>&id,"turn_sha256"=>hash,"sender"=>config.getattr("inbox_id")?,
        "binding_sha256"=>&binding,"subject"=>title,"body_text"=>body)),
    )?;
    draft_stage(api, &row, &id, &binding, &draft, call)
}

fn allowed(callback: &Obj<'_>) -> PyResult<bool> {
    Ok(callback.is_none() || callback.call0()?.is(&PyBool::new(callback.py(), true)))
}

#[pyfunction]
fn draft_approve<'p>(
    api: &Obj<'p>,
    host: &Obj<'p>,
    id: &Obj<'p>,
    review: &Obj<'p>,
    authorize: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = api.py();
    let ledger = host.getattr("ledger")?;
    let binding = host.getattr("binding")?;
    let status = || host.call_method1("status", (id,));
    let unavailable = || -> PyResult<_> { Ok(record!(py,"state"=>"unavailable").into_any()) };
    let current = ledger.call_method1("current", (id,))?;
    if !draft_authorized(&current, &binding, review)? {
        return status();
    }
    let class = api.get_item("Draft")?;
    let draft = class.call_method1("from_row", (&current,))?;
    let msg = draft.call_method1("outbound", (current.get_item("recipient")?,))?;
    let reply = draft.getattr("reply")?;
    if reply.is_truthy()?
        && !api.get_item("recheck_source")?.call1((host.getattr("config")?, &reply))?.is_truthy()?
    {
        return Ok(record!(py,"state"=>"source_unverified","draft_id"=>id.str()?).into_any());
    }
    if !allowed(authorize)? {
        return unavailable();
    }
    let row = ledger.call_method1("claim", (id, review, &binding))?;
    if row.is_none() {
        return status();
    }
    if !row.get_item("recipient")?.eq(msg.getattr("recipient")?)?
        || !class.call_method1("from_row", (&row,))?.eq(&draft)?
    {
        ledger.call_method1("finish", (id, py.None()))?;
        return status();
    }
    // A row lock may outlive owner authority. Release only before submission,
    // including on validation exceptions. Never replay a possibly sent message.
    let check = || -> PyResult<bool> {
        Ok(allowed(authorize)?
            && row.get_item("expires_at")?.gt(api
                .get_item("datetime")?
                .call_method1("now", (api.get_item("timezone")?.getattr("utc")?,))?)?)
    };
    let admitted = check();
    if !matches!(admitted, Ok(true)) {
        ledger.call_method1("release_unsent", (id, review, &binding))?;
        admitted?;
        return unavailable();
    }
    match host.getattr("adapter")?.call_method1("submit", (msg, id)) {
        Err(e) if e.value(py).is_instance(&api.get_item("AgentMailRejected")?)? => {
            ledger.call_method("finish", (id, py.None()), Some(&record!(py,"rejected"=>true)))?;
            return Ok(record!(py,"state"=>e.value(py).getattr("reason")?,"draft_id"=>id.str()?).into_any());
        }
        Err(e) if e.value(py).is_instance(&api.get_item("AgentMailSubmissionUncertain")?)? => {
            ledger.call_method1("finish", (id, py.None()))?;
        }
        Err(e) => return Err(e),
        Ok(receipt) => {
            let matched =
                !reply.is_truthy()? || receipt.getattr("thread_id")?.eq(reply.get_item("thread_id")?)?;
            let proof = if matched { receipt.getattr("message_id")? } else { py.None().into_bound(py) };
            ledger.call_method1("finish", (id, proof))?;
        }
    }
    status()
}
