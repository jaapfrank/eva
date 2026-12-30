//! Home Assistant result policy. The Python host scopes the SQL reads and
//! HTTP connection. A provider acknowledgement only proves an offer.
use super::*;
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(
        m,
        speaker_begin,
        speaker_prepare,
        speaker_finish,
        household_offer,
        household_offer_receipt,
        household_offer_failed
    );
    Ok(())
}

#[pyfunction]
fn speaker_begin<'p>(
    host: &Obj<'p>,
    target: &Obj<'p>,
    explicit: bool,
    idle: &Obj<'p>,
) -> PyResult<Option<Bound<'p, PyDict>>> {
    let py = host.py();
    let server = host.getattr("server")?;
    let service = if explicit {
        server.call_method1("explicit_delivery_session", (target,))?
    } else {
        let kwargs = record!(py,"token"=>server.getattr("authority")?.getattr("voice")?.getattr("token")?);
        for key in ["satellite_id", "device_id", "session_id"] {
            kwargs.set_item(key, target.get_item(key)?)?;
        }
        server.call_method("delivery_session", (), Some(&kwargs))?
    };
    let turn = service.call_method0("control_turn")?;
    let state = record!(py,"service"=>&service,"turn"=>&turn,"explicit"=>explicit,"target"=>target);
    if explicit {
        let work = service.call_method1("_load", (target, service.call_method1("origin", (&turn,))?))?;
        let satellite = host.call_method1("_validated_satellite", (&service, &work, target))?;
        if idle.call_method1("get", (&satellite,))?.is(&PyBool::new(py, false)) {
            return Ok(None);
        }
        state.set_item("satellite", satellite)?;
        state.set_item("work", work)?;
        state.set_item("speaker", true)?;
    } else {
        let destination = server.getattr("sessions")?.call_method1("native_delivery", (target,))?;
        state.set_item("speaker", destination.get_item("mode")?.eq("speaker")?)?;
        state.set_item("destination", destination)?;
        state.set_item("satellite", target.get_item("satellite_id")?)?;
    }
    Ok(Some(state))
}
fn delivery<'p>(state: &Obj<'p>, operation: &str, disposition: Option<&str>) -> PyResult<Obj<'p>> {
    let claim = state.get_item("claim")?;
    let kwargs = record!(state.py(),"work_id"=>state.get_item("work_id")?,"result_sha256"=>claim.get_item("result_sha256")?);
    if let Some(value) = disposition {
        kwargs.set_item("disposition", value)?;
    }
    state.get_item("service")?.call_method(
        "result_delivery",
        (state.get_item("turn")?, operation),
        Some(&kwargs),
    )
}

