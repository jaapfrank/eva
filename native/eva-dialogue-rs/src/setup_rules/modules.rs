//! Configuration inputs. A token is only returned for the private writer;
//! neither it nor its path ever becomes part of the persisted public module.
use super::*;

fn flag(d: &Map<'_>, k: &str, default: bool) -> PyResult<bool> {
    d.get_item(k)?.map_or(Ok(default), |v| v.is_truthy())
}
#[pyfunction]
fn setup_module<'p>(
    id: &str,
    config: &Map<'p>,
    d: &Map<'p>,
    probe: &Obj<'p>,
) -> PyResult<(String, String, String)> {
    let py = d.py();
    let enabled = flag(d, "enabled", flag(config, "enabled", false)?)?;
    config.set_item("enabled", enabled)?;
    let mut uid = String::new();
    let (path, key, error) = match id {
        "telegram" => ("telegram-bot-token", "bot_token", "Telegram bot-token heeft een ongeldig formaat"),
        "smart_home" => ("home-assistant-token", "token", "Home Assistant-token is te kort of ongeldig"),
        "mail" => ("eva-agentmail-api-key", "api_key", "E-mail API-sleutel is te kort"),
        _ => ("", "", ""),
    };
    let token = if key.is_empty() { String::new() } else { clean(d, key, "")? };
    let previous = |k: &str, default: &str| clean(d, k, &raw(config, k, default)?);
    if id == "smart_home" {
        let url = previous("url", "")?;
        let url = url.trim_end_matches('/');
        if enabled && !url.is_empty() {
            if let Err(e) = probe.call((), Some(&row!(py,"base_url"=>url))) {
                if e.is_instance_of::<pyo3::exceptions::PyValueError>(py) {
                    return Err(bad(py, &format!("ongeldige Home Assistant-URL: {}", e.value(py).str()?)));
                }
                return Err(e);
            }
            if !get(config, "url")?.eq(url)? {
                config.set_item("family_calendar_entity", "")?;
            }
            config.set_item("url", url)?;
        }
        config.set_item("allow_effects", flag(d, "allow_effects", flag(config, "allow_effects", false)?)?)?;
    }
    if !token.is_empty() {
        if token.chars().count() < 16 || (id != "mail" && token.bytes().any(|c| c <= 32)) {
            return Err(bad(py, error));
        }
        config.set_item("verified", false)?;
    }
    match id {
        "telegram" => {
            uid = previous("owner_user_id", "")?;
            if !uid.is_empty() {
                if !PyString::new(py, &uid).call_method0("isdigit")?.is_truthy()? {
                    return Err(bad(py, "Telegram gebruikers-ID moet uit cijfers bestaan"));
                }
                config.set_item("owner_user_id", &uid)?;
            }
        }
        "voice" => {
            let mode = raw(d, "speaker_mode", &raw(config, "speaker_mode", "browser_and_phone")?)?;
            if !matches!(mode.as_str(), "browser_and_phone" | "household_speakers") {
                return Err(bad(py, "ongeldige spraakmodus"));
            }
            config.set_item("speaker_mode", mode)?;
        }
        "holostage" => {
            config.set_item("device_label", limit(&previous("device_label", "Tablet / Scherm")?, 80))?
        }
        "digital_work" => config.set_item("allow_public_web", flag(d, "allow_public_web", true)?)?,
        "mail" => {
            let inbox = previous("inbox_id", "")?;
            if !inbox.is_empty() {
                config.set_item("inbox_id", inbox)?;
            }
        }
        _ => (),
    }
    Ok((path.into(), token, uid))
}

fn selected_voice(spec: &Obj<'_>, voice: &str) -> PyResult<String> {
    if spec.get_item("voices")?.contains(voice)? {
        Ok(voice.to_owned())
    } else {
        spec.get_item("default_voice")?.extract()
    }
}

// Setup and all microphone surfaces use the same catalog and default.
// Only reading saved preferences tolerates legacy or retired model IDs.
#[pyfunction]
fn live_voice_choice<'p>(config: &Map<'p>, models: &Map<'p>) -> PyResult<Map<'p>> {
    let py = config.py();
    let name = raw(config, "model", "")?;
    let id = if name == "gemini-3.8-live" { "gemini-live-1" } else { &name };
    let catalog = models.values();
    let spec = match models.get_item(id)? {
        Some(entry) => entry,
        None => catalog.get_item(0)?,
    };
    let requested = get(config, "voice")?.extract::<String>().unwrap_or_default();
    let voice = selected_voice(&spec, &requested)?;
    let voices = spec.get_item("voices")?.extract::<Vec<String>>()?;
    Ok(row!(py, "model"=>spec.get_item("model_id")?, "voice"=>voice, "voices"=>voices,
        "transport"=>spec.get_item("transport")?, "models"=>catalog))
}

