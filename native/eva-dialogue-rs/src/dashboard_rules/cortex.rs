//! Projection and action selection for the owner dashboard. The host resolves
//! the active adapters and enforces authentication before entering here.
use super::*;
use pyo3::types::PyFloat;

fn default<'p>(d: &Map<'p>, k: &str, fallback: &str) -> PyResult<Obj<'p>> {
    Ok(d.get_item(k)?.unwrap_or_else(|| PyString::new(d.py(),fallback).into_any()))
}
fn yes(v: &Obj<'_>) -> PyResult<bool> { Ok(v.is_exact_instance_of::<PyBool>() && v.is_truthy()?) }
fn strings<'p>(v: Obj<'p>) -> PyResult<Option<Vec<Bound<'p,PyString>>>> {
    let Ok(items) = v.cast::<PyList>() else { return Ok(None); };
    Ok(Some(items.iter().map(|x| x.str()).collect::<PyResult<_>>()?))
}

#[pyfunction]
fn dashboard_cloud<'p>(state: &Map<'p>, control: &Obj<'p>, subscription: &Map<'p>,
                       ready: bool, presets: &Obj<'p>) -> PyResult<Map<'p>> {
    let py = state.py();
    let selected = get(state,"selected_id")?;
    let connections = PyList::empty(py);
    let source = get(state,"connections")?;
    if source.is_truthy()? {
        let disabled = !control.is_none() && control.hasattr("external_spend_disabled")?
            && control.getattr("external_spend_disabled")?.is_truthy()?;
        for (id,raw) in source.cast::<PyDict>()?.iter() {
            let item = raw.cast::<PyDict>()?;
            let blocked = disabled && control.call_method1("budget_blocked",(item,))?.is_truthy()?;
            let row = row!(py,"id"=>&id);
            for k in ["kind","label","model","endpoint"] { row.set_item(k,default(item,k,"")?)?; }
            row.set_item("enabled",get(item,"enabled")?.is_truthy()?)?;
            if blocked { row.set_item("check_state","budget_blocked")?; }
            else { row.set_item("check_state",default(item,"check_state","unchecked")?)?; }
            row.set_item("checked_at",get(item,"checked_at")?)?;
            row.set_item("selected",id.eq(&selected)?)?;
            connections.append(row)?;
        }
    }
    let status = if ready {"ChatGPT Plus/Pro OAuth-lease actief en klaar (geen lokale GPU nodig)."}
                 else {"Beschikbaarheid van de ChatGPT-verbinding is niet bevestigd."};
    let codex = row!(py,"id"=>"openai_codex_oauth","label"=>"Bestaande OpenAI ChatGPT / Codex (OAuth)",
        "ready"=>ready,"selected"=>selected.is_none(),"detail_nl"=>status);
    Ok(row!(py,"selected_id"=>selected,"auto_failover"=>yes(&get(subscription,"auto_fallback")?)?,
        "local_gpu_required"=>false,"default_codex"=>codex,"connections"=>connections,
        "presets"=>presets,"has_live_sdk_verifier"=>!control.is_none()))
}

