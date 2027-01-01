//! One smart-home admission gate. Read projections are allowlisted.
//! The caller reserves a write and performs independent provider readback.
mod lights;
use super::*;
use pyo3::types::PyFloat;
pub(super) fn rejected(py: Python<'_>, fields: &[&str], prompt: Option<&str>) -> PyErr {
    let exc = (|| -> PyResult<_> {
        let cls = py.import("eva.application.conversation")?.getattr("ConversationActionInputRejected")?;
        let keys = PyTuple::new(py, fields.iter().copied())?;
        if let Some(msg) = prompt {
            cls.call((keys,), Some(&row!(py,"prompt"=>msg)))
        } else {
            cls.call1((keys,))
        }
    })();
    match exc {
        Ok(exc) => PyErr::from_value(exc),
        Err(e) => e,
    }
}
fn fallback<'p>(d: &Obj<'p>, key: &str, default: &str) -> PyResult<String> {
    let x = field(d, key)?;
    if x.is_truthy()? {
        x.str()?.extract()
    } else {
        Ok(default.to_owned())
    }
}
fn scalar<'p>(v: Obj<'p>) -> PyResult<Obj<'p>> {
    if v.is_none() || v.is_instance_of::<PyString>() || v.is_instance_of::<PyInt>() {
        return Ok(v);
    }
    if v.is_instance_of::<PyFloat>() {
        return v.call_method1("__format__", ("g",));
    }
    Ok(v.str()?.into_any())
}
fn scaled<'p>(v: &Obj<'p>, factor: f64) -> PyResult<Option<Obj<'p>>> {
    if (!v.is_instance_of::<PyFloat>() && !v.is_instance_of::<PyInt>()) || v.is_instance_of::<PyBool>() {
        return Ok(None);
    }
    Ok(Some(v.py().import("builtins")?.call_method1("round", (v.extract::<f64>()? * 100.0 / factor,))?))
}
// The action contract uses Celsius. HA's wire unit belongs to the individual state.
pub(super) fn fahrenheit(attrs: &Obj<'_>) -> PyResult<Option<bool>> {
    if !attrs.is_instance_of::<PyDict>() {
        return Ok(None);
    }
    let mut unit = None;
    for label in ["temperature_unit", "unit_of_measurement"] {
        if attrs.contains(label)? {
            let declared = match val(attrs, label)?.as_str() {
                "°C" => false,
                "°F" => true,
                _ => return Ok(None),
            };
            if unit.is_some_and(|u| u != declared) {
                return Ok(None);
            }
            unit = Some(declared);
        }
    }
    Ok(Some(unit.unwrap_or(false)))
}
#[pyfunction]
fn ha_climate_target(attrs: &Obj<'_>, celsius: f64) -> PyResult<Option<f64>> {
    Ok(fahrenheit(attrs)?.map(|f| if f { (celsius * 18.0 + 320.0) / 10.0 } else { celsius }))
}

fn climate_degrees<'p>(attrs: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    let py = attrs.py();
    let value = field(attrs, key)?;
    if value.is_none() { return Ok(value); }
    match fahrenheit(attrs)? {
        None => return Ok(none(py)),
        Some(false) => return scalar(value),
        Some(true) => (),
    }
    if value.is_instance_of::<PyBool>() {
        return Ok(none(py));
    }
    let Ok(fahrenheit) = value.extract::<f64>() else { return Ok(none(py)) };
    if !fahrenheit.is_finite() {
        return Ok(none(py));
    }
    scalar(((fahrenheit - 32.0) / 1.8).into_pyobject(py)?.into_any())
}

