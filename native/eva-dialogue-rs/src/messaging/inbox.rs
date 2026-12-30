use super::*;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(
        m,
        inbox_id,
        inbox_config,
        inbox_plan,
        inbox_command,
        inbox_proof,
        inbox_query,
        inbox_page,
        inbox_summary,
        inbox_message,
        inbox_payload
    );
    Ok(())
}

pub(super) fn identifier(v: &str) -> bool {
    (3..=240).contains(&v.len()) && v.bytes().all(|c| c.is_ascii_alphanumeric() || b"@._:+-".contains(&c))
}

#[pyfunction]
pub(super) fn inbox_id(value: &Obj<'_>) -> bool {
    let Ok(s) = value.extract::<&str>() else { return false };
    if identifier(s) {
        return true;
    }
    if s.len() > 512 {
        return false;
    }
    let Some((user, domain)) =
        s.strip_prefix('<').and_then(|s| s.strip_suffix('>')).and_then(|s| s.split_once('@'))
    else {
        return false;
    };
    !user.is_empty()
        && user.bytes().all(|c| c.is_ascii_alphanumeric() || b"_.+=:-".contains(&c))
        && domain.as_bytes().first().is_some_and(u8::is_ascii_alphanumeric)
        && domain.bytes().all(|c| c.is_ascii_alphanumeric() || b".-".contains(&c))
}

#[pyfunction]
fn inbox_config(config: &Obj<'_>, url: &Obj<'_>) -> PyResult<()> {
    let https = url.getattr("scheme")?.eq("https")?;
    let local = url.getattr("scheme")?.eq("http")?
        && matches!(url.getattr("hostname")?.extract::<&str>(), Ok("127.0.0.1" | "::1" | "localhost"));
    if !url.getattr("netloc")?.is_truthy()? || !(https || local) {
        return Err(bad("AgentMail URL must be HTTPS"));
    }
    if !identifier(&attr(config, "inbox_id")?) {
        return Err(bad("AgentMail inbox ID is invalid"));
    }
    if !(1..=4096).contains(&config.getattr("api_key")?.len()?) {
        return Err(bad("AgentMail API key is invalid"));
    }
    let timeout = config.getattr("request_timeout_seconds")?;
    if timeout.lt(2)? || timeout.gt(30)? {
        return Err(bad("AgentMail timeout is invalid"));
    }
    Ok(())
}

const LIST: &str = "agentmail.list_messages";
const GET: &str = "agentmail.get_message";
const PAGE: &str = "EvaMailInboxPage/v1";
const MESSAGE: &str = "EvaMailMessage/v1";

#[pyfunction]
fn inbox_plan<'p>(call: &Obj<'p>, binding: &str, planner: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = call.py();
    let args = call.getattr("arguments")?;
    let name = call.getattr("name")?;
    let (tool, op, key, out) = match name.extract::<&str>()? {
        "list_email_messages" => {
            if !matches_key(&args, "limit")? {
                return Err(conflict(py, "e-mail list action has wrong fields")?);
            }
            if !limit(&args.get_item("limit")?)? {
                return Err(conflict(py, "e-mail list limit is invalid")?);
            }
            (LIST, "list_messages", "limit", "inbox")
        }
        "read_email_message" => {
            if !matches_key(&args, "message_id")? {
                return Err(conflict(py, "e-mail read action has wrong fields")?);
            }
            if !inbox_id(&args.get_item("message_id")?) {
                return Err(conflict(py, "e-mail message ID is invalid")?);
            }
            (GET, "get_message", "message_id", "message")
        }
        _ => return Err(conflict(py, &format!("unsupported e-mail action {}", name.repr()?))?),
    };
    let receipt = record!(py,"operation"=>op);
    if tool == GET {
        receipt.set_item(key, args.get_item(key)?)?;
    }
    let expected = receipt.copy()?;
    expected.set_item("inbox_id_sha256", binding)?;
    let kwargs = record!(py,"tool_name"=>tool,"arguments"=>record!(py,key=>args.get_item(key)?),
        "expected_proof"=>expected,"receipt_output"=>receipt,"observation_output_key"=>out);
    planner.call((), Some(&kwargs))
}
fn limit(value: &Obj<'_>) -> PyResult<bool> {
    Ok(value.is_exact_instance_of::<PyInt>() && value.ge(1)? && value.le(20)?)
}