fn announcement<'p>(satellite: &Obj<'p>, message: &Obj<'p>) -> PyResult<Bound<'p, PyDict>> {
    Ok(record!(message.py(),"entity_id"=>satellite,"message"=>message,"preannounce"=>false))
}
#[pyfunction]
fn speaker_prepare<'p>(
    api: &Obj<'p>,
    host: &Obj<'p>,
    state: &Obj<'p>,
    idle: &Obj<'p>,
    client: &Obj<'p>,
) -> PyResult<Option<(&'static str, Bound<'p, PyDict>)>> {
    let py = host.py();
    let target = state.get_item("target")?;
    let service = state.get_item("service")?;
    let turn = state.get_item("turn")?;
    let explicit = state.get_item("explicit")?.extract::<bool>()?;
    let speaker = state.get_item("speaker")?.extract::<bool>()?;
    let mut satellite = state.get_item("satellite")?;
    let probe = |s: &Obj<'p>| host.call_method1("_probe_speaker", (client, s, idle))?.is_truthy();
    if speaker {
        if explicit || !idle.contains(&satellite)? {
            if !probe(&satellite)? {
                return Ok(None);
            }
        } else if host.call_method1("_streaming_busy", (&satellite,))?.is_truthy()?
            || !idle.get_item(&satellite)?.is_truthy()?
        {
            return Ok(None);
        }
    }
    let claim = if explicit {
        service.call_method("result_delivery", (&turn, "claim"), Some(&record!(py,"work_id"=>&target)))?
    } else {
        service.call_method1("poll", (&turn,))?
    };
    if claim.is_none() {
        return Ok(None);
    }
    state.set_item("claim", &claim)?;
    let id = if explicit { target.clone() } else { claim.get_item("work_id")? };
    state.set_item("work_id", &id)?;
    let work = if explicit {
        let work = state.get_item("work")?;
        // A new selection may have won the race before the claim was locked.
        satellite = host.call_method1("_validated_satellite", (&service, &work, &target))?;
        state.set_item("satellite", &satellite)?;
        if idle.call_method1("get", (&satellite,))?.is(&PyBool::new(py, false)) || !probe(&satellite)? {
            delivery(state, "defer", None)?;
            return Ok(None);
        }
        if delivery(state, "authorize", None)?.is_none() {
            return Ok(None);
        }
        work
    } else {
        service.call_method1("_load", (&id, service.call_method1("origin", (&turn,))?))?
    };
    let mut text =
        api.get_item("readable_work_result")?.call1((claim.get_item("result")?,))?.extract::<String>()?;
    if speaker {
        if let Some((end, _)) = text.char_indices().nth(4000) {
            text.truncate(text[..end].rfind(' ').unwrap_or(end));
            if !explicit {
                text.push_str(" Dit was het eerste deel.");
            }
            text.push_str(" Vraag me naar het volledige resultaat.");
        }
    }
    if !explicit {
        if delivery(state, "authorize", None)?.is_none() {
            return Ok(None);
        }
        let busy = speaker && !probe(&satellite)?;
        // A changed target is terminal, even if a concurrent probe found it busy.
        state.set_item("validating", true)?;
        service.call_method0("current")?;
        if !host
            .getattr("server")?
            .getattr("sessions")?
            .call_method1("native_delivery", (&target,))?
            .eq(state.get_item("destination")?)?
        {
            return Err(bad("native result destination changed"));
        }
        state.set_item("validating", false)?;
        if busy {
            delivery(state, "defer", None)?;
            return Ok(None);
        }
        if speaker && delivery(state, "authorize", None)?.is_none() {
            return Ok(None);
        }
    }
    if speaker {
        if !api.get_item("FAILURE_STATES")?.contains(work.getattr("state")?)? {
            text = format!("Over je opdracht {}: {text}", attr(&work, "title")?);
        }
        Ok(Some((
            "/api/services/assist_satellite/announce",
            announcement(&satellite, PyString::new(py, &text).as_any())?,
        )))
    } else {
        Ok(Some((
            "/api/events/eva2_work_result",
            record!(py,
           "conversation_id"=>state.get_item("destination")?.get_item("conversation_id")?,
           "satellite_id"=>satellite,"work_id"=>id,"title"=>work.getattr("title")?,
           "state"=>work.getattr("state")?,"text"=>text,"result_sha256"=>claim.get_item("result_sha256")?),
        )))
    }
}
#[pyfunction]
fn speaker_finish(state: &Obj<'_>, idle: &Obj<'_>, success: bool, post_started: bool) -> PyResult<bool> {
    if success || post_started || get(state, "validating")?.is_truthy()? {
        delivery(state, "ack", Some(if success { "offered" } else { "ambiguous" }))?;
        return Ok(true);
    }
    delivery(state, "defer", None)?;
    if state.get_item("speaker")?.is_truthy()? {
        idle.set_item(state.get_item("satellite")?, false)?;
        return Ok(false);
    }
    Ok(true)
}

