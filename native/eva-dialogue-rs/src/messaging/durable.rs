//! Historical Telegram grants, pairing data and bounded delivery payloads.
use super::*;
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(
        m,
        telegram_pair_start,
        telegram_pair_confirm,
        telegram_rebound,
        telegram_valid_grant,
        telegram_dynamic,
        telegram_consent_event,
        telegram_read_consent,
        telegram_reference,
        telegram_inline,
        telegram_proactive,
        telegram_document,
        telegram_delivery_claim
    );
    Ok(())
}

#[pyfunction]
fn telegram_valid_grant(grant: &Obj<'_>) -> bool {
    let Ok(value) = grant.extract::<&str>() else { return false };
    if matches!(value, "static:v1" | "dynamic") {
        return true;
    }
    let Some(id) = value.strip_prefix("static:") else { return false };
    id.len() == 36
        && id.bytes().enumerate().all(|(i, b)| {
            if matches!(i, 8 | 13 | 18 | 23) {
                b == b'-'
            } else {
                matches!(b,b'0'..=b'9'|b'a'..=b'f')
            }
        })
}

#[pyfunction]
fn telegram_rebound(
    store: &Obj<'_>,
    events: &Obj<'_>,
    msg: &Obj<'_>,
    principal: &Obj<'_>,
    grant: &Obj<'_>,
) -> PyResult<bool> {
    if !events.is_truthy()? {
        return Ok(false);
    }
    let first = events.get_item(0)?;
    if !first.getattr("event_type")?.eq("TELEGRAM_INGRESS_ADMITTED")? {
        return Ok(false);
    }
    let original = get(&first.getattr("payload")?, "data")?;
    let collision = || fail("Telegram update identity collision");
    if !dictionary(&original) {
        return Err(collision());
    }
    let owner = get(&original, "principal_id")?;
    if !string(&owner) {
        return Err(collision());
    }
    let kw = record!(store.py(),"principal_id"=>&owner);
    let expected = store.call_method("_message_data", (msg,), Some(&kw))?;
    if !original.contains("private_response")? {
        expected.call_method1("pop", ("private_response", store.py().None()))?;
    }
    let stored = get(&original, "private_grant")?;
    if original.contains("private_grant")? {
        if !telegram_valid_grant(&stored) {
            return Err(fail("Invalid stored Telegram private grant"));
        }
        expected.set_item("private_grant", &stored)?;
    }
    if !expected.eq(original)? {
        return Err(collision());
    }
    if owner.eq(principal)? {
        if grant.is_none() || stored.eq(grant)? {
            return Ok(false);
        }
        // Legacy v2 rows can still prove a grant from the saved private reply.
        if stored.is_none() {
            let reply = store.call_method1("_prepared_reply", (first.getattr("thread_id")?, events))?;
            if !reply.is_none() {
                let id = reply.getattr("private_binding_id")?;
                if !id.is_none() && grant.eq(format!("static:{id}"))? {
                    return Ok(false);
                }
            }
        }
    }
    Ok(true)
}
#[pyfunction]
fn telegram_dynamic<'p>(events: &Obj<'p>, uid: &Obj<'p>, class: &Obj<'p>) -> PyResult<Option<Obj<'p>>> {
    if !events.is_truthy()? {
        return Ok(None);
    }
    let data = get(&events.get_item(0)?.getattr("payload")?, "data")?;
    if !dictionary(&data) {
        return Err(fail("Telegram dynamic binding payload is invalid"));
    }
    let principal = get(&data, "principal_id")?;
    let user = get(&data, "telegram_user_id")?;
    if !string(&principal) || !user.is_exact_instance_of::<PyInt>() || !user.eq(uid)? {
        return Err(fail("Telegram dynamic binding data is invalid"));
    }
    Ok(Some(class.call1((uid, principal))?))
}

const FORMAT: &str = "%Y-%m-%dT%H:%M:%SZ";
fn datetime<'p>(api: &Obj<'p>, value: &Obj<'p>) -> PyResult<Obj<'p>> {
    let zone = record!(api.py(),"tzinfo"=>api.get_item("UTC")?);
    api.get_item("datetime")?.call_method1("strptime", (value.str()?, FORMAT))?.call_method(
        "replace",
        (),
        Some(&zone),
    )
}
fn telegram_read_challenge<'p>(api: &Obj<'p>, data: &Obj<'p>, code: &str) -> PyResult<Obj<'p>> {
    let date = get(data, "expires_at")?;
    let user = get(data, "requested_user_id")?;
    let chat = get(data, "requested_chat_id")?;
    if !string(&date) || !user.is_exact_instance_of::<PyInt>() || !string(&chat) {
        return Err(fail("Telegram pairing challenge data is invalid"));
    }
    let expires = datetime(api, &date).map_err(|_| fail("Telegram pairing challenge expiry is invalid"))?;
    api.get_item("TelegramPairingChallenge")?.call1((code, user, chat, expires))
}
fn telegram_matches(data: &Obj<'_>, challenge: &Obj<'_>, update: &Obj<'_>) -> PyResult<bool> {
    for k in ["code_sha256", "requested_chat_id", "requested_user_id"] {
        if !get(data, k)?.eq(challenge.getattr(k)?)? {
            return Ok(false);
        }
    }
    Ok(get(data, "update_id")?.eq(update)?)
}

