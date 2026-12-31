//! Wizard-only intents. No free text can pick a host method or bypass a session.
use super::*;

fn any(s: &str, keys: &[&str]) -> bool {
    keys.iter().any(|&k| s.contains(k))
}

#[pyfunction]
fn setup_module_intent<'p>(py: Python<'p>, input: &str) -> PyResult<Option<Map<'p>>> {
    let s = input.trim().to_lowercase();
    if s.is_empty() {
        return Ok(None);
    }
    let mut enable = false;
    let mut disable = false;
    // A multi-line utterance must not link a verb on one line to another line's object.
    for line in s.split('\n') {
        let mut zet = false;
        for word in line.split(|c: char| !c.is_alphanumeric() && c != '_').filter(|w| !w.is_empty()) {
            enable |= word == "activeren"
                || word == "aanzetten"
                || (zet && word == "aan")
                || ["koppel", "verbind", "activeer", "aansluit", "inschakel", "link"]
                    .iter()
                    .any(|&k| word.starts_with(k));
            disable |= word == "uitzetten"
                || (zet && word == "uit")
                || word.starts_with("deactiveer")
                || word.starts_with("uitschakel");
            zet |= word == "zet";
        }
    }
    let spaced = s.split_whitespace().collect::<Vec<_>>().join(" ");
    for (needle, out) in [("aan zetten", &mut enable), ("uit zetten", &mut disable)] {
        for (i, _) in spaced.match_indices(needle) {
            let boundary = |c: char| !c.is_alphanumeric() && c != '_';
            *out |= spaced[..i].chars().next_back().is_none_or(boundary)
                && spaced[i + needle.len()..].chars().next().is_none_or(boundary);
        }
    }
    let speaker = any(
        &s,
        &[
            "hey eva",
            "hé eva",
            "he eva",
            "voice pe",
            "assist satellite",
            "assist_satellite",
            "eva2_voice",
            "huiskamerspeaker",
            "woonkamerspeaker",
        ],
    ) || (s.contains("spraak") && any(&s, &["home assistant", "homeassistant", "speaker"]));
    if enable && !disable && speaker && !any(&s, &["automatisering", "webapp", "dashboard", "script"]) {
        return Ok(Some(row!(py,"kind"=>"connect_ha_hey_eva")));
    }
    if s.contains("module") && (enable || disable) {
        let modules: &[(&str, &[&str])] = &[
            ("voice", &["spraak", "huiskamerspeaker", "speaker", "hey eva", "hé eva", "voice"]),
            ("smart_home", &["slim huis", "home assistant", "sensor"]),
            ("holostage", &["holostage", "scherm", "podium"]),
            ("digital_work", &["zelfstandig werk", "veilige browser", "digitaal werk", "browser"]),
            ("telegram", &["telegram"]),
            ("mail", &["e-mail", "email", "postvak", "mail"]),
        ];
        for (id, keys) in modules {
            if any(&s, keys) {
                return Ok(Some(row!(py,"kind"=>"toggle_module","module_id"=>*id,"enabled"=>!disable)));
            }
        }
    }
    Ok(None)
}

