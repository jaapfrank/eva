//! Personal calendar policy. Resolve identities before contacting a service.
//! Schedules use local wall time; the adapter owns tzdb, service I/O and delivery.
use super::travel::{clock, fold, mapping};
use super::*;
use std::collections::BTreeMap;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(
        m,
        household_brief_preferences,
        household_brief_update,
        household_brief_member,
        household_brief_home,
        household_brief_states,
        household_brief_sources,
        household_brief_wall,
        household_brief_entities,
        household_brief_events,
        household_brief_first,
        household_brief_text,
        household_departure_text
    );
    Ok(())
}
const MODE: &str = "transport_mode";
const BUFFER: &str = "buffer_minutes";
const ALARM: &str = "pre_departure_enabled";
const DAILY: &str = "morning_time";
const WEEK: &str = "weekly_slot";

fn value(d: &Obj<'_>, k: &str, default: &str) -> PyResult<String> {
    let s = text(d, k)?;
    Ok(if s.is_empty() { default.to_owned() } else { s })
}
fn int(v: &Obj<'_>) -> PyResult<i64> {
    v.py().import("builtins")?.call_method1("int", (v,))?.extract()
}
#[pyfunction]
fn household_brief_preferences<'p>(d: &Obj<'p>) -> PyResult<Obj<'p>> {
    let b = get(d, BUFFER)?;
    let mins = if b.is_truthy()? { int(&b)?.clamp(5, 60) } else { 15 };
    Ok(map!(d.py(),MODE=>value(d,MODE,"auto")?.to_lowercase(),BUFFER=>mins,
        DAILY=>text(d,DAILY)?,WEEK=>text(d,WEEK)?,ALARM=>d.call_method1("get",(ALARM,true))?.is_truthy()?))
}
#[pyfunction]
fn household_brief_update(
    d: &Obj<'_>,
    mode: Option<&str>,
    buffer: &Obj<'_>,
    daily: Option<&str>,
    week: Option<&str>,
    alarm: &Obj<'_>,
) -> PyResult<()> {
    let canonical = match mode.unwrap_or("").trim().to_ascii_lowercase().as_str() {
        "auto" | "driving" => Some("auto"),
        "fiets" | "cycling" => Some("fiets"),
        "lopen" | "foot" => Some("lopen"),
        _ => None,
    };
    if let Some(s) = canonical {
        d.set_item(MODE, s)?;
    }
    if !buffer.is_none() {
        let n = int(buffer)?;
        if n > 0 {
            d.set_item(BUFFER, n.clamp(5, 60))?;
        }
    }
    if let Some(s) = daily.map(str::trim) {
        if s.is_empty() {
            d.set_item(DAILY, "")?;
        } else if let Some((h, m)) = clock(s) {
            d.set_item(DAILY, format!("{h:02}:{m:02}"))?;
        }
    }
    if let Some(s) = week {
        d.set_item(WEEK, bounded(&s.to_uppercase(), 24))?;
    }
    if !alarm.is_none() {
        d.set_item(ALARM, alarm.is_truthy()?)?;
    }
    Ok(())
}

