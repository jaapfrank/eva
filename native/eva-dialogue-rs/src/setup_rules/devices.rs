//! Discovery projects only public identifiers. HTTP effects stay in the host.
use super::*;
use std::collections::HashSet;

#[pyfunction]
fn setup_camera_discovery<'p>(out: &Map<'p>, rows: &Obj<'p>, service: &str) -> PyResult<()> {
    let py = out.py();
    let cameras = get(out, "cameras")?.cast_into::<PyList>()?;
    let displays = get(out, "display_entities")?.cast_into::<PyList>()?;
    let mut existing = HashSet::new();
    if !service.is_empty() {
        for row in cameras.iter() {
            existing.insert(text(row.cast::<PyDict>()?, "label", "")?.to_lowercase());
        }
    }
    let Ok(items) = rows.cast::<PyList>() else { return Ok(()) };
    for item in items.iter() {
        let Ok(d) = item.cast::<PyDict>() else { continue };
        if !service.is_empty() {
            let id = text(d, "id", "")?;
            if id.is_empty() {
                continue;
            }
            let label = text(d, "name", &id)?;
            if !existing.insert(label.to_lowercase()) {
                continue;
            }
            cameras.append(row!(py,"entity_id"=>format!("protect:{service}:{id}"),"label"=>label,
                "state"=>text(d,"state","CONNECTED")?,"source"=>"unifi_protect"))?;
            continue;
        }
        let id = text(d, "entity_id", "")?;
        let camera = id.starts_with("camera.");
        if !camera && !id.starts_with("notify.") && !id.starts_with("switch.") {
            continue;
        }
        let state = text(d, "state", "")?;
        let label = if let Ok(attrs) = section(d, "attributes") {
            text(&attrs, "friendly_name", &id)?
        } else {
            id.clone()
        };
        if camera {
            if state != "unavailable" && !id.contains("valetudo") && !id.contains("low_resolution") {
                cameras.append(row!(py,"entity_id"=>id,"label"=>label,"state"=>state,"source"=>"ha"))?;
            }
        } else {
            let both = format!("{id} {label}").to_lowercase();
            if both.contains("display") || both.contains("keuken_scherm") {
                displays.append(row!(py,"entity_id"=>id,"label"=>label,"state"=>state))?;
            }
        }
    }
    Ok(())
}

#[pyfunction]
fn setup_screen<'p>(config: &Map<'p>, available: &Map<'p>, host: &str, origin: &str) -> PyResult<Map<'p>> {
    let py = config.py();
    let port = py.get_type::<PyInt>().call1((text(config, "https_port", "8766")?,))?;
    let cameras = get(available, "cameras")?;
    let mut camera = text(config, "camera_entity_id", "")?;
    if camera.is_empty() {
        for c in cameras.try_iter()? {
            let c = c?.cast_into::<PyDict>()?;
            let label = text(&c, "label", "")?.to_lowercase();
            let preferred = ["keuken", "woonkamer", "doorbell", "deurbel"].iter().any(|k| label.contains(k));
            if camera.is_empty() || preferred {
                camera = text(&c, "entity_id", "")?;
            }
            if preferred {
                break;
            }
        }
    }
    let enabled = config.get_item("enabled")?.map_or(Ok(true), |v| v.is_truthy())?;
    Ok(row!(py,"enabled"=>enabled,"label"=>text(config,"label","Keuken Hoofdscherm (UC-Display-SE-21)")?,
        "room"=>text(config,"room","keuken")?,"camera_entity_id"=>camera,
        "camera_snapshot_url"=>text(config,"camera_snapshot_url","")?,
        "wake_entity_id"=>text(config,"wake_entity_id","notify.keuken_scherm")?,
        "https_origin"=>format!("https://{host}:{}",port.str()?),"https_port"=>port,
        "kiosk_preview_url"=>format!("{origin}/?kiosk=1"),"available_cameras"=>cameras,
        "detected_displays"=>get(available,"display_entities")?))
}

#[pyfunction]
fn setup_conversation(rows: &Bound<'_, PyList>) -> PyResult<String> {
    let mut found = None;
    for row in rows.iter() {
        let Ok(d) = row.cast::<PyDict>() else { continue };
        let id = text(d, "entity_id", "")?;
        if id == "conversation.eva2" {
            return Ok(id);
        }
        if found.is_none() && id.starts_with("conversation.") && id.to_lowercase().contains("eva") {
            found = Some(id);
        }
    }
    Ok(found.unwrap_or_else(|| "conversation.eva2".into()))
}

#[pyfunction]
fn setup_pipeline_actions<'p>(
    rows: &Bound<'p, PyList>,
    name: &str,
    satellites: Vec<String>,
) -> PyResult<Vec<(&'static str, Map<'p>)>> {
    let py = rows.py();
    let mut actions = Vec::new();
    let name = name.to_lowercase();
    for row in rows.iter() {
        let Ok(d) = row.cast::<PyDict>() else { continue };
        let id = text(d, "entity_id", "")?;
        let low = id.to_lowercase();
        if id.starts_with("select.") && ["pipeline", "assistant", "pijplijn"].iter().any(|k| low.contains(k))
        {
            let Ok(attrs) = section(d, "attributes") else { continue };
            let options = get(&attrs, "options")?;
            if !options.is_truthy()? {
                continue;
            }
            for opt in options.try_iter()? {
                let option = opt?.str()?.to_string();
                let lower = option.to_lowercase();
                if lower == name || matches!(lower.as_str(), "eva2" | "eva" | "preferred") {
                    if !option.is_empty() && !get(d, "state")?.eq(&option)? {
                        actions.push((
                            "/api/services/select/select_option",
                            row!(py,"entity_id"=>&id,"option"=>option),
                        ));
                    }
                    break;
                }
            }
        } else if id.starts_with("switch.")
            && low.contains("mute")
            && get(d, "state")?.eq("on")?
            && satellites
                .iter()
                .any(|s| s.split_once('.').is_some_and(|(_, key)| !key.is_empty() && id.contains(key)))
        {
            actions.push(("/api/services/switch/turn_off", row!(py,"entity_id"=>id)));
        }
    }
    Ok(actions)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(setup_camera_discovery, m)?)?;
    m.add_function(wrap_pyfunction!(setup_screen, m)?)?;
    m.add_function(wrap_pyfunction!(setup_conversation, m)?)?;
    m.add_function(wrap_pyfunction!(setup_pipeline_actions, m)?)
}
