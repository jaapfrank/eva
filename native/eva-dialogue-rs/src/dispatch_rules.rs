//! Channel policy and receipt verification. No I/O, retries or cached authority.
use super::Obj;
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyInt, PyList, PyString, PyTuple};
mod fanout;
mod ingress;
pub(crate) use ingress::dispatch_feedback;

pub(super) fn register(m: &Bound<'_,PyModule>) -> PyResult<()> {
    fanout::register(m)?;
    ingress::register(m)?;
    m.add_function(wrap_pyfunction!(dispatch_receipt, m)?)?;
    m.add_function(wrap_pyfunction!(dispatch_proof, m)?)?;
    m.add_function(wrap_pyfunction!(dispatch_private, m)?)?;
    m.add_function(wrap_pyfunction!(dispatch_contact, m)?)?;
    m.add_function(wrap_pyfunction!(dispatch_voice, m)?)?;
    m.add_function(wrap_pyfunction!(dispatch_contacts, m)?)?;
    m.add_function(wrap_pyfunction!(dispatch_payload, m)?)?;
    m.add_function(wrap_pyfunction!(dispatch_reply, m)?)
}

fn fail(msg: &'static str) -> PyErr { PyRuntimeError::new_err(msg) }
fn bad(msg: &'static str) -> PyErr { PyValueError::new_err(msg) }
fn get<'p>(obj: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    if !obj.is_instance_of::<PyDict>() { return Ok(obj.py().None().into_bound(obj.py())); }
    obj.call_method1("get", (key,))
}
fn positive(v: &Obj<'_>) -> PyResult<bool> { Ok(v.is_exact_instance_of::<PyInt>() && v.gt(0)?) }
fn digits(text: &str) -> bool {
    !text.is_empty() && !text.starts_with('0') && text.bytes().all(|b| b.is_ascii_digit())
}

#[pyfunction]
fn dispatch_private(chat: &Obj<'_>) -> PyResult<()> {
    if !matches!(chat.extract::<&str>(), Ok(v) if v.len() <= 16 && digits(v)) {
        return Err(bad("Telegram proactive recipient must be a private user"));
    }
    Ok(())
}

#[pyfunction]
pub(super) fn dispatch_proof(chat: &str, receipt: &Obj<'_>) -> bool {
    receipt.extract::<&str>().ok().is_some_and(|id| id.len() <= 160 &&
        id.strip_prefix(&format!("telegram:{chat}:")).is_some_and(digits))
}

// Never coerce true or floating-point IDs to an authenticated chat or question.
#[pyfunction]
fn dispatch_receipt<'p>(mode: &str, result: &Obj<'p>, chat: &str, text: &Obj<'p>,
                        reply: &Obj<'p>, filename: &Obj<'p>, size: usize) -> PyResult<(String,Option<String>)> {
    let msg = match mode {
        "reply" => "Telegram sendMessage receipt does not prove the exact reply",
        "inline" => "Telegram sendMessage receipt does not match private recipient",
        "document" => "Telegram document receipt does not prove the original delivery",
        "proactive" => "Telegram proactive receipt does not prove the intended private delivery",
        _ => return Err(bad("Unknown Telegram receipt kind")),
    };
    if mode == "document" && !result.is_instance_of::<PyDict>() {
        return Err(fail("Telegram document receipt is invalid"));
    }
    let id = get(result,"message_id")?;
    let target = get(result,"chat")?;
    let user = get(&target,"id")?;
    let kind = get(&target,"type")?;
    let group = mode == "reply" && chat.starts_with('-');
    let valid_chat = if group { kind.eq("group")? || kind.eq("supergroup")? } else { kind.eq("private")? };
    let content = get(result, if mode == "document" {"caption"} else {"text"})?;
    if !positive(&id)? || !user.is_exact_instance_of::<PyInt>() || !user.str()?.as_any().eq(chat)?
        || !valid_chat || !content.eq(text)? { return Err(fail(msg)); }
    if !reply.is_none() {
        let question = get(&get(result,"reply_to_message")?,"message_id")?;
        if !positive(&question)? || !question.eq(reply)? {
            return Err(fail(if mode == "proactive" {
                "Telegram receipt does not prove the original question binding"
            } else {msg}));
        }
    }
    let file = if mode == "document" {
        let doc = get(result,"document")?;
        let bytes = get(&doc,"file_size")?;
        let file = get(&doc,"file_id")?;
        if !get(&doc,"file_name")?.eq(filename)? || !bytes.is_exact_instance_of::<PyInt>()
            || !bytes.eq(size)? || !file.is_instance_of::<PyString>() || !file.is_truthy()? { return Err(fail(msg)); }
        Some(file.extract()?)
    } else {None};
    Ok((format!("telegram:{chat}:{id}"),file))
}

fn normalized(value: &Obj<'_>) -> PyResult<String> {
    PyString::new(value.py()," ").call_method1("join",(value.call_method0("split")?,))?
        .call_method0("casefold")?.extract()
}

#[pyfunction]
fn dispatch_contact(turn: &Obj<'_>, args: &Obj<'_>) -> PyResult<bool> {
    if !args.is_instance_of::<PyDict>() || args.len()? != 3 { return Ok(false); }
    for key in ["contact_ref","text","request_quote"] {
        let v = get(args,key)?;
        if !v.is_instance_of::<PyString>() || !v.call_method0("strip")?.is_truthy()?
            || (key == "text" && v.len()? > 4096) { return Ok(false); }
    }
    let now = turn.getattr("text")?.call_method1("partition",("\n[Eerder in dit lopende spraakgesprek:",))?.get_item(0)?;
    Ok(normalized(&now)?.contains(&normalized(&get(args,"request_quote")?)?))
}

// Only an explicit first-person instruction in this turn can select the
// verified owner bridge from a shared voice session. Names never select it.
#[pyfunction]
fn dispatch_voice(turn: &Obj<'_>) -> PyResult<bool> {
    let line = normalized(&turn.getattr("text")?.call_method1("partition",("\n[Eerder in dit lopende spraakgesprek:",))?.get_item(0)?)?;
    let tokens = line.split(|c:char| !c.is_alphanumeric()).filter(|s| !s.is_empty()).collect::<Vec<_>>();
    let has = |words:&[&str]| tokens.iter().any(|w| words.contains(w));
    Ok(has(&["telegram"]) && has(&["stuur","sturen","verstuur","versturen","zend","zenden","deel","delen"])
        && !has(&["niet","geen","nooit","niemand","behalve","zonder","annuleer","stop"])
        && (tokens.windows(2).any(|p| matches!(p, ["naar"|"aan","mij"]|["mijn","telegram"]|
            ["stuur"|"verstuur"|"zend","me"|"mij"]|["met","mij"])) ||
            tokens.windows(3).any(|p| p == ["mijn","eigen","telegram"])))
}

#[pyfunction]
fn dispatch_contacts<'p>(entries: &Obj<'p>, digest:&Obj<'p>) -> PyResult<Bound<'p,PyDict>> {
    let contacts = PyDict::new(entries.py());
    for entry in entries.try_iter()? {
        let entry = entry?;
        let chat = entry.getattr("telegram_user_id")?.str()?;
        let binding = entry.getattr("principal_binding_id")?;
        if binding.is_none() || !entry.getattr("allowed_chat_ids")?.contains(&chat)? {continue;}
        let identity = PyDict::new(entries.py());
        identity.set_item("chat_id",chat)?;
        identity.set_item("principal_id",entry.getattr("principal_id")?)?;
        identity.set_item("principal_binding_id",binding)?;
        contacts.set_item(format!("telegram-contact:{}",digest.call1((&identity,))?),identity)?;
    }
    Ok(contacts)
}

#[pyfunction]
fn dispatch_payload<'p>(host:&Obj<'p>, message:&Obj<'p>, principal:&Obj<'p>, audience:&Obj<'p>,
                        wire:&Obj<'p>) -> PyResult<(Bound<'p,PyDict>,String,String)> {
    if !audience.getattr("principal_id")?.eq(principal)? {return Err(bad("Telegram turn audience principal differs"));}
    let chat = message.getattr("chat_id")?;
    let group = audience.getattr("kind")?.eq("telegram_group")?;
    if chat.extract::<&str>()?.starts_with('-') != group {return Err(bad("Telegram turn audience differs from chat"));}
    if group && !audience.getattr("group_chat_id")?.eq(&chat)? {return Err(bad("Telegram group audience differs from chat"));}
    let conversation = format!("telegram:{chat}");
    let id = format!("{conversation}:{}",message.getattr("message_id")?);
    let payload = PyDict::new(host.py());
    let local=wire.is_none();
    if local {payload.set_item("audience",audience)?;}
    else {payload.set_item("audience",wire.call1((audience,))?)?;}
    payload.set_item("conversation_id",&conversation)?;
    payload.set_item("message_id",&id)?;
    payload.set_item("installation_id",host.getattr("_installation_id")?)?;
    payload.set_item("tenant_id",host.getattr("_tenant_id")?)?;
    payload.set_item("principal_id",principal)?;
    let text=message.getattr("text")?;
    if local && text.is_none() {payload.set_item("text","")?;} else {payload.set_item("text",text)?;}
    payload.set_item("occurred_at",stamp(message,"occurred_at")?)?;
    let context = message.getattr("reply_context")?;
    if local {payload.set_item("reply_context",context)?;}
    else if context.is_truthy()? {payload.set_item("reply_context",context.call_method0("to_wire")?)?;}
    Ok((payload,conversation,id))
}
fn stamp<'p>(obj:&Obj<'p>,key:&str) -> PyResult<Obj<'p>> {
    obj.getattr(key)?.call_method1("strftime",("%Y-%m-%dT%H:%M:%SZ",))
}
fn hash<'p>(value:&Obj<'p>) -> PyResult<Obj<'p>> {
    value.py().import("hashlib")?.call_method1("sha256",(value.call_method0("encode")?,))?.call_method0("hexdigest")
}
#[pyfunction]
fn dispatch_reply<'p>(decoded:&Obj<'p>, conversation:&str, id:&str, class:&Obj<'p>) -> PyResult<Obj<'p>> {
    let text=get(decoded,"text")?;
    let digest=get(decoded,"text_sha256")?;
    if !get(decoded,"contract")?.eq("EvaInternalGroundedReply/v1")? || !get(decoded,"conversation_id")?.eq(conversation)?
        || !get(decoded,"message_id")?.eq(id)? || !text.is_instance_of::<PyString>() || !digest.is_instance_of::<PyString>() {
        return Err(fail("Living Core conversation reply contract differs"));
    }
    if !text.is_truthy()? || !text.eq(text.call_method0("strip")?)? || !hash(&text)?.eq(&digest)? {
        return Err(fail("Living Core conversation reply content differs"));
    }
    class.call1((conversation,id,text,digest))
}
