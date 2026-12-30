//! Minimal projections for the wizard, paired living stage and WebRTC startup.
//! Explicit public keys prevent provider credentials leaking to a dashboard.
use super::*;

fn dict<'p>(d: &Map<'p>, key: &str) -> PyResult<Map<'p>> {
    Ok(section(d, key).unwrap_or_else(|_| PyDict::new(d.py())))
}
fn sequence<'p>(d: &Map<'p>, key: &str) -> PyResult<Obj<'p>> {
    let v = get(d, key)?;
    if v.is_truthy()? {
        d.py().get_type::<PyList>().call1((v,))
    } else {
        Ok(PyList::empty(d.py()).into_any())
    }
}
fn attrs<'p>(data: &Obj<'p>, keys: &[&str]) -> PyResult<Map<'p>> {
    let out = PyDict::new(data.py());
    for name in keys {
        out.set_item(*name, data.getattr(*name)?)?;
    }
    Ok(out)
}

#[pyfunction]
fn setup_model<'p>(
    state: &Map<'p>,
    codex: &Obj<'p>,
    connections: &Obj<'p>,
    presets: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let out = section(state, "model")?.copy()?;
    let list = PyList::empty(state.py());
    for item in presets.try_iter()? {
        let item = item?;
        let visible = PyDict::new(state.py());
        for key in
            ["preset_id", "kind", "label", "default_model", "default_endpoint", "requires_api_key", "hint_nl"]
        {
            visible.set_item(key, item.get_item(key)?)?;
        }
        list.append(visible)?;
    }
    out.set_item("codex", codex)?;
    out.set_item("api_presets", list)?;
    out.set_item("configured_api_connections", connections)?;
    Ok(out)
}

#[pyfunction]
fn setup_hardware<'p>(
    state: &Map<'p>,
    detected: &Map<'p>,
    tiers: &Obj<'p>,
    cache: &Obj<'p>,
    root: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let py = state.py();
    let choices = PyList::empty(py);
    let wizard = !cache.is_none();
    for tier in tiers.try_iter()? {
        let tier = tier?;
        let row = attrs(&tier, &["label", "summary"])?;
        row.set_item(if wizard { "tier" } else { "tier_id" }, tier.getattr("tier")?)?;
        if wizard {
            row.set_item(
                "postgres_shared_buffers_mb",
                cache.call1((root, tier.getattr("postgres_shared_buffers_mb")?))?,
            )?;
            row.set_item("hindsight_threads", tier.getattr("hindsight_threads")?)?;
        }
        choices.append(row)?;
    }
    let hw = section(state, "hardware")?;
    let amount = if let Some(v) = hw.get_item("monthly_spend_cents")? {
        py.get_type::<PyInt>().call1((v,))?
    } else {
        py.get_type::<PyInt>().call0()?
    };
    if wizard {
        let out = detected.copy()?;
        out.set_item("selected_tier", get(&hw, "tier")?)?;
        out.set_item("monthly_spend_eur", amount.extract::<f64>()? / 100.0)?;
        out.set_item("tiers", choices)?;
        Ok(out)
    } else {
        Ok(row!(py,"tier"=>hw.get_item("tier")?.unwrap_or(get(detected,"recommended_tier")?),
            "monthly_spend_cents"=>amount,"detected"=>detected,"tiers"=>choices))
    }
}

#[pyfunction]
fn setup_presets<'p>(presets: &Obj<'p>, themes: bool) -> PyResult<Bound<'p, PyList>> {
    let py = presets.py();
    let out = PyList::empty(py);
    for p in presets.try_iter()? {
        let p = p?;
        let row = attrs(&p, &["preset_id", "label", "tagline", "proactivity"])?;
        if themes {
            let label = raw(&row, "label", "")?;
            let (color, accent, orb) = match raw(&row, "preset_id", "")?.as_str() {
                "warm_huisgenoot" => ("#38bdf8", "#10b981", "Warm & Gezellig"),
                "nuchter_direct" => ("#22d3ee", "#818cf8", "Scherp & Droog"),
                "creatief_nieuwsgierig" => ("#c084fc", "#f472b6", "Speels & Creatief"),
                "kalm_zorgvuldig" => ("#34d399", "#64748b", "Rustig op Achtergrond"),
                _ => ("#38bdf8", "#10b981", label.as_str()),
            };
            row.set_item("color", color)?;
            row.set_item("accent", accent)?;
            row.set_item("orb", orb)?;
        } else {
            for k in ["temperament", "voice_qualities"] {
                row.set_item(k, py.get_type::<PyList>().call1((p.getattr(k)?,))?)?;
            }
            row.set_item("humour", p.getattr("humour")?)?;
        }
        out.append(row)?;
    }
    Ok(out)
}

