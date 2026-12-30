//! Classify before loading the hub. Only inspect the screen-scoped ledger
//! selected by the host, never the global activity history.
use super::*;

#[pyfunction]
fn voice_status_query(low: &str) -> Option<(&'static str, bool)> {
    let clean = low.split_whitespace().collect::<Vec<_>>().join(" ");
    let query = re!(r#"^eva[,\s]+"#).replace(&clean, "");
    let q = query.trim_matches([' ', '.', '!', '?']);
    if re!(r#"\A(?:waar ben je (?:nu )?mee bezig|wat ben je aan het doen|(?:(?:laat|toon|bekijk|open) )?(?:(?:de|alle|openstaande|recente) )?(?:takenkaart|opdrachtenkaart|opdrachten|taken)(?: zien)?)\z"#).is_match(q){return Some(("tasks",re!(r#"\b(?:alle|overzicht|laat|toon|gedaan|uitgevoerd)\b"#).is_match(low)));}
    if re!(r#"\A(?:(?:er staat (?:niks|niets) (?:in|op) (?:mijn |het )?scherm|ik zie geen (?:opdrachten|kaarten)|(?:mijn |het )?scherm is leeg|waar (?:staat|staan|zie ik) (?:mijn |de |alle )?(?:opdrachten|taken|creaties|kaarten)|open (?:het |mijn )?(?:opdrachtenpaneel|podium|overzicht|rechterpaneel|atelier)))\z"#).is_match(q){return Some(("screen",low.contains("atelier")||low.contains("creatie")));}
    if (re!(r#"\b(?:check|controleer|hoe\s+(?:staat|gaat)|wat\s+is\s+de\s+status(?:\s+van)?|zijn\s+er)\b.*\b(?:systeem|hardware|geheugen|ram|cpu|processor|schijfruimte|services|poorten|home\s*assistant|fouten|storingen|problemen)\b"#).is_match(low)||re!(r#"\b(?:systeemstatus|hardwarestatus|systeemcheck|ben\s+je\s+vastgelopen)\b"#).is_match(low))&&!re!(r#"\b(?:maak|bouw|installeer|koppel|wijzig|pas\s+aan|schakel|zet)\b"#).is_match(low){
        return Some(("health",low.contains("home assistant")||low.contains("homeassistant")));
    }
    if re!(r#"\b(?:welke\s+(?:eigen\s+)?(?:vaardigheden|skills|creaties|apps)|scan\s+(?:mijn\s+|het\s+|ons\s+)?(?:thuis)?netwerk|wat\s+zit\s+er\s+in\s+(?:de\s+|mijn\s+)?kluis|welke\s+(?:koppelingen|apparaten)\s+(?:heb\s+je|staan\s+er|zie\s+je))\b"#).is_match(low)&&!re!(r#"\b(?:maak|bouw|samenvoeg|voeg\s+samen|compileer|download)\b"#).is_match(low){
        return Some(("overview",["netwerk","scan","apparaten"].iter().any(|k|low.contains(*k))));
    }
    None
}

fn child<'p>(row: &Dict<'p>, key: &str) -> Dict<'p> {
    field(row, key).and_then(|v| v.cast_into::<PyDict>().ok()).unwrap_or_else(|| PyDict::new(row.py()))
}
fn count(row: &Dict<'_>, key: &str) -> usize {
    field(row, key).and_then(|v| v.len().ok()).unwrap_or_default()
}
fn value(row: &Dict<'_>, key: &str, default: &str) -> String {
    row.get_item(key)
        .ok()
        .flatten()
        .and_then(|v| v.str().ok()?.extract().ok())
        .unwrap_or_else(|| default.to_owned())
}
fn rows<'p>(row: &Dict<'p>, key: &str) -> PyResult<Vec<Dict<'p>>> {
    field(row, key).map(|v| v.extract()).unwrap_or_else(|| Ok(Vec::new()))
}
#[pyfunction]
fn voice_screen_reply(
    items: Vec<Dict<'_>>,
    screen: bool,
    expanded: bool,
    creations: usize,
) -> PyResult<(String, &'static str)> {
    let n = items.len();
    let tab = "opdrachten";
    if screen {
        if expanded {
            return Ok((
                format!(
                    "Ik heb het Atelier met je {creations} creatie(s) direct rechts op je scherm geopend!"
                ),
                "atelier",
            ));
        }
        return Ok((format!("Ik heb het paneel 📋 Opdrachten & Uitkomsten ({n} opdrachten, {creations} creaties) nu direct rechts op je scherm geopend!"),tab));
    }
    if n == 0 {
        return Ok(("Op dit scherm staat nu geen lopende taak.".to_owned(), tab));
    }
    let mut counts = [0usize; 4];
    for item in items {
        let index = match text(&item, "status").as_str() {
            "running" if !expanded => {
                let steps = rows(&item, "steps")?;
                let hint = steps
                    .last()
                    .map(|step| format!(" (laatste stap: {})", value(step, "label", "None")))
                    .unwrap_or_default();
                return Ok((format!("Op dit scherm loopt een opdracht{hint}."), tab));
            }
            "running" => 0,
            "completed" => 1,
            "failed" => 2,
            _ => 3,
        };
        counts[index] += 1;
    }
    let parts = counts
        .into_iter()
        .zip(["bezig", "afgerond", "niet gelukt", "onbekende status"])
        .filter(|(k, _)| *k != 0)
        .map(|(k, label)| format!("{k} {label}"))
        .collect::<Vec<_>>();
    Ok((format!("Op dit scherm staan {n} opdrachten: {}.", parts.join("; ")), tab))
}

