//! Telegram control commands run only after durable admission.
use super::*;
use pyo3::exceptions::PyException;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(m, telegram_control_authorized);
    m.add_class::<TelegramDraft>()
}

pub(super) fn command<'p>(
    api: &Obj<'p>,
    host: &Obj<'p>,
    raw: &Obj<'p>,
    msg: &Obj<'p>,
    command: &str,
    admitted: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = api.py();
    let pairing = host.getattr("_pairing")?;
    let found = api.get_item("_LINK_CONFIRM")?.call_method1("fullmatch", (command,))?;
    if !pairing.is_none() && !found.is_none() {
        let sender = msg.getattr("sender_id")?;
        let chat = msg.getattr("chat_id")?;
        let startup = host.getattr("_pairing_bindings")?;
        if !admitted
            .call_method1("resolve", (&sender, &chat))?
            .eq(startup.call_method1("resolve", (&sender, &chat))?)?
            || !admitted
                .call_method1("private_grant", (&sender,))?
                .eq(startup.call_method1("private_grant", (&sender,))?)?
        {
            return host.call_method1(
                "_local_reply",
                (msg, "Je koppeling is gewijzigd. Vraag een nieuwe code aan."),
            );
        }
        let kw = record!(py,"code"=>found.call_method1("group",(1,))?,"sender_id"=>sender,"chat_id"=>chat,"now"=>host.call_method0("_now")?);
        return host.call_method1("_local_reply", (msg, pairing.call_method("confirm", (), Some(&kw))?));
    }
    let directory = host.getattr("_person_directory")?;
    if !directory.is_none()
        && raw.getattr("text")?.extract::<Option<&str>>()?.is_some_and(|s| s.trim_start().starts_with('/'))
    {
        let result = directory.call_method(
            "handle_command",
            (raw,),
            Some(&record!(py,"now"=>host.call_method0("_now")?)),
        )?;
        if !result.is_none() {
            let bindings = result.get_item(1)?;
            if !bindings.is_none() {
                host.setattr("_bindings", bindings)?;
            }
            return host.call_method1("_local_reply", (msg, result.get_item(0)?));
        }
    }
    Ok(py.None().into_bound(py))
}
pub(super) fn pocket<'p>(host: &Obj<'p>, msg: &Obj<'p>, owner: &Obj<'p>) -> PyResult<Obj<'p>> {
    let handler = host.getattr("_pocket_confirmation")?;
    let text = if handler.is_none() {
        "Privé-Pocket bevestigen is nog niet beschikbaar."
    } else {
        match handler.call1((msg, owner)) {
            Err(e) if e.is_instance_of::<PyException>(host.py()) => {
                "De Pocket-bevestiging is tijdelijk niet te controleren."
            }
            Err(e) => return Err(e),
            Ok(v) if v.eq("approved")? => "Dit Pocket-toestel is als privé bevestigd.",
            Ok(v) if v.eq("denied")? => "De Pocket-aanvraag is afgewezen.",
            _ => "Deze Pocket-code is ongeldig, verlopen of al verwerkt. Controleer de status in Pocket.",
        }
    };
    host.call_method1("_local_reply", (msg, text))
}

pub(super) fn delegated<'p>(
    api: &Obj<'p>,
    host: &Obj<'p>,
    msg: &Obj<'p>,
    owner: &Obj<'p>,
    audience: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = api.py();
    let handler = host.getattr("_delegated_work_commands")?;
    let tenant = host.getattr("_tenant_id")?;
    let installation = host.getattr("_installation_id")?;
    let text = msg.getattr("text")?;
    if handler.is_none()
        || tenant.is_none()
        || installation.is_none()
        || text.is_none()
        || !audience.getattr("kind")?.eq("private_person")?
    {
        return Ok(py.None().into_bound(py));
    }
    let chat = msg.getattr("chat_id")?;
    let convo = format!("telegram:{}", chat.str()?);
    let kw = record!(py,"tenant_id"=>tenant,"installation_id"=>installation,"principal_id"=>owner,"conversation_id"=>&convo,
        "message_id"=>format!("{convo}:{}",msg.getattr("message_id")?.str()?),"text"=>text,"reply_context"=>msg.getattr("reply_context")?,
        "occurred_at"=>msg.getattr("occurred_at")?.call_method1("strftime",("%Y-%m-%dT%H:%M:%SZ",))?);
    let turn = api.get_item("ConversationTurn")?.call_method("private", (), Some(&kw))?;
    let binding =
        host.getattr("_bindings")?.call_method1("resolve_binding_id", (msg.getattr("sender_id")?, chat))?;
    let reply = handler.call_method("handle", (turn,), Some(&record!(py,"principal_binding_id"=>binding)))?;
    if reply.is_none() {
        return Ok(reply);
    }
    let usage = py.import("builtins")?.call_method1("getattr", (&reply, "model_usage", py.None()))?;
    api.get_item("TelegramCoreReply")?.call(
        (
            reply.getattr("conversation_id")?,
            reply.getattr("message_id")?,
            reply.getattr("text")?,
            reply.getattr("text_sha256")?,
        ),
        Some(&record!(py,"model_usage"=>usage)),
    )
}
#[pyfunction]
fn telegram_control_authorized(
    api: &Obj<'_>,
    native: &Obj<'_>,
    host: &Obj<'_>,
    active: &Obj<'_>,
    msg: &Obj<'_>,
) -> PyResult<bool> {
    let current = active.get_item(0)?;
    if !native.call_method1("dispatch_stop", (current, msg, api.get_item("STOP_COMMANDS")?))?.is_truthy()? {
        return Ok(false);
    }
    let owner = active.get_item(1)?;
    let audience = active.get_item(2)?;
    if !audience.getattr("kind")?.eq("telegram_group")? {
        return host
            .call_method1("_private_recipient_current", (msg, owner, host.getattr("_bindings")?))?
            .is_truthy();
    }
    let read = host.getattr("_bindings_reader")?;
    let live = if read.is_none() { host.getattr("_bindings")? } else { read.call0()? };
    let resolved =
        host.call_method("_resolve_principal", (msg,), Some(&record!(api.py(),"bindings"=>live)))?;
    Ok(!resolved.get_item(1)?.is_truthy()?
        && resolved.get_item(0)?.eq(&owner)?
        && host.call_method1("_group_reference", (msg, owner))?.eq(audience.getattr("consent_ref")?)?)
}