#[pyfunction]
fn setup_eva<'p>(c: &Map<'p>, house: &Map<'p>, presets: &Obj<'p>, fallback: &Obj<'p>) -> PyResult<Map<'p>> {
    let py = c.py();
    let profile = dict(house, "eva_profile")?;
    let stage = fallback.is_none();
    let out = PyDict::new(py);
    for (k, v) in [
        ("display_name", "Eva"),
        ("preset_id", "warm_huisgenoot"),
        ("proactivity", "balanced"),
        ("humour", ""),
    ] {
        if stage {
            out.set_item(k, c.get_item(k)?.unwrap_or_else(|| PyString::new(py, v).into_any()))?;
        } else if matches!(k, "humour" | "proactivity") {
            out.set_item(k, text(c, k, &fallback.getattr(k)?.extract::<String>()?)?)?;
        } else {
            out.set_item(k, text(c, k, v)?)?;
        }
    }
    for k in ["temperament", "voice_qualities", "example_responses"] {
        if !stage && k != "example_responses" && !get(c, k)?.is_truthy()? {
            out.set_item(k, py.get_type::<PyList>().call1((fallback.getattr(k)?,))?)?;
        } else {
            out.set_item(k, sequence(c, k)?)?;
        }
    }
    out.set_item("personality_axes", dict(c, "personality_axes")?.copy()?)?;
    for k in ["persona_summary", "tone_guidelines"] {
        out.set_item(k, text(&profile, k, &text(c, k, "")?)?)?;
    }
    if stage {
        out.set_item("persona_note", text(c, "persona_note", "")?)?;
        out.set_item("presets", setup_presets(presets, true)?)?;
    }
    Ok(out)
}

#[pyfunction]
pub(super) fn setup_core_rule(rule: &str) -> bool {
    let s = rule.trim().to_lowercase();
    [
        "het kerngezin bestaat uitsluitend uit",
        "andere personen (buren, familie, bezoekers",
        "val het gezin niet lastig met losse",
        "niet overleggen maar direct doen:",
        "eigen omgeving:",
        "home assistant:",
        "koppelingen & kluis:",
        "zelfbouw & onderzoek",
        "los-het-zelf-op keten",
        "aide² zelfherstel",
        "eigen eva-modules",
        "volledige omgevingscontrole",
    ]
    .iter()
    .any(|prefix| s.starts_with(prefix))
}
#[pyfunction]
fn setup_household<'p>(
    state: &Map<'p>,
    house: &Map<'p>,
    context: &str,
    enrolled: &Obj<'p>,
    shield: bool,
    reason: &str,
    resolve: &Obj<'p>,
    languages: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let py = state.py();
    let profile = section(state, "profile")?;
    let guest = shield || get(state, "guest_mode_active")?.is_truthy()?;
    let owner = if context == "realtime" {
        text(&profile, "owner_name", "Jaap")?
    } else {
        raw(&profile, "owner_name", "Jaap")?
    };
    let out = row!(py,"owner_name"=>owner,"family_members"=>sequence(&profile,"family_members")?,"guest_mode_active"=>guest);
    if context != "realtime" {
        let members = PyList::empty(py);
        if context != "reply" {
            for raw in sequence(house, "members")?.try_iter()? {
                let raw = raw?;
                let Ok(m) = raw.cast::<PyDict>() else { continue };
                if !get(m, "status")?.eq("active")? {
                    continue;
                }
                let id = text(m, "member_id", "")?;
                members.append(row!(py,"member_id"=>&id,"display_name"=>text(m,"display_name","")?,
                    "role"=>text(m,"role","gezin")?,"notes"=>text(m,"notes","")?,
                    "voice_enrolled"=>enrolled.contains(&id)?))?;
            }
        }
        out.set_item("privacy_shield_active", guest)?;
        out.set_item("privacy_shield_reason", reason)?;
        out.set_item("members", members)?;
        if !context.is_empty() {
            return Ok(out);
        }
    }
    let eva = dict(house, "eva_profile")?;
    let rules = sequence(&eva, "household_rules")?
        .try_iter()?
        .map(|r| r?.str()?.extract::<String>())
        .collect::<PyResult<Vec<_>>>()?;
    let custom = rules.iter().filter(|s| !setup_core_rule(s)).collect::<Vec<_>>();
    out.set_item("custom_rules", custom)?;
    out.set_item("language", resolve.call1((text(&profile, "language", "nl-NL")?,))?.getattr("code")?)?;
    if context.is_empty() {
        out.set_item("installation_name", raw(&profile, "installation_name", "Eva thuis")?)?;
        out.set_item("supported_languages", py.get_type::<PyList>().call1((languages,))?)?;
        out.set_item("all_rules", rules)?;
    }
    Ok(out)
}