fn key(d: &Obj<'_>, k: &str) -> PyResult<String> {
    fold(d.py(), text(d, k)?.trim())
}
fn resident(m: &Obj<'_>) -> PyResult<bool> {
    Ok(matches!(text(m, "role")?.as_str(), HEAD | "gezin"))
}
#[pyfunction]
fn household_brief_member<'p>(members: &Obj<'p>, target: &str, owner: bool) -> PyResult<Option<Obj<'p>>> {
    let needle = fold(members.py(), target.trim())?;
    let mut matched = None;
    let mut best = 0;
    for row in members.try_iter()? {
        let m = row?;
        if !m.is_instance_of::<PyDict>() || !get(&m, "status")?.eq("active")? {
            continue;
        }
        let score = if needle.is_empty() {
            if owner && get(&m, "role")?.eq(HEAD)? {
                3
            } else {
                0
            }
        } else if key(&m, "member_id")? == needle {
            3
        } else if key(&m, "principal_id")? == needle {
            2
        } else if key(&m, "display_name")? == needle {
            1
        } else {
            0
        };
        if score > best {
            best = score;
            matched = Some(m);
        } else if score == best {
            matched = None;
        }
    }
    Ok(matched)
}
#[pyfunction]
fn household_brief_home(member: &Obj<'_>, members: &Obj<'_>, fallback: &str) -> PyResult<String> {
    let own = text(member, "home_location")?.trim().to_owned();
    if !own.is_empty() || !resident(member)? {
        return Ok(own);
    }
    for m in members.try_iter()? {
        let m = m?;
        if get(&m, "role")?.eq(HEAD)? {
            let city = text(&m, "home_location")?.trim().to_owned();
            if !city.is_empty() {
                return Ok(city);
            }
            break;
        }
    }
    Ok(fallback.to_owned())
}
#[pyfunction]
fn household_brief_states<'p>(states: &Obj<'p>) -> PyResult<(Option<Obj<'p>>, String)> {
    let py = states.py();
    let mut weather = None;
    let mut zone = String::new();
    for row in states.try_iter()? {
        let row = row?;
        if !mapping(&row)? {
            continue;
        }
        let eid = text(&row, "entity_id")?;
        if eid != "zone.home" && (weather.is_some() || !eid.starts_with("weather.")) {
            continue;
        }
        let a = get(&row, "attributes")?;
        let attrs = if mapping(&a)? { a } else { PyDict::new(py).into_any() };
        let name = text(&attrs, "friendly_name")?.trim().to_owned();
        if eid == "zone.home" {
            if !matches!(name.to_lowercase().as_str(), "" | "home" | "thuis") {
                zone = name;
            }
        } else {
            let state = text(&row, "state")?;
            if !matches!(state.as_str(), "unknown" | "unavailable") {
                weather = Some(map!(py,"available"=>true,"label"=>if name.is_empty(){"Thuis"}else{&name},
                    "condition"=>state,"temperature"=>get(&attrs,"temperature")?));
            }
        }
    }
    Ok((weather, zone))
}

#[pyfunction]
fn household_brief_sources(
    member: &Obj<'_>,
    services: &Obj<'_>,
    personal: bool,
    unique: bool,
) -> PyResult<(String, Vec<String>)> {
    let display = if !unique { String::new() } else { key(member, "display_name")? };
    let mid = key(member, "member_id")?;
    let pid = key(member, "principal_id")?;
    let shared = !personal && get(member, "role")?.eq(HEAD)?;
    let mut ids = Vec::new();
    if mapping(services)? {
        for item in services.call_method0("items")?.try_iter()? {
            let pair = item?;
            let cfg = pair.get_item(1)?;
            if !mapping(&cfg)? || !get(&cfg, "service_kind")?.eq("calendar")? {
                continue;
            }
            // A typed identifier cannot be satisfied by another member's display name.
            let member = key(&cfg, "member_id")?;
            let principal = key(&cfg, "principal_id")?;
            let allowed = if !member.is_empty() || !principal.is_empty() {
                (member.is_empty() || member == mid) && (principal.is_empty() || principal == pid)
            } else {
                let who = key(&cfg, "for_person")?;
                if who.is_empty() { shared } else { who == mid || who == pid || who == display }
            };
            if allowed {
                ids.push(pair.get_item(0)?.str()?.to_string());
            }
        }
    }
    Ok((display, ids))
}

struct WallCalendars {
    rows: Vec<(String, String, String)>,
    ids: BTreeMap<String, usize>,
    names: BTreeMap<String, usize>,
}

impl WallCalendars {
    fn read(wall: &Obj<'_>) -> PyResult<Self> {
        let mut result = Self { rows: Vec::new(), ids: BTreeMap::new(), names: BTreeMap::new() };
        for m in rows(wall, "members")? {
            if mapping(&m)? {
                let id = key(&m, "id")?;
                let name = key(&m, "name")?;
                *result.ids.entry(id.clone()).or_default() += 1;
                *result.names.entry(name.clone()).or_default() += 1;
                result.rows.push((id, name, key(&m, "calendar_entity")?));
            }
        }
        Ok(result)
    }

    fn fallback_name<'a>(&self, id: &str, display: &'a str) -> &'a str {
        // Even a duplicated ID rules out a name-based reassignment.
        if (!id.is_empty() && self.ids.contains_key(id))
            || self.names.get(display).copied().unwrap_or_default() > 1
        {
            ""
        } else {
            display
        }
    }
}

