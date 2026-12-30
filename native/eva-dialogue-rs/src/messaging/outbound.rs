use super::*;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(m, mail_attachment, mail_outbound, mail_submission, mail_acceptance, mail_denial);
    Ok(())
}

#[pyfunction]
fn mail_attachment(file: &Obj<'_>, pattern: &Obj<'_>, maximum: usize) -> PyResult<()> {
    let name = file.getattr("filename")?;
    if !string(&name)
        || name.len()? > 120
        || !pattern.call_method1("fullmatch", (&name,))?.is_truthy()?
        || name.extract::<&str>()?.contains("..")
    {
        return Err(bad("Invalid attachment filename"));
    }
    let mime = match name.extract::<&str>()?.rsplit('.').next().unwrap_or("").to_ascii_lowercase().as_str() {
        "txt" => "text/plain",
        "md" => "text/markdown",
        _ => return Err(bad("Invalid attachment format")),
    };
    if !file.getattr("content_type")?.eq(mime)? {
        return Err(bad("Invalid attachment format"));
    }
    let raw = file.getattr("content")?;
    let size = || bad("Invalid attachment size");
    let bytes = raw.cast::<PyBytes>().map_err(|_| size())?.as_bytes();
    if !(1..=maximum).contains(&bytes.len()) {
        return Err(size());
    }
    if std::str::from_utf8(bytes).is_err() {
        return Err(bad("Invalid UTF-8 attachment"));
    }
    if bytes.iter().any(|b| matches!(*b,0..=8|11|12|14..=31|127)) {
        return Err(bad("Invalid attachment text"));
    }
    Ok(())
}

#[pyfunction]
fn mail_outbound(api: &Obj<'_>, mail: &Obj<'_>) -> PyResult<()> {
    let recipient = mail.getattr("recipient")?;
    if !ascii_token(&recipient, 254) {
        return Err(bad("Invalid recipient address"));
    }
    let kw = record!(api.py(),"addr_spec"=>&recipient);
    let parsed =
        api.get_item("Address")?.call((), Some(&kw)).map_err(|_| bad("Invalid recipient address"))?;
    if !parsed.getattr("domain")?.is_truthy()? || !parsed.getattr("addr_spec")?.eq(&recipient)? {
        return Err(bad("Use one exact recipient address"));
    }
    let subject = mail.getattr("subject")?;
    if !(1..=200).contains(&subject.len()?) || subject.extract::<&str>()?.bytes().any(|b| b < 32 || b == 127)
    {
        return Err(bad("Invalid e-mail subject"));
    }
    let text = mail.getattr("text")?;
    if !nonempty(&text)? || text.extract::<&str>()?.len() > 16_000 {
        return Err(bad("Invalid e-mail text"));
    }
    let reply = mail.getattr("reply_to_message_id")?;
    if !reply.is_none() && !inbox::inbox_id(&reply) {
        return Err(bad("Invalid AgentMail reply message ID"));
    }
    let invalid = || bad("Invalid e-mail attachments");
    let items = mail.getattr("attachments")?;
    let files = items.cast::<PyTuple>().map_err(|_| invalid())?;
    if files.len() > api.get_item("MAX_ATTACHMENTS")?.extract::<usize>()? {
        return Err(invalid());
    }
    let mut budget = api.get_item("MAX_ATTACHMENT_BYTES")?.extract::<usize>()?;
    let mut names = HashSet::with_capacity(files.len());
    let class = api.get_item("OutboundAttachment")?;
    for file in files.iter() {
        if !file.is_instance(&class)?
            || !names.insert(file.getattr("filename")?.call_method0("casefold")?.extract::<String>()?)
        {
            return Err(invalid());
        }
        budget = budget.checked_sub(file.getattr("content")?.len()?).ok_or_else(invalid)?;
    }
    Ok(())
}

#[pyfunction]
fn mail_submission<'p>(mail: &Obj<'p>, quote: &Obj<'p>) -> PyResult<(String, Bound<'p, PyDict>)> {
    let out = record!(mail.py(),"to"=>vec![mail.getattr("recipient")?],"text"=>mail.getattr("text")?);
    let reply = mail.getattr("reply_to_message_id")?;
    let path = if reply.is_none() {
        out.set_item("subject", mail.getattr("subject")?)?;
        "send".to_owned()
    } else {
        out.set_item("reply_all", false)?;
        format!("{}/reply", quote.call1((reply, "@._:+-"))?)
    };
    let files = mail.getattr("attachments")?;
    if files.is_truthy()? {
        let rows =
            files.try_iter()?.map(|file| file?.call_method0("as_payload")).collect::<PyResult<Vec<_>>>()?;
        out.set_item("attachments", rows)?;
    }
    Ok((path, out))
}

#[pyfunction]
fn mail_acceptance<'p>(api: &Obj<'p>, data: &Obj<'p>, reply: &Obj<'p>) -> PyResult<Obj<'p>> {
    let message = get(data, "message_id")?;
    let thread = get(data, "thread_id")?;
    let valid = |id: &Obj<'_>| matches!(id.extract::<&str>(),Ok(v) if (1..=512).contains(&v.len()) && v.bytes().all(|b|b.is_ascii_graphic()));
    if get(data, "error")?.is_truthy()?
        || (data.contains("ok")?
            && !(data.get_item("ok")?.is_instance_of::<PyBool>() && data.get_item("ok")?.is_truthy()?))
        || !valid(&message)
        || !valid(&thread)
        || message.eq(reply)?
    {
        return Err(PyErr::from_value(
            api.get_item("AgentMailSubmissionUncertain")?.call1(("Invalid AgentMail receipt",))?,
        ));
    }
    api.get_item("AgentMailAcceptance")?.call1((message, thread))
}

#[pyfunction]
fn mail_denial(data: &Obj<'_>) -> PyResult<Option<bool>> {
    if !dictionary(data)
        || data.contains("message_id")?
        || !get(data, "code")?.eq("message_rejected")?
        || !get(data, "name")?.eq("MessageRejectedError")?
    {
        return Ok(None);
    }
    let reason = get(data, "message")?;
    Ok(Some(
        string(&reason)
            && reason.call_method0("casefold")?.extract::<&str>()?.contains("suppressed by agentmail"),
    ))
}
