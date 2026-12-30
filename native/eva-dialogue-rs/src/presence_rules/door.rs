//! Home Assistant discovery, cooldowns and delivery planning. A named sensor
//! by itself cannot establish either an empty home or a delivery.
use super::*;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(presence_topology, m)?)?;
    m.add_function(wrap_pyfunction!(presence_camera, m)?)?;
    m.add_function(wrap_pyfunction!(presence_trigger, m)?)?;
    m.add_function(wrap_pyfunction!(presence_transition, m)?)?;
    m.add_function(wrap_pyfunction!(presence_reserve, m)?)?;
    m.add_function(wrap_pyfunction!(presence_resident, m)?)?;
    m.add_function(wrap_pyfunction!(presence_action, m)?)
}
fn contains(s: &str, terms: &[&str]) -> bool {
    terms.iter().any(|k| s.contains(*k))
}
fn numbered(s: &str) -> Option<(&str, &str)> {
    let (base, num) = s.rsplit_once('_')?;
    (!num.is_empty() && num.bytes().all(|b| b.is_ascii_digit())).then_some((base, &s[base.len()..]))
}
#[pyfunction]
fn presence_trigger(entity: &str) -> Option<&'static str> {
    let id = entity.trim().to_ascii_lowercase();
    let obj = id.strip_prefix("binary_sensor.")?;
    if contains(obj, &["occupancy", "count", "home", "zone", "away"]) {
        return None;
    }
    let name = numbered(obj).map_or(obj, |(head, _)| head);
    ["person_detected", "persoon_gedetecteerd", "person", "persoon"]
        .iter()
        .any(|k| name.strip_suffix(*k).is_some_and(|p| p.is_empty() || p.ends_with('_')))
        .then_some("camera_person")
}
type Transition<'p> = (String, String, String, Obj<'p>, Obj<'p>);
#[pyfunction]
fn presence_transition<'p>(frame: &Obj<'p>) -> PyResult<Option<Transition<'p>>> {
    if !frame.is_instance_of::<PyDict>() || !get(frame, "type")?.eq("event")? {
        return Ok(None);
    }
    let event = get(frame, "event")?;
    if !event.is_instance_of::<PyDict>() {
        return Ok(None);
    }
    let data = get(&event, "data")?;
    if !data.is_instance_of::<PyDict>() {
        return Ok(None);
    }
    let eid = text(&data, "entity_id")?;
    let new = get(&data, "new_state")?;
    if eid.is_empty() || !new.is_instance_of::<PyDict>() {
        return Ok(None);
    }
    let before = get(&data, "old_state")?;
    let old = if before.is_instance_of::<PyDict>() { text(&before, "state")? } else { String::new() };
    let state = text(&new, "state")?;
    if state.is_empty() || old == state {
        return Ok(None);
    }
    let attrs = get(&new, "attributes")?;
    let attrs = if attrs.is_instance_of::<PyDict>() { attrs } else { PyDict::new(frame.py()).into_any() };
    Ok(Some((eid, old, state, new, attrs)))
}