#[pyfunction]
fn ha_summary<'p>(row: &Obj<'p>) -> PyResult<Map<'p>> {
    let py = row.py();
    let id = fallback(row, "entity_id", "")?;
    let attrs = get(row, "attributes")?;
    let out = row!(py,"entity_id"=>&id,"name"=>fallback(&attrs,"friendly_name",&id)?,"state"=>fallback(row,"state","unknown")?);
    let add = |key: &str, dest: &str| out.set_item(dest, scalar(field(&attrs, key)?)?);
    let clip = |k: &str, n: usize| -> PyResult<()> {
        let v = field(&attrs, k)?;
        if v.is_truthy()? {
            out.set_item(k, v.str()?.extract::<String>()?.chars().take(n).collect::<String>())?;
        }
        Ok(())
    };
    match id.split('.').next().unwrap_or_default() {
        "climate" => {
            out.set_item("current_temperature_c", climate_degrees(&attrs, "current_temperature")?)?;
            out.set_item("target_temperature_c", climate_degrees(&attrs, "temperature")?)?;
            let act = field(&attrs, "hvac_action")?;
            if !act.is_none() {
                out.set_item("hvac_action", act.str()?)?;
            }
            if !field(&attrs, "current_humidity")?.is_none() {
                add("current_humidity", "humidity_pct")?;
            }
        }
        "weather" => {
            add("temperature", "temperature")?;
            add("humidity", "humidity_pct")?;
            add("wind_speed", "wind_speed")?;
            let unit = text(&attrs, "temperature_unit")?;
            if !unit.is_none() {
                out.set_item("temperature_unit", &unit)?;
            }
            if unit.eq("°C")? {
                add("temperature", "temperature_c")?;
            }
        }
        "sensor" => {
            for (k, dest) in [("unit_of_measurement", "unit"), ("device_class", "device_class")] {
                let v = field(&attrs, k)?;
                if v.is_truthy()? {
                    out.set_item(dest, v.str()?)?;
                }
            }
        }
        "light" => {
            if let Some(v) = scaled(&field(&attrs, "brightness")?, 255.0)? {
                out.set_item("brightness_pct", v)?;
            }
            if !field(&attrs, "color_temp_kelvin")?.is_none() {
                add("color_temp_kelvin", "color_temp_kelvin")?;
            }
        }
        "media_player" => {
            if let Some(v) = scaled(&field(&attrs, "volume_level")?, 1.0)? {
                out.set_item("volume_pct", v)?;
            }
            for key in ["media_title", "media_artist", "media_album_name"] {
                clip(key, 80)?;
            }
            clip("app_name", 48)?;
        }
        "automation" => clip("last_triggered", 32)?,
        _ => (),
    }
    Ok(out)
}

