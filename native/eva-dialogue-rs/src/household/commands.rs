//! Deterministic owner and member commands. No model or external requests.
use super::*;
const LOCATION_HELP:&str="Je hebt nog geen woonplaats ingesteld. Stuur `/woonplaats <Plaatsnaam>` (bijv. `/woonplaats Groningen`).";
const HELP:&str="\nSnelcommando's:\n/uitnodigen <Naam> [gezin|familie_extern|bekende|gast] — maak eenmalige 1-klik link\n/rol <Naam> <gezin|familie_extern|bekende|gast> — wijzig rol\n/woonplaats <Naam> <Plaats> — stel woonplaats in voor weer & routes\n/intrekken <Naam> — pauzeer persoon of trek link in\n/heractiveren <Naam> — activeer gepauzeerde persoon\n/eva — bekijk of wijzig Eva's stijl & huisregels\n/netwerk — scan je thuisnetwerk op apparaten & camera's\n/koppel <apparaat-id> [kamer] — keur apparaat goed & activeer orgaan\n/kluis <apparaat-id> <geheim> — sla wachtwoord versleuteld op (buiten LLM & gewist uit chat)\n/huisveld — bekijk ruimtelijk bewegingsveld & actieve organen";
const INVITE_HELP:&str="Gebruik: /uitnodigen <Naam> [gezin|familie_extern|bekende|gast]\nVoorbeelden:\n- `/uitnodigen Dochter gezin`\n- `/uitnodigen Mama familie_extern`\n- `/uitnodigen Bezoeker gast`";

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(m, household_command, household_member_command, household_owner_command);
    Ok(())
}

#[pyfunction]
fn household_command(
    sender: &Obj<'_>,
    chat: &str,
    text: Option<&str>,
    owner: Option<i64>,
) -> Option<(String, String, bool)> {
    let tg = id(sender)?;
    if owner.is_some_and(|o| tg != o) || chat != tg.to_string() {
        return None;
    }
    let raw = text?.trim();
    if !raw.starts_with('/') {
        return None;
    }
    let (cmd, arg) = raw.split_once(char::is_whitespace).unwrap_or((raw, ""));
    let cmd = cmd.split('@').next()?.to_lowercase();
    let member =
        matches!(cmd.as_str(), "/woonplaats" | "/weer" | "/route" | "/dagoverzicht" | "/weekoverzicht");
    (member || owner.is_some()).then(|| (cmd, arg.trim().to_owned(), member))
}

fn invoke<'p>(store: &Obj<'p>, method: &str, now: &Obj<'p>, kw: &Obj<'p>) -> PyResult<Obj<'p>> {
    kw.set_item("now", now)?;
    Ok(store.call_method(method, (), Some(kw.cast::<PyDict>()?))?)
}

fn status<'p>(store: &Obj<'p>, now: &Obj<'p>) -> PyResult<Obj<'p>> {
    invoke(store, "status", now, PyDict::new(store.py()).as_any())
}

#[pyfunction]
fn household_member_command<'p>(
    store: &Obj<'p>,
    s: &Obj<'p>,
    tg: i64,
    cmd: &str,
    arg: &str,
    now: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    let py = store.py();
    let members = rows(s, "members")?;
    let mut matched = None;
    for m in &members {
        if id(&get(m, TG)?) == Some(tg) && get(m, "status")?.eq("active")? {
            if matched.is_some() {
                return Ok(None);
            }
            matched = Some(m);
        }
    }
    let Some(m) = matched else {
        return Ok(None);
    };
    let kind = required(m, "role")?;
    let member = required(m, "member_id")?;
    if cmd != "/woonplaats" {
        if !matches!(kind.as_str(), HEAD | "gezin" | "familie_extern") {
            return Ok(None);
        }
        let report = match cmd {
            "/weer" => "weer",
            "/route" => "eerste_afspraak_route",
            "/dagoverzicht" => "dagoverzicht",
            "/weekoverzicht" => "weekoverzicht",
            _ => return Ok(None),
        };
        return Ok(Some(map!(py,"kind"=>report,"target_person"=>&member,"caller_member_id"=>&member,
            "caller_role"=>kind,"deliver_telegram"=>false,"now"=>now)));
    }
    let result = if arg.is_empty() {
        let loc = text(m, "home_location")?;
        if loc.trim().is_empty() && matches!(kind.as_str(), HEAD | "gezin") {
            return Ok(Some(map!(py,"kind"=>"home_zone","fallback"=>LOCATION_HELP)));
        } else if loc.trim().is_empty() {
            LOCATION_HELP.into()
        } else {
            format!("Jouw ingestelde woonplaats is: {}", loc.trim())
        }
    } else {
        let mut other = None;
        if kind == HEAD {
            if let Some((name, location)) = arg.split_once(char::is_whitespace) {
                let key = name.to_lowercase();
                for row in &members {
                    if lower(row, "display_name")? == key || lower(row, "member_id")? == key {
                        other = Some((row, location.trim()));
                        break;
                    }
                }
            }
        }
        let (target, loc, message) = if let Some((row, place)) = other {
            (
                required(row, "member_id")?,
                place,
                format!("Woonplaats van '{}' is ingesteld op '{place}'.", required(row, "display_name")?),
            )
        } else {
            (member, arg, format!("Jouw woonplaats is ingesteld op '{arg}'."))
        };
        invoke(store, "set_home_location", now, &map!(py,"target"=>target,"home_location"=>loc))?;
        message
    };
    Ok(Some(PyString::new(py, &result).into_any()))
}