#[pyfunction]
fn voice_health(diag: &Dict<'_>, show_bridge: bool, ms: i64, fmt: &Bound<'_, PyAny>) -> PyResult<String> {
    let checks = diag
        .get_item("checks")?
        .ok_or_else(|| pyo3::exceptions::PyKeyError::new_err("checks"))?
        .cast_into::<PyDict>()?;
    let hw = child(&checks, "hardware");
    let ports = child(&checks, "services_and_ports");
    let active = ports.iter().filter(|(_, v)| v.is_truthy().unwrap_or(false)).count();
    let ha = child(&checks, "smart_home_bridge");
    let mut bridge = String::new();
    if flag(&ha, "configured") {
        let url = value(&ha, "url", "lokaal");
        let status = value(&ha, "token_status", "None");
        bridge = if status == "ok" {
            format!(" Home Assistant ({url}) is online en geautoriseerd.")
        } else {
            format!(" Let op: Home Assistant ({url}) meldt {status}.")
        };
    } else if show_bridge {
        bridge = " Home Assistant heeft nog geen actief token gekoppeld.".to_owned();
    }
    let issues = match count(diag, "open_incidents") {
        0 => " Geen openstaande fouten.".to_owned(),
        n => format!(" Open incidenten: {n}."),
    };
    let num = |key: &str, d: i32| -> PyResult<String> {
        match hw.get_item(key)? {
            Some(v) => fmt.call1((v, d))?,
            None => fmt.call1((0, d))?,
        }
        .extract()
    };
    Ok(format!("Systeemcheck klaar ({ms} ms): load {} op {} kernen, {} van {} GiB RAM vrij, {} GiB schijfruimte vrij en {active}/{} poorten actief.{bridge}{issues}",
        num("load_1m",2)?,value(&hw,"cpu_cores","?"),num("ram_available_gib",1)?,num("ram_total_gib",1)?,num("disk_free_gib",0)?,ports.len()))
}

#[pyfunction]
fn voice_overview(
    ov: &Dict<'_>,
    creations: Vec<Dict<'_>>,
    low: &str,
    lan: bool,
    ms: i64,
) -> PyResult<String> {
    let mut parts = Vec::new();
    let count_creations = creations.len();
    if low.contains("creatie") || low.contains("apps") {
        let names = creations
            .iter()
            .take(5)
            .filter(|v| flag(v, "slug"))
            .map(|v| format!("{} (/creaties/{})", value(v, "titel", "None"), value(v, "slug", "")))
            .collect::<Vec<_>>();
        parts.push(if names.is_empty() {
            "nog geen creaties in mijn Atelier".to_owned()
        } else {
            format!("{count_creations} creaties in mijn Atelier ({})", names.join(", "))
        });
    } else {
        let names = rows(ov, "custom_capabilities")?
            .iter()
            .filter(|v| flag(v, "capability_id"))
            .map(|v| value(v, "capability_id", ""))
            .collect::<Vec<_>>();
        parts.push(if names.is_empty() {
            "nog geen eigen Python-vaardigheden opgeslagen".to_owned()
        } else {
            format!(
                "{} eigen Python-vaardigheden actief ({})",
                names.len(),
                names[..names.len().min(5)].join(", ")
            )
        });
        if count_creations > 0 {
            parts.push(format!("{count_creations} Atelier-creaties klaar"));
        }
    }
    let key = if flag(ov, "configured_vault_services") {
        "configured_vault_services"
    } else {
        "configured_services"
    };
    let services = rows(ov, key)?
        .iter()
        .filter(|v| flag(v, "has_credential"))
        .take(5)
        .map(|v| if flag(v, "title") { text(v, "title") } else { text(v, "service_id") })
        .collect::<Vec<_>>();
    if !services.is_empty() {
        parts.push(format!("gekoppelde kluisdiensten: {}", services.join(", ")));
    }
    if lan {
        let mut devices = Vec::new();
        let console = child(ov, "unifi_console_detected");
        if flag(&console, "reachable") {
            devices.push(format!("UniFi op {}", value(&console, "ip", "None")));
        }
        let ha = child(ov, "home_assistant_detected");
        if flag(&ha, "reachable") {
            devices.push(format!(
                "Home Assistant op {}",
                if flag(&ha, "ip") { text(&ha, "ip") } else { "poort 8123".to_owned() }
            ));
        }
        let n = count(ov, "discovered_lan_devices");
        if n > 0 {
            devices.push(format!("{n} ontdekte LAN-apparaten"));
        }
        if !devices.is_empty() {
            parts.push(format!("op je netwerk: {}", devices.join(", ")));
        }
    }
    Ok(format!("Direct gecheckt ({ms} ms): {}.", parts.join("; ")))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(voice_status_query, m)?)?;
    m.add_function(wrap_pyfunction!(voice_screen_reply, m)?)?;
    m.add_function(wrap_pyfunction!(voice_health, m)?)?;
    m.add_function(wrap_pyfunction!(voice_overview, m)?)?;
    Ok(())
}
