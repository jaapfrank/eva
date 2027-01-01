//! Only authenticated, unambiguous inbound data may produce a durable reply.
use super::*;

pub(super) fn register(m:&Bound<'_,PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(dispatch_inbound,m)?)?;
    m.add_function(wrap_pyfunction!(dispatch_binding,m)?)?;
    m.add_function(wrap_pyfunction!(dispatch_feedback,m)?)?;
    m.add_function(wrap_pyfunction!(dispatch_redact,m)?)?;
    m.add_function(wrap_pyfunction!(dispatch_recipient,m)?)?;
    m.add_function(wrap_pyfunction!(dispatch_message,m)?)?;
    m.add_function(wrap_pyfunction!(dispatch_prepare,m)?)?;
    m.add_function(wrap_pyfunction!(dispatch_restore,m)?)?;
    m.add_function(wrap_pyfunction!(dispatch_saved,m)?)?;
    m.add_function(wrap_pyfunction!(dispatch_current,m)?)?;
    m.add_function(wrap_pyfunction!(dispatch_stop,m)?)?;
    m.add_function(wrap_pyfunction!(dispatch_claim,m)?)?;
    m.add_function(wrap_pyfunction!(dispatch_check_rejection,m)?)?;
    m.add_function(wrap_pyfunction!(dispatch_rebound,m)?)
}

fn chat_id(value:&str) -> bool {
    let n=value.strip_prefix('-').unwrap_or(value);
    value.len() <= 32 && !n.is_empty() && n.bytes().all(|b| b.is_ascii_digit())
}
pub(super) fn timestamp(obj:&Obj<'_>, utc:&Obj<'_>, key:&str, zone:&'static str, seconds:&'static str)->PyResult<()> {
    let time=obj.getattr(key)?;
    if time.getattr("tzinfo")?.is_none() || !time.call_method0("utcoffset")?.eq(utc.call_method1("utcoffset",(&time,))?)? {
        return Err(bad(zone));
    }
    if time.getattr("microsecond")?.is_truthy()? {return Err(bad(seconds));}
    Ok(())
}

#[pyfunction]
fn dispatch_inbound(api:&Obj<'_>, msg:&Obj<'_>) -> PyResult<()> {
    let update=msg.getattr("update_id")?;
    let id=msg.getattr("message_id")?;
    let sender=msg.getattr("sender_id")?;
    if !update.is_exact_instance_of::<PyInt>() || update.lt(0)? || !positive(&id)? || !positive(&sender)? {
        return Err(bad("Telegram ingress identity is invalid"));
    }
    let chat=msg.getattr("chat_id")?;
    if !chat_id(chat.extract()?) {return Err(bad("Telegram ingress chat is invalid"));}
    timestamp(msg,&api.get_item("UTC")?,"occurred_at","Telegram ingress timestamp must be UTC",
              "Telegram ingress timestamp must use whole seconds")?;
    let text=msg.getattr("text")?;
    if !text.is_none() && (!text.call_method0("strip")?.is_truthy()? || text.len()? > 4096) {
        return Err(bad("Telegram ingress text is invalid"));
    }
    let data=msg.getattr("callback_data")?;
    if !data.is_none() && data.len()? > 256 {return Err(bad("Telegram callback data is invalid"));}
    let private=chat.eq(sender.str()?)? && msg.getattr("callback_query_id")?.is_none() && text.is_truthy()?;
    let quote=msg.getattr("reply_context")?;
    if !msg.getattr("print_photo")?.is_none() && (!private || !quote.is_none() || text.extract::<&str>()?.starts_with('/')) {
        return Err(bad("Photo reading requires an independent private request"));
    }
    if !quote.is_none() {
        let invalid=|| bad("Telegram reply context is invalid");
        if !private || !data.is_none() || !quote.is_instance(&api.get_item("ConversationReplyContext")?)? {return Err(invalid());}
        let source=quote.getattr("source_ref")?;
        let n=source.extract::<&str>()?.strip_prefix(&format!("telegram:{chat}:")).filter(|v| digits(v)).ok_or_else(invalid)?;
        if id.le(msg.py().import("builtins")?.call_method1("int",(n,))?)?
            || quote.getattr("occurred_at")?.gt(stamp(msg,"occurred_at")?)?
            || !api.get_item("safe_quotation")?.call1((quote.getattr("text")?,))?.is_truthy()? {return Err(invalid());}
    }
    Ok(())
}