#[pyfunction]
fn inbox_command<'p>(client: &Obj<'p>, command: &Obj<'p>) -> PyResult<Obj<'p>> {
    let args = command.getattr("arguments")?;
    match command.getattr("tool_name")?.extract::<&str>()? {
        LIST => {
            if !matches_key(&args, "limit")? {
                return Err(bad("e-mail list command has wrong fields"));
            }
            if !args.get_item("limit")?.is_exact_instance_of::<PyInt>() {
                return Err(bad("e-mail list command limit is invalid"));
            }
            client.call_method("list_messages", (), Some(args.cast::<PyDict>()?))
        }
        GET => {
            if !matches_key(&args, "message_id")? {
                return Err(bad("e-mail read command has wrong fields"));
            }
            let key = args.get_item("message_id")?;
            if !string(&key) {
                return Err(bad("e-mail read command message ID is invalid"));
            }
            client.call_method1("get_message", (key,))
        }
        _ => Err(bad("e-mail tool command is unsupported")),
    }
}

#[pyfunction]
fn inbox_proof<'p>(
    request: &Obj<'p>,
    dispatch: &Obj<'p>,
    inbox: &Obj<'p>,
    proof: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let missing = || fail("e-mail read lacks an observation");
    if dispatch.is_none() || !dispatch.getattr("accepted")?.is_truthy()? {
        return Err(missing());
    }
    let observation = get(&dispatch.getattr("details")?, "observation")?;
    if !dictionary(&observation) {
        return Err(missing());
    }
    let expected = request.getattr("expected_proof")?;
    if !get(&expected, "inbox_id_sha256")?.eq(sha(inbox)?)? {
        return Err(fail("e-mail read is bound to another inbox"));
    }
    let contract = get(&observation, "contract")?;
    let op = get(&expected, "operation")?;
    let valid = match request.getattr("tool_name")?.extract::<&str>()? {
        LIST => contract.eq(PAGE)? && get(&observation, "inbox_id")?.eq(inbox)? && op.eq("list_messages")?,
        GET => {
            let summary = get(&observation, "summary")?;
            contract.eq(MESSAGE)?
                && dictionary(&summary)
                && get(&summary, "message_id")?.eq(get(&expected, "message_id")?)?
                && op.eq("get_message")?
        }
        _ => return Err(bad("e-mail tool command is unsupported")),
    };
    if !valid {
        return Err(fail("e-mail observation differs from the admitted read"));
    }
    let evidence = record!(request.py(),"observation_sha256"=>digest(&observation)?,"observation"=>observation,"source"=>"external_email_read");
    proof.call1(("verified", expected, evidence))
}