fn listing(s: &Obj<'_>) -> PyResult<String> {
    let mut lines = vec!["Gezinshoofd-overzicht (gekoppelde personen):".to_owned()];
    for m in rows(s, "members")? {
        let status = if get(&m, "status")?.eq("active")? { "actief" } else { "gepauzeerd" };
        let tg = match id(&get(&m, TG)?) {
            Some(n) => format!("Telegram {n}"),
            None => "nog geen Telegram".into(),
        };
        let loc = text(&m, "home_location")?;
        let location = if loc.is_empty() { String::new() } else { format!(" · 📍 {loc}") };
        lines.push(format!(
            "- {} [{}] · {status} ({tg}){location}",
            required(&m, "display_name")?,
            required(&m, "role")?
        ));
    }
    let mut header = false;
    for i in rows(s, "invites")? {
        if !get(&i, "status")?.eq("pending")? {
            continue;
        }
        if !header {
            lines.push("\nOpen eenmalige uitnodigingen:".into());
            header = true;
        }
        lines.push(format!(
            "- {} [{}] · geldig t/m {} ({})",
            required(&i, "label")?,
            required(&i, "role")?,
            required(&i, "expires_at")?,
            required(&i, "invite_id")?
        ));
    }
    lines.push(HELP.into());
    Ok(lines.join("\n"))
}

fn profile<'p>(store: &Obj<'p>, now: &Obj<'p>, arg: &str) -> PyResult<String> {
    let py = store.py();
    let (sub, rest) = arg.split_once(char::is_whitespace).unwrap_or((arg, ""));
    let rest = rest.trim();
    let update = |kw: &Obj<'p>| invoke(store, "update_eva_profile", now, kw);
    match sub.to_lowercase().as_str() {
        ""=>{
            let s=status(store,now)?;
            let p=s.get_item(PROFILE)?;
            let rules=p.get_item("household_rules")?.extract::<Vec<String>>()?;
            let list=if rules.is_empty() {"(geen)".to_owned()} else {
                rules.iter().enumerate().map(|(i,r)| format!("{}. {r}",i+1)).collect::<Vec<_>>().join("\n")
            };
            Ok(format!("Eva-profiel (v{}):\n- Naam: {}\n- Persoonlijkheid: {}\n- Spreekstijl: {}\n- Huisregels:\n{list}\n\nAanpassen:\n/eva persoonlijkheid <nieuwe omschrijving>\n/eva stijl <nieuwe spreekstijl>\n/eva regel + <nieuwe huisregel>\n/eva regel - <nummer>\n/eva herstel",
                revision(&s)?,required(&p,"display_name")?,required(&p,"persona_summary")?,required(&p,"tone_guidelines")?))
        }
        "herstel"=>{
            let s=invoke(store,"rollback_eva_profile",now,PyDict::new(py).as_any())?;
            Ok(format!("Eva-profiel teruggezet naar vorige versie (nu v{}).",revision(&s)?))
        }
        "naam" if !rest.is_empty()=>{
            let s=update(&map!(py,"display_name"=>rest))?;
            Ok(format!("Naam bijgewerkt naar '{}' (v{}).",required(&s.get_item(PROFILE)?,"display_name")?,revision(&s)?))
        }
        "persoonlijkheid"|"karakter" if !rest.is_empty()=>Ok(format!("Eva's persoonlijkheid is bijgewerkt (v{}).",revision(&update(&map!(py,"persona_summary"=>rest))?)?)),
        "stijl"|"toon" if !rest.is_empty()=>Ok(format!("Eva's spreekstijl is bijgewerkt (v{}).",revision(&update(&map!(py,"tone_guidelines"=>rest))?)?)),
        "regel" if rest.starts_with(['+','-'])=>{
            let value=rest[1..].trim();
            let mut list=status(store,now)?.get_item(PROFILE)?.get_item("household_rules")?.extract::<Vec<String>>()?;
            if rest.starts_with('+') {
                list.push(value.to_string());
                let s=update(&map!(py,"household_rules"=>list))?;
                Ok(format!("Huisregel toegevoegd (#{}, v{}).",s.get_item(PROFILE)?.get_item("household_rules")?.len()?,revision(&s)?))
            } else {
                let Ok(index)=value.parse::<usize>() else {return Ok("Gebruik: /eva regel - <regelnummer>".into());};
                if index==0 || index>list.len() {return Ok(format!("Regelnummer {index} bestaat niet."));}
                let removed=list.remove(index-1);
                let s=update(&map!(py,"household_rules"=>list))?;
                Ok(format!("Huisregel verwijderd ('{removed}', v{}).",revision(&s)?))
            }
        }
        _=>Ok("Onbekend /eva-subcommando. Gebruik /eva voor het overzicht, of pas alles visueel aan in het Gezinshoofd-paneel van het dashboard.".into()),
    }
}