#[pyfunction]
fn dispatch_binding(entry:&Obj<'_>, pattern:&Obj<'_>, uuid:&Obj<'_>) -> PyResult<()> {
    if !positive(&entry.getattr("telegram_user_id")?)? ||
        !pattern.call_method1("fullmatch",(entry.getattr("principal_id")?,))?.is_truthy()? {
        return Err(bad("Telegram principal binding is invalid"));
    }
    let id=entry.getattr("principal_binding_id")?;
    if !id.is_none() {uuid.call1((id,)).map_err(|_| bad("Telegram principal binding ID is invalid"))?;}
    let allowed=entry.getattr("allowed_chat_ids")?;
    if !allowed.is_truthy()? {return Err(bad("Telegram principal binding has no allowed chat"));}
    let chats=allowed.extract::<Vec<String>>()?;
    if !allowed.is_instance_of::<PyTuple>() || chats.windows(2).any(|p| p[0]>=p[1]) || chats.iter().any(|c| !chat_id(c)) {
        return Err(bad("Telegram principal chat binding is invalid"));
    }
    Ok(())
}

#[pyfunction]
pub(crate) fn dispatch_feedback(text:&Obj<'_>) -> PyResult<Option<&'static str>> {
    Ok(match normalized(text)?.trim_matches([' ','.','!',',','…']) {
        "begin hier niet meer over"|"kom hier niet meer op terug"|"dit wil ik niet meer horen"=>Some("mute"),
        "je mag hier weer over beginnen"|"je mag hier weer op terugkomen"=>Some("resume"),
        "hoeft niet meer"|"dat hoeft niet meer"|"is al geregeld"|"al geregeld"|"is al klaar"|"is al gelukt"|
        "al gedaan"|"laat maar"|"laat maar zitten"=>Some("dismiss"),
        "nu niet"|"later"|"liever later"|"vraag het later nog eens"|"straks"|"nu even niet"=>Some("later"),
        _=>None,
    })
}

#[pyfunction]
fn dispatch_redact<'p>(api:&Obj<'p>,text:&Obj<'p>)->PyResult<(&'static str,Obj<'p>)> {
    let label=text.call_method0("strip")?;
    for (kind,key,method) in [("pocket","_POCKET_CONFIRM","match"),("invite","_INVITE_START","fullmatch"),
                              ("secret","_KLUIS_SECRET","match")] {
        if api.get_item(key)?.call_method1(method,(&label,))?.is_truthy()? {
            return Ok((kind,api.get_item(format!("{key}_REDACTED"))?));
        }
    }
    let clean=api.get_item("_INVITE_TOKEN_INLINE")?.call_method1("sub",("inv_[REDACTED]",text))?;
    Ok(("text",api.get_item("_VAULT_FILL_TOKEN_INLINE")?.call_method1("sub",("vlt_[REDACTED]",clean))?))
}

#[pyfunction]
fn dispatch_recipient<'p>(message:&Obj<'p>, bindings:&Obj<'p>, dynamic:&Obj<'p>) -> PyResult<(Option<Obj<'p>>,bool)> {
    let sender=message.getattr("sender_id")?;
    let chat=message.getattr("chat_id")?;
    let principal=bindings.call_method1("resolve_sender",(&sender,))?;
    let granted=bindings.call_method1("resolve",(&sender,&chat))?;
    if !principal.is_none() && !dynamic.is_none() && !principal.eq(dynamic)? {return Ok((None,true));}
    if !granted.is_none() {return Ok((Some(granted),false));}
    Ok((chat.eq(sender.str()?)?.then(||dynamic.clone()),false))
}

