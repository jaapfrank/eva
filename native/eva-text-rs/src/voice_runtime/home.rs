//! One set of projections for direct voice replies and tool results.
//! The host performs only authorised network I/O and supplies ranked entities.
use super::*;
use pyo3::types::{PyInt, PyList};
use std::collections::HashSet;

#[pyfunction]
fn voice_read_plan(low: &str, room: &str) -> Vec<&'static str> {
    let mut plan = Vec::new();
    if re!(r"\b(?:hoe\s+(?:koud|warm)\s+is\s+het\s+buiten|wat\s+is\s+de\s+buitentemperatuur|hoe\s+is\s+het\s+weer\s+(?:nu|buiten|thuis))\b").is_match(low){plan.push("lees_weer");}
    // Ambient readings require Core's scoped lookup. Only the distinct
    // thermostat setting request belongs to this legacy tool plan.
    if room != "buiten" && re!(r"\bwaar\s+staat\s+de\s+(?:thermostaat|verwarming)\s+op\b").is_match(low) {
        plan.push("lees_klimaat");
    }
    if re!(r"\b(?:welke\s+lampen\s+staan\s+(?:er\s+)?aan|staat\s+(?:het\s+licht|de\s+lamp|er\s+licht)\b.*\baan)\b").is_match(low){plan.push("lees_status");}
    plan
}

fn attrs<'p>(row: &Dict<'p>) -> Dict<'p> {
    field(row, "attributes")
        .and_then(|v| v.cast_into::<PyDict>().ok())
        .unwrap_or_else(|| PyDict::new(row.py()))
}
fn name(row: &Dict<'_>, data: &Dict<'_>, room: &str, direct: bool) -> String {
    let label = text(data, "friendly_name");
    if !label.is_empty() {
        label
    } else if !direct {
        text(row, "entity_id")
    } else if room.is_empty() {
        "binnen".to_owned()
    } else {
        room.to_owned()
    }
}
fn spoken<'p>(py: Python<'p>, kind: &str, msg: String) -> PyResult<Option<Dict<'p>>> {
    let out = PyDict::new(py);
    out.set_item("reply_text", msg)?;
    out.set_item("fastpath_kind", kind)?;
    Ok(Some(out))
}