#[pyfunction]
fn household_brief_wall<'p>(
    member: &Obj<'p>,
    wall: &Obj<'p>,
    display: &str,
    personal: bool,
    shared: bool,
    start: &str,
    end: &str,
) -> PyResult<(String, Vec<Obj<'p>>)> {
    let mid = key(member, "member_id")?;
    let wall_members = WallCalendars::read(wall)?;
    let display = wall_members.fallback_name(&mid, display);
    let ids = &wall_members.ids;
    let mut allowed = BTreeSet::new();
    if !mid.is_empty() && ids.get(&mid).copied().unwrap_or_default() <= 1 {
        allowed.insert(mid);
    }
    if !display.is_empty() {
        if !personal && !ids.contains_key(display) {
            allowed.insert(display.to_owned());
        }
        for (id, name, _) in wall_members.rows {
            if name == display && !id.is_empty() && ids.get(&id) == Some(&1) {
                allowed.insert(id);
            }
        }
    }
    if shared || get(member, "role")?.eq(HEAD)? {
        allowed.insert("gezin".to_owned());
    }
    let mut out = Vec::new();
    for event in rows(wall, "custom_events")? {
        if !mapping(&event)? || (personal && !get(&event, "member_id")?.is_truthy()?) {
            continue;
        }
        let day = text(&event, "date")?;
        if (start..=end).contains(&day.as_str())
            && allowed.contains(&fold(wall.py(), &value(&event, "member_id", "gezin")?)?)
        {
            out.push(event);
        }
    }
    Ok((display.to_owned(), out))
}

#[pyfunction]
#[pyo3(signature = (wall, family, states, display, owner_view, member_id = ""))]
fn household_brief_entities(
    wall: &Obj<'_>,
    family: Option<&str>,
    states: &Obj<'_>,
    display: &str,
    owner_view: bool,
    member_id: &str,
) -> PyResult<Vec<String>> {
    let member_id = fold(wall.py(), member_id.trim())?;
    let wall_members = WallCalendars::read(wall)?;
    let display = wall_members.fallback_name(&member_id, display);
    let ids = &wall_members.ids;
    let mut out = Vec::new();
    if let Some(s) = family.filter(|s| !s.is_empty()) {
        out.push(s.to_owned());
    }
    for (id, name, ce) in wall_members.rows {
        let own = !member_id.is_empty() && member_id == id && ids.get(&id) == Some(&1);
        if !ce.is_empty()
            && (owner_view || own || matches!(name.as_str(), "gezin" | "familie")
                || (!display.is_empty() && name == display && (id.is_empty() || ids.get(&id) == Some(&1))))
            && !out.contains(&ce)
        {
            out.push(ce);
            if out.len() == 4 {
                break;
            }
        }
    }
    if out.is_empty() && states.is_truthy()? {
        for row in states.try_iter()? {
            let row = row?;
            if !mapping(&row)? {
                continue;
            }
            let id = text(&row, "entity_id")?;
            if !id.starts_with("calendar.") {
                continue;
            }
            let s = fold(row.py(), &id)?;
            let slug = &s["calendar.".len()..];
            if !slug.is_empty() && (slug == display || matches!(slug, "gezin" | "family")) && !out.contains(&id) {
                out.push(id);
                if out.len() == 4 {
                    break;
                }
            }
        }
    }
    Ok(out)
}