type Panel<'p> = (Option<&'static str>, Option<&'static str>, Option<Map<'p>>);
#[pyfunction]
fn setup_panel<'p>(py: Python<'p>, input: &str) -> PyResult<Panel<'p>> {
    let s = input.to_lowercase();
    let has = |keys: &[&str]| any(&s, keys);
    let link = has(&[
        "koppel",
        "verbind",
        "aansluit",
        "instel",
        "inlog",
        "token",
        "sleutel",
        "toegang",
        "activeer",
        "activeren",
    ]);
    if has(&["long living token", "long-lived token", "slim huis koppelen", "lampen koppelen"])
        || (link && has(&["home assistant", "homeassistant"]))
    {
        return Ok((Some("smart_home"), Some("home_assistant"), None));
    }
    let (id, kind, title, url, mode, instructions, combined) = if link
        && s.contains("protect")
        && has(&["netwerk", "network", "wifi", "wi-fi"])
    {
        ("unifi_network","unifi_network","UniFi Netwerk & UniFi Protect","","api_key",
        "Plak je UniFi OS Integration API-Key (Control Plane → Integrations) en laat het vinkje aan staan: dan worden zowel UniFi Netwerk als UniFi Protect in één klik versleuteld gekoppeld!",true)
    } else if link && (s.contains("unifi protect") || (s.contains("protect") && s.contains("camera"))) {
        ("unifi_protect","unifi_protect","UniFi Protect Camera's & Deurbel","","api_key",
        "Maak in UniFi OS → Instellingen → Control Plane → Integrations een API-Key aan (of kies Lokaal account).",false)
    } else if link && s.contains("unifi") {
        ("unifi_network","unifi_network","UniFi Netwerk & Wi-Fi Aanwezigheid","","api_key",
        "Plak je UniFi OS Integration API-Key (Control Plane → Integrations) of gebruik een lokaal alleen-lezen UniFi-account.",false)
    } else if link && has(&["agenda", "caldav", "kalender", "icloud agenda", "google calendar"]) {
        ("gezins_agenda","calendar","Agenda (CalDAV / iCloud / Google ICS)","https://caldav.icloud.com","basic_auth",
        "Vul je CalDAV-adres + app-specifiek wachtwoord in (of kies ICS-link voor een geheime Google/Outlook agenda-URL).",false)
    } else if link && has(&["e-mail", "email", "mailbox", "imap", "gmail"]) {
        ("eigen_email","email","E-mail (IMAP & SMTP)","imaps://imap.gmail.com:993","imap_password",
        "Vul je IMAP-server, e-mailadres en een App-wachtwoord in. Alles blijft AES-256 versleuteld in Eva's lokale kluis.",false)
    } else {
        let panel = if has(&["telegram koppelen", "botfather"]) {
            Some("telegram")
        } else if has(&["open kluis", "koppelingen openen", "nieuwe koppeling"]) {
            Some("integrations")
        } else if has(&["open wizard", "start wizard", "kennismaking starten", "onboarding"]) {
            Some("wizard")
        } else {
            None
        };
        return Ok((panel, None, None));
    };
    let card = row!(py,"service_id"=>id,"service_kind"=>kind,"title"=>title,"default_url"=>url,"auth_mode"=>mode,"instructions_nl"=>instructions);
    let required = if combined { vec![kind, "unifi_protect"] } else { vec![kind] };
    Ok((
        Some("integrations"),
        Some(kind),
        Some(row!(py,"card"=>card,"required"=>required,"include_ids"=>!combined&&kind.starts_with("unifi_"))),
    ))
}

#[pyfunction(signature=(evidence, members, *, required_client=None))]
fn setup_audience<'p>(
    evidence: &Map<'p>, members: &Obj<'p>, required_client: Option<&str>,
) -> PyResult<(&'static str, Option<String>)> {
    let guest = ("guest", None);
    let owner = ("owner", None);
    let status = text(evidence, "status", "")?;
    let candidate = status.trim() == "household_voice_candidate";
    let matched = get(evidence, "matched")?;
    if let Some(client) = required_client {
        // Only a server observation for this device may bind a shared turn.
        // Names are display labels, never sufficient to select a microphone user.
        if !candidate || text(evidence, "client_id", "")? != client
            || text(evidence, "member_id", "")?.trim().is_empty()
        {
            return Ok(guest);
        }
    }
    if status.trim() == "unknown_voice"
        || (matched.is_exact_instance_of::<PyBool>()
            && !matched.is_truthy()?
            && (candidate || get(evidence, "enrolled_count")?.is_truthy()?))
    {
        return Ok(guest);
    }
    if !candidate {
        return Ok(owner);
    }
    let fold = |d: &Map<'_>| -> PyResult<String> {
        PyString::new(d.py(), text(d, "display_name", "")?.trim()).call_method0("casefold")?.extract()
    };
    let mid = text(evidence, "member_id", "")?;
    let mid = mid.trim();
    let name = fold(evidence)?;
    let mut selected = None;
    for m in members.try_iter()? {
        let m = m?;
        let Ok(d) = m.cast::<PyDict>() else { continue };
        let same = if !mid.is_empty() {
            text(d, "member_id", "")? == mid
        } else {
            !name.is_empty() && fold(d)? == name
        };
        if same {
            if selected.is_some() || !get(d, "status")?.eq("active")? {
                return Ok(guest);
            }
            selected = Some(d.clone());
        }
    }
    let Some(m) = selected else { return Ok(guest) };
    if get(&m, "role")?.eq("gezinshoofd")? {
        return Ok(owner);
    }
    let id = text(&m, "principal_id", &text(&m, "member_id", "")?)?;
    if get(&m, "role")?.eq("gezin")? && !id.trim().is_empty() {
        return Ok(("household_member", Some(id.trim().into())));
    }
    Ok(guest)
}

