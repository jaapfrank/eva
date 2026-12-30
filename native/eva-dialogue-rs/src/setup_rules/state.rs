use super::*;

#[pyfunction]
fn setup_state<'p>(
    env: &Map<'p>,
    tier: &Obj<'p>,
    family_calendar: &str,
    stored: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let py = env.py();
    let val = |k: &str, default: &str| raw(env, k, default);
    let ha = val("EVA_HOME_ASSISTANT_URL", "http://homeassistant.local:8123")?;
    let inbox = val("EVA_AGENTMAIL_INBOX_ID", "")?;
    let modules = row!(py,
        "telegram"=>row!(py,"enabled"=>get(env,"EVA_TELEGRAM_BOT_TOKEN_FILE")?.is_truthy()?,
            "owner_user_id"=>"","bot_username"=>"","verified"=>false),
        "smart_home"=>row!(py,"enabled"=>get(env,"EVA_HOME_ASSISTANT_URL")?.is_truthy()?,"url"=>ha,
            "allow_effects"=>val("EVA_HOME_ASSISTANT_EFFECTS_ENABLED","false")?=="true",
            "family_calendar_entity"=>family_calendar,"verified"=>false),
        "voice"=>row!(py,"enabled"=>val("EVA_HOUSEHOLD_VOICE_SESSION_ENABLED","false")?=="true",
            "speaker_mode"=>"household_speakers","devices"=>PyDict::new(py),
            "discovered_satellites"=>PyList::empty(py),"eva_voice_url"=>"","ha_entry_id"=>"","ha_entity_id"=>"",
            "ha_auto_configured"=>false,"pipeline_synced"=>false,"last_linked_at"=>py.None()),
        "holostage"=>row!(py,"enabled"=>val("EVA_HOLOSTAGE_LAN_ENABLED","true")?!="false",
            "device_label"=>"Woonkamer / Tablet"),
        "digital_work"=>row!(py,"enabled"=>val("EVA_DELEGATED_DIGITAL_ENABLED","true")?!="false","allow_public_web"=>true),
        "mail"=>row!(py,"enabled"=>!inbox.is_empty(),"inbox_id"=>inbox,"verified"=>false));
    let state = row!(py,"contract"=>"EvaApplianceState/v1",
        "profile"=>row!(py,"installation_name"=>"Eva thuis","owner_name"=>"Jaap","family_members"=>PyList::empty(py),
            "language"=>"nl-NL","time_zone"=>"Europe/Amsterdam"),
        "hardware"=>row!(py,"tier"=>tier,"monthly_spend_cents"=>0),
        "ids"=>row!(py,"tenant_id"=>val("EVA_RUNTIME_TENANT_ID","11111111-1111-1111-8111-111111111111")?,
            "installation_id"=>val("EVA_RUNTIME_INSTALLATION_ID","22222222-2222-2222-8222-222222222222")?,
            "principal_id"=>val("EVA_RUNTIME_PRINCIPAL_ID","33333333-3333-3333-8333-333333333333")?,
            "binding_id"=>val("EVA_DASHBOARD_PRINCIPAL_BINDING_ID","44444444-4444-4444-8444-444444444444")?),
        "model"=>row!(py,"mode"=>"codex","conversation_model"=>val("EVA_CONVERSATION_MODEL","gpt-6.3-astra")?,
            "reasoning_effort"=>val("EVA_CONVERSATION_REASONING_EFFORT","low")?,"selected_api_id"=>py.None()),
        "modules"=>&modules,"last_applied_at"=>py.None(),"awakening_completed"=>false,"awakening_turns"=>0,
        "guest_mode_active"=>false,"wizard_completed"=>false,
        "realtime_voice"=>row!(py,"model"=>"gpt-realtime-2.1","voice"=>"marin"),
        "main_display"=>row!(py,"enabled"=>true,"label"=>"Keuken Hoofdscherm (UniFi Connect Display)","room"=>"keuken",
             "camera_entity_id"=>"","camera_snapshot_url"=>"","wake_entity_id"=>"notify.keuken_scherm","https_port"=>8766));
    if stored.is_none() {
        return Ok(state);
    }
    let old = stored.cast::<PyDict>()?;
    for k in ["profile", "hardware", "ids", "model", "realtime_voice", "main_display"] {
        if let Ok(v) = section(old, k) {
            section(&state, k)?.update(v.as_mapping())?;
        }
    }
    if let Ok(saved) = section(old, "modules") {
        for (k, v) in modules.iter() {
            if let Some(value) = saved.get_item(k)? {
                if let Ok(data) = value.cast::<PyDict>() {
                    v.cast::<PyDict>()?.update(data.as_mapping())?;
                }
            }
        }
    }
    for k in
        ["last_applied_at", "awakening_completed", "awakening_turns", "guest_mode_active", "wizard_completed"]
    {
        let v = get(old, k)?;
        let valid = match k {
            "last_applied_at" => v.is_instance_of::<PyString>(),
            "awakening_turns" => v.is_instance_of::<PyInt>() && !v.is_instance_of::<PyBool>(),
            _ => v.is_instance_of::<PyBool>(),
        };
        if valid {
            state.set_item(k, v)?;
        }
    }
    Ok(state)
}