fn available(v: &Obj<'_>) -> PyResult<bool> {
    Ok(v.is_truthy()? && !v.eq("unavailable")? && !v.eq("unknown")?)
}
pub(super) fn completeness(checked: usize, missing: usize) -> (&'static str, &'static str) {
    if checked == 0 {
        ("unavailable", "unavailable")
    } else if missing != 0 {
        ("partial", "partial")
    } else {
        ("verified", "complete")
    }
}
fn name(row: &Obj<'_>) -> PyResult<String> {
    let id = fallback(row, "entity_id", "")?;
    let label = fallback(&get(row, "attributes")?, "friendly_name", "")?;
    ha_source_label(row.py(), &label, &id)
}
#[pyfunction]
pub(super) fn ha_source_label(py: Python<'_>, label: &str, id: &str) -> PyResult<String> {
    let (domain, slug) = id.split_once('.').unwrap_or((id, ""));
    let clean =
        |s: &str| s.split_whitespace().collect::<Vec<_>>().join(" ").chars().take(80).collect::<String>();
    let mut value = clean(label);
    let fold = |s: &str| -> PyResult<String> { PyString::new(py, s).call_method0("casefold")?.extract() };
    let raw = fold(&value)?;
    if raw.is_empty()
        || raw == fold(id)?
        || (!domain.is_empty() && raw.starts_with(&format!("{}.", fold(domain)?)))
        || raw.starts_with("calendar.")
    {
        value = clean(&if slug.is_empty() { id } else { slug }.replace('_', " "));
    }
    Ok(if value.is_empty() { "onbekende bron".into() } else { value })
}
#[pyfunction]
fn ha_presence<'p>(states: &Obj<'p>) -> PyResult<Map<'p>> {
    let (mut n, mut home, mut missing) = (0, 0, 0);
    for row in states.try_iter()? {
        let row = row?;
        if !val(&row, "entity_id")?.starts_with("person.") {
            continue;
        }
        let state = text(&row, "state")?;
        n += 1;
        if state.eq("home")? {
            home += 1
        }
        if !available(&state)? {
            missing += 1
        }
    }
    let (status, level) = completeness(n - missing, missing);
    Ok(row!(states.py(),"status"=>status,"completeness"=>level,"operation"=>"read_presence",
        "tracked_people"=>n,"home_indications"=>home,"unknown_indications"=>missing,"coverage"=>"configured_person_entities_only"))
}
type Matches<'p> = Vec<(usize, Obj<'p>)>;
fn target(s: &str) -> &str {
    if s.is_empty() {
        "huis"
    } else {
        s
    }
}
fn ha_status<'p>(hits: Matches<'p>, needle: &str, args: &Obj<'p>) -> PyResult<Map<'p>> {
    let py = args.py();
    let filter = get(args, "state")?;
    let mut selected = Vec::new();
    let mut checked = Vec::new();
    let mut missing = Vec::new();
    let n = hits.len();
    let mut unknown = 0;
    for (score, row) in hits {
        let state = get(&row, "state")?;
        if !available(&state)? {
            unknown += 1;
            if missing.len() < 12 {
                missing.push(name(&row)?);
            }
        } else {
            if checked.len() < 20 {
                checked.push(name(&row)?);
            }
            if filter.is_none() || filter.eq(state)? {
                selected.push((std::cmp::Reverse(score), val(&row, "entity_id")?, row));
            }
        }
    }
    selected.sort_by(|a, b| a.0.cmp(&b.0).then_with(|| a.1.cmp(&b.1)));
    let rows = PyList::empty(py);
    for (_, _, row) in selected.iter().take(20) {
        rows.append(ha_summary(row)?)?;
    }
    let (status, level) = completeness(n - unknown, unknown);
    Ok(
        row!(py,"status"=>if n==0{"target_not_found"}else{status},"completeness"=>level,"operation"=>"read_status",
        "target"=>target(needle),"domain"=>get(args,"domain")?,"state_filter"=>filter,"matched_count"=>n,"unknown_count"=>unknown,
        "matching_state_count"=>selected.len(),"sources_checked"=>checked,"sources_unavailable"=>missing,"entities"=>rows),
    )
}
fn ha_climate<'p>(py: Python<'p>, hits: Matches<'p>, needle: &str) -> PyResult<Map<'p>> {
    let mut groups = [Vec::new(), Vec::new(), Vec::new()];
    let mut missing = Vec::new();
    let mut unknown = 0;
    for (score, row) in hits {
        let id = val(&row, "entity_id")?;
        let attrs = get(&row, "attributes")?;
        let group = match id.split('.').next().unwrap_or_default() {
            "climate" => 0,
            "weather" => 2,
            "sensor" => {
                let class = val(&attrs, "device_class")?;
                let unit = val(&attrs, "unit_of_measurement")?;
                if id.contains("cpu")
                    || id.contains("processor")
                    || class.contains("battery")
                    || (!matches!(class.as_str(), "temperature" | "humidity")
                        && !unit.to_lowercase().contains("°c")
                        && unit != "%")
                {
                    continue;
                }
                1
            }
            _ => continue,
        };
        if !available(&get(&row, "state")?)? {
            unknown += 1;
            if missing.len() < 12 {
                missing.push(name(&row)?);
            }
        } else {
            groups[group].push((std::cmp::Reverse(score), fallback(&attrs, "friendly_name", &id)?, row));
        }
    }
    let mut checked = Vec::new();
    let mut count = 0;
    let mut truncated = false;
    let out = PyDict::new(py);
    for (i, key) in ["climate_zones", "sensors", "outdoor_weather"].iter().enumerate() {
        let rows = &mut groups[i];
        if i < 2 {
            rows.sort_by(|a, b| a.0.cmp(&b.0).then_with(|| a.1.cmp(&b.1)));
        }
        let limit = if i < 2 { 8 } else { 2 };
        truncated |= rows.len() > limit;
        let list = PyList::empty(py);
        for (_, _, row) in rows.iter().take(limit) {
            if checked.len() < 12 {
                checked.push(name(row)?);
            }
            list.append(ha_summary(row)?)?;
            count += 1;
        }
        out.set_item(*key, list)?;
    }
    let (status, level) = completeness(count, unknown);
    out.set_item(
        "status",
        if !needle.is_empty() && count + unknown == 0 { "target_not_found" } else { status },
    )?;
    out.set_item("completeness", level)?;
    out.set_item("operation", "read_climate")?;
    out.set_item("target", target(needle))?;
    out.set_item("sources_checked", checked)?;
    out.set_item("unavailable_count", unknown)?;
    out.set_item("sources_unavailable", missing)?;
    if truncated {
        out.set_item("truncated", true)?;
    }
    Ok(out)
}
#[pyfunction]
fn ha_admit_control<'p>(
    adapter: &Obj<'p>,
    turn: &Obj<'p>,
    args: &Obj<'p>,
    properties: &Obj<'p>,
    readable: &Obj<'p>,
) -> PyResult<String> {
    let py = adapter.py();
    let invalid = |fields: &[&str]| rejected(py, fields, None);
    let op = val(args, "operation")?;
    if !properties.is_instance_of::<PyDict>()
        || !matches!(
            op.as_str(),
            "read_local_fact"
                | "read_climate"
                | "set_climate"
                | "read_status"
                | "read_presence"
                | "read_family_calendar"
                | "read_calendars"
                | "control_lights"
                | "activate_scene"
                | "control_media"
                | "list_or_toggle_automation"
        )
    {
        return Err(invalid(&["operation"]));
    }
    for k in args.try_iter()? {
        if !properties.contains(k?)? {
            return Err(invalid(&["operation"]));
        }
    }
    if !get(args, "calendar_query")?.is_none() && op != "read_calendars" {
        return Err(invalid(&["calendar_query"]));
    }
    let allowed = || adapter.call_method1("_principal_in_allowlist", (turn,))?.is_truthy();
    let mut general = matches!(op.as_str(), "set_climate" | "activate_scene" | "control_media");
    match op.as_str() {
        "control_media" => {
            let action = val(args, "media_action")?;
            if !matches!(action.as_str(), "play" | "pause" | "stop" | "turn_on" | "turn_off" | "volume_set")
                || get(args, "volume_pct")?.is_none() == (action == "volume_set")
            {
                return Err(invalid(&["media_action", "volume_pct"]));
            }
        }
        "read_presence" => {
            if !turn
                .getattr("audience")?
                .getattr_opt("kind")?
                .is_some_and(|k| k.eq("private_person").unwrap_or(false))
                || !allowed()?
            {
                return Err(conflict(py, "Presence requires private household authority"));
            }
            if args.cast::<PyDict>()?.iter().any(|(k, v)| !k.eq("operation").unwrap_or(false) && !v.is_none())
            {
                return Err(rejected(
                    py,
                    &["operation"],
                    Some("Presence only supports aggregate household status."),
                ));
            }
        }
        "read_calendars" if !adapter.call_method1("_private_calendar_owner", (turn,))?.is_truthy()? => {
            return Err(conflict(
                py,
                "Reading all Home Assistant calendars requires verified owner/private household authority",
            ))
        }
        "read_status" => {
            let domain = get(args, "domain")?;
            let state = get(args, "state")?;
            if (!domain.is_none() && (!domain.is_instance_of::<PyString>() || !readable.contains(domain)?))
                || (!state.is_none() && !state.eq("on")? && !state.eq("off")?)
            {
                return Err(invalid(&["domain", "state"]));
            }
        }
        "list_or_toggle_automation" => {
            if !allowed()? {
                return Err(conflict(
                    py,
                    "Automation inventory and control require an authorized household/owner principal",
                ));
            }
            general = fallback(args, "automation_action", "list")? != "list";
        }
        _ => (),
    }
    if general || op == "control_lights" {
        if !adapter
            .call_method("_is_authorized", (turn,), Some(&row!(py,"write_effect"=>true)))?
            .is_truthy()?
        {
            return Err(conflict(
                py,
                "Smart-home write effects require authorized household/owner permission",
            ));
        }
        let ha = adapter.getattr("_ha")?;
        if general && (ha.is_none() || !ha.getattr("api_enabled")?.is_truthy()?) {
            return Err(conflict(
                py,
                "General Home Assistant API is required for this smart-home domain write",
            ));
        }
    }
    Ok(op)
}

