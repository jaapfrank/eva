//! Shared household rules and tone for the POSIX and portable installers.
use super::stage::setup_core_rule;
use super::*;
use std::collections::HashSet;

fn names(d: &Map<'_>, k: &str, default: &str) -> PyResult<String> {
    let data = get(d, k)?;
    if !data.is_truthy()? {
        return Ok(default.into());
    }
    Ok(data.extract::<Vec<String>>()?.join(", "))
}

#[pyfunction]
fn setup_base_rules(owner: &str, family: Vec<String>) -> Vec<String> {
    let family = family.iter().map(|s| s.trim()).filter(|s| !s.is_empty()).collect::<Vec<_>>();
    let suffix = if family.is_empty() { String::new() } else { format!(" en {}", family.join(", ")) };
    vec![
        format!("Het kerngezin bestaat uitsluitend uit {owner} (gezinshoofd){suffix}."),
        "Andere personen (buren, familie, bezoekers of uitgenodigde gasten) horen niet bij het kerngezin; deel nooit privégegevens, agenda's of gesprekken van het kerngezin met gasten.".into(),
        "Val het gezin niet lastig met losse 'wie is dit?'-vragen bij vage of voorbijlopende camerabeelden.".into(),
    ]
}

fn merge(
    owner: &str,
    family: Vec<String>,
    system: Vec<String>,
    custom: &str,
    extra: Vec<String>,
    previous: &Map<'_>,
) -> PyResult<Vec<String>> {
    let mut rules = setup_base_rules(owner, family);
    rules.extend(system);
    let mut seen: HashSet<_> = rules.iter().map(|s| s.to_lowercase()).collect();
    let mut add = |s: &str| {
        let clean = words(s, 275);
        if rules.len() < 24
            && !clean.is_empty()
            && !setup_core_rule(&clean)
            && seen.insert(clean.to_lowercase())
        {
            rules.push(clean);
        }
    };
    for line in custom.lines() {
        let line = line.trim_matches(&[' ', '-', '•', '\t', '\r'][..]);
        add(&words(line, 260));
    }
    for line in extra {
        add(&line);
    }
    let old = get(previous, "household_rules")?;
    if old.is_truthy()? {
        for rule in old.try_iter()? {
            add(&rule?.str()?.to_string());
        }
    }
    rules.truncate(24);
    Ok(rules)
}

#[pyfunction]
fn setup_house_profile<'p>(
    character: &Map<'p>,
    live: &Map<'p>,
    owner: &str,
    family: Vec<String>,
    snapshot: &Map<'p>,
    system: Vec<String>,
    extra: Vec<String>,
    tone: &str,
    reset: bool,
    portable: bool,
    refresh: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let py = character.py();
    let name = text(character, "display_name", "Eva")?;
    let name = if name.trim().is_empty() { "Eva" } else { name.trim() };
    let old = section(snapshot, "eva_profile").unwrap_or_else(|_| PyDict::new(py));
    let existing = text(&old, "tone_guidelines", "")?;
    let existing = existing.trim();
    let mut effective = family;
    if effective.is_empty() {
        let members = get(snapshot, "members")?;
        if members.is_truthy()? {
            for m in members.try_iter()? {
                let m = m?;
                let Ok(m) = m.cast::<PyDict>() else { continue };
                if get(m, "role")?.eq("gezin")? && get(m, "status")?.eq("active")? {
                    let member = text(m, "display_name", "")?;
                    if portable {
                        effective.push(member);
                    } else if !member.trim().is_empty() {
                        effective.push(member.trim().into());
                    }
                }
            }
        }
    }
    let summary;
    let mut base;
    if portable {
        let traits = names(character, "temperament", "warm, attent")?;
        let voice = names(character, "voice_qualities", "natuurlijk, vlot")?;
        let humour = text(character, "humour", "Subtiel en gevat.")?;
        let humour = humour.trim();
        let activity = text(character, "proactivity", "balanced")?;
        let people =
            if effective.is_empty() { String::new() } else { format!(" en {}", effective.join(", ")) };
        summary=format!("{name} ({traits}) — levende digitale huisgenoot van {owner}{people}. Humor: {humour}. Initiatief: {}.",activity.trim());
        base = format!("Praat natuurlijk en menselijk Nederlands ({voice}). {humour}");
        if !tone.is_empty() {
            base.push_str(&format!(" {tone}"));
        } else if existing.starts_with(&base) && existing.len() > base.len() {
            base = existing.into();
        } else if !existing.starts_with("Praat natuurlijk en menselijk Nederlands (") {
            base.push_str(&format!(" {existing}"));
        }
    } else {
        summary = text(live, "persona_summary", "")?.trim().to_owned();
        base = words(&text(live, "tone_guidelines", "")?, usize::MAX);
        if !tone.is_empty() {
            let override_text = words(tone, 180);
            let budget = 578usize.saturating_sub(override_text.chars().count()).max(120);
            base = format!("{} {override_text}", limit(&base, budget).trim_end());
        } else if !existing.is_empty() && !reset {
            let renewed = refresh.call1((existing, &base))?;
            if !renewed.is_none() {
                base = renewed.extract()?;
            } else if existing != base {
                if existing.starts_with(&limit(&base, 120)) {
                    base = existing.into();
                } else if !existing.starts_with("Stem & klank:") && !existing.starts_with("Praat natuurlijk")
                {
                    base = format!("{} {}", limit(&base, 395).trim_end(), limit(existing, 180));
                }
            }
        }
    }
    let rules = merge(owner, effective, system, &text(character, "custom_rules", "")?, extra, &old)?;
    Ok(row!(py,"display_name"=>limit(name,40),"persona_summary"=>limit(&summary,580),
        "tone_guidelines"=>words(&base,580),"household_rules"=>rules))
}