#[pyfunction]
fn telegram_consent_event<'p>(consent: &Obj<'p>) -> PyResult<Bound<'p, PyDict>> {
    let row = tagged(consent, &["group_chat_id", "principal_id"])?;
    for key in ["expires_at", "granted_at"] {
        row.set_item(key, consent.getattr(key)?.call_method1("strftime", (FORMAT,))?)?;
    }
    Ok(row)
}
#[pyfunction]
fn telegram_read_consent<'p>(api: &Obj<'p>, row: &Obj<'p>) -> PyResult<Obj<'p>> {
    let read = || {
        api.get_item("TelegramGroupConsent")?.call1((
            row.get_item("group_chat_id")?.str()?,
            row.get_item("principal_id")?.str()?,
            datetime(api, &row.get_item("granted_at")?)?,
            datetime(api, &row.get_item("expires_at")?)?,
        ))
    };
    read().map_err(|_| fail("Telegram group consent payload is invalid"))
}
#[pyfunction]
fn telegram_reference<'p>(
    api: &Obj<'p>,
    events: &Obj<'p>,
    principal: &str,
    chat: &str,
    now: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    if !events.is_truthy()? {
        return Err(fail("Telegram group consent timeline is empty"));
    }
    let event = events.get_item(events.len()? - 1)?;
    let data = get(&event.getattr("payload")?, "data")?;
    if !dictionary(&data) {
        return Err(fail("Telegram group consent payload is invalid"));
    }
    let consent = telegram_read_consent(api, &data)?;
    let kw = record!(api.py(),"principal_id"=>principal,"group_chat_id"=>chat,"now"=>now);
    if !consent.call_method("permits", (), Some(&kw))?.is_truthy()? {
        return Ok(None);
    }
    Ok(Some(api.get_item("TelegramGroupConsentReference")?.call1((
        principal,
        chat,
        event.getattr("operation_id")?,
    ))?))
}

fn cut(text: &str, bound: usize) -> &str {
    &text[..text.char_indices().nth(bound).map_or(text.len(), |(i, _)| i)]
}
#[pyfunction]
fn telegram_inline<'p>(
    chat: &str,
    text: &Obj<'p>,
    buttons: &Obj<'p>,
    silent: bool,
) -> PyResult<Bound<'p, PyDict>> {
    if !chat.bytes().all(|b| b.is_ascii_digit()) || !chat.bytes().any(|b| b != b'0') || !nonempty(text)? {
        return Err(bad("Telegram inline message requires a positive private chat_id and text"));
    }
    let py = text.py();
    let keyboard = PyList::empty(py);
    for line in buttons.try_iter()? {
        let row = PyList::empty(py);
        for button in line?.try_iter()? {
            let button = button?;
            if !dictionary(&button)
                || !get(&button, "text")?.is_truthy()?
                || !get(&button, "callback_data")?.is_truthy()?
            {
                continue;
            }
            let out = PyDict::new(py);
            for k in ["text", "callback_data"] {
                out.set_item(k, cut(button.get_item(k)?.str()?.to_str()?, 64))?;
            }
            row.append(out)?;
        }
        if !row.is_empty() {
            keyboard.append(row)?;
        }
    }
    let payload =
        record!(py,"chat_id"=>chat,"text"=>cut(text.extract()?,4096),"disable_notification"=>silent);
    if !keyboard.is_empty() {
        payload.set_item("reply_markup", record!(py,"inline_keyboard"=>keyboard))?;
    }
    Ok(payload)
}