#[pyfunction]
fn setup_realtime<'p>(d: &Map<'p>, previous: &Obj<'p>, models: &Obj<'p>) -> PyResult<(Map<'p>, Map<'p>)> {
    let py = d.py();
    let model = text(d, "model", "gpt-realtime-2.1")?;
    let model = model.trim();
    if !models.contains(model)? {
        return Err(bad(py, "onbekend realtime spraakmodel"));
    }
    let spec = models.get_item(model)?;
    let voice = selected_voice(&spec, text(d, "voice", "")?.trim())?;
    let key = text(d, "api_key", "")?;
    let key = key.trim();
    let allow = if d.contains("allow_paid_audio_api")? {
        flag(d, "allow_paid_audio_api", false)?
    } else if !key.is_empty() {
        true
    } else if let Ok(prev) = previous.cast::<PyDict>() {
        flag(prev, "allow_paid_audio_api", false)?
    } else {
        false
    };
    let config = row!(py,"model"=>model,"voice"=>voice,"allow_paid_audio_api"=>allow);
    let service = if key.is_empty() {
        PyDict::new(py)
    } else {
        let (slot, title, url) = if spec.get_item("provider")?.eq("gemini_live")? {
            ("gemini_live", "Google Gemini Live 1 Sleutel", "https://generativelanguage.googleapis.com")
        } else {
            ("openai_realtime", "OpenAI Realtime 2.1 Sleutel", "https://api.openai.com")
        };
        row!(py,"service_id"=>slot,"service_kind"=>slot,"title"=>title,"base_url"=>url,
            "auth_mode"=>"api_key","secret"=>key,"run_probe"=>false)
    };
    Ok((config, service))
}

#[pyfunction]
fn setup_ha_inventory<'p>(rows: &Obj<'p>) -> PyResult<Map<'p>> {
    let mut allow = Vec::<String>::new();
    let (mut lights, mut switches, mut sensors, mut total) = (0, 0, 0, 0);
    if let Ok(items) = rows.cast::<PyList>() {
        total = items.len();
        for row in items.iter() {
            let Ok(item) = row.cast::<PyDict>() else { continue };
            let id = text(item, "entity_id", "")?;
            let id = id.trim();
            let Some((domain, key)) = id.split_once('.') else { continue };
            if key.is_empty() {
                continue;
            }
            match domain {
                "light" => lights += 1,
                "switch" => switches += 1,
                "sensor" | "binary_sensor" => {
                    sensors += 1;
                    continue;
                }
                _ => continue,
            }
            if allow.len() < 8000
                && key.bytes().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'_')
            {
                allow.push(format!("{id}:turn_on"));
                allow.push(format!("{id}:turn_off"));
            }
        }
    }
    if allow.is_empty() {
        allow.extend(["switch.eva_appliance:turn_on".into(), "switch.eva_appliance:turn_off".into()]);
    }
    Ok(
        row!(rows.py(),"lights"=>lights,"switches"=>switches,"sensors"=>sensors,"total"=>total,"allowlist"=>allow),
    )
}

#[pyfunction]
fn setup_display(config: &Map<'_>, d: &Map<'_>) -> PyResult<()> {
    if d.contains("label")? {
        let label = words(&text(d, "label", "")?, 80);
        if !label.is_empty() {
            config.set_item("label", label)?;
        } else if !config.contains("label")? {
            config.set_item("label", "Hoofdscherm")?;
        }
    }
    if d.contains("room")? {
        let mut room = String::new();
        let mut space = false;
        for c in text(d, "room", "keuken")?.to_lowercase().chars() {
            if c.is_ascii_lowercase() || c.is_ascii_digit() || matches!(c, '_' | '-') {
                if space {
                    room.push('_');
                }
                room.push(c);
                space = false;
            } else {
                space = true;
            }
        }
        let room = room.trim_matches('_');
        config.set_item("room", if room.is_empty() { "keuken" } else { room })?;
    }
    for (k, n) in [("camera_entity_id", 120), ("camera_snapshot_url", 300), ("wake_entity_id", 120)] {
        if d.contains(k)? {
            config.set_item(k, limit(text(d, k, "")?.trim(), n))?;
        }
    }
    Ok(())
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(setup_module, m)?)?;
    m.add_function(wrap_pyfunction!(setup_realtime, m)?)?;
    m.add_function(wrap_pyfunction!(live_voice_choice, m)?)?;
    m.add_function(wrap_pyfunction!(setup_ha_inventory, m)?)?;
    m.add_function(wrap_pyfunction!(setup_display, m)?)
}
