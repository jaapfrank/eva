//! Bounded projections for an authenticated live turn. Data access stays with the host.
use super::super::speech::clean_voice_fact;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyDict;
use sha2::{Digest, Sha256};
use std::collections::HashSet;

type Row<'p> = Bound<'p, PyAny>;
fn field<'p>(row: &Row<'p>, key: &str) -> Option<Row<'p>> {
    row.get_item(key).ok().filter(|v| !v.is_none())
}
fn text(row: &Row<'_>, key: &str) -> String {
    field(row, key)
        .filter(|v| v.is_truthy().unwrap_or(false))
        .and_then(|v| v.str().ok()?.extract().ok())
        .unwrap_or_default()
}
fn rows<'p>(row: &Row<'p>, key: &str) -> impl Iterator<Item = Row<'p>> {
    field(row, key).and_then(|v| v.try_iter().ok()).into_iter().flatten().map_while(Result::ok)
}

#[pyfunction]
fn voice_owner_card(card: &Row<'_>, connections: &Row<'_>) -> Vec<String> {
    let mut lines = vec![];
    let mut seen = HashSet::new();
    let facts = rows(card, "facts")
        .filter_map(|s| s.extract::<String>().ok())
        .map(|s| clean_voice_fact(&s, 160))
        .filter(|s| !s.is_empty() && seen.insert(s.to_lowercase()))
        .take(8)
        .collect::<Vec<_>>();
    if !facts.is_empty() {
        lines.push(format!(
            "Parate persoons- & projectkennis over de eigenaar (uit jouw geheugen): {}",
            facts.join(" · ")
        ));
    }
    if let Some(style) =
        field(card, "style_mirror").and_then(|v| v.extract::<String>().ok()).filter(|s| !s.trim().is_empty())
    {
        lines.push(format!(
            "Bekende spreek- & communicatievoorkeur van de eigenaar: {}",
            clean_voice_fact(&style, 340)
        ));
    }
    let mut goals = vec![];
    if let Some(map) = field(connections, "goals").and_then(|v| v.cast_into::<PyDict>().ok()) {
        for (_, goal) in map.iter().take(4) {
            if text(&goal, "status") == "completed" {
                continue;
            }
            let service = text(&goal, "service_or_integration");
            let line = clean_voice_fact(&text(&goal, "goal_nl"), 140);
            if !line.is_empty() {
                goals.push(if service.trim().is_empty() { line } else { format!("{}: {line}", service.trim()) });
            }
        }
    }
    if !goals.is_empty() {
        lines.push(format!("Openstaande koppel- & vervolgklussen: {}", goals.join(" ; ")));
    }
    lines
}

#[pyfunction]
fn voice_recent(snapshot: &Row<'_>) -> Vec<String> {
    const HEADER: &str = "RECENTE CONTEXT (eerder werk, geen lopend gesprek of toestemming):";
    let mut left = 1800 - HEADER.chars().count();
    let mut lines = vec![];
    for work in rows(snapshot, "recent_work") {
        let prompt = text(&work, "prompt");
        let outcome = text(&work, "outcome");
        let (p, o) = (prompt.trim(), outcome.trim());
        if p.is_empty() && o.is_empty() {
            continue;
        }
        if p.len() + o.len() > left * 4 {
            break;
        }
        let status = text(&work, "status");
        let status = if status.is_empty() { "onbekend" } else { &status };
        let steps = text(&work, "steps").trim().parse::<i64>().unwrap_or_default();
        let line = format!("- Lopend/recent werk ({status}, {steps} stappen): {p} → {o}");
        let used = line.chars().count() + 1;
        if used > left {
            break;
        }
        left -= used;
        if lines.is_empty() {
            lines.push(HEADER.to_owned());
        }
        lines.push(line);
    }
    lines
}

