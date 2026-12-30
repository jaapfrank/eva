//! Session identity policy. The timeline adapter always commits decisions
//! transactionally before returning a successful acknowledgement.
use super::*;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(
        m,
        household_speaker_command,
        household_speaker_current,
        household_speaker_decision,
        household_speaker_personal,
        household_speaker_turn,
        household_speaker_context,
        household_speaker_request,
        household_speaker_status
    );
    Ok(())
}

#[pyfunction]
fn household_speaker_current<'p>(service: &Obj<'p>, data: &Obj<'p>, actual: &Obj<'p>) -> PyResult<Obj<'p>> {
    let binding = data.get_item("session")?;
    if !actual.eq(&binding)?
        || !data.get_item("owner")?.eq(service.getattr("owner")?)?
        || !service.call_method0("recipient")?.eq(data.get_item("chat_id")?)?
    {
        return Err(error("Voice identity authority changed"));
    }
    Ok(binding)
}
fn deadline<'p>(now: &Obj<'p>, minutes: u32) -> PyResult<Obj<'p>> {
    let delta = now.py().import("datetime")?.getattr("timedelta")?.call1((0, minutes * 60))?;
    now.call_method1("__add__", (delta,))
}
#[pyfunction]
fn household_speaker_request<'p>(
    thread: &str,
    data: &Obj<'p>,
    now: &Obj<'p>,
    code: &str,
) -> PyResult<(Obj<'p>, String)> {
    let payload = map!(now.py(),"thread_id"=>thread,"checkpoint_id"=>format!("{thread}:requested"),
        "occurred_at"=>now,"event_type"=>"VOICE_IDENTITY_REQUESTED","phase"=>"delivery_started",
        "deadline"=>deadline(now,3)?,"data"=>data);
    let text=format!("Praat jij nu met Eva via de huisspeaker? Bevestig alleen als jij dit gesprek voert. Na bevestiging mag Eva jouw persoonlijke geheugen, agenda en functies in dit spraakgesprek gebruiken en uitspreken. De koppeling eindigt met dit gesprek.\n\nAntwoord binnen drie minuten met: STEM JA {code}\nOf wijs af met: STEM NEE {code}");
    Ok((payload, text))
}
#[pyfunction]
fn household_speaker_command(
    service: &Obj<'_>,
    turn: &Obj<'_>,
    sender: &Obj<'_>,
    chat: &Obj<'_>,
) -> PyResult<Option<(bool, String)>> {
    let line = turn.getattr("text")?.extract::<String>()?;
    let mut parts = line.split_whitespace();
    let (Some(keyword), Some(reply), Some(code), None) =
        (parts.next(), parts.next(), parts.next(), parts.next())
    else {
        return Ok(None);
    };
    if !keyword.strip_prefix('/').unwrap_or(keyword).eq_ignore_ascii_case("stem")
        || code.len() != 10
        || !code.bytes().all(|c| c.is_ascii_hexdigit())
    {
        return Ok(None);
    }
    let accepted = match reply.to_ascii_lowercase().as_str() {
        "ja" => true,
        "nee" => false,
        _ => return Ok(None),
    };
    let from = sender.str()?.to_string();
    if !turn.getattr("audience")?.getattr("kind")?.eq("private_person")? || !chat.eq(&from)? {
        return Err(error("Voice identity needs private Telegram confirmation"));
    }
    let bindings = service.getattr("runtime")?.call_method0("_telegram_principal_bindings_loader")?;
    if !bindings.call_method1("resolve", (sender, chat))?.eq(service.getattr("owner")?)?
        || !bindings
            .call_method1("resolve_binding_id", (sender, chat))?
            .eq(service.getattr("owner_binding")?)?
        || !turn.getattr("principal_id")?.eq(format!("telegram:{from}"))?
        || !chat.eq(service.call_method0("recipient")?)?
    {
        return Err(error("Voice confirmation belongs to another person"));
    }
    Ok(Some((accepted, code.to_ascii_uppercase())))
}