#[pyfunction]
fn voice_home_read<'p>(
    action: &str,
    room: &str,
    states: &Bound<'p, PyAny>,
    rank: &Bound<'p, PyAny>,
    fmt: &Bound<'p, PyAny>,
    weather: &Dict<'p>,
    owner: Option<&str>,
) -> PyResult<Option<Dict<'p>>> {
    let py = states.py();
    let direct = owner.is_some();
    let rows = |domain: &str| {
        rank.call1((states, domain, if domain == "weather." { "" } else { room }))?.extract::<Vec<Dict<'p>>>()
    };
    let num = |row: &Dict<'p>, k: &str| fmt.call1((field(row, k), 1))?.extract::<String>();
    let out = PyDict::new(py);
    out.set_item("ok", true)?;
    match action {
        "lees_weer" => {
            let Some(row) = rows("weather.")?.into_iter().next() else {
                if direct {
                    return Ok(None);
                }
                out.set_item("ok", false)?;
                out.set_item("fout_nl", "Geen weersensor gevonden in Home Assistant.")?;
                return Ok(Some(out));
            };
            let a = attrs(&row);
            let state = text(&row, "state");
            let cond = field(weather, &state).map(|v| v.extract::<String>()).transpose()?.unwrap_or(state);
            let temp = num(&a, "temperature")?;
            if let Some(person) = owner {
                return spoken(
                    py,
                    "ha_weather",
                    format!("Buiten is het op dit moment {cond} en {temp} graden, {person}."),
                );
            }
            out.set_item("samenvatting_nl", format!("Buiten is het {cond} en {temp} °C."))?;
            out.set_item("conditie", cond)?;
            out.set_item("temperatuur_c", field(&a, "temperature"))?;
            out.set_item("luchtvochtigheid_pct", field(&a, "humidity"))?;
        }
        "lees_klimaat" => {
            let found = PyList::empty(py);
            for row in rows("climate.")?.into_iter().take(if direct { 1 } else { 5 }) {
                let a = attrs(&row);
                let label = name(&row, &a, room, direct);
                if direct {
                    if field(&a, "current_temperature").is_none() {
                        break;
                    }
                    let temp = num(&a, "current_temperature")?;
                    let target = if field(&a, "temperature").is_some() {
                        format!(" (ingesteld op {} graden)", num(&a, "temperature")?)
                    } else {
                        String::new()
                    };
                    return spoken(
                        py,
                        "ha_climate_read",
                        format!("Bij {label} is het nu {temp} graden{target}."),
                    );
                }
                let item = PyDict::new(py);
                item.set_item("naam", label)?;
                item.set_item("status", field(&row, "state"))?;
                item.set_item("huidige_temp_c", field(&a, "current_temperature"))?;
                item.set_item("ingestelde_temp_c", field(&a, "temperature"))?;
                found.append(item)?;
            }
            let limit = (found.len() + 6).min(8);
            for row in rows("sensor.")? {
                let a = attrs(&row);
                let unit = text(&a, "unit_of_measurement");
                if text(&a, "device_class") != "temperature" && unit != "°C" && (direct || unit != "°F") {
                    continue;
                }
                let label = name(&row, &a, room, direct);
                if direct {
                    return spoken(
                        py,
                        "ha_sensor_read",
                        format!("{label} meet nu {} graden.", num(&row, "state")?),
                    );
                }
                let item = PyDict::new(py);
                item.set_item("naam", label)?;
                item.set_item("temperatuur_c", field(&row, "state"))?;
                found.append(item)?;
                if found.len() >= limit {
                    break;
                }
            }
            if direct {
                return Ok(None);
            }
            out.set_item("gevonden", found)?;
        }
        "lees_status" => {
            let lights = rows("light.")?;
            if direct && lights.is_empty() {
                return Ok(None);
            }
            let mut on = Vec::new();
            let mut off = 0;
            for row in lights {
                match text(&row, "state").as_str() {
                    "on" => on.push(name(&row, &attrs(&row), room, false)),
                    "off" => off += 1,
                    _ => {}
                }
            }
            if direct {
                let scope = if room.is_empty() { " in huis".to_owned() } else { format!(" in de {room}") };
                let msg = match on.len() {
                    0 => format!("Er staan op dit moment geen lampen aan{scope}."),
                    1..=4 => format!("Op dit moment staan{scope} aan: {}.", on.join(", ")),
                    n => format!("Er staan nu {n} lampen aan{scope}, waaronder {}.", on[..3].join(", ")),
                };
                return spoken(py, "ha_lights_read", msg);
            }
            out.set_item("aantal_lampen_aan", on.len())?;
            out.set_item("aantal_lampen_uit", off)?;
            out.set_item("lampen_aan", on)?;
        }
        _ => return Ok(None),
    }
    Ok(Some(out))
}

const OPENING: &[&str] = &[
    "eva", "hey", "hè", "hé", "hoi", "hallo", "ja", "goed", "top", "prima", "mooi", "dank",
    "dankje", "dankjewel", "bedankt", "wel", "uh", "eh", "uhm", "ehm", "ok", "oke", "oké",
    "nou", "en", "dan", "graag", "alsjeblieft",
];
static GOODNIGHT: LazyLock<Regex> = LazyLock::new(|| Regex::new(concat!(
    r" (?:want |omdat )?(?:(?:ik|we|wij) (?:ga|gaan)(?: nu)? (?:slapen|naar bed)|",
    r"(?:ik|we|wij) (?:naar bed|slapen) (?:ga|gaan)|welterusten|slaap lekker)$"
)).unwrap());
static ROOM: LazyLock<Regex> = LazyLock::new(|| Regex::new(concat!(
    r"\b(?:alle |de |het )?(?:lampen|lichten|verlichting|licht) (?:in|op|van) ",
    r"(?:(?:de|het) )?([a-zà-ÿ][a-zà-ÿ0-9_-]*) (aan|uit)"
)).unwrap());