#[pyfunction]
fn voice_household(hh: &Row<'_>, name: &str, codex: bool) -> (String, String) {
    let owner = text(hh, "owner_name");
    let owner = if owner.is_empty() { "de eigenaar" } else { &owner };
    let family = rows(hh, "family_members")
        .filter_map(|v| v.str().ok()?.extract::<String>().ok())
        .filter(|s| !s.trim().is_empty())
        .collect::<Vec<_>>();
    let family = if family.is_empty() { String::new() } else { format!(" en {}", family.join(", ")) };
    let rules = rows(hh, "custom_rules")
        .take(if codex { 8 } else { 10 })
        .filter_map(|v| v.str().ok()?.extract::<String>().ok())
        .collect::<Vec<_>>();
    (
        format!("Je bent {name}, de digitale huisgenoot van {owner}{family}."),
        if rules.is_empty() { String::new() } else { format!("Actieve huisafspraken: {}", rules.join("; ")) },
    )
}

#[pyfunction]
fn voice_authority_token(token: &str, digest: &str) -> bool {
    if !(1..=4096).contains(&token.len()) || !token.bytes().all(|c| c.is_ascii_graphic()) {
        return false;
    }
    use std::fmt::Write;
    let mut actual = String::with_capacity(64);
    for byte in Sha256::digest(token.as_bytes()) {
        let _ = write!(&mut actual, "{byte:02x}");
    }
    actual == digest
}
#[pyfunction]
fn voice_policy_devices(devices: &Bound<'_, PyDict>, start: &str, end: &str) -> PyResult<()> {
    let mut ids = HashSet::new();
    for (_, value) in devices.iter() {
        if !ids.insert(value.extract::<String>()?) {
            return Err(PyValueError::new_err("Household voice devices must be unique"));
        }
    }
    if start >= end {
        return Err(PyValueError::new_err("Household voice authority has no valid lifetime"));
    }
    Ok(())
}
#[pyfunction]
fn voice_policy_active(policy: &Row<'_>, stamp: &str) -> PyResult<bool> {
    let start = policy.getattr("effective_at")?.extract::<String>()?;
    let end = policy.getattr("expires_at")?.extract::<String>()?;
    Ok(policy.getattr("state")?.extract::<String>()? == "enabled" && start.as_str() <= stamp && stamp < end.as_str())
}
#[pyfunction]
fn voice_policy_member(policy: &Row<'_>, stamp: &str, principal: &str, household: &str) -> PyResult<bool> {
    let Some(device) = principal.strip_prefix("household-device:") else {
        return Ok(false);
    };
    if policy.getattr("household_id")?.extract::<String>()? != household || !voice_policy_active(policy, stamp)? {
        return Ok(false);
    }
    for (_, id) in policy.getattr("devices")?.cast::<PyDict>()?.iter() {
        if id.extract::<String>()? == device {
            return Ok(true);
        }
    }
    Ok(false)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(voice_weather, m)?)?;
    m.add_function(wrap_pyfunction!(voice_status, m)?)?;
    m.add_function(wrap_pyfunction!(voice_owner_card, m)?)?;
    m.add_function(wrap_pyfunction!(voice_recent, m)?)?;
    m.add_function(wrap_pyfunction!(voice_household, m)?)?;
    m.add_function(wrap_pyfunction!(voice_authority_token, m)?)?;
    m.add_function(wrap_pyfunction!(voice_policy_devices, m)?)?;
    m.add_function(wrap_pyfunction!(voice_policy_active, m)?)?;
    m.add_function(wrap_pyfunction!(voice_policy_member, m)?)?;
    Ok(())
}