#[pyfunction]
fn dashboard_subscriptions<'p>(state: &Map<'p>, cloud: &Map<'p>, schema: &Obj<'p>) -> PyResult<Bound<'p,PyList>> {
    let py = state.py();
    let result = PyList::empty(py);
    let selected = default(state,"selected_provider","gemini_argon")?;
    let mut gemini = None;
    let mut anthropic = None;
    let connections = get(cloud,"connections")?;
    if connections.is_truthy()? {
        for item in connections.try_iter()? {
            let item = item?;
            if item.get_item("enabled")?.is_truthy()? && item.get_item("check_state")?.eq("ready")? {
                match item.get_item("kind")?.extract::<&str>() {
                    Ok("gemini") if gemini.is_none() => gemini = Some(item.get_item("model")?),
                    Ok("anthropic") if anthropic.is_none() => anthropic = Some(item.get_item("model")?),
                    _ => {}
                }
            }
        }
    }
    let defaults = get(cloud,"default_codex")?;
    let dump = row!(py,"mode"=>"json");
    let profiles = [
        ("gemini_argon","Google Gemini Cloud","Google DeepMind","gemini-2.5-pro",
        "Google AI Studio / Gemini Cloud API","ide_bridge","~0.6s eerste token · Cloud (geen GPU vereist)",
        "Razendsnel redeneren en 1M context via Google Cloud; geen lokale videokaart nodig.",
        "Koppel in tabblad 'Brein & Cloud' een Google AI Studio sleutel voor directe cloud-activering.",gemini),
        ("claude_subscription","Anthropic Claude Cloud","Anthropic","claude-sonnet-4-5",
        "Anthropic Cloud API","oauth_session","~0.8s eerste token · Cloud (geen GPU vereist)",
        "Natuurlijke Nederlandse toon, empathische nuance en sterk in zelf-ontwikkeling (AIDE²).",
        "Koppel in tabblad 'Brein & Cloud' een Anthropic API-sleutel voor directe cloud-activering.",anthropic),
        ("openai_codex","OpenAI ChatGPT / Codex (OAuth Lease)","OpenAI","gpt-6-astra",
        "ChatGPT Plus / Pro Abonnement (OAuth Lease)","consumer_lease","~1.1s eerste token · OAuth-lease",
        "Bestaande geautoriseerde OAuth-lease voor gesprekken, achtergrondwerk en verificatie.","",None)
    ];
    for (i,(id,name,vendor,fallback,plan,auth,latency,strengths,hint,model)) in profiles.into_iter().enumerate() {
        let codex = id == "openai_codex";
        let ready = if codex { defaults.get_item("ready")?.is_truthy()? } else { model.is_some() };
        let status = if codex { defaults.get_item("detail_nl")?.str()?.to_string() }
            else if let Some(active) = &model {
                let brand = if id=="gemini_argon" {"Gemini"} else {"Claude"};
                format!("Geverifieerde {brand} Cloud verbinding actief ({}).",active.str()?)
            } else { hint.to_owned() };
        let values = row!(py,"id"=>id,"name"=>name,"vendor"=>vendor,
            "model_id"=>model.unwrap_or_else(|| PyString::new(py,fallback).into_any()),"subscription_plan"=>plan,
            "auth_mode"=>auth,"session_ready"=>ready,"quota_state"=>if ready {"available"} else if codex {"exhausted"} else {"standby"},
            "selected"=>selected.eq(id)?,"fallback_priority"=>i+1,"latency_profile"=>latency,
            "strengths_nl"=>strengths,"status_detail_nl"=>status);
        result.append(schema.call((),Some(&values))?.call_method("model_dump",(),Some(&dump))?)?;
    }
    Ok(result)
}

#[pyfunction]
fn dashboard_stimulus(pulse: &Obj<'_>, parsed: &Obj<'_>, runtime: &Obj<'_>) -> PyResult<()> {
    let py = pulse.py();
    if parsed.getattr("kind")?.eq("resident_feedback")? {
        let mut owner = parsed.getattr("resident_id")?;
        if !owner.is_truthy()? && runtime.hasattr("_dashboard_owner_principal_id")? {
            owner = runtime.getattr("_dashboard_owner_principal_id")?;
        }
        let name = parsed.getattr("resident_name")?;
        let amount = parsed.getattr("actual_receptivity")?;
        let args = attr(parsed,&["observed_mood","context_hypothesis"])?;
        args.set_item("principal_id",if owner.is_truthy()? {owner.str()?.to_string()} else {"owner".into()})?;
        if name.is_truthy()? {args.set_item("display_name",name)?;} else {args.set_item("display_name","Gezinslid")?;}
        if amount.is_none() {args.set_item("actual_receptivity",0.3)?;} else {args.set_item("actual_receptivity",amount)?;}
        pulse.call_method("record_resident_signal",(),Some(&args))?;
    } else {
        let args = row!(py,"kind"=>parsed.getattr("kind")?,"intensity"=>parsed.getattr("intensity")?);
        pulse.call_method("apply_sensory_stimulus",(),Some(&args))?;
    }
    Ok(())
}

#[pyfunction]
fn dashboard_household<'p>(hh: &Obj<'p>, d: &Map<'p>) -> PyResult<Option<Map<'p>>> {
    let py = hh.py();
    let action = text(d,"action","")?;
    let role = if get(d,"role")?.eq("gezin")? {"gezin"} else {"gast"};
    match action.trim() {
        "update_profile" => {
            let kw = row!(py,"display_name"=>get(d,"display_name")?,"persona_summary"=>get(d,"persona_summary")?,
                "tone_guidelines"=>get(d,"tone_guidelines")?,"household_rules"=>strings(get(d,"household_rules")?)?);
            hh.call_method("update_eva_profile",(),Some(&kw))?;
        }
        "rollback_profile" => { hh.call_method0("rollback_eva_profile")?; }
        "create_invite" => {
            let kw = row!(py,"label"=>text(d,"label","")?, "role"=>role, "notes"=>text(d,"notes","")?);
            let ttl = get(d,"ttl_hours")?;
            if ttl.is_exact_instance_of::<PyInt>() {kw.set_item("ttl_hours",ttl)?;}
            else {kw.set_item("ttl_hours",48)?;}
            let invite = hh.call_method("create_invite",(),Some(&kw))?;
            let public = PyDict::new(py);
            for k in ["invite_id","label","role","expires_at","start_command","deep_link","bot_username"] {
                public.set_item(k,invite.get_item(k)?)?;
            }
            return Ok(Some(public));
        }
        op @ ("pause_member"|"activate_member"|"remove_member"|"set_role"|"revoke_invite"|"upsert_member") => {
            let tg = get(d,"telegram_user_id")?;
            let kw = row!(py,"action"=>op,"target"=>text(d,"target","")?,"role"=>role,"display_name"=>text(d,"display_name","")?,
                "telegram_user_id"=>tg.is_exact_instance_of::<PyInt>().then_some(tg),"notes"=>text(d,"notes","")?);
            hh.call_method("update_member_or_invite",(),Some(&kw))?;
        }
        _ => return Err(invalid("Onbekende gezinshoofd-actie")),
    }
    Ok(None)
}

