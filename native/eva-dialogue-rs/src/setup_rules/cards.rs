//! Public welcome and contact records. The host generates random tokens, checks
//! digests with compare_digest, and signs or persists the accepted changes.
use super::*;

#[pyfunction]
fn setup_origins(
    hostname: &str,
    ips: Vec<String>,
    scheme: &str,
    host: &str,
    port: u16,
) -> (String, Vec<String>) {
    let suffix = if matches!((scheme, port), ("http", 80) | ("https", 443)) {
        String::new()
    } else {
        format!(":{port}")
    };
    let mut urls = Vec::new();
    let mut add = |value: &str| {
        let url = format!("{scheme}://{value}{suffix}");
        if !urls.contains(&url) {
            urls.push(url);
        }
    };
    if !matches!(host, "" | "127.0.0.1" | "localhost" | "::1") {
        add(host);
    }
    for ip in ips {
        add(&ip);
    }
    if hostname.ends_with(".local") {
        add(hostname);
    } else {
        add(&format!("{hostname}.local"));
    }
    (urls[0].clone(), urls)
}

#[pyfunction]
fn setup_card<'p>(d: &Map<'p>, owner_modes: &Obj<'p>) -> PyResult<Map<'p>> {
    let py = d.py();
    let mode = clean(d, "mode", "pocket")?.to_lowercase();
    let label = words(&raw(d, "label", "Mijn Telefoon")?, 80);
    let label = if label.is_empty() { "Mijn Telefoon" } else { &label };
    let cfg = row!(py,"label"=>label,"form_factor"=>&mode);
    if owner_modes.contains(&mode)? {
        return Ok(cfg);
    }
    if !matches!(mode.as_str(), "pocket" | "unifi_screen" | "tv_cast" | "cockpit") {
        return Err(bad(py, "onbekend apparaattype voor koppeling"));
    }
    let private = d.get_item("allow_private")?.map_or(Ok(mode != "tv_cast"), |v| v.is_truthy())?;
    let voice = d.get_item("allow_owner_voice")?.map_or(Ok(mode == "pocket"), |v| v.is_truthy())?;
    let room = clean(d, "room_id", "woonkamer")?;
    cfg.set_item("room_id", if room.is_empty() { "woonkamer" } else { &room })?;
    cfg.set_item("allow_private_cards_when_alone", private)?;
    cfg.set_item("allow_owner_voice", voice)?;
    Ok(cfg)
}

#[pyfunction]
fn setup_pair_links<'p>(
    origin: &str,
    origins: Vec<String>,
    path: &str,
    short_code: &str,
    qr: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let py = qr.py();
    let url = format!("{origin}{path}");
    let alternatives = origins.iter().map(|base| format!("{base}{path}")).collect::<Vec<_>>();
    Ok(row!(py,"ok"=>true,"url"=>&url,"short_code"=>short_code,"short_pair_url"=>format!("{origin}/koppel"),
        "alternate_urls"=>alternatives,"qr_svg"=>qr.call1((&url,))?))
}

#[pyfunction]
fn setup_welcome<'p>(d: &Map<'p>, token_hash: &str, now: &str, epoch: i64) -> PyResult<Map<'p>> {
    let py = d.py();
    let name = words(&text(d, "member_name", "Gezinslid")?, 64);
    if name.is_empty() {
        return Err(bad(py, "vul een naam in voor het welkomstkaartje"));
    }
    let role = text(d, "role", "gezin")?.trim().to_lowercase();
    if !matches!(role.as_str(), "gezin" | "gast") {
        return Err(bad(py, "rol moet 'gezin' of 'gast' zijn"));
    }
    let ttl = if role == "gezin" { 7 * 86400 } else { 2 * 86400 };
    Ok(row!(py,"welcome_id"=>format!("wlk_{}",limit(token_hash,10)),"token_sha256"=>token_hash,
        "member_name"=>name,"role"=>role,"personal_note"=>words(&text(d,"personal_note","")?,200),
        "status"=>"pending","created_at"=>now,"expires_epoch"=>epoch.saturating_add(ttl),"completed_at"=>py.None()))
}

#[pyfunction]
fn setup_member(profile: &Map<'_>, name: &str) -> PyResult<bool> {
    let owner = text(profile, "owner_name", "Jaap")?;
    let rows = get(profile, "family_members")?;
    let mut family = Vec::new();
    if rows.is_truthy()? {
        for v in rows.try_iter()? {
            family.push(v?.str()?.to_string());
        }
    }
    let lower = name.to_lowercase();
    if owner.to_lowercase() == lower || family.iter().any(|v| v.to_lowercase() == lower) {
        return Ok(false);
    }
    family.push(name.to_owned());
    family.truncate(12);
    profile.set_item("family_members", family)?;
    Ok(true)
}

