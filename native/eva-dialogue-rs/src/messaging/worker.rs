//! Telegram ingress state machine. Only fresh unsent claims can be released.
//! A provider refusal can retry the identical saved private reply, never a turn.
use super::*;
use pyo3::exceptions::{PyException, PyPermissionError};
use std::collections::HashMap;
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(m, telegram_process, telegram_claim);
    Ok(())
}
fn optional<'p>(object: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    let py = object.py();
    py.import("builtins")?.call_method1("getattr", (object, key, py.None()))
}
fn yes(value: &Obj<'_>) -> PyResult<bool> {
    Ok(value.is_instance_of::<PyBool>() && value.is_truthy()?)
}
fn private(msg: &Obj<'_>) -> PyResult<bool> {
    msg.getattr("chat_id")?.eq(msg.getattr("sender_id")?.str()?)
}
fn group(msg: &Obj<'_>) -> PyResult<bool> {
    Ok(msg.getattr("chat_id")?.extract::<&str>()?.starts_with('-'))
}

struct Ingress<'p> {
    api: Obj<'p>,
    native: Obj<'p>,
    host: Obj<'p>,
    store: Obj<'p>,
    provider: Obj<'p>,
    delays: HashMap<String, u64>,
}
struct Turn<'p> {
    msg: Obj<'p>,
    principal: Obj<'p>,
    bindings: Obj<'p>,
    job: Obj<'p>,
    audience: Obj<'p>,
    reply: Obj<'p>,
    pairing: bool,
    kind: String,
    command: String,
}
impl<'p> Ingress<'p> {
    fn now(&self) -> PyResult<Obj<'p>> {
        self.host.call_method0("_now")
    }
    fn stamp(&self) -> PyResult<Bound<'p, PyDict>> {
        Ok(record!(self.host.py(),"now"=>self.now()?))
    }
    fn reject(&self, msg: &Obj<'p>, reason: &str) -> PyResult<()> {
        self.store.call_method("reject", (msg,), Some(&record!(msg.py(),"reason"=>reason)))?;
        Ok(())
    }
    fn unauthorized(&self, msg: &Obj<'p>) -> PyResult<Option<Turn<'p>>> {
        self.reject(msg, "sender_or_chat_not_authorized")?;
        Ok(None)
    }
    fn callback(&self, msg: &Obj<'p>, callback: &Obj<'p>) -> PyResult<()> {
        let py = msg.py();
        let seen = optional(&self.store, "callback_handled")?;
        if seen.is_callable() && yes(&seen.call1((msg,))?)? {
            return Ok(());
        }
        let owner = self.host.call_method1("_resolve_principal", (msg,))?;
        let principal = owner.get_item(0)?;
        let answer = optional(&self.provider, "answer_callback_query")?;
        let clear = optional(&self.provider, "clear_inline_keyboard")?;
        if owner.get_item(1)?.is_truthy()? || principal.is_none() || !private(msg)? {
            self.reject(msg, "callback_not_authorized")?;
            if answer.is_callable() {
                answer.call1((callback, "Niet toegestaan."))?;
            }
            return Ok(());
        }
        let handler = self.host.getattr("_callback_handler")?;
        let mut ack = String::from("Opgeslagen.");
        let mut ok = false;
        if !handler.is_none() {
            match handler.call1((principal, msg)) {
                Ok(result) => {
                    if result.is_truthy()? {
                        ack = result.extract::<String>().unwrap_or_else(|_| "Actie mislukt.".into());
                    }
                    let low = ack.to_lowercase();
                    ok = !["niet gevonden", "toegestaan", "mislukt", "onbekende", "ongeldig"]
                        .iter()
                        .any(|w| low.contains(*w));
                }
                Err(e) if e.is_instance_of::<PyException>(py) => ack = "Actie mislukt.".into(),
                Err(e) => return Err(e),
            }
        }
        // Persist completion before provider acknowledgement. A failed
        // keyboard update cannot cause the action to run a second time.
        self.reject(msg, "callback_query_handled")?;
        if answer.is_callable() {
            answer.call1((callback, ack))?;
        }
        if clear.is_callable() && ok {
            clear.call1((msg.getattr("chat_id")?, msg.getattr("message_id")?))?;
        }
        Ok(())
    }
    fn admit(&self, raw: &Obj<'p>) -> PyResult<Option<Turn<'p>>> {
        let py = raw.py();
        let text = raw.getattr("text")?;
        if text.is_none() {
            self.reject(raw, "unsupported_non_text_message")?;
            return Ok(None);
        }
        let scrubbed = self.native.call_method1("dispatch_redact", (&self.api, &text))?;
        let kind = scrubbed.get_item(0)?.extract::<String>()?;
        let clean = scrubbed.get_item(1)?;
        let command = clean.call_method0("strip")?.extract::<String>()?;
        let msg = if clean.eq(text)? {
            raw.clone()
        } else {
            self.api.get_item("replace")?.call((raw,), Some(&record!(py,"text"=>clean)))?
        };
        let sender = msg.getattr("sender_id")?;
        let chat = msg.getattr("chat_id")?;
        let owner = self.host.call_method1("_resolve_principal", (&msg,))?;
        let mut principal = owner.get_item(0)?;
        let personal = private(&msg)?;
        if owner.get_item(1)?.is_truthy()?
            || (kind == "pocket"
                && (!personal
                    || self
                        .host
                        .getattr("_bindings")?
                        .call_method1("resolve_binding_id", (&sender, &chat))?
                        .is_none()))
        {
            return self.unauthorized(&msg);
        }
        let directory = self.host.getattr("_person_directory")?;
        let mut pairing = false;
        let mut reply = py.None().into_bound(py);
        if kind == "invite" && !directory.is_none() && personal {
            let redeemed = directory.call_method("try_redeem_invite", (raw,), Some(&self.stamp()?))?;
            if !redeemed.is_none() {
                principal = redeemed.get_item(0)?;
                let updated = redeemed.get_item(2)?;
                if !updated.is_none() {
                    self.host.setattr("_bindings", updated)?;
                }
                reply = self.host.call_method1("_local_reply", (&msg, redeemed.get_item(1)?))?;
            } else if principal.is_none() {
                return self.unauthorized(&msg);
            } else {
                reply = self.host.call_method1(
                    "_local_reply",
                    (&msg, "Deze uitnodigingslink is ongeldig, verlopen of al gebruikt."),
                )?;
            }
        } else if principal.is_none() {
            let pair = self.host.getattr("_pairing")?;
            if pair.is_none() || command != "/link" {
                return self.unauthorized(&msg);
            }
            let kw = tagged(&msg, &["update_id", "sender_id", "chat_id"])?;
            kw.set_item("now", self.now()?)?;
            let welcome = pair.call_method("begin", (), Some(&kw))?;
            if welcome.is_none() {
                return self.unauthorized(&msg);
            }
            pairing = true;
            principal = PyString::new(py, &format!("pairing:{sender}")).into_any();
            reply = self.host.call_method1("_local_reply", (&msg, welcome))?;
        }
        let kw = record!(py,"principal_id"=>&principal);
        let audience = self.api.get_item("MemoryAudience")?.call_method("private_person", (), Some(&kw))?;
        let bindings = self.host.getattr("_bindings")?;
        let grant = if personal && !pairing {
            Some(bindings.call_method1("private_grant", (sender,))?)
        } else {
            None
        };
        kw.set_item("private_grant", grant)?;
        let job = self.store.call_method("admit", (&msg,), Some(&kw))?;
        if job.is_none() {
            return Ok(None);
        }
        Ok(Some(Turn { msg, principal, bindings, job, audience, reply, pairing, kind, command }))
    }
    fn claim_command(&self, t: &mut Turn<'p>) -> PyResult<bool> {
        if t.job.getattr("phase")?.eq("command_claimed")? {
            let deadline = t.job.getattr("command_deadline")?;
            if !deadline.is_none() && deadline.gt(self.now()?)? {
                return Ok(false);
            }
            t.reply=self.host.call_method1("_local_reply",(&t.msg,"Ik kan niet controleren of de wijziging is gelukt. Ik voer de opdracht niet opnieuw uit. Controleer de huidige instelling."))?;
        } else if t.reply.is_none() && !self.host.getattr("_person_directory")?.is_none() && private(&t.msg)?
        {
            let prefix = t
                .command
                .split_whitespace()
                .next()
                .unwrap_or("")
                .split('@')
                .next()
                .unwrap_or("")
                .to_lowercase();
            if self.api.get_item("_DIRECTORY_MUTATIONS")?.contains(prefix)? {
                let claim = optional(&self.store, "claim_command")?;
                if claim.is_callable() {
                    t.job = claim.call((&t.job,), Some(&self.stamp()?))?;
                    if !t.job.is_instance(&self.api.get_item("TelegramIngressJob")?)? {
                        return Err(fail("Telegram command admission is unavailable"));
                    }
                }
            }
        }
        Ok(true)
    }
    fn respond(&self, t: &mut Turn<'p>, raw: &Obj<'p>) -> PyResult<Option<Obj<'p>>> {
        let py = raw.py();
        let msg = &t.msg;
        let owner = &t.principal;
        if group(msg)? {
            let reference = self.host.call_method1("_group_reference", (msg, owner))?;
            if reference.is_none() {
                let kw = self.stamp()?;
                kw.set_item("reason", "group_consent_required")?;
                self.store.call_method("reject_admitted", (&t.job,), Some(&kw))?;
                return Ok(None);
            }
            let kw = record!(py,"principal_id"=>owner,"group_chat_id"=>msg.getattr("chat_id")?,"consent_ref"=>reference);
            t.audience = self.api.get_item("MemoryAudience")?.call_method("telegram_group", (), Some(&kw))?;
        }
        let personal = t.audience.getattr("kind")?.eq("private_person")?;
        if t.reply.is_none() && personal {
            t.reply = super::controls::command(&self.api, &self.host, raw, msg, &t.command, &t.bindings)?;
        }
        if !msg.getattr("print_photo")?.is_none() {
            let read = optional(&self.provider, "read_print")?;
            let text = if read.is_callable() {
                read.call1((msg,))?.str()?.to_string()
            } else {
                "Plak de tekst van de foto hier, dan kijk ik mee.".into()
            };
            t.reply = self.host.call_method1("_local_reply", (msg, text))?;
        } else if t.kind == "pocket" {
            t.reply = super::controls::pocket(&self.host, raw, owner)?;
        }
        if t.reply.is_none() && msg.getattr("unresolved_stop_target")?.is_truthy()? {
            t.reply = self.host.call_method1(
                "_local_reply",
                (msg, "Welke opdracht wil je stoppen? Ik kan dit bericht niet aan één taak koppelen."),
            )?;
        }
        let kw = record!(py,"principal_id"=>owner);
        if t.reply.is_none() {
            t.reply = self.host.call_method("_private_group_consent_reply", (msg,), Some(&kw))?;
        }
        kw.set_item("audience", &t.audience)?;
        if t.reply.is_none() {
            t.reply = super::controls::delegated(&self.api, &self.host, msg, owner, &t.audience)?;
        }
        if !t.reply.is_none() {
            return Ok(Some(py.None().into_bound(py)));
        }
        let reader = self.host.getattr("_pending_vault_marker_reader")?;
        let marker =
            if !reader.is_none() && personal { reader.call0()? } else { PyString::new(py, "").into_any() };
        t.reply = self.host.call_method("_core_reply_with_optional_draft", (msg,), Some(&kw))?;
        Ok(Some(marker))
    }
    fn linked_text(&self, t: &Turn<'p>, marker: &Obj<'p>) -> PyResult<Obj<'p>> {
        let text = t.reply.getattr("text")?;
        if marker.is_none() || !t.audience.getattr("kind")?.eq("private_person")? {
            return Ok(text);
        }
        let link = self.host.getattr("_pending_vault_link_provider")?;
        if link.is_none() {
            return Ok(text);
        }
        let generate = || -> PyResult<Option<Obj<'p>>> {
            let bound = optional(&t.reply, "vault_request_id")?;
            let key = if bound.is_truthy()? {
                PyString::new(text.py(), &format!("bound:{bound}")).into_any()
            } else {
                marker.clone()
            };
            let value = link.call1((&t.principal, key))?;
            if value.is_truthy()? {
                let suffix = format!(
                    "\n\n🔐 Vul de gegevens veilig in via deze eenmalige thuislink (10 min geldig):\n{value}"
                );
                if text.len()? + suffix.chars().count() <= 4096 {
                    return Ok(Some(text.add(suffix)?));
                }
            }
            Ok(None)
        };
        match generate() {
            Ok(Some(v)) => Ok(v),
            Ok(None) => Ok(text),
            Err(e) if e.is_instance_of::<PyException>(text.py()) => Ok(text),
            Err(e) => Err(e),
        }
    }
    fn deliver(&mut self, mut t: Turn<'p>, raw: &Obj<'p>) -> PyResult<Option<&'static str>> {
        let py = raw.py();
        let chat = attr(&t.msg, "chat_id")?;
        let mut elapsed = None;
        let mut usage = None;
        let mut current_text = None;
        let mut callback = py.None().into_bound(py);
        if t.job.getattr("reply")?.is_none() {
            let clock = self.api.get_item("monotonic")?;
            let start = clock.call0()?.extract::<f64>()?;
            if !self.claim_command(&mut t)? {
                self.delays.insert(chat, 3);
                return Ok(None);
            }
            let marker = match self.respond(&mut t, raw) {
                Ok(Some(m)) => m,
                Ok(None) => return Ok(None),
                Err(e) if e.is_instance_of::<PyException>(py) => {
                    if t.job.getattr("phase")?.eq("command_claimed")? {
                        self.delays.insert(chat, 3);
                        return Ok(None);
                    }
                    self.store.call_method("fail_processing", (&t.job, e.value(py)), Some(&self.stamp()?))?;
                    return Ok(Some("processing_failed"));
                }
                Err(e) => return Err(e),
            };
            elapsed = Some((clock.call0()?.extract::<f64>()? - start) * 1000.0);
            usage = Some(optional(&t.reply, "model_usage")?);
            current_text = Some(self.linked_text(&t, &marker)?);
            let saved = self
                .native
                .call_method1("dispatch_saved", (&self.api, &t.msg, &t.reply, &t.audience, &t.bindings))?;
            callback = saved.get_item(1)?;
            t.job = self.store.call_method(
                "prepare_reply",
                (&t.job, saved.get_item(0)?),
                Some(&self.stamp()?),
            )?;
        }
        let limited = self.api.get_item("TelegramProviderRateLimited")?;
        let claimed =
            match self.host.call_method1("_claim_current_reply", (&t.job, &t.msg, &t.bindings, t.pairing)) {
                Ok(claimed) => claimed,
                Err(e) if e.value(py).is_instance(&limited)? => {
                    self.delays.insert(chat, e.value(py).getattr("retry_after_seconds")?.extract()?);
                    return Ok(None);
                }
                Err(e) => return Err(e),
            };
        if claimed.is_none() {
            return Ok(None);
        }
        let reply = claimed.getattr("reply")?;
        let text = match current_text {
            Some(data) => data,
            None if !reply.is_none() => reply.getattr("text")?,
            None => PyString::new(py, "").into_any(),
        };
        let plain = private(&t.msg)?
            && !t.command.is_empty()
            && !t.command.starts_with('/')
            && !matches!(t.kind.as_str(), "pocket" | "invite")
            && t.msg.getattr("print_photo")?.is_none();
        let receipt = match self.provider.call_method1("send_reply", (&t.msg, &text)) {
            Ok(receipt) => receipt,
            Err(e) if e.is_instance_of::<PyException>(py) => {
                let defer = optional(&self.store, "defer_delivery")?;
                let error = e.value(py);
                if error.is_instance(&limited)?
                    && defer.is_callable()
                    && plain
                    && callback.is_none()
                    && !reply.is_none()
                    && reply.getattr("text")?.eq(text)?
                {
                    defer.call((&claimed, error), Some(&self.stamp()?))?;
                    self.delays.insert(chat, error.getattr("retry_after_seconds")?.extract()?);
                    return Ok(None);
                }
                self.store.call_method("mark_delivery_ambiguous", (&claimed, error), Some(&self.stamp()?))?;
                return Ok(Some("delivery_ambiguous"));
            }
            Err(e) => return Err(e),
        };
        self.store.call_method("acknowledge_delivery", (&claimed, &receipt), Some(&self.stamp()?))?;
        self.host.call_method1("_after_delivery", (claimed, receipt, plain, elapsed, usage, callback))?;
        Ok(None)
    }
}