#[pyfunction]
fn setup_catalog<'p>(mods: &Map<'p>, catalog: &Obj<'p>, view: &str, info: &Map<'p>) -> PyResult<Map<'p>> {
    let py = mods.py();
    let voice = dict(mods, "voice")?;
    let policy = get(info, "policy")?;
    let policy = policy.cast::<PyDict>().ok();
    let active = if let Some(p) = policy { get(p, "state")?.eq("enabled")? } else { false };
    let auto = get(&voice, "ha_auto_configured")?.is_truthy()?;
    let sats = sequence(&voice, "discovered_satellites")?;
    let mut devices = dict(&voice, "devices")?;
    if devices.is_empty() {
        if let Some(p) = policy {
            devices = dict(p, "devices")?;
        }
    }
    let health = text(info, "ha_health", "unconfigured")?;
    let connected = get(info, "ha_ready")?.is_truthy()? && health != "auth_invalid";
    let items = PyList::empty(py);
    for cat in catalog.try_iter()? {
        let cat = cat?;
        let id = cat.getattr("module_id")?.extract::<String>()?;
        let cfg = dict(mods, &id)?;
        let on = get(&cfg, "enabled")?.is_truthy()?;
        let item =
            attrs(&cat, if view == "realtime" { &["title"] } else { &["title", "summary", "ram_hint"] })?;
        if view == "wizard" {
            let copy = cfg.copy()?;
            copy.set_item("secret_present", get(info, &id)?.is_truthy()?)?;
            item.set_item("module_id", id)?;
            item.set_item("has_connection_test", cat.getattr("has_connection_test")?)?;
            item.set_item("config", copy)?;
        } else {
            item.set_item("id", &id)?;
            item.set_item("enabled", on)?;
            if view == "stage" {
                let label = match id.as_str() {
                    "voice" if on && auto => {
                        let count = if sats.is_truthy()? { sats.len()? } else { devices.len() };
                        format!("✓ Actief & Hey Eva gekoppeld ({count} speaker(s))")
                    }
                    "voice" if on && active => "✓ Aan · Spraakpoort actief op LAN".into(),
                    "voice" => "Uitgeschakeld".into(),
                    "smart_home" if health == "auth_invalid" => "⚠️ Sleutel verlopen (HTTP 401)".into(),
                    "smart_home" if connected => "✓ Actief verbonden".into(),
                    _ if !on => "Uitgeschakeld".into(),
                    "smart_home" => "Aan · wacht op token".into(),
                    "telegram" | "mail" if get(info, &id)?.is_truthy()? => "✓ Actief gekoppeld".into(),
                    "telegram" => "Aan · wacht op QR-koppeling".into(),
                    "mail" => "Aan · wacht op postvak".into(),
                    _ => "✓ Ingeschakeld".into(),
                };
                item.set_item("status_label", label)?;
            }
        }
        items.append(item)?;
    }
    let details = row!(py,"enabled"=>get(&voice,"enabled")?.is_truthy()?,"ha_auto_configured"=>auto);
    if view == "stage" {
        details.set_item("policy_active", active)?;
        details.set_item("ha_connected", connected)?;
        details.set_item("discovered_satellites", sats)?;
        details.set_item("linked_devices", devices.copy()?)?;
        details.set_item("ha_entity_id", text(&voice, "ha_entity_id", "")?)?;
        details.set_item("pipeline_synced", get(&voice, "pipeline_synced")?.is_truthy()?)?;
        details.set_item("last_linked_at", get(&voice, "last_linked_at")?)?;
        details.set_item("zip_download_path", "/internal/v1/appliance/ha-voice/eva2_voice.zip")?;
        for key in ["token_present", "eva_voice_url", "wyoming_stt_port", "wyoming_endpoint"] {
            details.set_item(key, get(info, key)?)?;
        }
    }
    Ok(row!(py,"items"=>items,"ha_voice"=>details))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(setup_catalog, m)?)?;
    m.add_function(wrap_pyfunction!(setup_household, m)?)?;
    m.add_function(wrap_pyfunction!(setup_eva, m)?)?;
    m.add_function(wrap_pyfunction!(setup_presets, m)?)?;
    m.add_function(wrap_pyfunction!(setup_core_rule, m)?)?;
    m.add_function(wrap_pyfunction!(setup_hardware, m)?)?;
    m.add_function(wrap_pyfunction!(setup_model, m)?)
}
