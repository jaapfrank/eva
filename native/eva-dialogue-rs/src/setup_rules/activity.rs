//! Bounded notification, undo and reply views. Guest turns never receive a
//! speaker label and cannot select a household identity from free text.
use super::*;
use std::collections::HashSet;

fn values<'p>(d: &Map<'p>, key: &str) -> PyResult<Obj<'p>> {
    let v = get(d, key)?;
    if v.is_truthy()? {
        d.py().get_type::<PyList>().call1((v,))
    } else {
        Ok(PyList::empty(d.py()).into_any())
    }
}
fn strings(d: &Map<'_>, k: &str) -> PyResult<Vec<String>> {
    values(d, k)?.try_iter()?.map(|x| x?.str()?.extract()).collect()
}
fn integer(d: &Map<'_>, k: &str, otherwise: i64) -> PyResult<i64> {
    let value = get(d, k)?;
    if value.is_truthy()? {
        d.py().get_type::<PyInt>().call1((value,))?.extract()
    } else {
        Ok(otherwise)
    }
}

#[pyfunction]
fn setup_undo<'p>(
    state: &Map<'p>,
    character: &Map<'p>,
    house: &Map<'p>,
    change: &str,
    now: &str,
    label: &str,
    old: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let py = state.py();
    let profile = section(state, "profile")?;
    let person = row!(py,"family_members"=>strings(&profile,"family_members")?);
    for (k, v) in [
        ("installation_name", "Eva thuis"),
        ("owner_name", "Jaap"),
        ("language", "nl-NL"),
        ("time_zone", "Europe/Amsterdam"),
    ] {
        person.set_item(k, raw(&profile, k, v)?)?;
    }
    let mut pronouns = strings(character, "pronouns")?;
    if pronouns.is_empty() {
        pronouns = vec!["zij".into(), "haar".into()];
    }
    let character_settings = row!(py,"pronouns"=>pronouns,"temperament"=>strings(character,"temperament")?,
        "voice_qualities"=>strings(character,"voice_qualities")?,"personality_axes"=>section(character,"personality_axes")?.copy()?,
        "persona_note"=>text(character,"persona_note","")?);
    for (k, v) in [
        ("preset_id", "warm_huisgenoot"),
        ("display_name", "Eva"),
        ("language", "nl-NL"),
        ("humour", ""),
        ("proactivity", "balanced"),
        ("custom_rules", ""),
    ] {
        character_settings.set_item(k, raw(character, k, v)?)?;
    }
    let eva = section(house, "eva_profile").unwrap_or_else(|_| PyDict::new(py));
    let household = row!(py,"display_name"=>raw(&eva,"display_name","Eva")?,"persona_summary"=>raw(&eva,"persona_summary","")?,
        "tone_guidelines"=>raw(&eva,"tone_guidelines","")?,"household_rules"=>strings(&eva,"household_rules")?);
    let list = PyList::empty(py);
    list.append(row!(py,"change_id"=>change,"created_at"=>now,"label"=>limit(label,140),"undone"=>false,
        "profile"=>person,"awakening_completed"=>get(state,"awakening_completed")?.is_truthy()?,
        "guest_mode_active"=>get(state,"guest_mode_active")?.is_truthy()?,"character"=>character_settings,
        "household_eva_profile"=>household))?;
    for v in old.try_iter()? {
        if list.len() == 20 {
            break;
        }
        let v = v?;
        if v.is_instance_of::<PyDict>() {
            list.append(v)?;
        }
    }
    Ok(row!(py,"entries"=>list))
}

