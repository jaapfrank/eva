//! Explicit ordinary-light commands. The provider owns authorization, dispatch
//! and fresh reads. A selection itself never grants permission to switch.
use super::*;

const ALL: &str = "alle lampen";

fn request(py: Python<'_>, text: &str) -> PyResult<Option<(String, bool, String)>> {
    py.import("eva.adapters.local_tokenizer")?.call_method0("native_text")?
        .call_method1("voice_light_request", (text,))?.extract()
}

#[pyfunction]
fn ha_light_call<'p>(turn: &Obj<'p>, name: &str) -> PyResult<Option<Obj<'p>>> {
    let py = turn.py();
    let audience = turn.getattr("audience")?.getattr("kind")?;
    if (!audience.eq("private_person")? && !audience.eq("household")?)
        || turn.getattr("conversation_id")?.call_method1("startswith", ("household:guest:",))?.is_truthy()?
    {
        return Ok(None);
    }
    for key in ["media_context", "reply_context", "project_id", "observation_binding"] {
        if turn.getattr_opt(key)?.is_some_and(|value| !value.is_none()) {
            return Ok(None);
        }
    }
    let text = turn.getattr("text")?.extract::<String>()?;
    let Some((state, _, room)) = request(py, &text)? else { return Ok(None) };
    let message = turn.getattr("message_id")?.extract::<String>()?;
    let input = PyString::new(py, &format!("{message}\n{text}")).into_any();
    let hash = sha_text(&input)?.extract::<String>()?;
    let target = if room.is_empty() { ALL } else { &room };
    let args = row!(py,"operation"=>"control_lights","target"=>target,"state"=>state);
    Ok(Some(py.import("eva.application.conversation")?.call_method1(
        "ConversationActionCall", (format!("eva_lights_{}", &hash[..32]), name, args),
    )?))
}

#[pyfunction]
fn ha_light_scope(registry: &Obj<'_>, room: &str) -> PyResult<HashSet<String>> {
    let lights = registry.get_item("lights")?.cast_into::<PyDict>()?;
    let mut selected = HashSet::new();
    let mut area = None;
    if !room.is_empty() {
        let areas = registry.get_item("areas")?.cast_into::<PyDict>()?;
        for (key, label) in areas.iter() {
            if label.call_method0("strip")?.call_method0("casefold")?.eq(room)? {
                if area.is_some() {
                    return Ok(selected);
                }
                area = Some(key);
            }
        }
        if area.is_none() {
            return Ok(selected);
        }
    }
    for (key, value) in lights.iter() {
        if let Some(area) = &area {
            if value.ne(area)? {
                continue;
            }
        }
        selected.insert(key.extract()?);
    }
    Ok(selected)
}

#[pyfunction]
fn ha_individual_light(key: &str, attrs: &Obj<'_>) -> PyResult<bool> {
    if !attrs.is_instance_of::<PyDict>() || attrs.contains("entity_id")?
        || get(attrs, "is_hue_group")?.is_truthy()? || key == "light.all" || key.contains("led_ring")
    {
        return Ok(false);
    }
    let name = get(attrs, "friendly_name")?;
    Ok(!name.is_truthy()? || attrs.py().import("re")?
        .call_method1("search", (r"(?i)\bled[\s_-]*ring\b", name.str()?))?.is_none())
}

// Count absent and unreachable individual lamps, but never include a group
// in the write or confirmation. The same selection is used after a lost reply.
#[pyfunction]
fn ha_light_selection(
    rows: &Obj<'_>, registered: &Obj<'_>, wanted: &Obj<'_>,
) -> PyResult<(HashSet<String>, Vec<String>, usize)> {
    let mut present = HashSet::new();
    let mut selected = HashSet::new();
    let mut available = HashSet::new();
    let mut change = Vec::new();
    for row in rows.try_iter()? {
        let row = row?;
        let key = get(&row, "entity_id")?;
        if !registered.contains(&key)? {
            continue;
        }
        let key = key.extract::<String>()?;
        present.insert(key.clone());
        if selected.contains(&key) {
            return Err(err("Duplicate light in response"));
        }
        let attrs = row.call_method1("get", ("attributes", PyDict::new(row.py())))?;
        if !ha_individual_light(&key, &attrs)? {
            continue;
        }
        selected.insert(key.clone());
        let state = get(&row, "state")?;
        if state.eq("on")? || state.eq("off")? {
            if !state.eq(wanted)? {
                change.push(key.clone());
            }
            available.insert(key);
        }
    }
    change.sort_unstable();
    let unknown = registered.len()? - present.len() + selected.len() - available.len();
    Ok((available, change, unknown))
}

#[pyfunction]
fn ha_light_reply(turn: &Obj<'_>, receipt: &Obj<'_>) -> PyResult<String> {
    let out = receipt.getattr("output")?;
    let args = receipt.getattr("call")?.getattr("arguments")?;
    let state = if args.get_item("state")?.eq("off")? { "uit" } else { "aan" };
    let request = request(turn.py(), &turn.getattr("text")?.extract::<String>()?)?;
    let (bedtime, room) = request.map(|(_, b, r)| (b, r)).unwrap_or_default();
    let place = if room.is_empty() { String::new() } else { format!(" in de {room}") };
    let count = get(&out, "confirmed")?;
    if !count.is_instance_of::<PyInt>() || !count.gt(0)? {
        return Ok(match val(&out, "status")?.as_str() {
            "authentication_failed" => "De koppeling met de lampen weigert toegang. Ik heb geen bevestiging.".into(),
            "effect_unconfirmed" => "Ik heb de opdracht verstuurd, maar de nieuwe stand is nog niet bevestigd.".into(),
            _ if !room.is_empty() => format!("Ik vind geen bereikbare lampen{place}. Ik heb niets geschakeld."),
            _ => "Ik krijg de lampen nu niet in beeld. Ik heb niets geschakeld.".into(),
        });
    }
    if get(&out, "unconfirmed")?.is_truthy()? {
        return Ok(format!("Bij {} lampen is de stand {state} bevestigd. De rest is nog onzeker.", count.str()?));
    }
    let mut reply = if get(&out, "unavailable")?.is_truthy()? {
        format!("Alle bereikbare lampen{place} zijn {state}. Een deel is offline.")
    } else if get(&out, "change_count")?.eq(0)? {
        format!("Alle lampen{place} waren al {state}.")
    } else {
        format!("Alle lampen{place} zijn {state}.")
    };
    if bedtime && state == "uit" {
        reply.push_str(" Slaap lekker.");
    }
    Ok(reply)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    exports!(m, ha_light_call, ha_light_scope, ha_individual_light,
        ha_light_selection, ha_light_reply)
}