fn measured(row: &Row<'_>, key: &str, min: f64, max: f64) -> Option<f64> {
    use pyo3::types::{PyFloat, PyInt};
    let value = field(row, key)?;
    if !value.is_exact_instance_of::<PyFloat>() && !value.is_exact_instance_of::<PyInt>() {
        return None;
    }
    value.extract::<f64>().ok().filter(|v| (min..=max).contains(v))
}
fn number(value: f64) -> String {
    let s = format!("{value:.1}");
    s.strip_suffix(".0").unwrap_or(&s).replace('.', ",")
}
fn degrees(value: f64) -> String {
    format!("{} {}", number(value), if value.abs() == 1. { "graad" } else { "graden" })
}
#[pyfunction]
fn voice_weather(
    focus: &str,
    current: bool,
    label: &str,
    row: &Row<'_>,
    units: &Row<'_>,
    conditions: &Row<'_>,
) -> Option<String> {
    let state = text(row, "condition");
    let condition = text(conditions, &state);
    let temp =
        measured(row, "temperature", -100., 100.).and_then(|v| match text(units, "temperature_unit").as_str() {
            "°C" => Some(v),
            "°F" => format!("{:.1}", (v - 32.) / 1.8).parse().ok(),
            _ => None,
        });
    let rain = measured(row, "precipitation", 0., 5000.);
    let chance = measured(row, "precipitation_probability", 0., 100.);
    let wet = matches!(state.as_str(), "rainy" | "pouring" | "snowy" | "snowy-rainy" | "hail" | "lightning-rainy");
    let dry = !wet && rain == Some(0.)
        && chance.unwrap_or_default() == 0.;
    let integer = |v: f64| degrees(v.round_ties_even() as i32 as f64);
    Some(match focus {
        "wind" => {
            let factor = match text(units, "wind_speed_unit").as_str() {
                "km/h" => 1.,
                "m/s" => 3.6,
                "mph" => 1.609344,
                "kn" => 1.852,
                _ => return None,
            };
            let speed = (measured(row, "wind_speed", 0., 600.)? * factor).round_ties_even() as i32;
            let direction = measured(row, "wind_bearing", 0., 360.)
                .map(|angle| {
                    let names = [
                        "noorden",
                        "noordoosten",
                        "oosten",
                        "zuidoosten",
                        "zuiden",
                        "zuidwesten",
                        "westen",
                        "noordwesten",
                    ];
                    format!(" uit het {}", names[((angle + 22.5) / 45.) as usize % 8])
                })
                .unwrap_or_default();
            format!("{label} waait het met ongeveer {speed} kilometer per uur{direction}.")
        }
        "temperature" if current => format!("Buiten is het nu {}.", degrees(temp?)),
        "temperature" => format!("{label} wordt het maximaal {}.", integer(temp?)),
        "amount" if text(units, "precipitation_unit") == "mm" => {
            format!("{label} verwacht ik {} millimeter neerslag.", number(rain?))
        }
        "amount" => return None,
        "rain" if current => match state.as_str() {
            "rainy" | "pouring" | "lightning-rainy" => "Ja, het regent nu.".to_owned(),
            "sunny" | "clear-night" | "cloudy" | "partlycloudy" => "Nee, het is nu droog.".to_owned(),
            _ if !condition.is_empty() => format!("Buiten is het nu {condition}."),
            _ => return None,
        },
        "rain" | "chance" if chance.is_some() => {
            format!("{label} is de kans op neerslag {} procent.", number(chance?))
        }
        "chance" if dry => format!("{label} wordt er geen neerslag verwacht. Ik heb geen exact percentage."),
        "chance" => return None,
        "rain" if dry => format!("{label} blijft het naar verwachting droog."),
        "rain" if rain.is_some_and(|v| v > 0.) && text(units, "precipitation_unit") == "mm" => {
            format!("{label} verwacht ik ongeveer {} millimeter neerslag.", number(rain?))
        }
        _ if condition.is_empty() => return None,
        "rain" if !wet => return None,
        "rain" => format!("{label} wordt het {condition}."),
        _ if current => format!("Buiten is het nu {condition} en {}.", degrees(temp?)),
        _ => format!(
            "{label} wordt het {condition}{}, met een maximum van {}.",
            if dry { " en droog" } else { "" },
            integer(temp?)
        ),
    })
}