#[pyfunction]
fn telegram_process<'p>(
    native: &Obj<'p>,
    api: &Obj<'p>,
    host: &Obj<'p>,
    updates: &Obj<'p>,
) -> PyResult<&'static str> {
    let mut batch = Ingress {
        api: api.clone(),
        native: native.clone(),
        host: host.clone(),
        store: host.getattr("_store")?,
        provider: host.getattr("_provider")?,
        delays: HashMap::new(),
    };
    // Only the ordered store can prove a whole batch. A duplicate update ID
    // needs a fresh check after the first copy may have completed.
    let finished = optional(&batch.store, "update_finished")?;
    let prior = if updates.len()? > 1 && batch.store.get_type().hasattr("finished_updates")? {
        batch.store.call_method1("finished_updates", (updates,))?
    } else {
        updates.py().None().into_bound(updates.py())
    };
    for raw in updates.try_iter()? {
        let msg = raw?;
        if !prior.is_none() {
            if prior.contains(msg.getattr("update_id")?)? {
                continue;
            }
        } else if finished.is_callable() && yes(&finished.call1((&msg,))?)? {
            continue;
        }
        let callback = msg.getattr("callback_query_id")?;
        if !batch.delays.is_empty()
            && batch.delays.contains_key(&attr(&msg, "chat_id")?)
            && callback.is_none()
        {
            let text = msg.getattr("text")?;
            if text.is_none()
                || !api
                    .get_item("STOP_COMMANDS")?
                    .contains(text.call_method0("strip")?.call_method0("lower")?)?
            {
                let hold = optional(&batch.store, "hold_offset")?;
                if !hold.is_callable() {
                    break;
                }
                hold.call((msg.getattr("update_id")?,), Some(&batch.stamp()?))?;
                continue;
            }
        }
        let reader = host.getattr("_bindings_reader")?;
        if !reader.is_none() {
            host.setattr("_bindings", reader.call0()?)?;
        }
        if !callback.is_none() {
            batch.callback(&msg, &callback)?;
            continue;
        }
        if let Some(turn) = batch.admit(&msg)? {
            if let Some(status) = batch.deliver(turn, &msg)? {
                return Ok(status);
            }
        }
    }
    if let Some(&seconds) = batch.delays.values().min() {
        return Err(PyErr::from_value(api.get_item("_ReplyDeferred")?.call1((seconds,))?));
    }
    Ok("processed")
}