#[pyfunction]
fn setup_member_target(house: &Map<'_>, name: &str, exclude_owner: bool) -> PyResult<String> {
    let group = get(house, "members")?;
    let key = name.to_lowercase();
    if group.is_truthy()? {
        for member in group.try_iter()? {
            let member = member?;
            let Ok(d) = member.cast::<PyDict>() else { continue };
            if exclude_owner && get(d, "role")?.eq("gezinshoofd")? {
                continue;
            }
            if text(d, "display_name", "")?.trim().to_lowercase() == key {
                return Ok(d.as_any().get_item("member_id")?.str()?.to_string());
            }
        }
    }
    Ok(String::new())
}

#[pyfunction]
fn setup_greeting<'p>(rec: &Map<'p>, profile: &Map<'p>, character: &Map<'p>) -> PyResult<Map<'p>> {
    let py = rec.py();
    let eva = text(character, "display_name", "Eva")?;
    let owner = text(profile, "owner_name", "Jaap")?;
    let member = rec.as_any().get_item("member_name")?.str()?.to_string();
    let role = rec.as_any().get_item("role")?.str()?.to_string();
    let (greeting, chips) = if role == "gezin" {
        (format!("Hoi {member}! Wat leuk om je te ontmoeten — ik ben {eva}. {owner} vertelde al dat we hier samen in huis wonen! Zeg gerust even gedag met je stem of laat weten wat jij fijn vindt (en wanneer ik je juist met rust moet laten)."),
        vec!["Houd antwoorden lekker vlot en gezellig","'s Ochtends vroeg liever nog even rust",
            "Help me graag met muziek, school of plannen","Droge humor mag altijd!"])
    } else {
        (format!("Hoi {member}! Welkom bij {owner} thuis. Ik ben {eva}, de digitale huisgenoot hier in huis. Vertel gerust waar ik je tijdens je bezoek mee kan helpen!"),
        vec!["Gezellig kennis te maken!","Leuke muziektips of weetjes voor aan tafel","Houd het lekker luchtig en kort"])
    };
    Ok(row!(py,"contract"=>"EvaMemberWelcome/v1","welcome_id"=>rec.as_any().get_item("welcome_id")?,
        "eva_name"=>eva,"owner_name"=>owner,"member_name"=>member,"role"=>role,
        "personal_note"=>raw(rec,"personal_note","")?,"greeting_text"=>greeting,"wish_chips"=>chips,
        "status"=>raw(rec,"status","pending")?))
}

#[pyfunction]
fn setup_welcome_reply<'p>(
    url: &Obj<'p>,
    member: &str,
    role: &str,
    enrolled: bool,
    eva: &str,
    wishes: &str,
) -> PyResult<Map<'p>> {
    let mut path = url.getattr("path")?.str()?.to_string();
    for (prefix, key) in [('?', "query"), ('#', "fragment")] {
        let part = url.getattr(key)?.str()?.to_string();
        if !part.is_empty() {
            path.push(prefix);
            path.push_str(&part);
        }
    }
    let voice = if enrolled { " Ik herken je stem voortaan meteen in huis!" } else { "" };
    let wish = if wishes.is_empty() {
        String::new()
    } else {
        format!(" En ik onthoud goed wat je zei: \"{wishes}\".")
    };
    let reply=format!("Superleuk {member}!{voice}{wish} Je eigen {eva} Pocket staat nu klaar — klik hieronder om haar op je telefoon te openen.");
    Ok(row!(url.py(),"ok"=>true,"member_name"=>member,"role"=>role,"voice_enrolled"=>enrolled,
        "reply_text"=>reply,"pocket_url"=>url.call_method0("geturl")?,"pocket_path"=>path))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(setup_origins, m)?)?;
    m.add_function(wrap_pyfunction!(setup_card, m)?)?;
    m.add_function(wrap_pyfunction!(setup_pair_links, m)?)?;
    m.add_function(wrap_pyfunction!(setup_welcome, m)?)?;
    m.add_function(wrap_pyfunction!(setup_member, m)?)?;
    m.add_function(wrap_pyfunction!(setup_member_target, m)?)?;
    m.add_function(wrap_pyfunction!(setup_greeting, m)?)?;
    m.add_function(wrap_pyfunction!(setup_welcome_reply, m)?)
}