fn event<'p>(
    ev: &Obj<'p>,
    source: &str,
    seen: &mut BTreeSet<String>,
) -> PyResult<Option<(String, String, Obj<'p>)>> {
    let py = ev.py();
    if !mapping(ev)? {
        return Ok(None);
    }
    let start = value(ev, "start_iso", &text(ev, "start")?)?;
    if start.is_empty() {
        return Ok(None);
    }
    let title = value(ev, "summary", &value(ev, "title", "(Afspraak)")?)?.trim().to_owned();
    // Distinct UTC minutes can share the same local clock time during a DST fold.
    let instant = value(ev, "_utc_minute", clip(&start, 16))?;
    let folded = fold(py, &title)?;
    let dedupe = format!("{folded}|{instant}");
    if seen.contains(&dedupe) {
        return Ok(None);
    }
    let date = value(ev, "date", clip(&start, 10))?;
    let timed = start.contains('T');
    let mut time = text(ev, "start_time")?;
    if time.is_empty() && timed && start.chars().nth(15).is_some() {
        time = start.chars().skip(11).take(5).collect();
    }
    // Retain the pre-conversion minute for existing departure receipts and synthetic UIDs.
    let original = value(ev, "_source_minute", clip(&start, 16))?;
    let mut uid = value(ev, "uid", &text(ev, "id")?)?;
    if uid.is_empty() {
        let legacy = format!("{folded}|{original}");
        let digest = py
            .import("hashlib")?
            .call_method1("sha256", (pyo3::types::PyBytes::new(py, legacy.as_bytes()),))?
            .call_method0("hexdigest")?
            .extract::<String>()?;
        uid = clip(&digest, 12).to_owned();
    }
    let item = map!(py,"uid"=>uid,"summary"=>title,"location"=>clip(value(ev,"location",&text(ev,"note")?)?.trim(),160),
        "start_iso"=>&start,"end_iso"=>value(ev,"end_iso",&start)?,"date"=>&date,"start_time"=>&time,"end_time"=>text(ev,"end_time")?,
        "all_day"=>ev.call_method1("get",("all_day",!timed))?.is_truthy()?,"source"=>source);
    if original != clip(&start, 16) {
        item.set_item("_source_minute", original)?;
    }
    seen.insert(dedupe);
    Ok(Some((date, if time.is_empty() { String::new() } else { instant }, item)))
}
#[pyfunction]
fn household_brief_events<'p>(sources: &Obj<'p>) -> PyResult<Vec<Obj<'p>>> {
    let mut seen = BTreeSet::new();
    let mut events = Vec::new();
    for pair in sources.try_iter()? {
        let pair = pair?;
        let source = pair.get_item(0)?.extract::<String>()?;
        let batch = pair.get_item(1)?;
        if !batch.is_truthy()? {
            continue;
        }
        let Ok(items) = batch.try_iter() else { continue };
        for ev in items {
            let ev = ev?;
            if let Ok(Some(row)) = event(&ev, &source, &mut seen) {
                events.push(row);
            }
        }
    }
    events.sort_by(|a, b| a.0.cmp(&b.0).then_with(|| a.1.cmp(&b.1)));
    Ok(events.into_iter().map(|(_, _, e)| e).collect())
}

