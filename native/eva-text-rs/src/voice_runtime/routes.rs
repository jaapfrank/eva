//! Route complete, unambiguous utterances only. Device writes, delivery and
//! current membership checks stay in the host.
use super::*;

#[pyfunction]
fn fast_voice_route<'p>(py: Python<'p>, low: &str, owner: &str, guest: bool) -> PyResult<Dict<'p>> {
    let out = PyDict::new(py);
    if re!(r#"\b(?:geen|niet|nooit|zonder|behalve|waarom|stel dat|wat als|hoe werkt|bedoelde)\b"#)
        .is_match(low)
    {
        return Ok(out);
    }
    if re!(r#"\A(?:[\s,!.:?-]*(?:ok[eé]\s*,?\s*)?(?:doei(?:\s+doei)?|doeg|daag|houdoe|tot\s+(?:zo|straks|ziens|later|morgen)|slaap\s+lekker|welterusten|(?:we\s+)?sluiten\s+(?:nu\s+)?(?:het\s+|dit\s+|ons\s+|de\s+)?(?:gesprek|sessie)(?:\s+af)?|(?:sluit|stop|be[eë]indig|verlaat)\s+(?:nu\s+)?(?:het\s+|dit\s+|ons\s+|de\s+)?(?:gesprek|sessie|verbinding)|gesprek\s+(?:af)?sluiten|sessie\s+(?:af)?sluiten|hang\s+(?:maar\s+)?op|ophangen)(?:\s+eva)?[\s,!.:?-]*)\z"#).is_match(low){
        out.set_item("reply_text",format!("Doei {owner}, tot straks!"))?;
        out.set_item("fastpath_kind","session_goodbye_close")?;
        out.set_item("close_live_session",true)?;
        return Ok(out);
    }
    if re!(r#"\b(?:doei|sluiten\s+het\s+gesprek|gesprek\s+sluiten)\b"#).is_match(low) && re!(r#"\b(?:kun\s+je|kan\s+je|wil\s+je|kun\s+jij|kan\s+jij)\b.*\b(?:sessie|gesprek|verbinding)\b.*\b(?:sluiten|afsluiten|stoppen|be[eë]indigen)\b"#).is_match(low){
        out.set_item("reply_text",format!("Ja zeker, {owner}! Dat zit direct in mij ingebouwd: zodra je 'doei', 'tot zo', 'we sluiten het gesprek' of 'sluit de sessie' zegt of typt, sluit ik ons gesprek en de live spraakverbinding meteen netjes af."))?;
        out.set_item("fastpath_kind","session_close_capability_confirm")?;
        return Ok(out);
    }
    let raw = low.split_whitespace().collect::<Vec<_>>().join(" ");
    let simple = re!(r#"^eva[,\s]+"#).replace(&raw, "");
    let simple = simple.trim_matches([' ', '.', '!', '?']);
    let destination=if re!(r#"\A(?:(?:laat|toon|open|ga naar|schakel (?:over )?naar|zet) (?:me |mij )?(?:het |de )?(?:wandscherm|wand ?dashboard|gezinsdashboard|hoofdscherm dashboard|dashboard|skylight)(?: zien| aan)?)\z"#).is_match(simple){
        Some(("Ik schakel het scherm nu direct naar het Wandscherm!","screen_navigate_wall","/wand"))
    }else if re!(r#"\A(?:(?:laat|toon|open|ga (?:terug )?naar|schakel (?:terug )?naar|terug naar) (?:me |mij )?(?:het |de )?(?:3d ?eva|3d[ -]?scherm|3d[ -]?podium|avatar[ -]?scherm)(?: zien)?)\z"#).is_match(simple){
        Some(("Ik schakel het scherm terug naar 3D Eva!","screen_navigate_stage","/?kiosk=1&stage=1"))
    }else{None};
    if let Some((reply, kind, url)) = destination {
        out.set_item("reply_text", reply)?;
        out.set_item("fastpath_kind", kind)?;
        out.set_item("navigate_url", url)?;
        out.set_item("stage_refresh", false)?;
        return Ok(out);
    }
    if guest || re!(r#"\b(?:schrijf|programmeer|bouw\w*|maak\s+(?:een\s+)?(?:nieuw\w*|eigen|interactie\w*|live|mooi\w*)?\s*(?:dashboard|bord|scherm|webapp|app|creatie|overzicht|skill|vaardigheid)|maak\s+een\s+nieuwe|ontwerp\w*|cre[eë]er\w*|pas\s+aan|koppel|verbind|waarom|leg\s+uit|herinner|weet\s+je\s+nog|zoek\s+op\s+internet|samenvoeg\w*|voeg\s+samen|firmware|flash|compileer|evolueer|aide2|update\s+jezelf)\b"#).is_match(low){return Ok(out);}
    if let Some(briefing)=re!(r#"\A(?:(?:(?P<verb>stuur|verstuur|toon|geef|laat|lees) (?:me )?)?(?:het |de |mijn )?(?:weekoverzicht|ochtendbriefing|dagoverzicht|vertrekroute|vertrekadvies|route naar (?:mijn )?eerste afspraak|weerbericht)(?: zien| voor)?(?P<telegram> (?:naar|via|op) (?:mijn )?telegram)?)\z"#).captures(simple){
        let send=briefing.name("verb").is_some_and(|v|matches!(v.as_str(),"stuur"|"verstuur"));
        if send!=briefing.name("telegram").is_some(){return Ok(out);}
        let kind=if low.contains("weekoverzicht"){"weekoverzicht"}
            else if low.contains("route")||low.contains("vertrek"){"eerste_afspraak_route"}
            else if low.contains("weer"){"weer"}else{"dagoverzicht"};
        out.set_item("briefing",kind)?;
        out.set_item("telegram",send)?;
    }
    if !re!(r#"\b(?:weekoverzicht|ochtendbriefing|dagoverzicht|vertrekroute|vertrekadvies)\b"#).is_match(low)
        && !re!(r#"\b(?:morgen|maandag|dinsdag|woensdag|donderdag|vrijdag|weekend)\b"#).is_match(low)
    {
        out.set_item("continue", true)?;
        out.set_item(
            "skill",
            re!(r#"\A^(?:gebruik|start|voer|draai|bereken|reken)\s"#).is_match(simple)
                && !re!(r#"\b(?:en dan|en daarna|maar|als|tenzij)\b"#).is_match(low),
        )?;
    }
    Ok(out)
}

type Action = (String, String, String);
fn light_clause(input: &str) -> Option<Action> {
    if input.is_empty() || re!(r#"\b(?:waarom|hoeveel|welke|wanneer|wat\s+is|staat\s+.{0,32}\b(?:aan|uit)|is\s+.{0,24}\b(?:aan|uit)|herinner|maak|bouw|zoek|verander|uitleg|vertel|automatisering|schema|timer|over\s+\d+\s*(?:min|sec|uur)|en\s+dan|daarna|gesprek|sessie|verbinding|waker|wakeword|wandscherm|dashboard|boodschap|nagaan|duurde)\b"#).is_match(input){return None;}
    let on = re!(r#"\b(?:aan|on|aanzet(?:ten)?|aandoen?|inschakel(?:en)?)\b"#).is_match(input);
    let off = re!(r#"\b(?:uit|off|uitzet(?:ten)?|uitdoen?|uitschakel(?:en)?)\b"#).is_match(input);
    let dim = re!(r#"\b(?:dim(?:men)?|zet\s+.*?\bop)\b.*?\b(\d{1,3})\s*(?:%|procent\b)"#).captures(input);
    let (action, clause, level) = if let Some(c) = dim {
        let value = c.get(1)?;
        let n = value.as_str().parse::<u8>().ok()?;
        if on || off || !(1..=100).contains(&n) {
            return None;
        }
        let clause = format!("{}{}", &input[..value.start()], &input[c.get(0)?.end()..]);
        if clause.contains('%') || re!(r"\bprocent\b").is_match(&clause) {
            return None;
        }
        ("dim_lampen", clause, format!("{n}%"))
    } else {
        if on == off || re!(r#"\b(?:dim|dimmen|procent)\b|%"#).is_match(input) {
            return None;
        }
        (if on { "lampen_aan" } else { "lampen_uit" }, input.to_owned(), String::new())
    };
    let clean=re!(r#"\b(?:eva|hey|h[eé]|hoi|hallo|nou|ok[eé]|ja|ik|wil|willen|kunnen|mogen|graag|dat|je|jij|kun|kan|zou|mag|even|maar|weer|ook|nog|nu|wel|alle|het|de|in|op|bij|van|voor|naar|is|opdracht|geven|zet|zetten|doe|doen|aanzet(?:ten)?|uitzet(?:ten)?|aandoen?|uitdoen?|inschakel(?:en)?|uitschakel(?:en)?|aan|uit|dim(?:men)?|licht(?:en|je)?|lamp(?:en|je)?|verlichting|alsjeblieft|aub|procent|please|turn|switch|the|lights?|lamps?|on|off)\b"#).replace_all(&clause," ");
    let clean = re!(r#"[^a-z0-9à-ÿ\s_-]+"#).replace_all(&clean, " ");
    let mut target = clean.split_whitespace().collect::<Vec<_>>().join(" ");
    if target.is_empty() {
        if let Some(c) =
            re!(r#"\b([a-zà-ÿ]{3,20})(?:lamp(?:en|je)?|licht(?:en|je)?|verlichting)\b"#).captures(&clause)
        {
            target = c[1].to_owned();
        } else if !re!(r#"\b(?:lamp(?:en)?|licht(?:en)?|verlichting|lights?|lamps?)\b"#).is_match(&clause) {
            return None;
        }
    }
    Some((action.to_owned(), target, level))
}

#[pyfunction]
fn voice_light(low: &str, detect_room: &Bound<'_, PyAny>) -> PyResult<Option<Action>> {
    if low.is_empty() || low.chars().count()>280 || re!(r#"\b(?:niet|geen|nooit|nee|niets|niks|behalve|zonder|tenzij|als|straks|later|morgen|over|waarom|hoe|nagaan|duurde|automatisering|schema|timer|don['’]t|not|never|except|unless|if|instead|no)\b|[;:‘’“”"]|\d[.,]\d|[-+]\s*\d"#).is_match(low){return Ok(None);}
    let text = low.trim().trim_end_matches(['.', '!']);
    let mut previous = Vec::new();
    let mut start = 0;
    for split in re!(r"[.!]+|,\s*").find_iter(text) {
        if split.as_str().starts_with(',')
            && !re!(r"^(?:zou|kun|kan|wil|zet|doe|dim|please|turn|switch)\b").is_match(&text[split.end()..])
        {
            continue;
        }
        previous.push(&text[start..split.start()]);
        start = split.end();
    }
    if !previous.is_empty() {
        let prefix = previous.join(" ");
        if re!(r#"\b(?:aan|uit|zet|doe|dim|on|off|turn|switch)\b|licht|lamp|[?]"#).is_match(&prefix)
            || detect_room.call1((prefix,))?.is_truthy()?
        {
            return Ok(None);
        }
    }
    let clause = re!(r#"^(?:(?:eva|hey|h[eé]|hoi|hallo|nou|ja|ok[eé]|please|graag)[,\s]+)+"#)
        .replace(text[start..].trim(), "");
    if re!(r#"\A(?:kun|kan|wil|zou)\s+(?:je|jij)\b"#).is_match(&clause) {
        if !re!(r#"\b(?:(?:aan|uit)?(?:zet(?:ten)?|doen?)|(?:in|uit)schakelen|dimmen)\b"#).is_match(&clause) {
            return Ok(None);
        }
    } else if !re!(r#"\A(?:zet|doe|dim|turn|switch|ik wil dat je|maar weer)\b"#).is_match(&clause)
        || clause.contains('?')
    {
        return Ok(None);
    }
    if clause.trim_end_matches('?').contains('?')
        || re!(r#"\b(?:staat|staan|is|zijn|blijft|controleren|kijken|checken)\b"#).is_match(&clause)
        || re!(r#"\b(?:aan|uit|on|off)\b"#).find_iter(&clause).nth(1).is_some()
    {
        return Ok(None);
    }
    Ok(light_clause(&clause.replace(',', " en ")))
}

// Validate every item before the first write. Report partial confirmations,
// never replay an earlier accepted item after a failure.
#[pyfunction]
fn voice_groceries(raw: &str, low: &str) -> Option<(&'static str, Vec<String>)> {
    if !(low.contains("boodschap") || low.contains("gezinsbord"))
        || re!(r"\b(?:geen|niet|nooit|zonder|behalve|als|maar|straks|morgen|later)\b").is_match(low)
    {
        return None;
    }
    let command = re!(r"(?i)^eva[,\s]+").replace(raw.trim_matches([' ', '.', '!']), "");
    let trim = |s: &str| s.trim_matches([' ', '.', '!', '?', '"', '\'']).to_owned();
    let valid = |s: &str| (2..=80).contains(&s.chars().count());
    if !raw.contains('?') {
        if let Some(add)=re!(r"(?i)^(?:zet|voeg|plaats|schrijf)\s+(.{1,120}?)\s+(?:toe\s+)?(?:op|aan|bij)\s+(?:het\s+|de\s+|ons\s+|onze\s+)?boodschappen(?:lijst(?:je)?)?(?:\s+toe)?$").captures(&command){
            let mut items=Vec::new();
            for part in re!(r"\s*(?:,|\ben\b)\s*").split(&add[1]){
                let item=trim(&re!(r"(?i)^(?:een|wat|nog|ook|graag|even)\s+").replace(part.trim(),""));
                if !valid(&item) || items.len()==8{return None;}
                items.push(item);
            }
            return Some(("add",items));
        }
        if let Some(remove)=re!(r"(?i)^(?:haal|verwijder|streep|vink)\s+(.{1,120}?)\s+(?:af\s+)?(?:van|uit|op|door\s+op)\s+(?:het\s+|de\s+|ons\s+|onze\s+)?boodschappen(?:lijst(?:je)?)?(?:\s+af)?$").captures(&command){
            let item=trim(&remove[1]);
            if valid(&item){return Some(("check",vec![item]));}
        }
    }
    re!(r"\b(?:wat\s+staat\s+er|welke\s+boodschappen(?:\s+staan\s+er)?|lees\s+(?:de\s+|het\s+|ons\s+)?boodschappen|(?:laat|toon|open|bekijk|geef|zie)\b.{0,40}\b(?:boodschappen(?:lijst(?:je)?)?|gezinsbord)|(?:boodschappen(?:lijst(?:je)?)?|gezinsbord)\b.{0,24}\b(?:zien|tonen|openen|weergeven))\b").is_match(low).then(||("read",Vec::new()))
}

#[pyfunction]
fn grocery_reply<'p>(py: Python<'p>, action: &str, labels: Vec<String>, error: &str) -> PyResult<Dict<'p>> {
    let joined = labels.join(", ");
    let (reply, title) = match action {
        "add" => {
            let verb =
                if labels.len() > 1 || joined.to_lowercase().ends_with('s') { "staan" } else { "staat" };
            (
                format!("Geregeld! {joined} {verb} nu op jullie boodschappenlijstje."),
                "🛒 Op het boodschappenlijstje gezet",
            )
        }
        "check" => (
            format!("Afgevinkt! Ik heb {joined} doorgestreept op het boodschappenlijstje."),
            "✓ Afgevinkt op boodschappenlijst",
        ),
        _ if !labels.is_empty() => (
            format!("Ik heb jullie boodschappenlijstje op het scherm geopend! Er staat nu op: {joined}."),
            "",
        ),
        _ if !error.is_empty() => (error.to_owned(), ""),
        _ => (
            "Ik heb het boodschappenlijstje op het scherm geopend — hij is op dit moment helemaal leeg!"
                .to_owned(),
            "",
        ),
    };
    let changes = pyo3::types::PyList::empty(py);
    if !title.is_empty() {
        let change = PyDict::new(py);
        change.set_item("change_id", "")?;
        change.set_item("kind", "family_board")?;
        change.set_item("title", title)?;
        change.set_item("summary", joined)?;
        change.set_item("undoable", false)?;
        changes.append(change)?;
    }
    let out = PyDict::new(py);
    out.set_item("reply_text", reply)?;
    out.set_item("fastpath_kind", format!("family_board_grocery_{action}"))?;
    out.set_item("open_spatial_tab", "gezin")?;
    out.set_item("stage_refresh", true)?;
    out.set_item("applied_changes", changes)?;
    Ok(out)
}

// Only server-verified candidates can expose member details to the display.
// Never echo model errors, raw IDs or arbitrary reason strings to logs.
#[pyfunction]
fn voice_monitor<'p>(data: &Dict<'p>) -> PyResult<(String, Dict<'p>)> {
    let state = text(data, "status");
    let reason = text(data, "reason");
    let code = match state.as_str() {
        "household_voice_candidate" | "unknown_voice" | "no_speech" | "superseded" => state.as_str(),
        _ => "unavailable",
    };
    let detail = match (code, reason.as_str()) {
        ("unknown_voice", "guest_shield" | "f0_pitch_mismatch")
        | ("no_speech", "silero_vad_no_speech" | "non_speech_ambient_audio" | "insufficient_voiced_audio") => {
            format!(" reason={reason}")
        }
        ("unknown_voice", _) => " reason=no_confident_match".to_owned(),
        _ => String::new(),
    };
    let result = PyDict::new(data.py());
    if let Some(status) = data.get_item("status")? {
        result.set_item("status", status)?;
    }
    if code == "no_speech" {
        // Silence carries a fixed zero, even when a stale candidate supplied a score.
        result.set_item("similarity_pct", 0)?;
    } else if code == "household_voice_candidate" {
        for key in ["member_id", "display_name", "similarity_pct"] {
            if let Some(value) = data.get_item(key)? {
                result.set_item(key, value)?;
            }
        }
    }
    Ok((format!("{code}{detail}"), result))
}

#[pyfunction]
fn voice_similarity(data: &Dict<'_>) -> i32 {
    use pyo3::types::{PyBool, PyInt};
    for (key, scale) in [("similarity_pct", 1.), ("similarity_ppm", 10000.)] {
        let Some(value) = field(data, key) else {
            continue;
        };
        if value.is_instance_of::<PyBool>() {
            continue;
        }
        if let Ok(number) = data.py().get_type::<PyInt>().call1((value,)).and_then(|v| v.extract::<f64>()) {
            return (number / scale).round_ties_even().clamp(0., 100.) as i32;
        }
    }
    0
}

#[pyfunction]
fn voice_audience_valid(speaker: &str, mode: &str, member: bool) -> bool {
    !speaker.is_empty()
        && match mode {
            "owner" => speaker == "owner" || speaker.starts_with("owner-"),
            "household_member" => member,
            _ => false,
        }
}

#[pyfunction]
fn voice_prompt(
    fresh: &str,
    speaker: &str,
    mode: &str,
    member: bool,
    name: &str,
    score: i32,
) -> Option<String> {
    if !voice_audience_valid(speaker, mode, member) {
        return None;
    }
    Some(if name.is_empty() {
        fresh.to_owned()
    } else {
        format!("[Stemherkenning: geverifieerde spreker is {name} ({score}% stemmatch)] {fresh}")
    })
}

#[pyfunction]
fn voice_surface_prompt(prompt: &str, heard: &str, surface: &str, visual: bool) -> String {
    if !surface.is_empty() && (visual || re!(r"(?i)\b(?:apparaat|scherm|wandscherm|ruimte|waar ben je|waar praat|waar spreek|waar sta je|wat kun je hier)\b").is_match(heard)){
        let placed=format!("[Apparaat voor dit gesprek. {surface}] {prompt}");
        if placed.len()<=4096{return placed;}
    }
    prompt.to_owned()
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(voice_monitor, m)?)?;
    m.add_function(wrap_pyfunction!(voice_similarity, m)?)?;
    m.add_function(wrap_pyfunction!(voice_audience_valid, m)?)?;
    m.add_function(wrap_pyfunction!(voice_prompt, m)?)?;
    m.add_function(wrap_pyfunction!(voice_surface_prompt, m)?)?;

    m.add_function(wrap_pyfunction!(voice_groceries, m)?)?;
    m.add_function(wrap_pyfunction!(grocery_reply, m)?)?;

    m.add_function(wrap_pyfunction!(fast_voice_route, m)?)?;
    m.add_function(wrap_pyfunction!(voice_light, m)?)?;
    Ok(())
}