#[pyfunction]
fn setup_profile(state: &Map<'_>, d: &Map<'_>, language: &Obj<'_>, tiers: &Obj<'_>) -> PyResult<()> {
    let py = d.py();
    let owner = clean(d, "owner_name", "")?;
    let name = clean(d, "installation_name", "Eva thuis")?;
    let old = text(&section(state, "profile")?, "language", "nl-NL")?;
    let old = if old.trim().is_empty() { "nl-NL" } else { old.trim() };
    let lang = text(d, "language", old)?;
    let lang = language.call1((if lang.trim().is_empty() { old } else { lang.trim() },))?.getattr("code")?;
    let mut zone = clean(d, "time_zone", "Europe/Amsterdam")?;
    if zone.is_empty() {
        zone = "Europe/Amsterdam".into();
    }
    let mut family = if d.contains("family_members")? {
        fields(get(d, "family_members")?)?
            .ok_or_else(|| bad(py, "gezinsleden moeten tekst of een lijst zijn"))?
    } else {
        Vec::new()
    };
    family.truncate(12);
    if owner.is_empty() || owner.chars().count() > 80 {
        return Err(bad(py, "vul een geldige naam in (1–80 tekens)"));
    }
    if name.is_empty() || name.chars().count() > 80 {
        return Err(bad(py, "vul een geldige naam voor deze installatie in"));
    }
    let hw = section(state, "hardware")?;
    let tier = clean(d, "tier", &raw(&hw, "tier", "")?)?;
    if !tiers.contains(&tier)? {
        return Err(bad(py, "kies een geldig hardwareprofiel (compact, standard of performance)"));
    }
    let zones = py.import("zoneinfo")?;
    if let Err(e) = zones.getattr("ZoneInfo")?.call1((&zone,)) {
        if e.is_instance_of::<pyo3::exceptions::PyValueError>(py)
            || e.is_instance(py, &zones.getattr("ZoneInfoNotFoundError")?)
        {
            return Err(bad(py, "tijdzone is ongeldig (gebruik bijv. Europe/Amsterdam)"));
        }
        return Err(e);
    }
    state.set_item(
        "profile",
        row!(py,"installation_name"=>name,"owner_name"=>owner,"family_members"=>family,
        "language"=>lang,"time_zone"=>zone),
    )?;
    hw.set_item("tier", tier)
}

#[pyfunction]
fn setup_budget(state: &Map<'_>, d: &Map<'_>) -> PyResult<()> {
    let py = d.py();
    let amount = if let Some(v) = d.get_item("monthly_spend_eur")? {
        py.get_type::<pyo3::types::PyFloat>()
            .call1((v,))
            .and_then(|v| v.extract::<f64>())
            .map_err(|_| bad(py, "maandplafond moet een getal in euro zijn"))?
    } else {
        0.0
    };
    if !(0.0..=10000.0).contains(&amount) {
        return Err(bad(py, "maandplafond moet tussen € 0 en € 10.000 liggen"));
    }
    section(state, "hardware")?.set_item("monthly_spend_cents", (amount * 100.0).round_ties_even() as i64)?;
    let model = section(state, "model")?;
    for (k, options) in
        [("mode", &["codex", "api"][..]), ("reasoning_effort", &["low", "medium", "high"][..])]
    {
        let value = get(d, k)?;
        if let Ok(s) = value.extract::<&str>() {
            if options.contains(&s) {
                model.set_item(k, s)?;
            }
        }
    }
    Ok(())
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(setup_state, m)?)?;
    m.add_function(wrap_pyfunction!(setup_profile, m)?)?;
    m.add_function(wrap_pyfunction!(setup_budget, m)?)
}