fn ha_light_plan<'p>(
    args: &Obj<'p>,
    needle: &str,
    hits: Matches<'p>,
    settings: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = args.py();
    let invalid = |key: &str| rejected(py, &[key], None);
    if needle.is_empty() {
        return Err(invalid("target"));
    }
    let desired = fallback(args, "state", "on")?;
    let bri = get(args, "brightness_pct")?;
    let kelvin = get(args, "color_temp_kelvin")?;
    let rgb = get(args, "rgb_color")?;
    let dim = !bri.is_none() || !kelvin.is_none() || !rgb.is_none();
    let service = match desired.as_str() {
        "on" => "turn_on",
        "off" if !dim => "turn_off",
        "toggle" if !dim => "toggle",
        _ => return Err(invalid("state")),
    };
    for (key, value, low, high) in
        [("brightness_pct", &bri, 1, 100), ("color_temp_kelvin", &kelvin, 2000, 6500)]
    {
        if !value.is_none() && (!value.is_exact_instance_of::<PyInt>() || !integer(value, low, high)?) {
            return Err(invalid(key));
        }
    }
    if !rgb.is_none() {
        if !kelvin.is_none() || !rgb.is_instance_of::<PyList>() || rgb.len()? != 3 {
            return Err(invalid("rgb_color"));
        }
        for c in rgb.try_iter()? {
            let c = c?;
            if !c.is_exact_instance_of::<PyInt>() || !integer(&c, 0, 255)? {
                return Err(invalid("rgb_color"));
            }
        }
    }
    if hits.is_empty() {
        return Ok(row!(py,"status"=>"target_not_found","target"=>needle).into_any());
    }
    let floor = if hits.iter().any(|(s, _)| *s >= 100) { 100 } else { hits[0].0.saturating_sub(15).max(15) };
    let selected: Vec<_> = hits.into_iter().filter_map(|(s, r)| (s >= floor).then_some(r)).collect();
    if selected.is_empty() || selected.len() > 8 {
        return Ok(row!(py,"status"=>"ambiguous_target","target"=>needle).into_any());
    }
    let (mut lights, mut switches) = (Vec::new(), Vec::new());
    let before = PyDict::new(py);
    let limited = !settings.getattr("api_enabled")?.is_truthy()?;
    for row in &selected {
        let state = val(row, "state")?;
        if !matches!(state.as_str(), "on" | "off") {
            return Ok(
                row!(py,"status"=>"unavailable","operation"=>"control_lights","action_admitted"=>false)
                    .into_any(),
            );
        }
        let id = val(row, "entity_id")?;
        if limited
            && (service == "toggle"
                || dim
                || !settings.getattr("effect_allowlist")?.contains(format!("{id}:{service}"))?)
        {
            return Err(conflict(py, "Target light/switch effect is outside the configured allowlist"));
        }
        before.set_item(&id, state)?;
        if id.starts_with("light.") {
            lights.push(id)
        } else if id.starts_with("switch.") {
            switches.push(id)
        } else {
            return Err(invalid("target"));
        }
    }
    if dim && !switches.is_empty() {
        return Err(invalid("target"));
    }
    let commands = PyList::empty(py);
    if !lights.is_empty() {
        let payload = row!(py,"entity_id"=>lights);
        for k in ["brightness_pct", "color_temp_kelvin", "rgb_color"] {
            let v = get(args, k)?;
            if !v.is_none() {
                payload.set_item(k, v)?;
            }
        }
        commands.append((format!("/api/services/light/{service}"), payload))?;
    }
    if !switches.is_empty() {
        commands.append((format!("/api/services/switch/{service}"), row!(py,"entity_id"=>switches)))?;
    }
    Ok((selected, commands, before, desired, !dim, service).into_pyobject(py)?.into_any())
}