#[pyfunction]
fn setup_broadcast<'p>(
    ring: &Bound<'p, PyList>,
    event: &Map<'p>,
    id: &str,
    now: i64,
    live: bool,
) -> PyResult<(Map<'p>, Bound<'p, PyList>)> {
    let py = event.py();
    let url = limit(text(event, "navigate_url", "")?.trim(), 120);
    let entry = row!(py,"id"=>id,"created_ms"=>integer(event,"created_ms",now)?,
        "applied_changes"=>values(event,"applied_changes")?,"navigate_url"=>(!url.is_empty()).then_some(url),
        "target_client_id"=>limit(text(event,"target_client_id","")?.trim(),64),"live_followup"=>live);
    for (k, v) in
        [("kind", "proactive"), ("title", ""), ("text", ""), ("user_text", ""), ("outcome", "succeeded")]
    {
        entry.set_item(k, text(event, k, v)?)?;
    }
    for k in ["conjure_panel", "conjure_preset", "open_spatial_tab"] {
        entry.set_item(k, get(event, k)?)?;
    }
    let mut keep = Vec::new();
    let mut duplicate = false;
    for item in ring.iter() {
        let d = item.cast::<PyDict>()?;
        duplicate |= raw(d, "id", "None")? == id;
        if integer(d, "created_ms", 0)? >= now - 600_000 {
            keep.push(item);
        }
    }
    if !duplicate && integer(&entry, "created_ms", 0)? >= now - 600_000 {
        keep.push(entry.clone().into_any());
    }
    let start = keep.len().saturating_sub(32);
    Ok((entry, PyList::new(py, &keep[start..])?))
}

#[pyfunction]
fn setup_messages<'p>(ring: &Bound<'p, PyList>, alerts: &Obj<'p>, cutoff: i64) -> PyResult<Vec<Map<'p>>> {
    let mut seen = HashSet::new();
    let mut events = Vec::new();
    for (source, external) in [(ring.as_any(), false), (alerts, true)] {
        for event in source.try_iter()? {
            let d = event?.cast_into::<PyDict>()?;
            let at = integer(&d, "created_ms", 0)?;
            if !external && at < cutoff {
                continue;
            }
            if !seen.insert(raw(&d, "id", "None")?) {
                continue;
            }
            events.push((at, d.copy()?));
        }
    }
    events.sort_by_key(|(at, _)| *at);
    let skip = events.len().saturating_sub(16);
    Ok(events.into_iter().skip(skip).map(|(_, d)| d).collect())
}

#[pyfunction]
fn setup_recent_work<'p>(items: &Obj<'p>, maximum: usize) -> PyResult<Vec<Map<'p>>> {
    let py = items.py();
    let mut picked = Vec::new();
    for item in items.try_iter()? {
        if picked.len() == maximum {
            break;
        }
        let item = item?;
        let Ok(d) = item.cast::<PyDict>() else { continue };
        let steps = get(d, "steps")?;
        let n = if steps.is_truthy()? { steps.len()? } else { 0 };
        if n == 0 {
            let duration = get(d, "duration_s")?;
            if !duration.is_truthy()? || py.get_type::<pyo3::types::PyFloat>().call1((duration,))?.lt(1.0)? {
                continue;
            }
        }
        picked.push(row!(py,"status"=>text(d,"status","")?,"prompt"=>limit(&text(d,"prompt","")?,180),
            "outcome"=>limit(&text(d,"outcome","")?,300),"steps"=>n));
    }
    Ok(picked)
}

#[pyfunction]
fn setup_work<'p>(py: Python<'p>, age: &Obj<'p>, items: &Obj<'p>) -> PyResult<Map<'p>> {
    let running = !age.is_none();
    let elapsed = if running { (age.extract::<f64>()?.round_ties_even() as i64).max(1) } else { 0 };
    let mut latest = String::new();
    if running {
        for v in items.try_iter()? {
            let v = v?;
            let Ok(d) = v.cast::<PyDict>() else { continue };
            if !get(d, "status")?.eq("running")? {
                continue;
            }
            let steps = get(d, "steps")?;
            if steps.is_truthy()? {
                let step = steps.get_item(-1)?;
                if let Ok(d) = step.cast::<PyDict>() {
                    latest = text(d, "label", "")?;
                }
            }
            break;
        }
    }
    Ok(
        row!(py,"running"=>running,"elapsed_s"=>elapsed,"label"=>if running{"Eva is bezig met een gesprek"}else{""},"latest_step"=>latest),
    )
}