#[pyfunction]
fn presence_topology<'p>(states: &Obj<'p>) -> PyResult<Obj<'p>> {
    let (mut speaker, mut lcd, mut cam, mut parcel, mut tts): (String, String, String, String, String) =
        Default::default();
    let (mut seen, mut home, mut all_away) = (false, false, true);
    for row in states.try_iter()? {
        let row = row?;
        let eid = text(&row, "entity_id")?;
        let low = eid.to_lowercase();
        let bell = contains(&low, &["doorbell", "deurbel"]);
        let front = bell || low.contains("voordeur");
        match low.split_once('.').map(|(domain, _)| domain) {
            Some("person") => {
                let state = text(&row, "state")?.to_lowercase();
                seen = true;
                home |= state == "home";
                all_away &= state == "not_home";
            }
            Some("media_player") if front && low.contains("speaker") => {
                if text(&row, "state")? != "unavailable" || speaker.is_empty() {
                    speaker = eid;
                }
            }
            Some("text") if bell => lcd = eid,
            Some("camera") if front => {
                if contains(&low, &["package", "pakket"]) {
                    parcel = eid;
                } else if low.contains("high") || cam.is_empty() {
                    cam = eid;
                }
            }
            Some("tts") if tts.is_empty() || low.contains("piper") => tts = eid,
            _ => (),
        }
    }
    if tts.is_empty() {
        tts = "tts.piper".into();
    }
    Ok(record!(states.py(),"speaker_entity_id"=>speaker,"lcd_text_entity_id"=>lcd,
            "main_camera_id"=>cam,"package_camera_id"=>parcel,"tts_engine_id"=>tts,
            "someone_home"=>home || !seen,"confirmed_away"=>seen && all_away))
}
fn folded(py: Python<'_>, s: &str) -> PyResult<String> {
    if s.is_ascii() {
        Ok(s.to_ascii_lowercase())
    } else {
        pyo3::types::PyString::new(py, s).call_method0("casefold")?.extract()
    }
}
fn camera_label(name: &str) -> &str {
    let suffix = "High resolution channel";
    let mut label = name;
    if let Some(i) = name.len().checked_sub(suffix.len()) {
        if name.get(i..).is_some_and(|s| s.eq_ignore_ascii_case(suffix))
            && name[..i].ends_with(char::is_whitespace)
        {
            label = &name[..i];
        }
    }
    if label.trim().is_empty() {
        name
    } else {
        label.trim()
    }
}
#[pyfunction]
fn presence_camera(entity: &str, hint: &str, states: &Obj<'_>) -> PyResult<(String, String)> {
    let py = states.py();
    let query = folded(py, hint)?;
    let tokens: Vec<_> =
        query.split(|c: char| !c.is_ascii_alphanumeric()).filter(|s| s.len() >= 2).collect();
    let suffix = numbered(entity.trim()).map(|(_, n)| n);
    // Retain a unique highest score only. Ties cannot identify a camera.
    let mut best = 0;
    let mut winner = None;
    for row in states.try_iter()? {
        let row = row?;
        let eid = text(&row, "entity_id")?;
        let low = eid.to_lowercase();
        if !low.starts_with("camera.")
            || contains(&low, &["low_resolution", "valetudo", "package"])
            || text(&row, "state")? == "unavailable"
        {
            continue;
        }
        let attrs = get(&row, "attributes")?;
        let mut name =
            if attrs.is_instance_of::<PyDict>() { text(&attrs, "friendly_name")? } else { String::new() };
        if name.is_empty() {
            name = eid.clone();
        }
        let label = folded(py, &name)?;
        let id = folded(py, &eid)?;
        let mut score = 0i64;
        if !query.is_empty() {
            if label.contains(&query) {
                score += 40;
            }
            if low.contains(&query) {
                score += 25;
            }
        }
        for &token in &tokens {
            if label.contains(token) || id.contains(token) {
                score += 10;
            }
        }
        if score == 0 {
            continue;
        }
        if let Some(n) = suffix {
            score += if low.ends_with(n) { 20 } else { -15 };
        } else if numbered(&low).is_some() {
            score -= 10;
        }
        if low.contains("high") {
            score += 5;
        }
        if score > best {
            best = score;
            winner = Some((eid, camera_label(&name).to_owned()));
        } else if score == best {
            winner = None;
        }
    }
    Ok(winner.unwrap_or_else(|| (String::new(), if hint.is_empty() { entity } else { hint }.to_owned())))
}
fn recent(now: f64, last: f64, seconds: f64) -> bool {
    last > 0. && now - last < seconds
}
fn claim(times: &Obj<'_>, key: &str, now: f64, seconds: f64, force: bool) -> PyResult<bool> {
    let d = times.cast::<PyDict>()?;
    let last = d.get_item(key)?.map(|t| t.extract::<f64>()).transpose()?.unwrap_or_default();
    if !force && recent(now, last, seconds) {
        return Ok(false);
    }
    // Evict old identities without forgetting concurrent, still-active timers.
    if d.len() >= 64 {
        let mut stale = Vec::new();
        for (k, v) in d.iter() {
            if !recent(now, v.extract()?, seconds) {
                stale.push(k);
            }
        }
        for k in stale {
            d.del_item(k)?;
        }
    }
    d.set_item(key, now)?;
    Ok(true)
}
#[pyfunction]
fn presence_reserve<'p>(ctrl: &Obj<'p>, kind: &str, entity: &str, now: f64) -> PyResult<Option<Obj<'p>>> {
    let py = ctrl.py();
    let status =
        |s: &str| -> PyResult<Option<Obj<'p>>> { Ok(Some(record!(py,"status"=>s,"trigger"=>kind))) };
    if kind == "camera_person" {
        if claim(
            &ctrl.getattr("_last_camera_person_mono")?,
            &entity.trim().to_lowercase(),
            now,
            60.,
            false,
        )? {
            return Ok(None);
        }
        return Ok(Some(record!(py,"status"=>"debounced","trigger"=>kind,"entity_id"=>entity)));
    }
    let ring = recent(now, ctrl.getattr("_last_ring_mono")?.extract()?, 12.);
    let package = recent(now, ctrl.getattr("_last_package_mono")?.extract()?, 15.);
    let (key, blocked) = match kind {
        "ring" => ("_last_ring_mono", ring),
        "package" => ("_last_package_mono", package),
        _ if ring || package => return status("superseded"),
        _ => ("_last_person_mono", recent(now, ctrl.getattr("_last_person_mono")?.extract()?, 90.)),
    };
    if blocked {
        return status("debounced");
    }
    ctrl.setattr(key, now)?;
    Ok(None)
}
#[pyfunction]
fn presence_resident<'p>(faces: &Obj<'p>, recognized: &Obj<'p>) -> PyResult<Option<Obj<'p>>> {
    if !resident(recognized)? {
        return Ok(None);
    }
    for face in faces.try_iter()? {
        if !face?.is(recognized) {
            continue;
        }
        let public = PyDict::new(faces.py());
        for (k, v) in recognized.cast::<PyDict>()?.iter() {
            let name = k.str()?.to_string();
            if !matches!(name.as_str(), "role" | "member_id") {
                public.set_item(name, v)?;
            }
        }
        return Ok(Some(public.into_any()));
    }
    Ok(None)
}