#[pyfunction]
fn inbox_query<'p>(count: &Obj<'p>, token: &Obj<'p>) -> PyResult<Bound<'p, PyDict>> {
    if !limit(count)? {
        return Err(bad("AgentMail list limit is outside 1..20"));
    }
    let query = record!(count.py(),"limit"=>count.str()?,"include_spam"=>"false");
    if !token.is_none() {
        if !ascii_token(token, 2048) {
            return Err(bad("AgentMail page token is invalid"));
        }
        query.set_item("page_token", token)?;
    }
    Ok(query)
}
#[pyfunction]
fn inbox_page<'p>(api: &Obj<'p>, inbox: &Obj<'p>, raw: &Obj<'p>, count: usize) -> PyResult<Obj<'p>> {
    let rows = get(raw, "messages")?;
    if !rows.is_instance_of::<PyList>() || rows.len()? > count {
        return Err(fail("AgentMail message page is invalid"));
    }
    let class = api.get_item("MailMessageSummary")?;
    let messages = rows.try_iter()?.map(|row| inbox_summary(&row?, &class)).collect::<PyResult<Vec<_>>>()?;
    let next = get(raw, "next_page_token")?;
    if !next.is_none() && !ascii_token(&next, 2048) {
        return Err(fail("AgentMail next-page token is invalid"));
    }
    api.get_item("MailInboxPage")?.call1((inbox, PyTuple::new(raw.py(), messages)?, next))
}
#[pyfunction]
fn inbox_summary<'p>(raw: &Obj<'p>, class: &Obj<'p>) -> PyResult<Obj<'p>> {
    let invalid = || fail("AgentMail message summary is invalid");
    if !dictionary(raw) {
        return Err(invalid());
    }
    let mut args = Vec::with_capacity(8);
    for key in ["message_id", "thread_id", "timestamp", "from", "to", "subject", "preview", "labels"] {
        let v = get(raw, key)?;
        if matches!(key, "to" | "labels") {
            let fields = v.cast::<PyList>().map_err(|_| invalid())?;
            if !fields.iter().all(|x| string(&x)) {
                return Err(invalid());
            }
            args.push(PyTuple::new(raw.py(), fields.iter())?.into_any());
        } else {
            if !string(&v) {
                return Err(invalid());
            }
            if v.extract::<&str>()?.len() > 20_000 {
                return Err(fail("AgentMail message summary is too large"));
            }
            args.push(v);
        }
    }
    class.call1(PyTuple::new(raw.py(), args)?)
}
#[pyfunction]
fn inbox_message<'p>(api: &Obj<'p>, id: &str, raw: &Obj<'p>) -> PyResult<Obj<'p>> {
    let summary = inbox_summary(raw, &api.get_item("MailMessageSummary")?)?;
    if !summary.getattr("message_id")?.eq(id)? {
        return Err(fail("AgentMail returned another message"));
    }
    let invalid = || fail("AgentMail message content is invalid");
    let field = |k| -> PyResult<Obj<'p>> {
        let v = get(raw, k)?;
        if !v.is_truthy()? {
            return Ok(PyString::new(raw.py(), "").into_any());
        }
        if !string(&v) || v.extract::<&str>()?.len() > 100_000 {
            return Err(invalid());
        }
        Ok(v)
    };
    let files = get(raw, "attachments")?;
    let n = if !files.is_truthy()? { 0 } else { files.cast::<PyList>().map_err(|_| invalid())?.len() };
    if n > 100 {
        return Err(invalid());
    }
    api.get_item("MailMessage")?.call1((summary, field("text")?, field("extracted_text")?, n))
}

fn envelope<'p>(row: &Obj<'p>) -> PyResult<Bound<'p, PyDict>> {
    let out = tagged(row, &["message_id", "thread_id", "timestamp", "sender", "subject", "preview"])?;
    for key in ["labels", "recipients"] {
        let v = row.getattr(key)?;
        out.set_item(key, PyList::new(row.py(), v.cast::<PyTuple>()?.iter())?)?;
    }
    Ok(out)
}

#[pyfunction]
fn inbox_payload<'p>(item: &Obj<'p>, page: bool) -> PyResult<Bound<'p, PyDict>> {
    let out = if page {
        let doc = tagged(item, &["inbox_id", "next_page_token"])?;
        let rows =
            item.getattr("messages")?.try_iter()?.map(|m| envelope(&m?)).collect::<PyResult<Vec<_>>>()?;
        doc.set_item("messages", rows)?;
        doc
    } else {
        let doc = tagged(item, &["attachment_count", "extracted_text", "text"])?;
        doc.set_item("summary", envelope(&item.getattr("summary")?)?)?;
        doc
    };
    out.set_item("contract", if page { PAGE } else { MESSAGE })?;
    Ok(out)
}