#[pyfunction]
fn setup_local_change(changes: &Bound<'_, PyList>, text: &str) -> PyResult<bool> {
    if changes.is_empty() || text.contains('?') {
        return Ok(false);
    }
    for change in changes.iter() {
        if !matches!(
            change.get_item("kind")?.extract::<&str>(),
            Ok("guest_mode" | "household_rule" | "tone_preference" | "household_intro")
        ) {
            return Ok(false);
        }
    }
    Ok(true)
}

#[pyfunction]
fn setup_local_reply(
    error: &str,
    changes: &Bound<'_, PyList>,
    guest: bool,
    panel: &str,
    owner: &str,
    name: &str,
    family: Vec<String>,
    voice: bool,
) -> PyResult<String> {
    if !error.is_empty() {
        return Ok(format!("Mijn diepe kern kon dit verzoek even niet afronden ({}). Probeer het over een paar seconden gerust nog eens!",limit(error,140)));
    }
    let family = family.join(", ");
    if !changes.is_empty() {
        let top = changes.get_item(changes.len() - 1)?.cast_into::<PyDict>()?;
        return Ok(match text(&top,"kind","")?.as_str(){
            "guest_mode" if guest=>"Ik heb het privéschild aangezet zodat gezinszaken netjes onder ons blijven, en ik doe met plezier mee als gastvrouw.".into(),
            "guest_mode"=>format!("Welkom terug onder ons, {owner}! De visite-modus is uit en alle gezinskaarten zijn weer zichtbaar."),
            "household_rule"=>format!("Staat genoteerd, {owner}: \"{}\". Mocht je je bedenken, dan draai je het met één tik weer terug.",raw(&top,"summary","")?),
            "tone_preference"=>format!("Helemaal goed, {owner} — ik pas mijn toon meteen voor je aan!"),
            "household_intro"=>{
                let clause=if family.is_empty(){String::new()}else{format!(" en fijn dat ik ook voor {family} klaar mag staan")};
                let extra=if voice{" Ik heb meteen je stemgeluid lokaal opgeslagen zodat ik je herken."}else{""};
                format!("Aangenaam {owner}{clause}! Ik ben {name}, en ik voel me hier nu al thuis.{extra}")
            }
            _=>format!("Geregeld, {owner}! {}",raw(&top,"summary","")?),
        });
    }
    Ok(match panel {
        "rules" => format!(
            "Hier zijn onze actuele huisafspraken, {owner}. Zeg het gerust als we iets willen bijstellen."
        ),
        "devices" => format!("Dit heb ik tot nu toe op ons thuisnetwerk gezien, {owner}."),
        "family" => {
            "Hier kun je meteen je eigen telefoon of een persoonlijke welkomstkaart voor het gezin koppelen."
                .into()
        }
        _ => {
            let clause = if family.is_empty() { String::new() } else { format!(" en {family}") };
            format!("Hoi {owner}! Ik ben {name} en ik sta klaar voor jou{clause}. Vertel me gerust wat je fijn vindt in huis of tik op een van mijn sferen.")
        }
    })
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(setup_module_intent, m)?)?;
    m.add_function(wrap_pyfunction!(setup_panel, m)?)?;
    m.add_function(wrap_pyfunction!(setup_audience, m)?)?;
    m.add_function(wrap_pyfunction!(setup_local_change, m)?)?;
    m.add_function(wrap_pyfunction!(setup_local_reply, m)?)
}