fn ha_single_plan<'p>(
    op: &str,
    args: &Obj<'p>,
    needle: &str,
    hits: &Obj<'p>,
    states: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = args.py();
    let invalid = |k: &str| rejected(py, &[k], None);
    let mut temp = None;
    let mode = get(args, "hvac_mode")?;
    let auto = fallback(args, "automation_action", "list")?;
    let list = op == "list_or_toggle_automation" && auto == "list";
    if op == "set_climate" {
        let raw = get(args, "temperature_c")?;
        if raw.is_none() && mode.is_none() {
            return Err(invalid("temperature_c"));
        }
        if !raw.is_none() {
            if raw.is_instance_of::<PyBool>()
                || !(raw.is_instance_of::<PyFloat>()
                    || raw.is_instance_of::<PyInt>()
                    || raw.is_instance_of::<PyString>())
            {
                return Err(invalid("temperature_c"));
            }
            let input = raw.str()?.extract::<String>()?.replace("°C", "").replace('°', "").replace(',', ".");
            let value = py
                .import("builtins")?
                .call_method1("float", (input.trim(),))
                .and_then(|v| v.extract::<f64>())
                .map_err(|_| invalid("temperature_c"))?;
            if !(10.0..=26.0).contains(&value) {
                return Err(invalid("temperature_c"));
            }
            temp = Some((value * 2.0).round_ties_even() / 2.0);
        }
    } else if needle.is_empty() && !list {
        return Err(invalid("target"));
    }
    if list {
        let summaries = PyList::empty(py);
        for r in hits.try_iter()?.take(24) {
            summaries.append(ha_summary(&r?)?)?;
        }
        return Ok(row!(py,"status"=>"verified","operation"=>op,"automations"=>summaries).into_any());
    }
    if !hits.is_truthy()? {
        let result = row!(py,"status"=>"target_not_found");
        let (prefix, label, max) = match op {
            "set_climate" => ("climate.", "available_climate_zones", usize::MAX),
            "activate_scene" => ("scene.", "available_scenes", 12),
            "list_or_toggle_automation" => ("automation.", "available_automations", 16),
            _ => {
                result.set_item("target", needle)?;
                return Ok(result.into_any());
            }
        };
        let items = PyList::empty(py);
        for r in states.try_iter()? {
            let r = r?;
            if val(&r, "entity_id")?.starts_with(prefix) {
                items.append(ha_summary(&r)?)?;
                if items.len() == max {
                    break;
                }
            }
        }
        result.set_item(label, items)?;
        return Ok(result.into_any());
    }
    let row = hits.get_item(0)?;
    let id = row.get_item("entity_id")?;
    let commands = PyList::empty(py);
    let kwargs = PyDict::new(py);
    let kind = match op {
        "set_climate" => {
            if !mode.is_none() {
                if !matches!(mode.extract::<&str>(), Ok("heat" | "off" | "auto" | "cool")) {
                    return Err(invalid("hvac_mode"));
                }
                commands.append((
                    "/api/services/climate/set_hvac_mode",
                    row!(py,"entity_id"=>&id,"hvac_mode"=>mode),
                ))?;
            }
            if let Some(t) = temp {
                let Some(t) = ha_climate_target(&get(&row, "attributes")?, t)? else {
                    return Ok(row!(py,"status"=>"unavailable","operation"=>op,
                                   "action_admitted"=>false,"reason"=>"temperature_unit").into_any());
                };
                commands.append((
                    "/api/services/climate/set_temperature",
                    row!(py,"entity_id"=>&id,"temperature"=>t),
                ))?;
            }
            "climate"
        }
        "activate_scene" => {
            commands.append(("/api/services/scene/turn_on", row!(py,"entity_id"=>&id)))?;
            "scene"
        }
        "control_media" => {
            let action = val(args, "media_action")?;
            let service = match action.as_str() {
                "play" => "media_play",
                "pause" => "media_pause",
                "stop" => "media_stop",
                "turn_on" | "turn_off" | "volume_set" => action.as_str(),
                _ => return Err(invalid("media_action")),
            };
            let payload = row!(py,"entity_id"=>&id);
            if service == "volume_set" {
                let volume = get(args, "volume_pct")?;
                if !integer(&volume, 0, 100)? {
                    return Err(invalid("volume_pct"));
                }
                payload.set_item("volume_level", volume.extract::<f64>()? / 100.0)?;
            }
            commands.append((format!("/api/services/media_player/{service}"), payload))?;
            kwargs.set_item("action", service)?;
            "media_player"
        }
        "list_or_toggle_automation" => {
            if !matches!(auto.as_str(), "turn_on" | "turn_off" | "toggle" | "trigger") {
                return Err(invalid("automation_action"));
            }
            commands.append((format!("/api/services/automation/{auto}"), row!(py,"entity_id"=>&id)))?;
            kwargs.set_item("automation_action", auto)?;
            "automation"
        }
        _ => return Err(invalid("operation")),
    };
    Ok((commands, kind, kwargs).into_pyobject(py)?.into_any())
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    lights::register(m)?;
    exports!(m, ha_route, ha_climate_target, ha_summary, ha_source_label, ha_presence, ha_admit_control)
}