fn destination<'p>(host: &Obj<'p>, expected: &Obj<'p>, file: bool) -> PyResult<Obj<'p>> {
    let configured = host.getattr("_chat_id")?;
    let resolver = host.getattr("_recipient_resolver")?;
    let chat = if resolver.is_none() { configured.clone() } else { resolver.call0()? };
    host.call_method1("_validate_private_chat", (&chat,))?;
    if !configured.is_none() && !configured.eq(&chat)? {
        return Err(fail(if file {
            "saved Telegram destination differs from verified owner"
        } else {
            "configured Telegram recipient differs from verified owner"
        }));
    }
    if !expected.is_none() && !expected.eq(&chat)? {
        return Err(fail("saved Telegram destination differs from verified owner"));
    }
    Ok(chat)
}
fn reply_to(body: &Bound<'_, PyDict>, id: &Obj<'_>) -> PyResult<()> {
    if !id.is_exact_instance_of::<PyInt>() || id.lt(1)? {
        return Err(bad("Telegram reply message identity is invalid"));
    }
    body.set_item("reply_parameters", record!(id.py(),"message_id"=>id,"allow_sending_without_reply"=>false))
}
#[pyfunction]
fn telegram_proactive<'p>(
    host: &Obj<'p>,
    text: &Obj<'p>,
    silent: bool,
    expected: &Obj<'p>,
    reply: &Obj<'p>,
) -> PyResult<Bound<'p, PyDict>> {
    if !nonempty(text)? || text.len()? > 4096 {
        return Err(bad("Telegram proactive text is invalid"));
    }
    let target = destination(host, expected, false)?;
    let out = record!(host.py(),"chat_id"=>target,"disable_notification"=>silent,"text"=>text);
    if !reply.is_none() {
        reply_to(&out, reply)?;
    }
    Ok(out)
}
#[pyfunction]
fn telegram_document<'p>(
    host: &Obj<'p>,
    expected: &Obj<'p>,
    reply: &Obj<'p>,
    caption: &str,
) -> PyResult<Bound<'p, PyDict>> {
    host.call_method1("_validate_private_chat", (expected,))?;
    let target = destination(host, expected, true)?;
    let out = record!(host.py(),"chat_id"=>target,"disable_notification"=>true,"caption"=>caption);
    reply_to(&out, reply)?;
    Ok(out)
}
#[pyfunction]
fn telegram_delivery_claim(job: &Obj<'_>, reference: &Obj<'_>) -> PyResult<()> {
    let reply = job.getattr("reply")?;
    if !job.getattr("phase")?.eq("delivery_claimed")? || reply.is_none() {
        return Err(bad("Telegram reply has no delivery claim"));
    }
    let msg = job.getattr("message")?;
    let chat = msg.getattr("chat_id")?;
    if !chat.eq(msg.getattr("sender_id")?.str()?)? {
        let operation = reply.getattr("group_consent_operation")?;
        if !operation.is_truthy()? {
            return Err(bad("Telegram reply has no group consent operation"));
        }
        reference.call1((job.getattr("principal_id")?, chat, operation))?;
    }
    Ok(())
}