fn settle(host: &Obj<'_>, state: &Obj<'_>, outcome: &str, proof: &str) -> PyResult<()> {
    host.call_method(
        "settle_expression",
        (state.get_item("admission")?,),
        Some(&record!(host.py(),"outcome"=>outcome,"proof_sha256"=>proof)),
    )?;
    state.set_item("settled", true)
}
fn proof(claim: &Obj<'_>, outcome: &str) -> PyResult<String> {
    let data = tagged(claim, &["operation_id", "source_event_id"])?;
    data.set_item("outcome", outcome)?;
    digest(data.as_any())
}
#[pyfunction]
fn household_offer<'p>(
    api: &Obj<'p>,
    host: &Obj<'p>,
    state: &Obj<'p>,
    client: &Obj<'p>,
) -> PyResult<Option<Bound<'p, PyDict>>> {
    let py = host.py();
    let payload = state.get_item("payload")?;
    let store = host.getattr("store")?;
    let idle = || {
        api.get_item("NativeWorkDelivery")?
            .call_method1("_idle", (client, host.getattr("binding")?.getattr("satellite_id")?))?
            .is_truthy()
    };
    let open = || host.call_method1("_window_open", (host.call_method0("_now")?,))?.is_truthy();
    let context = || -> PyResult<_> { Ok(record!(py,"binding"=>&payload,"now"=>host.call_method0("_now")?)) };
    if !idle()? {
        return Ok(None);
    }
    host.call_method0("authorize")?;
    if !open()? {
        return Ok(None);
    }
    let claim = store.call_method("claim_next_household_expression", (), Some(&context()?))?;
    if claim.is_none() {
        return Ok(None);
    }
    state.set_item("claim", &claim)?;
    if !claim.is_instance(&api.get_item("ProactiveExpressionClaim")?)?
        || !nonempty(&claim.getattr("text")?)?
        || claim.getattr("text")?.len()? > 600
        || !claim.getattr("urgency")?.get_type().is(&py.get_type::<PyInt>())
        || !matches!(claim.getattr("urgency")?.extract::<i32>(), Ok(1..=3))
    {
        return Err(bad("household initiative claim is invalid"));
    }
    let verify = || store.call_method("authorize_household_expression", (&claim,), Some(&context()?));
    verify()?;
    if !idle()? {
        return Ok(None);
    }
    // Each blocking probe or provenance read can cross a quiet-hours boundary.
    host.call_method0("authorize")?;
    if !open()? {
        return Ok(None);
    }
    verify()?;
    if !open()? {
        return Ok(None);
    }
    let check = host.getattr("validate_expression")?;
    if if check.is_none() {
        store.call_method1("household_expression_requires_guard", (&claim,))?.is_truthy()?
    } else {
        check.call1((&claim,))?.is(&PyBool::new(py, false))
    } {
        return Ok(None);
    }
    host.call_method0("authorize")?;
    verify()?;
    if !open()? {
        return Ok(None);
    }
    let admit = host.getattr("admit_expression")?;
    if !admit.is_none() {
        let admission = admit.call1((&claim,))?;
        state.set_item("admission", &admission)?;
        if !dictionary(&admission)
            || !get(&admission, "admitted_now")?.is_instance_of::<PyBool>()
            || !admission.contains("receipt")?
        {
            return Err(bad("household effect admission is invalid"));
        }
        if !admission.get_item("admitted_now")?.is_truthy()? {
            return Ok(None);
        }
        if !open()? {
            settle(
                host,
                state,
                "not_dispatched",
                &proof(&claim, "attention closed before household announcement")?,
            )?;
            return Ok(None);
        }
    }
    Ok(Some(announcement(&host.getattr("binding")?.getattr("satellite_id")?, &claim.getattr("text")?)?))
}
#[pyfunction]
fn household_offer_receipt(host: &Obj<'_>, state: &Obj<'_>, status: &Obj<'_>) -> PyResult<String> {
    let claim = state.get_item("claim")?;
    let data = tagged(&claim, &["operation_id", "thread_id", "revision", "source_event_id"])?;
    data.set_item("binding", state.get_item("payload")?)?;
    data.set_item("text_sha256", digest(&claim.getattr("text")?)?)?;
    data.set_item("http_status", status)?;
    let hash = digest(data.as_any())?;
    if !get(state, "admission")?.is_none() {
        settle(host, state, "completed", &hash)?;
    }
    Ok(format!("ha-offered:{hash}"))
}
#[pyfunction]
fn household_offer_failed(host: &Obj<'_>, state: &Obj<'_>) -> PyResult<()> {
    let admission = get(state, "admission")?;
    if dictionary(&admission)
        && get(&admission, "admitted_now")?.is(&PyBool::new(host.py(), true))
        && !get(state, "settled")?.is_truthy()?
    {
        settle(
            host,
            state,
            "unknown",
            &proof(&state.get_item("claim")?, "household announcement unconfirmed")?,
        )?;
    }
    Ok(())
}