#[pyfunction]
fn setup_short_reply<'p>(
    hit: &Map<'p>,
    speaker: &Obj<'p>,
    stream: bool,
    pending: &Obj<'p>,
    before: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let py = hit.py();
    let result = row!(py,"ok"=>true,"reply_text"=>get(hit,"reply_text")?.str()?,"applied_changes"=>values(hit,"applied_changes")?,
        "conjure_panel"=>py.None(),"open_spatial_tab"=>get(hit,"open_spatial_tab")?,"navigate_url"=>get(hit,"navigate_url")?);
    if let Some(v) = hit.get_item("verified")? {
        result.set_item("verified", v)?;
    }
    if stream {
        for k in ["fastpath_kind", "latency_ms"] {
            result.set_item(k, get(hit, k)?)?;
        }
        result.set_item("close_live_session", get(hit, "close_live_session")?.is_truthy()?)?;
        result.set_item("conjure_preset", py.None())?;
        if let Ok(d) = pending.cast::<PyDict>() {
            if !d.is_empty() && !get(d, "requested_at")?.eq(before)? {
                result.set_item("conjure_panel", "integrations")?;
                result.set_item("conjure_preset", text(d, "service_kind", "auto")?)?;
            }
        }
    } else {
        result.set_item("fastpath_kind", text(hit, "fastpath_kind", "snelpad")?)?;
        result.set_item("voice_enrolled", false)?;
        result.set_item("speaker_match", speaker)?;
    }
    Ok(result)
}

#[pyfunction]
fn setup_turn<'p>(
    input: &str,
    audience: &str,
    member: &Obj<'p>,
    speaker: &Obj<'p>,
    stream: bool,
) -> PyResult<(&'static str, Map<'p>)> {
    let py = speaker.py();
    let mut message = input.to_owned();
    if audience != "guest" {
        if let Ok(evidence) = speaker.cast::<PyDict>() {
            if get(evidence, "status")?.eq("household_voice_candidate")? {
                let mut name = text(evidence, "display_name", "")?;
                if stream {
                    name.retain(|c| c.is_alphanumeric() || c.is_whitespace() || matches!(c, '_' | '-'));
                    name = limit(name.trim(), 40);
                }
                if !name.is_empty() {
                    let percentage = get(evidence, "similarity_pct")?;
                    let percent = if percentage.is_truthy()? {
                        py.get_type::<PyInt>().call1((percentage,))?.str()?.to_string()
                    } else if stream {
                        "0".into()
                    } else {
                        ((integer(evidence, "similarity_ppm", 900_000)? as f64 / 10_000.0)
                            .round_ties_even()
                            .clamp(0.0, 100.0) as i32)
                            .to_string()
                    };
                    message=format!("[Stemherkenning deze spreekbeurt: de huidige spreker is {name} ({percent}% stemmatch)] {input}");
                }
            }
        }
    }
    if stream && message.len() > 4096 {
        return Err(bad(py, "Dit bericht is te lang. Ik heb niets verstuurd."));
    }
    let body = row!(py,"text"=>message);
    if audience == "owner" {
        return Ok(("/internal/v1/dashboard/conversation/respond", body));
    }
    body.set_item("audience_mode", audience)?;
    if member.is_truthy()? {
        body.set_item("member_id", member)?;
    }
    Ok(("/internal/v1/dashboard/conversation/room-respond", body))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(setup_undo, m)?)?;
    m.add_function(wrap_pyfunction!(setup_broadcast, m)?)?;
    m.add_function(wrap_pyfunction!(setup_messages, m)?)?;
    m.add_function(wrap_pyfunction!(setup_recent_work, m)?)?;
    m.add_function(wrap_pyfunction!(setup_work, m)?)?;
    m.add_function(wrap_pyfunction!(setup_short_reply, m)?)?;
    m.add_function(wrap_pyfunction!(setup_turn, m)?)
}
