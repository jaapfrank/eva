//! Resolve a speaker once; assemble household names and private rules only
//! for active household members, never for visitors or external relatives.
use super::*;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(m, household_context);
    Ok(())
}

fn tg_id(principal: &str, conversation: &str) -> Option<i64> {
    let raw = if let Some(raw) = principal.strip_prefix("telegram:") {
        raw
    } else {
        conversation.strip_prefix("telegram:")?.split(':').next()?
    };
    if raw.bytes().all(|c| c.is_ascii_digit()) {
        raw.parse().ok()
    } else {
        None
    }
}

fn identify<'p>(
    members: &[Obj<'p>],
    principal: &str,
    conversation: &str,
    tg: Option<i64>,
    owner: i64,
) -> PyResult<Option<Obj<'p>>> {
    if principal == "guest-room-visitor" || conversation.starts_with("household:guest:") {
        return Ok(None);
    }
    let pid = principal.trim();
    let slug = pid
        .strip_prefix("household-member:")
        .unwrap_or_default()
        .trim()
        .to_lowercase();
    let dashboard = conversation.starts_with("dashboard:");
    if dashboard {
        // Once the dashboard has a binding, a display name, Telegram alias
        // or the first head record cannot stand in for the current operator.
        let mut bound = false;
        let mut exact = None;
        for m in members {
            let binding = text(m, "principal_binding_id")?;
            if !binding.is_empty() {
                bound = true;
                if !pid.is_empty()
                    && get(m, "principal_id")?.eq(pid)?
                    && conversation.strip_prefix("dashboard:") == Some(binding.as_str())
                    && exact.replace(m.clone()).is_some()
                {
                    return Ok(None);
                }
            }
        }
        if bound {
            return Ok(exact);
        }
    }
    let mut matched = None;
    let mut head = None;
    for m in members {
        if head.is_none() && get(m, "role")?.eq(HEAD)? {
            head = Some(m.clone());
        }
        if tg.is_some() && id(&get(m, TG)?) == tg {
            return Ok(Some(m.clone()));
        }
        if matched.is_none()
            && !pid.is_empty()
            && (get(m, "principal_id")?.eq(pid)?
                || get(m, "member_id")?.eq(pid)?
                || (!slug.is_empty()
                    && (lower(m, "member_id")? == slug
                        || lower(m, "display_name")?.trim() == slug)))
        {
            matched = Some(m.clone());
        }
    }
    if tg == Some(owner) {
        return Ok(head);
    }
    if dashboard {
        return Ok(matched.or(head));
    }
    Ok(matched)
}