// Local household operations use the existing manager, including its consent,
// device checks and ownership. No method is selected from untrusted input.
#[pyfunction]
fn dashboard_device<'p>(hp: &Obj<'p>, op: &str, d: &Map<'p>) -> PyResult<(String,Option<Obj<'p>>)> {
    let py = hp.py();
    let device = text(d,"device_id","")?;
    let answer = |msg: &str| Ok((msg.to_owned(),None));
    match op {
        "approve_device" | "ignore_device" => {
            let approve = op == "approve_device";
            let kw = row!(py,"device_id"=>device,"consent_status"=>if approve {"approved"} else {"ignored"});
            if approve {
                let room = text(d,"room_id","")?;
                let room = room.trim();
                kw.set_item("room_id",(!room.is_empty()).then_some(room))?;
            }
            hp.call_method("set_device_consent",(),Some(&kw))?;
            answer(if approve {"✓ Apparaat goedgekeurd en digitaal orgaan geactiveerd."} else {"✓ Apparaat op negeren gezet."})
        }
        "assign_room" => {
            let kw = row!(py,"device_id"=>device,"room_id"=>text(d,"room_id","")?);
            hp.call_method("assign_device_room",(),Some(&kw))?;
            answer("✓ Kamer gekoppeld aan apparaat.")
        }
        "pair_hue" => {
            let result = hp.call_method1("pair_philips_hue_bridge",(device,))?;
            let message = text(result.cast::<PyDict>()?,"message","✓ Hue Bridge gekoppeld.")?;
            Ok((message,Some(result)))
        }
        "poll_organ" => {
            let result = hp.call_method1("poll_organ",(device,))?;
            Ok((format!("⚡ {} ({} ms)",result.get_item("summary")?.str()?,result.get_item("latency_ms")?.str()?),Some(result)))
        }
        "ingest_signal" => {
            let metric = text(d,"metric_kind","zigbee_lqi")?;
            if !matches!(metric.as_str(),"zigbee_lqi"|"wifi_rtt_ms"|"motion_binary"|"light_state") {
                return Err(invalid("Ongeldig signaaltype"));
            }
            let value = match d.get_item("value")? {
                None => 0.0,
                Some(v) if v.is_exact_instance_of::<PyInt>() || v.is_exact_instance_of::<PyFloat>() => v.extract::<f64>()?,
                _ => return Err(invalid("Signaalwaarde moet numeriek zijn")),
            };
            let kw = row!(py,"room_id"=>text(d,"room_id","algemeen")?,"source_id"=>text(d,"source_id","manual")?,
                         "metric_kind"=>metric,"value"=>value);
            let snapshot = hp.call_method("ingest_signal_sample",(),Some(&kw))?;
            Ok((format!("🌊 Ruimtelijk huisveld bijgewerkt voor '{}'.",snapshot.get_item("room_id")?.str()?),Some(snapshot)))
        }
        "register_custom_organ" => {
            let kw = row!(py,"device_id"=>device,"source_code"=>text(d,"source_code","")?,
                         "run_live_probe"=>yes(&get(d,"run_live_probe")?)?);
            let organ = hp.call_method("register_custom_organ",(),Some(&kw))?;
            Ok((format!("🧬 Custom digitaal orgaan '{}' gevalideerd en geactiveerd.",organ.get_item("organ_id")?.str()?),Some(organ)))
        }
        _ => Err(invalid("Onbekende proprioceptie-actie")),
    }
}

pub(super) fn register(m: &Bound<'_,PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(dashboard_cloud,m)?)?;
    m.add_function(wrap_pyfunction!(dashboard_subscriptions,m)?)?;
    m.add_function(wrap_pyfunction!(dashboard_stimulus,m)?)?;
    m.add_function(wrap_pyfunction!(dashboard_household,m)?)?;
    m.add_function(wrap_pyfunction!(dashboard_device,m)?)
}