static COMMAND: LazyLock<Regex> = LazyLock::new(|| {
    let noun = concat!(
        r"(?:alle(?: de)? (?:lampen|lichten|verlichting)|",
        r"(?:(?:de )?(?:lampen|lichten|verlichting)|het licht) (?:overal|in (?:het |heel |het hele )?huis))"
    );
    let fill = r"(?:(?:nu|dan|even|graag|eens|maar|alsjeblieft|ook|nog|toch|voor me) )*";
    let home = r"(?: (?:in (?:het |heel |het hele )?huis|overal|thuis))?";
    Regex::new(&format!(concat!(
        r"\A(?:(?:zet|doe|schakel) {fill}{noun}{home} {fill}(?P<imperative>aan|uit)",
        r"|(?:wil|wilt|kun|kan|zou) (?:je|jij|u) {fill}{noun}{home} {fill}(?P<modal>aan|uit)",
        r"(?: ?(?:doen|zetten)|schakelen)|{noun}{home} (?P<brief>aan|uit))\z"
    ), fill = fill, noun = noun, home = home)).unwrap()
});

// An explicit whole-house or room command needs a complete current utterance.
// The broader voice intent detector must never grant a grouped light effect.
#[pyfunction]
fn voice_light_request(py: Python<'_>, text: &str) -> PyResult<Option<(&'static str, bool, String)>> {
    let source = py.import("eva.application.direct_contact")?.call_method1("current_utterance", (text,))?;
    let fresh = source.extract::<&str>()?;
    let space = |c: char| c.is_whitespace() || ('\x1c'..='\x1f').contains(&c);
    if fresh.is_empty() || fresh.chars().count() > 280
        || fresh.chars().any(|c| !space(c) && !c.is_alphanumeric() && !"_.,!?".contains(c)
            && !('À'..='ÿ').contains(&c))
    {
        return Ok(None);
    }
    let folded = crate::relevance::folded(py, fresh)?;
    let mut clause = folded.split(|c| space(c) || "!.,".contains(c))
        .filter(|s| !s.is_empty()).collect::<Vec<_>>().join(" ");
    let question = clause.contains('?');
    if question {
        if !clause.ends_with('?') || clause.matches('?').count() != 1 {
            return Ok(None);
        }
        clause.pop();
    }
    let polite = re!(r"\bdank je(?: wel)?\b").replace_all(clause.trim(), "bedankt");
    let words = polite.split_whitespace().skip_while(|word| OPENING.contains(word))
        .collect::<Vec<_>>().join(" ");
    let clean = re!(r" (?:alsjeblieft|alstublieft|graag|bedankt|dank je(?: wel)?|wat rustiger|rustig aan)$")
        .replace(&words, "");
    let mut command = clean.as_ref();
    let mut bedtime = false;
    if let Some(opening) = re!(r"^(?:(?:welterusten|slaap lekker|truste|trusten)(?: eva)? (?:en )?)?(?P<plan>(?:ik ga|we gaan|wij gaan) (?:nu )?(?:slapen|naar bed) (?:en )?)?(?P<verb>wil|wilt|kun|kan|zou|zet|doe|schakel) ").captures(command) {
        let Some(verb) = opening.name("verb") else { return Ok(None) };
        let start = verb.start();
        if start > 0 {
            bedtime = true;
            command = &command[start..];
            // A speaker's own plan is never an instruction without a sentence break.
            if opening.name("plan").is_some()
                && matches!(verb.as_str(), "zet" | "doe" | "schakel")
                && !re!(r"(?i)[.!]\s*(?:zet|doe|schakel)\s").is_match(fresh)
            {
                return Ok(None);
            }
        }
    }
    if let Some(closing) = GOODNIGHT.find(command) {
        bedtime = true;
        command = &command[..closing.start()];
    }
    let mut room = String::new();
    let rewritten;
    if let Some(scoped) = ROOM.captures(command) {
        if !matches!(&scoped[1], "huis" | "thuis") {
            room = scoped[1].to_owned();
            let (Some(before), Some(after)) = (scoped.get(0), scoped.get(2)) else { return Ok(None) };
            let start = before.start();
            let end = after.start();
            rewritten = format!("{}alle lampen {}", &command[..start], &command[end..]);
            command = &rewritten;
        }
    }
    let Some(matched) = COMMAND.captures(command) else { return Ok(None) };
    if question && matched.name("modal").is_none() {
        return Ok(None);
    }
    let Some(direction) = matched.name("imperative").or_else(|| matched.name("modal"))
        .or_else(|| matched.name("brief")) else { return Ok(None) };
    Ok(Some((if direction.as_str() == "uit" { "off" } else { "on" }, bedtime, room)))
}