#[pyfunction]
fn telegram_claim<'p>(
    host: &Obj<'p>,
    job: &Obj<'p>,
    msg: &Obj<'p>,
    bindings: &Obj<'p>,
    pairing: bool,
) -> PyResult<Option<Obj<'p>>> {
    let py = msg.py();
    let multi = group(msg)?;
    let personal = private(msg)? && !pairing;
    let reply = job.getattr("reply")?;
    let owner = job.getattr("principal_id")?;
    let operation =
        if reply.is_none() { py.None().into_bound(py) } else { reply.getattr("group_consent_operation")? };
    let store = host.getattr("_store")?;
    let now = || host.call_method0("_now");
    let authorized = |principal: &Obj<'p>, saved: &Obj<'p>| -> PyResult<bool> {
        let kw = record!(py,"prepared"=>saved);
        host.call_method("_private_recipient_current", (msg, principal, bindings), Some(&kw))?.is_truthy()
    };
    if !job.getattr("phase")?.eq("delivery_claimed")? {
        if multi {
            let live = host.call_method1("_group_reference", (msg, &owner))?;
            if live.is_none() || !live.getattr("operation_id")?.eq(&operation)? {
                store.call_method(
                    "reject_admitted",
                    (job,),
                    Some(&record!(py,"reason"=>"group_consent_required","now"=>now()?)),
                )?;
                return Ok(None);
            }
        }
        if personal && (reply.is_none() || !authorized(&owner, &reply)?) {
            store.call_method(
                "reject",
                (msg,),
                Some(&record!(py,"reason"=>"sender_or_chat_not_authorized")),
            )?;
            return Ok(None);
        }
    }
    let claim = store.call_method("claim_delivery", (job,), Some(&record!(py,"now"=>now()?)))?;
    if claim.is_none() {
        return Ok(None);
    }
    if !multi && !personal {
        return Ok(Some(claim));
    }
    let current = || -> PyResult<bool> {
        let principal = claim.getattr("principal_id")?;
        let prepared = claim.getattr("reply")?;
        if !principal.eq(&owner)? || prepared.is_none() {
            return Ok(false);
        }
        if !multi {
            return authorized(&principal, &prepared);
        }
        let reader = host.getattr("_bindings_reader")?;
        let active = if reader.is_truthy()? { reader.call0()? } else { host.getattr("_bindings")? };
        let resolved =
            host.call_method("_resolve_principal", (msg,), Some(&record!(py,"bindings"=>active)))?;
        let live = host.call_method1("_group_reference", (msg, &principal))?;
        Ok(!resolved.get_item(1)?.is_truthy()?
            && resolved.get_item(0)?.eq(&principal)?
            && !operation.is_none()
            && !live.is_none()
            && live.getattr("principal_id")?.eq(principal)?
            && live.getattr("group_chat_id")?.eq(msg.getattr("chat_id")?)?
            && live.getattr("operation_id")?.eq(&operation)?
            && prepared.getattr("group_consent_operation")?.eq(&operation)?)
    };
    let retry = match current() {
        Ok(true) => return Ok(Some(claim)),
        Ok(false) => None,
        Err(e) if e.is_instance_of::<PyException>(py) => Some(e),
        Err(e) => return Err(e),
    };
    let release = optional(&store, "finish_unsent")?;
    if release.is_callable() {
        release.call((&claim,), Some(&record!(py,"retry"=>retry.is_some(),"now"=>now()?)))?;
    } else if retry.is_none() {
        return Err(PyPermissionError::new_err("Telegram recipient changed before sending"));
    }
    if let Some(e) = retry {
        return Err(e);
    }
    Ok(None)
}