#[pyfunction]
fn setup_portable_members<'p>(
    previous: &Obj<'p>,
    owner: &str,
    family: Vec<String>,
    now: &str,
    random: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let py = previous.py();
    let members = PyList::empty(py);
    let member = |id: &str, name: &str, head: bool| -> PyResult<Map<'p>> {
        Ok(
            row!(py,"member_id"=>id,"display_name"=>limit(name,64),"role"=>if head{"gezinshoofd"}else{"gezin"},
            "telegram_user_id"=>py.None(),"status"=>"active","notes"=>if head{"Gezinshoofd & eigenaar"}else{"Kerngezin"},
            "added_at"=>now,"updated_at"=>now),
        )
    };
    let raw = if previous.is_truthy()? {
        let raw = previous.cast::<PyDict>()?.copy()?;
        let old = get(&raw, "members")?;
        if old.is_truthy()? {
            for m in old.try_iter()? {
                let m = m?;
                if let Ok(d) = m.cast::<PyDict>() {
                    let m = d.copy()?;
                    if get(&m, "role")?.eq("gezinshoofd")? {
                        m.set_item("display_name", limit(owner, 64))?;
                        m.set_item("updated_at", now)?;
                    }
                    members.append(m)?;
                }
            }
        }
        raw
    } else {
        members.append(member("owner-jaap", owner, true)?)?;
        row!(py,"contract"=>"EvaHouseholdHeadState/v1","revision"=>1,"telegram_bot_username"=>"",
            "eva_profile"=>PyDict::new(py),"previous_eva_profile"=>py.None(),"invites"=>PyList::empty(py))
    };
    let mut known = HashSet::new();
    known.insert(owner.to_lowercase());
    for m in members.iter() {
        known.insert(text(m.cast::<PyDict>()?, "display_name", "")?.to_lowercase());
    }
    for name in family.iter().take(10) {
        if known.insert(name.to_lowercase()) {
            let id = format!("gezin-{}", random.call1((4,))?.str()?);
            members.append(member(&id, name, false)?)?;
        }
    }
    raw.set_item("members", members)?;
    raw.set_item("updated_at", now)?;
    raw.set_item(
        "revision",
        py.get_type::<PyInt>()
            .call1((raw.get_item("revision")?.unwrap_or(py.get_type::<PyInt>().call1((1,))?),))?
            .add(1)?,
    )?;
    Ok(raw)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(setup_base_rules, m)?)?;
    m.add_function(wrap_pyfunction!(setup_house_profile, m)?)?;
    m.add_function(wrap_pyfunction!(setup_portable_members, m)?)
}
