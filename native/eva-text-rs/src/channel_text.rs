//! Preserve the provider envelope until reply origin and command authority are known.
use pyo3::{exceptions::PyRuntimeError, prelude::*};
use pyo3::types::{PyBool, PyDict, PyInt, PyList, PySlice, PyString, PyTuple};

type Obj<'p> = Bound<'p, PyAny>;
type Map<'p> = Bound<'p, PyDict>;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(telegram_updates, m)?)?;
    m.add_function(wrap_pyfunction!(telegram_reply_source, m)?)
}

fn field<'p>(row: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    if let Ok(map) = row.cast::<PyDict>() {
        if let Some(value) = map.get_item(key)? { return Ok(value); }
    }
    Ok(row.py().None().into_bound(row.py()))
}

fn integer(x: &Obj<'_>) -> bool { x.is_exact_instance_of::<PyInt>() }

fn private(chat: &Obj<'_>, sender: &Obj<'_>) -> PyResult<bool> {
    let chat_id = field(chat, "id")?;
    Ok(integer(sender) && sender.gt(0)? && integer(&chat_id)
        && chat_id.eq(sender)? && field(chat, "type")?.eq("private")?)
}

// A reply never transfers authority. Check both ends, including quote ordering.
#[pyfunction]
fn telegram_reply_source<'p>(msg: &Map<'p>, bot_id: &Obj<'p>) -> PyResult<Option<Obj<'p>>> {
    let source = field(msg, "reply_to_message")?;
    if !source.is_instance_of::<PyDict>() || !field(msg, "text")?.is_instance_of::<PyString>() {
        return Ok(None);
    }
    let sender = field(&field(msg, "from")?, "id")?;
    let author = field(&source, "from")?;
    let id = field(&author, "id")?;
    let bot = field(&author, "is_bot")?;
    let number = field(&source, "message_id")?;
    let date = field(&source, "date")?;
    if !private(&field(msg, "chat")?, &sender)? || !private(&field(&source, "chat")?, &sender)?
        || !integer(&id) || !bot.is_instance_of::<PyBool>()
        || !(if bot.is_truthy()? { id.str()?.as_any().eq(bot_id)? } else { id.eq(&sender)? })
        || !integer(&number) || number.le(0)? || number.ge(field(msg, "message_id")?)?
        || !integer(&date) || date.le(0)? || date.gt(field(msg, "date")?)? {
        return Ok(None);
    }
    for key in ["forward_origin", "forward_from", "forward_date", "sender_chat", "via_bot", "external_reply"] {
        if field(msg, key)?.is_truthy()? || field(&source, key)?.is_truthy()? { return Ok(None); }
    }
    Ok(Some(source))
}

fn direct(msg: &Map<'_>, chat: &Obj<'_>, sender: &Obj<'_>, id: &Obj<'_>) -> PyResult<bool> {
    let bot = field(sender, "is_bot")?;
    if !private(chat, id)? || !bot.is_instance_of::<PyBool>() || bot.is_truthy()? { return Ok(false); }
    for (key, _) in msg.iter() {
        if !matches!(key.extract::<&str>(), Ok("message_id" | "date" | "from" | "chat" | "text" |
            "entities" | "message_thread_id" | "is_topic_message" | "has_protected_content" | "link_preview_options")) {
            return Ok(false);
        }
    }
    let Some(raw) = msg.get_item("entities")? else { return Ok(true); };
    let Ok(items) = raw.cast::<PyList>() else { return Ok(false); };
    if items.len() != 1 { return Ok(items.is_empty()); }
    let item = items.get_item(0)?;
    Ok(item.is_instance_of::<PyDict>() && item.len()? == 3 && field(&item, "type")?.eq("bot_command")?
        && field(&item, "offset")?.eq(0)? && field(&item, "length")?.eq(6)?)
}

#[pyfunction]
fn telegram_updates<'p>(result: &Obj<'p>, bot_id: &Obj<'p>) -> PyResult<Bound<'p, PyTuple>> {
    let py = result.py();
    let error = |label: &str| PyRuntimeError::new_err(format!("Telegram {label} is invalid"));
    let items = result.cast::<PyList>().map_err(|_| error("getUpdates result"))?;
    if items.len() > 32 { return Err(error("getUpdates result")); }
    let api = py.import("eva.adapters.connectors.telegram")?;
    let inbound = api.getattr("TelegramInboundMessage")?;
    let dt = api.getattr("datetime")?;
    let utc = api.getattr("UTC")?;
    let one = 1i32.into_pyobject(py)?;
    let mut batch = Vec::with_capacity(items.len());
    for item in items.iter() {
        if !item.is_instance_of::<PyDict>() { return Err(error("update")); }
        let update = field(&item, "update_id")?;
        if !integer(&update) { return Err(error("update identity")); }
        let cb = field(&item, "callback_query")?;
        let callback = cb.is_instance_of::<PyDict>();
        let envelope = if callback { &cb } else { &item };
        let msg = field(envelope, "message")?;
        let chat = field(&msg, "chat")?;
        let sender = field(if callback { &cb } else { &msg }, "from")?;
        let user = field(&sender, "id")?;
        let mut target = field(&chat, "id")?;
        let mut id = field(&msg, "message_id")?;
        let mut date = field(&msg, "date")?;
        if callback {
            let code = field(&cb, "id")?;
            if !code.is_instance_of::<PyString>() { return Err(error("callback_query id")); }
            let code = code.call_method0("strip")?;
            if !code.is_truthy()? { return Err(error("callback_query id")); }
            if !integer(&user) || user.lt(1)? { return Err(error("callback_query sender")); }
            // Inline callbacks don't have a chat. Never match a private sender.
            if !integer(&target) { target = 0i32.into_pyobject(py)?.into_any(); }
            if !integer(&id) || id.lt(1)? { id = one.clone().into_any(); }
            if !integer(&date) || date.lt(0)? {
                date = dt.call_method1("now", (&utc,))?.call_method0("timestamp")?.call_method0("__int__")?;
            }
            let data = field(&cb, "data")?;
            let payload = if data.is_instance_of::<PyString>() { Some(data.get_item(PySlice::new(py, 0, 256, 1))?) } else { None };
            let stamp = dt.call_method1("fromtimestamp", (date, &utc))?;
            batch.push(inbound.call1((update, target.str()?, id, user, stamp, py.None(), code, payload))?);
        } else {
            let msg = msg.cast::<PyDict>().map_err(|_| error("update identity"))?;
            if !integer(&target) || !integer(&user) || !integer(&id) || !integer(&date) || date.lt(0)? {
                return Err(error("message envelope"));
            }
            let plain = direct(msg, &chat, &sender, &user)?;
            let content = api.call_method1("_telegram_content", (msg, bot_id, plain))?;
            let stamp = dt.call_method1("fromtimestamp", (date, &utc))?;
            batch.push(inbound.call1((update, target.str()?, id, user, stamp, content.get_item(0)?, py.None(),
                py.None(), content.get_item(1)?, content.get_item(2)?, content.get_item(3)?))?);
        }
    }
    PyTuple::new(py, batch)
}