#[pyfunction]
fn voice_light_body<'p>(
    py: Python<'p>,
    action: &str,
    ids: Vec<String>,
    value: &str,
) -> PyResult<Option<(&'static str, Dict<'p>)>> {
    let body = PyDict::new(py);
    body.set_item("entity_id", ids)?;
    let service = match action {
        "lampen_uit" => "turn_off",
        "lampen_aan" => "turn_on",
        "dim_lampen" => {
            let Some(pct) = re!(r"(?i)\A([1-9]\d?|100)\s*(?:%|procent)?\z").captures(value) else {
                return Ok(None);
            };
            body.set_item("brightness_pct", py.get_type::<PyInt>().call1((&pct[1],))?)?;
            "turn_on"
        }
        _ => return Ok(None),
    };
    Ok(Some((service, body)))
}

#[pyfunction]
fn voice_light_proof<'p>(
    lights: &Dict<'p>,
    service: &str,
    body: &Dict<'p>,
    rows: Vec<Dict<'p>>,
    uncertain: &str,
) -> PyResult<Dict<'p>> {
    let py = lights.py();
    let expected = if service == "turn_off" { "off" } else { "on" };
    let level = field(body, "brightness_pct")
        .map(|v| v.extract::<f64>())
        .transpose()?
        .map(|n| (n * 255.0 / 100.0).round_ties_even() as i32);
    let mut missing = lights.iter().map(|(k, _)| k.extract::<String>()).collect::<PyResult<HashSet<_>>>()?;
    let mut complete = rows.len() == missing.len();
    let mut verified = true;
    let states = PyList::empty(py);
    for row in rows {
        let id = text(&row, "entity_id");
        complete &= missing.remove(&id);
        verified &= text(&row, "state") == expected;
        if let Some(target) = level {
            verified &= field(&attrs(&row), "brightness").is_some_and(|v| {
                v.is_exact_instance_of::<PyInt>()
                    && v.extract::<i32>()
                        .is_ok_and(|val| (1..=255).contains(&val) && (target - val).abs() <= 1)
            });
        }
        let item = PyDict::new(py);
        item.set_item("entity_id", id)?;
        item.set_item("state", field(&row, "state"))?;
        states.append(item)?;
    }
    verified &= complete;
    let result = PyDict::new(py);
    result.set_item("ok", complete)?;
    result.set_item("verified", verified)?;
    result.set_item("aantal", lights.len())?;
    result.set_item("lampen", lights.values())?;
    result.set_item("readback_states", states)?;
    if verified {
        result.set_item("uitgevoerd", service)?;
    } else {
        result.set_item("fout_nl", uncertain)?;
    }
    Ok(result)
}

#[pyfunction]
fn voice_light_reply<'p>(action: &str, value: &str, result: &Dict<'p>) -> PyResult<Dict<'p>> {
    let out = PyDict::new(result.py());
    let verified = flag(result, "verified");
    let msg = if verified {
        let desired = match action {
            "lampen_aan" => "aan".to_owned(),
            "lampen_uit" => "uit".to_owned(),
            _ => format!("op {value}"),
        };
        let lamps =
            result.get_item("lampen")?.map(|v| v.extract::<Vec<String>>()).transpose()?.unwrap_or_default();
        if lamps.len() == 1 {
            format!("{} staat {desired}.", lamps[0])
        } else {
            format!("Alle {} lampen staan {desired}.", lamps.len())
        }
    } else {
        text(result, "fout_nl")
    };
    out.set_item("reply_text", msg)?;
    out.set_item("fastpath_kind", "ha_lights_control")?;
    out.set_item("verified", verified)?;
    out.set_item("needs_model", !result.contains("verified")?)?;
    Ok(out)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(voice_read_plan, m)?)?;
    m.add_function(wrap_pyfunction!(voice_home_read, m)?)?;
    m.add_function(wrap_pyfunction!(voice_light_request, m)?)?;
    m.add_function(wrap_pyfunction!(voice_light_body, m)?)?;
    m.add_function(wrap_pyfunction!(voice_light_proof, m)?)?;
    m.add_function(wrap_pyfunction!(voice_light_reply, m)?)?;
    Ok(())
}