fn family_note(
    s: &Obj<'_>,
    members: &[Obj<'_>],
    role: &str,
    name: &str,
    location: &str,
) -> PyResult<String> {
    let p = s.get_item(PROFILE)?;
    let display = required(&p, "display_name")?;
    let summary = required(&p, "persona_summary")?;
    let tone = required(&p, "tone_guidelines")?;
    let mut out=format!("Actief Gezinshoofd-profiel voor {display} (v{}): {summary} Spreekstijl: {tone} Huidige gesprekspartner: {name}",revision(s)?);
    let loc = if location.is_empty() {
        String::new()
    } else {
        format!(" Woonplaats: {location}.")
    };
    if role == HEAD {
        out +=
            &format!(" (gezinshoofd & eigenaar).{loc} Volledige regie over Eva en het huishouden.");
    } else {
        out+=&format!(" (gezinslid binnen het kerngezin).{loc} Stem warm en persoonlijk af op eigen voorkeuren en context.");
    }
    let (mut residents, mut remote, mut guests) = (Vec::new(), Vec::new(), Vec::new());
    for m in members {
        if !get(m, "status")?.eq("active")? {
            continue;
        }
        let person = required(m, "display_name")?;
        match required(m, "role")?.as_str() {
            kind @ (HEAD | "gezin") => residents.push(format!("{person} ({kind})")),
            "familie_extern" => {
                let place = text(m, "home_location")?;
                remote.push(if place.is_empty() {
                    person
                } else {
                    format!("{person} ({place})")
                });
            }
            "gast" | "bekende" => guests.push(person),
            _ => {}
        }
    }
    out += &format!(" Actieve gezinsleden: {}.", residents.join(", "));
    if !remote.is_empty() {
        out += &format!(" Gekoppelde familie elders: {}.", remote.join(", "));
    }
    if !guests.is_empty() {
        out += &format!(" Gekoppelde bekenden/gasten: {}.", guests.join(", "));
    }
    let rules = get(&p, "household_rules")?
        .extract::<Option<Vec<String>>>()?
        .unwrap_or_default()
        .join("; ");
    if !rules.is_empty() {
        out += &format!(" Vaste huisregels van het gezinshoofd: {rules}");
    }
    Ok(out)
}

#[pyfunction]
fn household_context<'p>(
    s: &Obj<'p>,
    principal: &str,
    conversation: &str,
    owner: i64,
    provisioned: bool,
) -> PyResult<Obj<'p>> {
    let members = rows(s, "members")?;
    let tg = tg_id(principal, conversation);
    let found = identify(&members, principal, conversation, tg, owner)?;
    let profile = s.get_item(PROFILE)?;
    let display = required(&profile, "display_name")?;
    let summary = required(&profile, "persona_summary")?;
    let (allowed, name, role, location, mid, pid) = if let Some(m) = found {
        (
            get(&m, "status")?.eq("active")?,
            required(&m, "display_name")?,
            required(&m, "role")?,
            text(&m, "home_location")?.trim().to_owned(),
            text(&m, "member_id")?,
            text(&m, "principal_id")?,
        )
    } else {
        let allowed = tg.is_none() || !provisioned;
        let guest = conversation.starts_with("whatsapp:")
            || conversation.starts_with("household:guest:")
            || principal.trim() == "guest-room-visitor"
            || (provisioned && !conversation.is_empty());
        (
            allowed,
            String::from(if allowed {
                "Gesprekspartner"
            } else {
                "Onbekend"
            }),
            String::from(if guest || !allowed { "gast" } else { "gezin" }),
            String::new(),
            String::new(),
            String::new(),
        )
    };
    let note = if !allowed {
        String::new()
    } else if matches!(role.as_str(), HEAD | "gezin") {
        family_note(s, &members, &role, &name, &location)?
    } else {
        let intro = format!(
            "Actief profiel voor {display}: {summary} Spreekstijl: {} Huidige gesprekspartner: {name}",
            required(&profile, "tone_guidelines")?
        );
        if role == "familie_extern" {
            let place = if location.is_empty() {
                "Woonplaats nog niet ingesteld (kan via `/woonplaats <Plaats>`). ".into()
            } else {
                format!("Woonplaats van {name}: {location} (gebruik deze plaats voor lokaal weer, nieuws en vertrekroutes). ")
            };
            format!("{intro} (familielid met eigen huishouden buiten het woonhuis van het gezinshoofd). {place}Help warm en persoonlijk vanuit haar/zijn eigen privé-geheugen, eigen vragen en familie-berichten. Bedien NOOIT lampen, verwarming, deuren, camera's of schermen van het woonhuis van het gezinshoofd en deel geen privégesprekken van andere gezinsleden.")
        } else {
            let label = if role == "bekende" {
                "bekende van het gezin"
            } else {
                "uitgenodigde gast buiten het kerngezin"
            };
            format!("{intro} ({label}). Wees vriendelijk en behulpzaam, maar deel NOOIT privéherinneringen, agenda's, geldzaken, interne huisregels, andere gastnamen of privégesprekken van het gezin, en bedien geen huisapparaten.")
        }
    };
    Ok(
        map!(s.py(),"allowed"=>allowed,"speaker_name"=>name,"speaker_role"=>role,"home_location"=>location,
        "member_id"=>mid,"person_principal_id"=>pid,"eva_display_name"=>display,"eva_persona_summary"=>summary,"self_context_note"=>note),
    )
}