// Pairing persists a hash only. On duplicate admission recover the first
// immutable expiry, never extend the confirmation window after a restart.
fn awaiting(
    api: &Obj<'_>,
    timeline: &Obj<'_>,
    id: &str,
    state: &Obj<'_>,
    challenge: &Obj<'_>,
    update: &Obj<'_>,
    now: &Obj<'_>,
) -> PyResult<()> {
    let py = api.py();
    let deadline = challenge.getattr("expires_at")?;
    if state.getattr("status")?.eq("waiting_for_proof")? {
        if !state.getattr("deadline")?.eq(deadline)? {
            return Err(fail("Telegram pairing challenge expiry collision"));
        }
        return Ok(());
    }
    if !state.getattr("status")?.eq("active")? {
        return Err(fail("Telegram pairing request cannot be resumed"));
    }
    let data = record!(py,"code_sha256"=>challenge.getattr("code_sha256")?,"update_id"=>update);
    let kw = record!(py,"thread_id"=>id,"expected_revision"=>state.getattr("revision")?,"checkpoint_id"=>format!("{id}:awaiting-confirmation"),
        "operation_id"=>state.getattr("operation_id")?,"occurred_at"=>now,"deadline"=>&deadline,"data"=>data,
        "event_type"=>"TELEGRAM_PAIRING_AWAITING_CONFIRMATION","phase"=>"awaiting_confirmation","status"=>"waiting_for_proof");
    if let Err(e) = timeline.call_method("transition", (), Some(&kw)) {
        if !e.value(py).is_instance(&api.get_item("CheckpointConflict")?)? {
            return Err(e);
        }
        let recovered = timeline.call_method1("load", (id,))?;
        if !recovered.getattr("status")?.eq("waiting_for_proof")?
            || !recovered.getattr("deadline")?.eq(deadline)?
        {
            return Err(e);
        }
    }
    Ok(())
}
#[pyfunction]
fn telegram_pair_start<'p>(
    api: &Obj<'p>,
    host: &Obj<'p>,
    challenge: &Obj<'p>,
    update: &Obj<'p>,
    now: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = api.py();
    if !update.is_exact_instance_of::<PyInt>() || update.lt(0)? {
        return Err(bad("Telegram pairing update is invalid"));
    }
    let id = format!("telegram-pairing-request:{}", update.str()?);
    let timeline = host.getattr("_timeline")?;
    let data = tagged(challenge, &["code_sha256", "requested_chat_id", "requested_user_id"])?;
    data.set_item("expires_at", challenge.getattr("expires_at")?.call_method1("strftime", (FORMAT,))?)?;
    data.set_item("update_id", update)?;
    let kw = record!(py,"thread_id"=>&id,"checkpoint_id"=>format!("{id}:requested"),"operation_id"=>&id,"occurred_at"=>now,
        "data"=>data,"event_type"=>"TELEGRAM_PAIRING_REQUESTED","phase"=>"pairing_requested","status"=>"active");
    let (state, selected) = match timeline.call_method("create_thread", (), Some(&kw)) {
        Ok(state) => (state, challenge.clone()),
        Err(e) if e.value(py).is_instance(&api.get_item("CheckpointConflict")?)? => {
            let events = timeline.call_method1("events", (&id,))?;
            let collision = || fail("Telegram pairing request identity collision");
            if !events.is_truthy()?
                || !events.get_item(0)?.getattr("event_type")?.eq("TELEGRAM_PAIRING_REQUESTED")?
            {
                return Err(collision());
            }
            let stored = get(&events.get_item(0)?.getattr("payload")?, "data")?;
            if !dictionary(&stored) {
                return Err(fail("Telegram pairing request payload is invalid"));
            }
            if !telegram_matches(&stored, challenge, update)? {
                return Err(collision());
            }
            (
                timeline.call_method1("load", (&id,))?,
                telegram_read_challenge(api, &stored, &attr(challenge, "code")?)?,
            )
        }
        Err(e) => return Err(e),
    };
    awaiting(api, &timeline, &id, &state, &selected, update, now)?;
    Ok(selected)
}
#[pyfunction]
fn telegram_pair_confirm<'p>(
    api: &Obj<'p>,
    host: &Obj<'p>,
    code: &str,
    user: &Obj<'p>,
    chat: &Obj<'p>,
    now: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = api.py();
    let none = || Ok(py.None().into_bound(py));
    let trusted = host.getattr("_trusted_bindings")?;
    let principal = trusted.call_method1("resolve", (user, chat))?;
    if principal.is_none() {
        return none();
    }
    let thread = host.call_method1("_find_challenge_thread", (code,))?;
    if thread.is_none() {
        return none();
    }
    let timeline = host.getattr("_timeline")?;
    let state = timeline.call_method1("load", (&thread,))?;
    let events = timeline.call_method1("events", (&thread,))?;
    if !events.is_truthy()? {
        return Err(fail("Telegram pairing challenge disappeared"));
    }
    let data = get(&events.get_item(0)?.getattr("payload")?, "data")?;
    if !dictionary(&data) {
        return Err(fail("Telegram pairing challenge payload is invalid"));
    }
    let challenge = telegram_read_challenge(api, &data, code)?;
    if !challenge.getattr("code_sha256")?.eq(get(&data, "code_sha256")?)? {
        return none();
    }
    let requested = challenge.getattr("requested_user_id")?;
    let status = state.getattr("status")?;
    if status.eq("completed")? {
        return host.call_method1("_binding_for", (requested,));
    }
    let kw = record!(py,"user_id"=>user,"chat_id"=>chat,"now"=>now);
    if !status.eq("waiting_for_proof")?
        || !challenge.call_method("may_confirm", (), Some(&kw))?.is_truthy()?
    {
        return none();
    }
    let reader = host.getattr("_bindings_reader")?;
    if !reader.is_none() {
        let live = reader.call0()?;
        if !live.call_method1("resolve", (user, chat))?.eq(&principal)?
            || !live
                .call_method1("resolve_binding_id", (user, chat))?
                .eq(trusted.call_method1("resolve_binding_id", (user, chat))?)?
        {
            return none();
        }
    }
    let binding = api.get_item("TelegramDynamicBinding")?.call1((&requested, &principal))?;
    host.call_method("_create_binding", (&binding,), Some(&record!(py,"now"=>now)))?;
    let data = record!(py,"confirmer_user_id"=>user,"principal_id"=>principal,"requested_user_id"=>requested);
    let kw = record!(py,"thread_id"=>&thread,"expected_revision"=>state.getattr("revision")?,"checkpoint_id"=>format!("{}:confirmed",thread.str()?),
        "operation_id"=>state.getattr("operation_id")?,"occurred_at"=>now,"data"=>data,"event_type"=>"TELEGRAM_PAIRING_CONFIRMED","phase"=>"pairing_confirmed","status"=>"completed");
    if let Err(e) = timeline.call_method("transition", (), Some(&kw)) {
        if !e.value(py).is_instance(&api.get_item("CheckpointConflict")?)?
            || !timeline.call_method1("load", (&thread,))?.getattr("status")?.eq("completed")?
        {
            return Err(e);
        }
    }
    Ok(binding)
}
