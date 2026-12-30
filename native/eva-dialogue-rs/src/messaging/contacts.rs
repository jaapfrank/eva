//! Telegram contacts. Never grant authority from a profile label or model
//! argument. Resolve the trusted recipient again inside the send callback.
use super::*;
use pyo3::exceptions::{PyException, PyOSError};
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(m, contact_caller, contact_filter, contact_execute, contact_recipient);
    Ok(())
}
fn shared(api: &Obj<'_>, turn: &Obj<'_>) -> PyResult<bool> {
    api.get_item("_shared_voice")?.call1((turn,))?.is_truthy()
}
fn settings(py: Python<'_>) -> PyResult<Obj<'_>> {
    py.import("eva.application.household_head_settings")?.call_method0("HouseholdHeadSettings")
}
fn optional<'p>(obj: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    obj.py().import("builtins")?.call_method1("getattr", (obj, key, obj.py().None()))
}
fn label(v: &Obj<'_>) -> PyResult<String> {
    Ok(if v.is_truthy()? { v.str()?.to_string() } else { String::new() })
}
fn family(host: &Obj<'_>, turn: &Obj<'_>) -> PyResult<(String, String)> {
    let py = host.py();
    let pid = label(&turn.getattr("principal_id")?)?.trim().to_owned();
    let conversation = attr(turn, "conversation_id")?;
    let mut matched = None;
    for b in host.call_method0("bindings_loader")?.getattr("_by_user")?.call_method0("values")?.try_iter()? {
        let b = b?;
        if b.getattr("principal_id")?.eq(&pid)? {
            let uid = b.getattr("telegram_user_id")?.str()?.to_string();
            if b.getattr("allowed_chat_ids")?.contains(&uid)? {
                matched = Some(uid);
                break;
            }
        }
    }
    let Some(uid) = matched else {
        return Err(conflict(py, "Telegram contact requires a verified binding")?);
    };
    if conversation != format!("telegram:{uid}") && conversation != format!("voice:room:{pid}") {
        return Err(conflict(py, "Telegram contact channel differs")?);
    }
    let hh = settings(py)?;
    if !hh.getattr("state_file")?.call_method0("is_file")?.is_truthy()? {
        return Err(conflict(py, "Telegram contact role store is unprovisioned")?);
    }
    let context = hh.call_method(
        "build_turn_context",
        (),
        Some(&record!(py,"principal_id"=>&pid,"conversation_id"=>conversation)),
    )?;
    if !get(&context, "allowed")?.is_truthy()?
        || !matches!(get(&context, "speaker_role")?.extract::<&str>(), Ok("gezin" | "familie_extern"))
    {
        return Err(conflict(py, "Telegram contact role is not authorized")?);
    }
    let display = label(&get(&context, "speaker_name")?)?;
    Ok((pid, if display.is_empty() { "Gezinslid".to_string() } else { display }))
}
#[pyfunction]
fn contact_caller(api: &Obj<'_>, host: &Obj<'_>, turn: &Obj<'_>) -> PyResult<(String, String)> {
    let py = host.py();
    let deny = || conflict(py, "Telegram contact requires the current private owner instruction");
    let audience = turn.getattr("audience")?;
    let conversation = attr(turn, "conversation_id")?;
    if !turn.getattr("observation_binding")?.is_none()
        || conversation.starts_with("initiative-task:")
        || !audience.getattr("kind")?.eq("private_person")?
        || !audience.getattr("principal_id")?.eq(turn.getattr("principal_id")?)?
    {
        return Err(deny()?);
    }
    let voice = shared(api, turn)?;
    if voice {
        api.get_item("require_current_private_voice_effect")?.call1((turn,))?;
    }
    let resolver = host.getattr("resolver")?;
    let pocket = host.getattr("pocket_only")?.is_truthy()?;
    let verified = host.getattr("verified_voice_only")?.is_truthy()?;
    if !resolver.is_none() && resolver.call1((turn,))?.eq(host.getattr("owner_id")?)? {
        if pocket && !conversation.starts_with("voice:pocket:") {
            return Err(conflict(py, "Telegram contact requires the current private Pocket turn")?);
        }
        if verified && !voice {
            api.get_item("require_current_private_voice_effect")?.call1((turn,))?;
        }
        return Ok((attr(host, "owner_id")?, String::new()));
    }
    if pocket || verified || host.getattr("bindings_loader")?.is_none() {
        return Err(deny()?);
    }
    match family(host, turn) {
        Err(e)
            if e.is_instance_of::<PyException>(py)
                && !e.value(py).is_instance(&api.get_item("ConversationConflict")?)? =>
        {
            let error = conflict(py, "Telegram contact authority check failed")?;
            error.set_cause(py, Some(e));
            Err(error)
        }
        result => result,
    }
}
fn family_members(py: Python<'_>, allowed: &mut HashSet<String>) -> PyResult<()> {
    let hh = settings(py)?;
    if hh.getattr("state_file")?.call_method0("is_file")?.is_truthy()? {
        let members = get(&hh.call_method0("status")?, "members")?;
        if !members.is_none() {
            for row in members.try_iter()? {
                let row = row?;
                if dictionary(&row)
                    && get(&row, "status")?.eq("active")?
                    && matches!(
                        get(&row, "role")?.extract::<&str>(),
                        Ok("gezinshoofd" | "gezin" | "familie_extern")
                    )
                {
                    let id = label(&get(&row, "principal_id")?)?;
                    if !id.is_empty() {
                        allowed.insert(id);
                    }
                }
            }
        }
    }
    Ok(())
}
#[pyfunction]
fn contact_filter<'p>(host: &Obj<'p>, caller: &str) -> PyResult<Obj<'p>> {
    let py = host.py();
    let contacts = host.call_method0("_contacts")?;
    let owner = label(&optional(&host.getattr("authority")?, "owner_id")?)?;
    if caller.is_empty() || owner.is_empty() || caller == owner {
        return Ok(contacts);
    }
    let mut allowed = HashSet::from([owner]);
    if let Err(e) = family_members(py, &mut allowed) {
        if !e.is_instance_of::<PyException>(py) {
            return Err(e);
        }
    }
    let out = PyDict::new(py);
    for (key, value) in contacts.cast::<PyDict>()?.iter() {
        if get(&value, "principal_id")?.extract::<&str>().is_ok_and(|pid| allowed.contains(pid)) {
            out.set_item(key, value)?;
        }
    }
    Ok(out.into_any())
}
fn listing<'p>(api: &Obj<'p>, host: &Obj<'p>, turn: &Obj<'p>, caller: &str) -> PyResult<Obj<'p>> {
    let py = host.py();
    let contacts = host.call_method1("_current_contacts", (turn, caller))?;
    let rows = PyList::empty(py);
    if shared(api, turn)? {
        // No profile lookup or third-party names on a shared device.
        let key = contacts
            .try_iter()?
            .next()
            .ok_or_else(|| bad("Telegram owner binding is absent or ambiguous"))??;
        rows.append(
            record!(py,"contact_ref"=>key,"is_caller"=>true,"identity_source"=>"trusted_private_binding"),
        )?;
    } else {
        let client = api.get_item("TelegramBotApiAdapter")?.call(
            (),
            Some(&record!(py,"bot_token"=>host.call_method0("credential")?,"timeout_seconds"=>2)),
        )?;
        let mut last = None;
        for (key, identity) in contacts.cast::<PyDict>()?.iter() {
            let chat = identity.get_item("chat_id")?;
            let profile = match client.call_method(
                "_call",
                ("getChat", record!(py,"chat_id"=>&chat)),
                Some(&record!(py,"maximum_response_bytes"=>8192)),
            ) {
                Err(e)
                    if contacts.len()? > 1
                        && (e.is_instance_of::<PyOSError>(py) || e.is_instance_of::<PyRuntimeError>(py)) =>
                {
                    last = Some(e);
                    continue;
                }
                other => other?,
            };
            if !dictionary(&profile)
                || !get(&profile, "id")?.get_type().is(&py.get_type::<PyInt>())
                || !profile.get_item("id")?.str()?.as_any().eq(&chat)?
                || !get(&profile, "type")?.eq("private")?
            {
                return Err(conflict(py, "Telegram contact profile belongs to another recipient")?);
            }
            let row = record!(py,"contact_ref"=>key,"identity_source"=>"trusted_private_binding");
            for k in ["first_name", "last_name", "username"] {
                row.set_item(k, get(&profile, k)?)?;
            }
            if !caller.is_empty() && identity.get_item("principal_id")?.eq(caller)? {
                row.set_item("is_caller", true)?;
            }
            rows.append(row)?;
        }
        if rows.is_empty() {
            if let Some(e) = last {
                return Err(e);
            }
        }
        host.call_method1("authorize_turn", (turn,))?;
        if !contacts.eq(host.call_method1("_current_contacts", (turn, caller))?)? {
            return Err(conflict(py, "Telegram contacts changed during discovery")?);
        }
    }
    let result = record!(py,"contacts"=>rows,"conversation_content_read"=>false);
    api.get_item("ToolDispatchResult")?.call1((true, py.None(), record!(py,"result"=>result)))
}
#[pyfunction]
fn contact_recipient<'p>(
    api: &Obj<'p>,
    host: &Obj<'p>,
    turn: &Obj<'p>,
    caller: &str,
    key: &Obj<'p>,
    identity: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    host.call_method1("ensure_running", (turn,))?;
    api.get_item("authorize_background_dispatch")?.call1((turn,))?;
    api.get_item("check_cancellation")?.call0()?;
    host.call_method1("authorize_turn", (turn,))?;
    let current = host.call_method1("_current_contacts", (turn, caller))?.call_method1("get", (key,))?;
    if !current.eq(identity)? {
        return Err(conflict(host.py(), "Telegram recipient changed before dispatch")?);
    }
    if shared(api, turn)? {
        api.get_item("require_current_private_voice_effect")?.call1((turn,))?;
    }
    api.get_item("check_cancellation")?.call0()?;
    current.get_item("chat_id")
}
#[pyfunction]
fn contact_execute<'p>(
    api: &Obj<'p>,
    native: &Obj<'p>,
    host: &Obj<'p>,
    command: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = host.py();
    let turn = host.call_method1("_bound", (command,))?;
    let authority = host.getattr("authority")?;
    let resolve = optional(&authority, "resolve_caller")?;
    let (caller, display) = if resolve.is_callable() {
        let who = resolve.call1((&turn,))?;
        (label(&who.get_item(0)?)?, label(&who.get_item(1)?)?)
    } else {
        (label(&optional(&authority, "owner_id")?)?, String::new())
    };
    if command.getattr("tool_name")?.eq(api.get_item("LIST")?)? {
        return listing(api, host, &turn, &caller);
    }
    let request = command.getattr("arguments")?.get_item("request")?;
    let key = request.get_item("contact_ref")?;
    let identity = host.call_method1("_current_contacts", (&turn, &caller))?.call_method1("get", (&key,))?;
    if identity.is_none() {
        return Err(conflict(py, "Telegram recipient changed before dispatch")?);
    }
    let callback = py.import("functools")?.call_method1(
        "partial",
        (native.getattr("contact_recipient")?, api, host, &turn, &caller, &key, &identity),
    )?;
    let delivery=api.get_item("TelegramProactiveDelivery")?.call((),Some(&record!(py,"bot_token"=>host.call_method0("credential")?,"recipient_resolver"=>callback,"timeout_seconds"=>10)))?;
    let text = request.get_item("text")?;
    let wire = if !display.is_empty() && caller != label(&optional(&authority, "owner_id")?)? {
        format!("[Bericht via Eva namens {display}]: {}", text.extract::<&str>()?)
            .chars()
            .take(4096)
            .collect::<String>()
    } else {
        text.extract::<String>()?
    };
    let receipt = delivery.call_method(
        "deliver_text",
        (wire,),
        Some(&record!(py,"expected_chat_id"=>identity.get_item("chat_id")?)),
    )?;
    let result = record!(py,"contact_ref"=>key,"receipt"=>&receipt,"delivery"=>"telegram_accepted","read_by_recipient"=>false);
    if shared(api, &turn)? {
        result.set_item("text_sha256", digest(&text)?)?;
    } else {
        result.set_item("text", text)?;
    }
    api.get_item("ToolDispatchResult")?.call1((true, receipt, record!(py,"result"=>result)))
}