#[pyfunction]
fn household_owner_command<'p>(
    store: &Obj<'p>,
    cmd: &str,
    arg: &str,
    now: &Obj<'p>,
) -> PyResult<Option<String>> {
    let py = store.py();
    let result = match cmd {
        "/leden" | "/gezin" => listing(&status(store, now)?)?,
        "/eva" => profile(store, now, arg)?,
        "/uitnodigen" => {
            if arg.is_empty() {
                return Ok(Some(INVITE_HELP.into()));
            }
            let (label, kind) = arg
                .rsplit_once(char::is_whitespace)
                .and_then(|(label, k)| role(k).ok().map(|r| (spaces(label), r)))
                .unwrap_or((arg.to_owned(), "gast"));
            let c = invoke(store, "create_invite", now, &map!(py,"label"=>label,"role"=>kind))?;
            let name = required(&c, "label")?;
            if get(&c, "bot_username")?.is_truthy()? {
                format!("Eenmalige uitnodigingslink aangemaakt voor {name} (rol: {kind}, 24 uur geldig):\n{}\n\nStuur deze link door. Zodra diegene op 'Start' tikt, koppelt Eva automatisch met gescheiden privacygrens en verbrandt de link direct.",required(&c,"deep_link")?)
            } else {
                format!("Eenmalige uitnodiging aangemaakt voor {name} (rol: {kind}, 24 uur geldig).\nLaat diegene dit eenmalige startbericht naar jouw Eva-bot sturen:\n{}",required(&c,"start_command")?)
            }
        }
        "/intrekken" | "/heractiveren" => {
            let pause = cmd == "/intrekken";
            if arg.is_empty() {
                return Ok(Some(
                    if pause {
                        "Gebruik: /intrekken <Naam of uitnodigings-ID>"
                    } else {
                        "Gebruik: /heractiveren <Naam>"
                    }
                    .into(),
                ));
            }
            let action = if pause { "pause_member" } else { "activate_member" };
            invoke(store, "update_member_or_invite", now, &map!(py,"action"=>action,"target"=>arg))?;
            if pause {
                format!("Toegang of uitnodiging voor '{arg}' is direct ingetrokken/gepauzeerd.")
            } else {
                format!("Toegang voor '{arg}' is weer geactiveerd.")
            }
        }
        "/rol" => {
            let Some((target, kind)) =
                arg.rsplit_once(char::is_whitespace).and_then(|(t, r)| role(r).ok().map(|k| (t.trim(), k)))
            else {
                return Ok(Some("Gebruik: /rol <Naam> <gezin|familie_extern|bekende|gast>".into()));
            };
            invoke(
                store,
                "update_member_or_invite",
                now,
                &map!(py,"action"=>"set_role","target"=>target,"role"=>kind),
            )?;
            format!("Rol van '{target}' is gewijzigd naar '{kind}'.")
        }
        _ => return Ok(None),
    };
    Ok(Some(result))
}