fn flag(row: &Row<'_>, key: &str) -> bool {
    field(row, key).is_some_and(|v| v.is_truthy().unwrap_or(false))
}
fn named(row: &Row<'_>, key: &str, id: &str) -> String {
    let title = text(row, key);
    if title.is_empty() {
        text(row, id)
    } else {
        title
    }
}
fn list(items: Vec<String>, fallback: &str) -> String {
    if items.is_empty() {
        fallback.to_owned()
    } else {
        items.join(", ")
    }
}

#[pyfunction]
fn voice_status(snapshot: &Row<'_>) -> (String, Vec<String>) {
    let empty = PyDict::new(snapshot.py()).into_any();
    let get = |key: &str| field(snapshot, key).unwrap_or_else(|| empty.clone());
    let home = field(&get("channels"), "smart_home").unwrap_or_else(|| empty.clone());
    let detected = field(&home, "lan_detected").unwrap_or_else(|| empty.clone());
    let url = text(&home, "url");
    let ha = if text(&home, "health_status") == "auth_invalid" {
        format!("SLEUTEL VERLOPEN (HTTP 401 op {url} — herstelkaart staat rechts klaar op het scherm)")
    } else if flag(&home, "enabled") && flag(&home, "secret_present") {
        format!("ACTIEF verbonden op {url}")
    } else if flag(&detected, "reachable") {
        format!("gevonden op {}, nog te koppelen", text(&detected, "ip"))
    } else {
        "nog niet gekoppeld".to_owned()
    };
    let integrations = get("integrations");
    let tools = |key: &str, id: &str| {
        rows(&integrations, key)
            .filter(|v| key != "services" || flag(v, "has_credential"))
            .map(|v| format!("{} (id='{}')", named(&v, "title", id), text(&v, id)))
            .collect::<Vec<_>>()
    };
    let vault = list(tools("services", "service_id"), "nog geen");
    let caps = list(tools("capabilities", "capability_id"), "0");
    let kb = list(
        rows(&integrations, "knowledge_bank")
            .take(12)
            .filter(|v| v.hasattr("get").unwrap_or(false))
            .map(|v| named(&v, "title", "item_id"))
            .collect(),
        "0",
    );
    let cameras = rows(&get("main_display"), "available_cameras")
        .take(16)
        .filter(|v| v.hasattr("get").unwrap_or(false))
        .map(|v| format!("{} ({})", named(&v, "label", "entity_id"), text(&v, "entity_id")))
        .collect::<Vec<_>>();
    let count = cameras.len();
    let cameras = list(cameras, "nog niet ontdekt (probeer bekijk_camera_beeld gerust)");
    let scenes = rows(snapshot, "recent_camera_observations")
        .take(4)
        .filter(|v| flag(v, "scene_description"))
        .map(|v| format!("{}: {}", named(&v, "camera_label", "camera_entity_id"), text(&v, "scene_description")))
        .collect();
    let modules = get("modules");
    let (mut on, mut off) = (vec![], vec![]);
    for item in rows(&modules, "items").filter(|v| v.hasattr("get").unwrap_or(false)) {
        let items = if flag(&item, "enabled") { &mut on } else { &mut off };
        items.push(named(&item, "title", "id").split('(').next().unwrap_or_default().trim().to_owned());
    }
    let (on, off) = (list(on, "standaard"), list(off, "geen"));
    let voice = field(&modules, "ha_voice").unwrap_or(empty);
    let hv = if flag(&voice, "ha_auto_configured") {
        "ACTIEF gekoppeld met Home Assistant"
    } else if flag(&voice, "enabled") {
        "module AAN (klaar om te koppelen)"
    } else {
        "module staat nog UIT"
    };
    (format!("Huidige huisstatus: Home Assistant is {ha}. Hey Eva huiskamerspeakers in Home Assistant: {hv}. Eva-modules AAN: {on}; UIT: {off}. Beschikbare camera's ({count}): {cameras}. Gekoppelde kluis-diensten: {vault}. Zelfgebouwde skills (direct uitvoerbaar!): {caps}. Gezins-Kennisbank naslagitems: {kb}."),scenes)
}