#[pyfunction]
fn dispatch_message<'p>(message:&Obj<'p>,owner:&Obj<'p>,feedback:&Obj<'p>) -> PyResult<Bound<'p,PyDict>> {
    let data=PyDict::new(message.py());
    let text=message.getattr("text")?;
    let quote=message.getattr("reply_context")?;
    if !owner.is_none() && !quote.is_none() {
        data.set_item("reply_context_sha256",quote.getattr("context_sha256")?)?;
        if text.is_truthy()? {
            let kind=feedback.call1((&text,))?;
            if !kind.is_none() {
                let response=PyDict::new(message.py());
                response.set_item("source_ref",quote.getattr("source_ref")?)?;
                response.set_item("kind",kind)?;
                data.set_item("private_response",response)?;
            }
        }
    }
    if message.getattr("unresolved_stop_target")?.is_truthy()? {data.set_item("unresolved_stop_target",true)?;}
    for key in ["chat_id","message_id","sender_id","update_id"] {data.set_item(key,message.getattr(key)?)?;}
    data.set_item("kind","telegram_inbound_message")?;
    data.set_item("occurred_at",stamp(message,"occurred_at")?)?;
    data.set_item("principal_id",owner)?;
    data.set_item("text",(!owner.is_none()).then_some(&text))?;
    data.set_item("text_sha256",if text.is_none(){None}else{Some(hash(&text)?)})?;
    Ok(data)
}

fn valid_reply(conversation:&Obj<'_>,id:&Obj<'_>,text:&Obj<'_>,digest:&Obj<'_>,chat:&Obj<'_>,number:&Obj<'_>) -> PyResult<bool> {
    Ok(conversation.eq(format!("telegram:{chat}"))? && id.eq(format!("telegram:{chat}:{number}"))?
        && text.is_instance_of::<PyString>() && text.call_method0("strip")?.is_truthy()? && text.len()? <= 4096
        && digest.eq(hash(text)?)?)
}

#[pyfunction]
fn dispatch_prepare<'p>(job:&Obj<'p>,reply:&Obj<'p>) -> PyResult<Bound<'p,PyDict>> {
    let msg=job.getattr("message")?;
    let text=reply.getattr("text")?;
    let digest=reply.getattr("text_sha256")?;
    if !valid_reply(&reply.getattr("conversation_id")?,&reply.getattr("message_id")?,&text,&digest,
                    &msg.getattr("chat_id")?,&msg.getattr("message_id")?)? {
        return Err(fail("Telegram reply belongs to another ingress"));
    }
    let data=PyDict::new(job.py());
    for key in ["conversation_id","message_id","group_consent_operation","private_binding_id"] {
        let v=reply.getattr(key)?;
        if !v.is_none(){data.set_item(key,v)?;}
    }
    data.set_item("principal_id",job.getattr("principal_id")?)?;
    data.set_item("update_id",msg.getattr("update_id")?)?;
    data.set_item("reply_text",text)?;
    data.set_item("reply_text_sha256",digest)?;
    Ok(data)
}

#[pyfunction]
fn dispatch_restore<'p>(events:&Obj<'p>,class:&Obj<'p>) -> PyResult<Option<Obj<'p>>> {
    let invalid=||fail("Invalid prepared Telegram reply");
    let mut result=None;
    for event in events.try_iter()? {
        let event=event?;
        if !event.getattr("event_type")?.eq("TELEGRAM_REPLY_PREPARED")? {continue;}
        let data=get(&event.getattr("payload")?,"data")?;
        let first=events.get_item(0)?;
        let original=get(&first.getattr("payload")?,"data")?;
        let conv=get(&data,"conversation_id")?;
        let id=get(&data,"message_id")?;
        let text=get(&data,"reply_text")?;
        let digest=get(&data,"reply_text_sha256")?;
        if result.is_some() || !first.getattr("event_type")?.eq("TELEGRAM_INGRESS_ADMITTED")?
            || !get(&data,"principal_id")?.eq(get(&original,"principal_id")?)?
            || !get(&data,"update_id")?.eq(get(&original,"update_id")?)?
            || !valid_reply(&conv,&id,&text,&digest,&get(&original,"chat_id")?,&get(&original,"message_id")?)? {
            return Err(invalid());
        }
        let kwargs=PyDict::new(events.py());
        for key in ["group_consent_operation","private_binding_id"] {
            let v=get(&data,key)?;
            if !v.is_none() && !v.is_instance_of::<PyString>() {return Err(fail("Invalid prepared Telegram binding"));}
            kwargs.set_item(key,v)?;
        }
        result=Some(class.call((conv,id,text,digest),Some(&kwargs))?);
    }
    Ok(result)
}