/// Bind exact entity reads to their original ID before ranking. Device lookup
/// and target ranking share the native resolver used during discovery.
fn ha_dispatch<'p>(
    provider: &Obj<'p>,
    call: &Obj<'p>,
    args: &Obj<'p>,
    turn: &Obj<'p>,
    step: &Obj<'p>,
    op: &str,
    current: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    use pyo3::types::PySet;
    let py = args.py();
    let module = py.import("eva.providers.smart_home_fast_actions")?;
    let text = module.call_method0("native_text")?;
    let readable = module.getattr("_READABLE_DOMAINS")?;
    let (needle, room, tokens): (String, String, Obj<'p>) =
        module.call_method1("_normalize_room_tokens", (get(args, "target")?,))?.extract()?;
    let exact = needle.split_once('.').is_some_and(|(d, n)| {
        !d.is_empty() && d.bytes().all(|c| c.is_ascii_lowercase() || c == b'_') && token(n)
    });
    let mut states = current.clone();
    if states.is_none() && matches!(op, "read_climate" | "read_status") {
        // Dispatch only admitted reads. Writes and their readback stay on REST.
        states = provider.call_method1("_stream_states", (op, get(args, "domain")?, exact.then_some(needle.as_str())))?;
    }
    if states.is_none()
        && exact
        && matches!(op, "read_status" | "read_climate")
        && readable.contains(needle.split('.').next().unwrap_or_default())?
    {
        let item = provider.call_method1("_fetch_entity_state", (&needle,))?;
        if val(&item, "entity_id")? == needle
            && field(&item, "state")?.is_instance_of::<PyString>()
            && field(&item, "attributes")?.is_instance_of::<PyDict>()
        {
            states = PyList::new(py, [item])?.into_any()
        }
    }
    if states.is_none() {
        states = provider.call_method0("_fetch_states")?
    }
    if exact && op != "read_presence" {
        let selected = PyList::empty(py);
        for row in states.try_iter()? {
            let row = row?;
            if row.get_item("entity_id")?.eq(&needle)? {
                selected.append(row)?
            }
        }
        states = selected.into_any()
    }
    let receipt = |output: Obj<'p>| module.call_method1("ConversationActionReceipt", (call, output));
    let matches =
        |rows: &Obj<'p>, opts: Map<'p>| text.call_method("ha_matches", (rows, &needle, &tokens), Some(&opts));
    let summary = wrap_pyfunction!(ha_summary, py)?;
    match op {
        "read_presence" => return receipt(ha_presence(&states)?.into_any()),
        "read_climate" => {
            let opts = row!(py,"domains"=>PySet::new(py,["climate","sensor","weather"])?,"weather"=>matches!(needle.as_str(),""|"buiten"|"weer"|"het weer"));
            return receipt(ha_climate(py, matches(&states, opts)?.extract()?, &needle)?.into_any());
        }
        "read_status" => {
            let domain = get(args, "domain")?;
            let domains = if domain.is_none() {
                readable
            } else {
                readable.call_method1("intersection", ((domain,),))?
            };
            return receipt(
                ha_status(matches(&states, row!(py,"domains"=>domains))?.extract()?, &needle, args)?
                    .into_any(),
            );
        }
        "control_lights" => {
            let opts = row!(py,"domains"=>PySet::new(py,["light","switch"])?,"lights"=>true,"rank"=>true);
            let plan =
                ha_light_plan(args, &needle, matches(&states, opts)?.extract()?, &provider.getattr("_ha")?)?;
            if plan.is_instance_of::<PyDict>() {
                return receipt(plan);
            }
            let (selected, commands, before, desired, simple, service): (Obj, Obj, Obj, Obj, Obj, Obj) =
                plan.extract()?;
            module.getattr("private_light_recovery")?.call_method(
                "reserve",
                (provider, turn, step, before, desired),
                Some(&row!(py,"simple"=>simple)),
            )?;
            return module.call_method(
                "verify_changes",
                (provider, call, selected, commands, summary, "entities"),
                Some(&row!(py,"service"=>service)),
            );
        }
        _ => {}
    }
    let prefix = match op {
        "list_or_toggle_automation" => "automation.",
        "set_climate" => "climate.",
        "control_media" => "media_player.",
        "activate_scene" => "scene.",
        _ => return Err(rejected(py, &["operation"], None)),
    };
    let autos = op == "list_or_toggle_automation";
    let unique = !autos || fallback(args, "automation_action", "list")? != "list";
    let rows = PyList::empty(py);
    if needle.is_empty() && autos {
        for state in states.try_iter()? {
            let state = state?;
            if val(&state, "entity_id")?.starts_with(prefix) {
                rows.append(state)?
            }
        }
    } else if !needle.is_empty() || op == "set_climate" {
        let opts = row!(py,"room"=>room,"prefix"=>prefix,"rank"=>true,"home_last"=>true,"unique"=>unique);
        if op == "control_media" {
            opts.set_item("blocked", vec!["unavailable"])?
        }
        let hits = matches(&states, opts)?;
        if hits.is_none() {
            return Err(PyErr::from_value(module.call_method1("AmbiguousHomeTarget", (needle,))?));
        }
        for item in hits.try_iter()? {
            rows.append(item?.get_item(1)?)?
        }
    }
    let plan = ha_single_plan(op, args, &needle, rows.as_any(), &states)?;
    if plan.is_instance_of::<PyDict>() {
        return receipt(plan);
    }
    let (commands, kind, options): (Obj, Obj, Map) = plan.extract()?;
    module.call_method(
        "verify_changes",
        (provider, call, rows.get_slice(0, 1), commands, summary, kind),
        Some(&options),
    )
}