// Keep at most one future in flight. Once the draft exceeds the Telegram
// bound, discard all following deltas without copying them.
#[pyclass(module = "eva_dialogue_rs")]
struct TelegramDraft {
    host: Py<PyAny>,
    lane: Py<PyAny>,
    send: Py<PyAny>,
    limit_error: Py<PyAny>,
    pending: Option<Py<PyAny>>,
    text: String,
    count: usize,
    last: usize,
    disabled: bool,
}
impl TelegramDraft {
    fn failed(&mut self, py: Python<'_>, error: PyErr) -> PyResult<bool> {
        if !error.is_instance_of::<PyException>(py) {
            return Err(error);
        }
        self.disabled = true;
        if error.value(py).is_instance(self.limit_error.bind(py))? {
            let host = self.host.bind(py);
            let delay = error.value(py).getattr("retry_after_seconds")?.extract::<f64>()?;
            let next = host.call_method0("_draft_clock")?.extract::<f64>()? + delay;
            host.setattr("_next_draft_at", host.getattr("_next_draft_at")?.extract::<f64>()?.max(next))?;
        }
        Ok(false)
    }
    fn settle(&mut self, py: Python<'_>, wait: bool) -> PyResult<bool> {
        if let Some(ref pending) = self.pending {
            if !wait && !pending.bind(py).call_method0("done")?.is_truthy()? {
                return Ok(false);
            }
            let result = pending.bind(py).call_method0("result");
            self.pending = None;
            if let Err(e) = result {
                return self.failed(py, e);
            }
        }
        Ok(!self.disabled)
    }
    fn queue(&mut self, py: Python<'_>, now: f64) -> PyResult<bool> {
        self.host.bind(py).setattr("_next_draft_at", now + 1.0)?;
        let lane = self.lane.bind(py);
        let send = self.send.bind(py);
        let job = if lane.is_none() {
            send.call1((&self.text,))
        } else {
            lane.call_method1("submit", (send, &self.text))
        };
        match job {
            Ok(future) => {
                if !lane.is_none() {
                    self.pending = Some(future.unbind());
                }
                self.last = self.count;
                Ok(true)
            }
            Err(e) => self.failed(py, e),
        }
    }
}
#[pymethods]
impl TelegramDraft {
    #[new]
    fn new(host: Py<PyAny>, lane: Py<PyAny>, send: Py<PyAny>, limit_error: Py<PyAny>) -> Self {
        Self {
            host,
            lane,
            send,
            limit_error,
            pending: None,
            text: String::new(),
            count: 0,
            last: 0,
            disabled: false,
        }
    }
    fn begin(&mut self, py: Python<'_>, now: f64) -> PyResult<bool> {
        self.queue(py, now)
    }
    fn finish(&mut self, py: Python<'_>) -> PyResult<()> {
        self.settle(py, true)?;
        Ok(())
    }
    fn __call__(&mut self, py: Python<'_>, delta: &str) -> PyResult<()> {
        if self.disabled {
            return Ok(());
        }
        for c in delta.chars() {
            if self.count == 4096 {
                self.disabled = true;
                self.text.clear();
                return Ok(());
            }
            self.text.push(c);
            self.count += 1;
        }
        if (self.last > 0 && self.count - self.last < 256) || self.text.trim().is_empty() {
            return Ok(());
        }
        let host = self.host.bind(py);
        let now = host.call_method0("_draft_clock")?.extract::<f64>()?;
        if now >= host.getattr("_next_draft_at")?.extract::<f64>()? && self.settle(py, false)? {
            self.queue(py, now)?;
        }
        Ok(())
    }
}