#[pyfunction]
fn household_brief_first<'p>(
    events: &Obj<'p>,
    kind: &str,
    today: &str,
    tomorrow: &str,
) -> PyResult<Option<Obj<'p>>> {
    if kind == "weekoverzicht" {
        return Ok(None);
    }
    for ev in events.try_iter()? {
        let ev = ev?;
        if get(&ev, "all_day")?.is_truthy()? || !get(&ev, "location")?.is_truthy()? {
            continue;
        }
        let date = text(&ev, "date")?;
        if date == today || (kind == "eerste_afspraak_route" && date == tomorrow) {
            return Ok(Some(ev));
        }
    }
    Ok(None)
}
fn label(py: Python<'_>, s: &str) -> PyResult<String> {
    let date = py.import("datetime")?.getattr("datetime")?.call_method1("strptime", (s, "%Y-%m-%d"))?;
    let weekday = date.call_method0("weekday")?.extract::<usize>()?;
    let day = date.call_method1("strftime", ("%d-%m",))?.extract::<String>()?;
    Ok(format!("{} {day}", ["ma", "di", "wo", "do", "vr", "za", "zo"][weekday]))
}
fn hhmm(dt: &Obj<'_>) -> PyResult<String> {
    dt.call_method1("strftime", ("%H:%M",))?.extract()
}
fn via(r: &Obj<'_>, brackets: bool) -> PyResult<String> {
    let v = text(r, "via_summary")?;
    Ok(if v.is_empty() {
        String::new()
    } else if brackets {
        format!(" ({v})")
    } else {
        format!(" {v}")
    })
}
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn household_brief_text(
    name: &str,
    kind: &str,
    today: &str,
    events: &Obj<'_>,
    weather: &Obj<'_>,
    first: &Obj<'_>,
    route: &Obj<'_>,
    depart: &Obj<'_>,
    buffer: i64,
    home: &str,
    external: bool,
) -> PyResult<String> {
    let mut lines = Vec::new();
    let loc = text(weather, "location")?;
    let tag = if loc.is_empty() { String::new() } else { format!(" ({loc})") };
    let report = weather
        .call_method1("get", ("summary_nl", if kind == "weer" { "onbekend" } else { "" }))?
        .str()?
        .to_string();
    let ready = route.is_truthy()? && !depart.is_none();
    match kind {
        "weer" => lines.push(format!("🌤️ Weerbericht voor {name}{tag}: {report}.")),
        "eerste_afspraak_route" => {
            if first.is_none() {
                lines.push(format!(
                    "📅 Hoi {name}, er staat voor vandaag/morgen geen afspraak met locatie in je agenda."
                ));
            } else {
                let title = text(first, "summary")?;
                let time = text(first, "start_time")?;
                let goal = text(first, "location")?;
                if home.is_empty() {
                    lines.push(format!("📍 Eerste afspraak: '{title}' om {time} ({goal}). Stel je woonplaats in met `/woonplaats <Plaats>`."));
                } else if ready {
                    lines.push(format!("🚗 Vertrekroute voor {name}: '{title}' om {time} in {goal}.\n• Reistijd {} vanaf {}: ~{} min ({} km{}).\n• Advies: vertrek rond {} (incl. {buffer} min speling).\n• Weer onderweg: {report}.",
                        text(route,"mode_nl")?,text(route,"origin")?,get(route,"duration_min")?,get(route,"distance_km")?,via(route,false)?,hhmm(depart)?));
                } else {
                    lines.push(format!("📍 Eerste afspraak: '{title}' om {time} ({goal}). Er is geen betrouwbare reistijd beschikbaar."));
                }
            }
        }
        _ => {
            let weekly = kind == "weekoverzicht";
            if weekly {
                lines.push(format!("🗓️ Weekoverzicht voor {name}{tag} — nu {report}:"));
            } else {
                lines.push(format!("☀️ Goedemorgen {name}! Weer{tag}: {report}."));
            }
            for e in events.try_iter()? {
                let e = e?;
                let date = text(&e, "date")?;
                if !weekly && date != today {
                    continue;
                }
                let when =
                    if weekly { format!("{} ", label(e.py(), &date).unwrap_or(date)) } else { String::new() };
                let time = if get(&e, "all_day")?.is_truthy()? {
                    "hele dag".to_owned()
                } else {
                    text(&e, "start_time")?
                };
                let place = text(&e, "location")?;
                let suffix = if place.is_empty() {
                    String::new()
                } else if weekly {
                    format!(" @ {place}")
                } else {
                    format!(" ({place})")
                };
                lines.push(format!("• {when}{time}: {}{suffix}", text(&e, "summary")?));
                if lines.len() == if weekly { 15 } else { 9 } {
                    break;
                }
            }
            if lines.len() == 1 {
                lines.push(
                    if weekly {
                        "• Geen geplande afspraken gevonden voor de komende 7 dagen."
                    } else {
                        "• Je agenda voor vandaag is vrij."
                    }
                    .to_owned(),
                );
            }
            if !weekly && !first.is_none() && text(first, "date")? == today && ready {
                lines.push(format!(
                    "🚗 Eerste rit: vertrek rond {} naar {} (~{} min {}).",
                    hhmm(depart)?,
                    text(first, "location")?,
                    get(route, "duration_min")?,
                    text(route, "mode_nl")?
                ));
            }
        }
    }
    if external && home.is_empty() {
        lines.push(
            "Tip: stuur `/woonplaats <Plaatsnaam>` zodat ik jouw lokale weer en routes gebruik.".to_owned(),
        );
    }
    Ok(lines.join("\n").trim().to_owned())
}
#[pyfunction]
fn household_departure_text(
    name: &str,
    ev: &Obj<'_>,
    route: &Obj<'_>,
    weather: &Obj<'_>,
    depart: &Obj<'_>,
    minutes: f64,
) -> PyResult<String> {
    let n = minutes.round_ties_even() as i64;
    let when = if n <= 2 {
        "nu vertrekken".to_owned()
    } else {
        format!("over {n} min ({}) vertrekken", hhmm(depart)?)
    };
    Ok(format!(
        "🚗 Vertrekwekker voor {name}: {when} naar '{}' ({}, {}). Reistijd {}: ~{} min, {} km{}. Weer: {}.",
        text(ev, "summary")?,
        text(ev, "start_time")?,
        text(ev, "location")?,
        text(route, "mode_nl")?,
        get(route, "duration_min")?,
        get(route, "distance_km")?,
        via(route, true)?,
        text(weather, "summary_nl")?
    ))
}