// A concurrent rejection is idempotent only for the exact same group update.
#[pyfunction]
fn dispatch_check_rejection<'p>(current:&Obj<'p>, events:&Obj<'p>, job:&Obj<'p>,
    data:&Obj<'p>, reply_type:&Obj<'p>, raced:bool) -> PyResult<bool> {
    let status=current.getattr("status")?;
    if status.eq("completed")? && events.len()? > 0 {
        let last=events.get_item(events.len()?-1)?;
        if last.getattr("event_type")?.eq("TELEGRAM_INGRESS_REJECTED_AFTER_ADMISSION")?
            && get(&last.getattr("payload")?,"data")?.eq(data)? {
            return Ok(true);
        }
    }
    if raced {return Err(fail("Telegram admitted rejection changed concurrently"));}
    if status.eq("completed")? {return Err(fail("Telegram admitted update is already completed"));}
    if status.eq("needs_help")? || current.getattr("revision")?.ne(job.getattr("revision")?)? {
        return Err(fail("Telegram admitted rejection revision differs"));
    }
    let phase=current.getattr("phase")?;
    if !job.getattr("message")?.getattr("chat_id")?.extract::<&str>()?.starts_with('-')
        || phase.eq("delivery_claimed")?
        || (!phase.eq("reply_prepared")? && dispatch_restore(events,reply_type)?.is_some()) {
        return Err(fail("Telegram update cannot be rejected before delivery"));
    }
    Ok(false)
}

#[pyfunction]
fn dispatch_rebound(events:&Obj<'_>) -> PyResult<&'static str> {
    for index in (0..events.len()?).rev() {
        let kind=events.get_item(index)?.getattr("event_type")?;
        return match kind.extract::<&str>()? {
            "RECOVERY_FAILED" => continue,
            "TELEGRAM_INGRESS_REJECTED_AFTER_ADMISSION"|"TELEGRAM_REPLY_DELIVERED"|"TELEGRAM_EFFECT_UNCERTAIN"|
            "TELEGRAM_DELIVERY_AMBIGUOUS"|"RECOVERY_NEEDS_HELP" => Ok("terminal"),
            "TELEGRAM_COMMAND_CLAIMED"|"TELEGRAM_DELIVERY_CLAIMED" => Ok("uncertain"),
            "TELEGRAM_RECIPIENT_CHECK_DEFERRED"|"TELEGRAM_DELIVERY_RATE_LIMITED"|"TELEGRAM_REPLY_PREPARED"|
            "TELEGRAM_INGRESS_ADMITTED" => Ok("retire"),
            _ => Err(fail("Telegram recipient change cannot be resolved")),
        };
    }
    Err(fail("Telegram recipient change cannot be resolved"))
}

// Save a substitute for one-shot material. No credential, OCR excerpt, or
// callback may be recovered on the next provider poll after a restart.
#[pyfunction]
fn dispatch_saved<'p>(api:&Obj<'p>,message:&Obj<'p>,reply:&Obj<'p>,audience:&Obj<'p>,bindings:&Obj<'p>) -> PyResult<(Obj<'p>,Option<Obj<'p>>)> {
    let py=reply.py();
    let mut callback=None;
    let original=reply.getattr("text")?;
    let text=if !message.getattr("print_photo")?.is_none() {
        PyString::new(py,"De tekst van je foto is na de herstart weg. Stuur de uitsnede nog eens.").into_any()
    } else if reply.getattr("ephemeral")?.is_truthy()? {
        callback=Some(reply.getattr("on_delivered")?);
        PyString::new(py,"Vraag je privéoverzicht na de herstart nog eens op.").into_any()
    } else {
        let clean=api.get_item("_INVITE_TOKEN_INLINE")?.call_method1("sub",("inv_[REDACTED]",&original))?;
        api.get_item("_VAULT_FILL_TOKEN_INLINE")?.call_method1("sub",("vlt_[REDACTED]",clean))?
    };
    let mut saved=if original.eq(&text)? && reply.getattr("on_delivered")?.is_none() {reply.clone()}
        else {api.get_item("TelegramCoreReply")?.call1((reply.getattr("conversation_id")?,reply.getattr("message_id")?,&text,hash(&text)?))?};
    let sender=message.getattr("sender_id")?;
    let chat=message.getattr("chat_id")?;
    let kwargs=PyDict::new(py);
    if audience.getattr("kind")?.eq("telegram_group")? && !audience.getattr("consent_ref")?.is_none() {
        kwargs.set_item("group_consent_operation",audience.getattr("consent_ref")?.getattr("operation_id")?)?;
    } else if chat.eq(sender.str()?)? {
        let binding=bindings.call_method1("resolve_binding_id",(sender,chat))?;
        kwargs.set_item("private_binding_id",if binding.is_none() {None} else {Some(binding.str()?)})?;
    }
    if !kwargs.is_empty() {saved=api.get_item("replace")?.call((saved,),Some(&kwargs))?;}
    Ok((saved,callback))
}