/// Resolve saved controls against the present catalog. Recheck the exact call
/// after fetching its targets, and forget read shortcuts whose evidence vanished.
#[pyfunction]
fn ha_route<'p>(
    provider: &Obj<'p>,
    turn: &Obj<'p>,
    call: &Obj<'p>,
    args: &Obj<'p>,
    step: &Obj<'p>,
    op: &str,
) -> PyResult<Obj<'p>> {
    let py = provider.py();
    let module = py.import("eva.providers.smart_home_fast_actions")?;
    let learned = module.getattr("learned_controls")?;
    let missed = || learned.call_method1("missed", (call,));
    let explicit = || provider.call_method1("explicit_action", (turn,))?.eq(call);
    let id = call.getattr("call_id")?.extract::<String>()?;
    let saved = id.starts_with("eva_saved_");
    let run = |current: &Obj<'p>| ha_dispatch(provider, call, args, turn, step, op, current);
    let read = || learned.call_method1("is_read", (call,))?.is_truthy();
    if id.starts_with("eva_source_") {
        if !provider.call_method1("_may_reuse", (turn, call))?.is_truthy()? || !read()? {
            return missed();
        }
        let source = provider.call_method1("_first_source", (turn,))?;
        if !source.is_truthy()? || !source.get_item(0)?.eq(call)? {
            return missed();
        }
        if op != "read_local_fact" {
            return run(&source.get_item(1)?);
        }
    }
    let settings = provider.getattr("_ha")?;
    let checked = |receipt: Obj<'p>| -> PyResult<Obj<'p>> {
        if saved && !settings.is_none() && !learned.call_method1("result", (&receipt,))?.is_truthy()? {
            learned.call_method1("invalidate", (turn, settings.getattr("endpoint_url")?, call))?;
            return missed();
        }
        Ok(receipt)
    };
    if op == "read_local_fact" {
        if saved && !explicit()? {
            return missed();
        }
        return checked(
            py.import("eva.providers.local_fact_route")?.call_method1("read_fact", (provider, turn, call))?,
        );
    }
    if op == "control_lights" {
        let target = fallback(args, "target", "")?;
        let normalized = PyString::new(py, &target).call_method0("casefold")?.extract::<String>()?;
        if id.starts_with("eva_lights_")
            || matches!(
                normalized.trim(),
                "alle lampen" | "alle lichten" | "alle verlichting" | "alle" | "alles" | "overal" | "all"
            )
        {
            // A model-generated broad label alone never authorizes a group.
            if settings.is_none() || !explicit()? {
                return module.call_method1(
                    "ConversationActionReceipt",
                    (call, row!(py,"status"=>"ambiguous_target","action_admitted"=>false)),
                );
            }
            return provider.call_method1("_switch_lights", (turn, call, step));
        }
    }
    if matches!(op, "read_family_calendar" | "read_calendars") {
        return provider.call_method(
            "_calendar",
            (turn, call, args),
            Some(&row!(py,"family"=>op=="read_family_calendar")),
        );
    }
    if !saved {
        return run(&none(py));
    }
    if settings.is_none() || !explicit()? {
        return missed();
    }
    let resolve = || -> PyResult<Obj<'p>> {
        learned.call_method1(
            "resolve_rows",
            (
                turn,
                settings.getattr("endpoint_url")?,
                call,
                provider.call_method1("_binding_states", (call,))?,
            ),
        )
    };
    let rows = match resolve() {
        Ok(rows) => rows,
        Err(e)
            if e.is_instance(py, &module.getattr("ConversationConflict")?)
                || e.is_instance(py, &module.getattr("WorkInterrupted")?)
                || e.is_instance(py, &module.getattr("error")?.getattr("HTTPError")?) =>
        {
            return Err(e)
        }
        Err(e)
            if e.is_instance_of::<pyo3::exceptions::PyOSError>(py)
                || e.is_instance_of::<PyRuntimeError>(py)
                || e.is_instance_of::<PyValueError>(py) =>
        {
            return missed()
        }
        Err(e) => return Err(e),
    };
    if !rows.is_truthy()? || !explicit()? {
        return missed();
    }
    let receipt = run(&rows)?;
    if read()? {
        checked(receipt)
    } else {
        Ok(receipt)
    }
}