#[pyfunction]
fn household_speaker_status(state: &Obj<'_>, now: &Obj<'_>) -> PyResult<String> {
    if now.lt(state.getattr("deadline")?)? {
        state.getattr("phase")?.extract()
    } else {
        Ok("expired".to_owned())
    }
}
const INVALID: &str = "Deze spraakbevestiging is niet meer geldig. Begin een nieuw spraakgesprek.";
const ALREADY: &str = "Dit spraakgesprek is al persoonlijk gekoppeld.";
#[pyfunction]
fn household_speaker_decision<'p>(
    thread: &Obj<'p>,
    state: &Obj<'p>,
    now: &Obj<'p>,
    message: &Obj<'p>,
    accepted: bool,
    conflict: bool,
) -> PyResult<(&'static str, Option<Obj<'p>>)> {
    if state.is_none() {
        return Ok((INVALID, None));
    }
    match household_speaker_status(state, now)?.as_str() {
        "confirmed" => return Ok((ALREADY, None)),
        "delivery_started" | "awaiting_confirmation" if !conflict => (),
        _ => return Ok((INVALID, None)),
    }
    let py = state.py();
    let (phase, event, reply) = if accepted {
        ("confirmed","VOICE_IDENTITY_CONFIRMED","Bevestigd. Je kunt nu verder praten met Eva via die speaker; dit gesprek gebruikt jouw persoonlijke context.")
    } else {
        ("denied", "VOICE_IDENTITY_DENIED", "Afgewezen. Het spraakgesprek blijft gedeeld.")
    };
    let data = map!(py,"telegram_message_id"=>message,"speaker_confirmed_at"=>now.call_method1("strftime",("%Y-%m-%dT%H:%M:%SZ",))?);
    let transition = map!(py,"thread_id"=>thread,"expected_revision"=>state.getattr("revision")?,
        "checkpoint_id"=>format!("{thread}:decision"),"phase"=>phase,"status"=>"completed","event_type"=>event,
        "occurred_at"=>now,"data"=>data,"deadline"=>deadline(now,30)?,"require_unexpired"=>true);
    Ok((reply, Some(transition)))
}
#[pyfunction]
fn household_speaker_personal(state: &Obj<'_>, now: &Obj<'_>) -> PyResult<bool> {
    if !state.getattr("phase")?.eq("confirmed")? {
        return Ok(false);
    }
    if now.ge(state.getattr("deadline")?)? {
        return Err(error("Personal voice session expired"));
    }
    Ok(true)
}
fn dt<'p>(stamp: &Obj<'p>) -> PyResult<Obj<'p>> {
    stamp
        .py()
        .import("datetime")?
        .getattr("datetime")?
        .call_method1("fromisoformat", (stamp.call_method1("replace", ("Z", "+00:00"))?,))
}
#[pyfunction]
fn household_speaker_turn<'p>(
    binding: &Obj<'p>,
    principal: &Obj<'p>,
    request: &Obj<'p>,
    content: &Obj<'p>,
    now: &Obj<'p>,
    source: &Obj<'p>,
    confirmation: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    if !source.is_none() {
        let data = confirmation.getattr("payload")?.get_item("data")?;
        let stamp = data.call_method1(
            "get",
            ("speaker_confirmed_at", confirmation.getattr("occurred_at")?.call_method0("isoformat")?),
        )?;
        // Never reinterpret shared household input received before confirmation.
        if dt(&source.getattr("occurred_at")?)?.le(dt(&stamp)?)? {
            return Ok(None);
        }
    }
    let cid = format!("voice:{}", required(binding, "session_id")?);
    let timestamp = now.call_method1("strftime", ("%Y-%m-%dT%H:%M:%SZ",))?;
    let turn = now.py().import("eva.application.conversation")?.getattr("ConversationTurn")?;
    Ok(Some(turn.call_method1(
        "private",
        (
            binding.get_item("tenant_id")?,
            binding.get_item("installation_id")?,
            principal,
            &cid,
            format!("{cid}:{request}"),
            content,
            timestamp,
        ),
    )?))
}
#[pyfunction]
fn household_speaker_context<'p>(
    payload: &Obj<'p>,
    prefix: &str,
    known: &Obj<'p>,
    confirmed: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = payload.py();
    let mut recent = Vec::new();
    for row in payload.getattr("recent")?.try_iter()? {
        let item = row?;
        if dt(&item.getattr("occurred_at")?)?.gt(confirmed)? {
            recent.push(item);
        }
    }
    let filter = |field: &str| -> PyResult<Vec<Obj<'p>>> {
        let mut out = Vec::new();
        for row in payload.getattr(field)?.try_iter()? {
            let item = row?;
            if known.contains(format!("{prefix}{}", item.getattr("message_id")?))? {
                out.push(item);
            }
        }
        Ok(out)
    };
    Ok(
        map!(py,"recent"=>recent,"active_work"=>filter("active_work")?,"work_results"=>filter("work_results")?),
    )
}