const GREETING: &str = "Hoi! Ik geef even door dat er iemand voor de deur staat.";
fn action<'p>(
    result: Obj<'p>,
    title: &str,
    message: &str,
    kind: &str,
    speech: &str,
    telegram: bool,
    photo: bool,
) -> PyResult<Obj<'p>> {
    Ok(record!(result.py(),"result"=>result,"title"=>title,"message"=>message,"kind"=>kind,
        "speech"=>speech,"telegram"=>telegram,"photo"=>photo))
}
fn quiet<'p>(result: Obj<'p>) -> PyResult<Obj<'p>> {
    Ok(record!(result.py(),"result"=>result))
}
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn presence_action<'p>(
    welcomed: &Obj<'p>,
    now: f64,
    trigger: &str,
    recognized: &Obj<'p>,
    topology: &Obj<'p>,
    scene: &str,
    camera: &str,
    place: &str,
    dimensions: (u32, u32),
    usable: bool,
) -> PyResult<Obj<'p>> {
    let py = welcomed.py();
    let home = get(topology, "someone_home")?.is_truthy()?;
    let outdoor = trigger == "camera_person";
    let (width, height) = dimensions;
    if !recognized.is_none() {
        let household = resident(recognized)?;
        let mut name = text(recognized, "person_label")?;
        if name.is_empty() {
            name = if household { "thuis" } else { "Bekende" }.to_owned();
        }
        if household || outdoor {
            let mut id = text(recognized, "member_id")?;
            if id.is_empty() {
                id = name.to_lowercase();
            }
            if !claim(welcomed, &id, now, 900., trigger == "ring")? {
                let status = if household { "resident_cooldown" } else { "visitor_cooldown" };
                let result = record!(py,"status"=>status,"person"=>name);
                if outdoor {
                    result.set_item("camera", camera)?;
                }
                return quiet(result);
            }
        }
        return match (outdoor, household) {
            (true, true) => action(
                record!(py,"status"=>"camera_resident_recognized","person"=>&name,"camera"=>camera,
                "width_px"=>width,"height_px"=>height),
                "H\u{e9}, daar ben je!",
                &format!("Hoi {name}! Ik zie je{place}."),
                "camera_resident_arrival",
                "",
                false,
                false,
            ),
            (true, false) => action(
                record!(py,"status"=>"camera_known_visitor_recognized","person"=>&name,"camera"=>camera),
                "Een bekend gezicht",
                &format!("Volgens mij zag ik {name}{place}."),
                "camera_known_visitor",
                "",
                true,
                true,
            ),
            (false, true) => {
                let message = format!("Welkom thuis, {name}!");
                action(
                    record!(py,"status"=>"resident_welcomed","person"=>name),
                    "Welkom thuis",
                    &message,
                    "resident_arrival",
                    &message,
                    false,
                    false,
                )
            }
            (false, false) => action(
                record!(py,"status"=>"known_visitor_handled","person"=>&name,"someone_home"=>home),
                "Bekende aan de deur",
                &format!("Volgens mij staat {name} voor de deur."),
                "doorbell_alert",
                GREETING,
                true,
                true,
            ),
        };
    }
    if outdoor {
        if home {
            return quiet(record!(py,"status"=>"camera_quiet_person_observed","camera"=>camera,
            "someone_home"=>true,"width_px"=>width,"height_px"=>height));
        }
        return action(
            record!(py,"status"=>"camera_away_person_notified","camera"=>camera),
            "Even opletten",
            &format!("Er lijkt iemand{place} te zijn. Ik kan niet goed zien wie."),
            "camera_away_person",
            "",
            true,
            usable,
        );
    }
    if !matches!(trigger, "ring" | "package") {
        return quiet(record!(py,"status"=>if home{"quiet_person_observed"}else{"away_person_observed"},
            "someone_home"=>home,"is_courier"=>false));
    }
    let courier = scene == "courier";
    if trigger == "package" && !courier {
        if scene != "parcel" {
            return quiet(record!(py,"status"=>"unconfirmed_package","is_courier"=>false));
        }
        return action(
            record!(py,"status"=>"parcel_seen","is_courier"=>false),
            "Voordeur",
            "\u{1f4e6} Ik zie een pakket bij de voordeur.",
            "doorbell_alert",
            "",
            true,
            true,
        );
    }
    // A package-only camera cannot have supplied a courier identification.
    if courier && !home && get(topology, "confirmed_away")?.extract::<bool>().ok() == Some(true) {
        let plan = action(
            record!(py,"status"=>"away_courier_observed","is_courier"=>true),
            "Voordeur",
            "\u{1f4e6} Er staat een bezorger met een pakket bij de voordeur.",
            "doorbell_alert",
            "Hoi! Wil je het pakketje achter in de schuur leggen?",
            true,
            true,
        )?;
        plan.set_item("followup", true)?;
        return Ok(plan);
    }
    action(
        record!(py,"status"=>if home{"someone_home_notified"}else{"visitor_notified"},"is_courier"=>courier),
        "Voordeur",
        if courier { "Er staat een bezorger voor de deur." } else { "Er is net aangebeld." },
        "doorbell_alert",
        GREETING,
        true,
        true,
    )
}