#[pyfunction]
fn dispatch_current(message:&Obj<'_>,principal:&Obj<'_>,admitted:&Obj<'_>,live:&Obj<'_>,resolved:&Obj<'_>,reply:&Obj<'_>)->PyResult<bool>{
    if resolved.get_item(1)?.is_truthy()? || !resolved.get_item(0)?.eq(principal)? {return Ok(false);}
    let sender=message.getattr("sender_id")?;
    let chat=message.getattr("chat_id")?;
    let route=(&sender,&chat);
    if !admitted.call_method1("resolve",route)?.eq(live.call_method1("resolve",route)?)? {return Ok(false);}
    let binding=live.call_method1("resolve_binding_id",route)?;
    if !binding.eq(admitted.call_method1("resolve_binding_id",route)?)? {return Ok(false);}
    if reply.is_none() {return Ok(true);}
    let expected=reply.getattr("private_binding_id")?;
    if binding.is_none() {Ok(expected.is_none())} else {expected.eq(binding.str()?)}
}

#[pyfunction]
fn dispatch_stop(current:&Obj<'_>,msg:&Obj<'_>,commands:&Obj<'_>)->PyResult<bool>{
    let chat=current.getattr("chat_id")?;
    let quote=msg.getattr("reply_context")?;
    let text=msg.getattr("text")?;
    Ok(msg.getattr("update_id")?.gt(current.getattr("update_id")?)?
        && msg.getattr("sender_id")?.eq(current.getattr("sender_id")?)?
        && msg.getattr("chat_id")?.eq(&chat)?
        && (quote.is_none() || quote.getattr("source_ref")?.eq(format!("telegram:{chat}:{}",current.getattr("message_id")?))?)
        && !msg.getattr("unresolved_stop_target")?.is_truthy()? && !text.is_none()
        && commands.contains(text.call_method0("strip")?.call_method0("casefold")?)?)
}

#[pyfunction]
fn dispatch_claim(current:&Obj<'_>,job:&Obj<'_>,now:&Obj<'_>,rate_limit:&Obj<'_>)->PyResult<&'static str>{
    if matches!(current.getattr("status")?.extract::<&str>()?,"completed"|"needs_help") {return Ok("skip");}
    let phase=current.getattr("phase")?;
    let deadline=current.getattr("deadline")?;
    let pending=!deadline.is_none() && deadline.gt(now)?;
    if phase.eq("delivery_claimed")? {return Ok(if pending {"skip"}else{"ambiguous"});}
    if !phase.eq("reply_prepared")? || job.getattr("reply")?.is_none() {
        return Err(fail("Telegram reply is not prepared for delivery"));
    }
    if pending {
        let seconds=deadline.sub(now)?.call_method0("total_seconds")?.extract::<f64>()?.ceil() as i64;
        return Err(PyErr::from_value(rate_limit.call1((seconds,))?));
    }
    if !current.getattr("revision")?.eq(job.getattr("revision")?)? {return Ok("skip");}
    Ok("claim")
}
