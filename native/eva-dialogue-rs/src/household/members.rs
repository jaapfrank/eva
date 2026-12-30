//! A single member creation path for manual enrollment and redeemed invites.
use super::*;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(m, household_invite, household_redeem, household_update);
    Ok(())
}

#[pyfunction]
fn household_invite<'p>(s: &Obj<'p>, data: &Obj<'p>, now: &str) -> PyResult<Obj<'p>> {
    let py = s.py();
    let label = checked(&data.get_item("label")?, "Naam voor uitnodiging", 64)?;
    let kind = role(&text(data, "role")?)?;
    let loc = bounded(&text(data, "home_location")?, 120);
    let notes = bounded(&text(data, "notes")?, 200);
    let bot = text(data, "bot_username")?.trim().trim_start_matches('@').to_owned();
    if (3..=64).contains(&bot.len()) && bot.bytes().all(|c| c == b'_' || c.is_ascii_alphanumeric()) {
        s.set_item("telegram_bot_username", bot)?;
    }
    let name = text(s, "telegram_bot_username")?;
    let record = map!(py,"invite_id"=>data.get_item("invite_id")?,"label"=>&label,"role"=>kind,"home_location"=>&loc,
        "notes"=>notes,"token_sha256"=>data.get_item("token_sha256")?,"status"=>"pending","created_at"=>now,
        "expires_at"=>data.get_item("expires_at")?,"redeemed_by_telegram_id"=>py.None(),"redeemed_at"=>py.None());
    let out = pick(&record, &["invite_id", "label", "role", "home_location", "expires_at"])?;
    let mut invites = vec![record];
    invites.extend(rows(s, "invites")?.into_iter().filter(|x| x.is_instance_of::<PyDict>()).take(39));
    s.set_item("invites", invites)?;
    touch(s, now)?;
    let raw = required(data, "token")?;
    out.set_item("start_command", format!("/start {raw}"))?;
    out.set_item(
        "deep_link",
        if name.is_empty() {
            format!("tg://resolve?start={raw}")
        } else {
            format!("https://t.me/{name}?start={raw}")
        },
    )?;
    out.set_item("bot_username", name)?;
    Ok(out)
}

struct Member<'a> {
    kind: &'a str,
    name: &'a str,
    tg: Option<i64>,
    location: Option<&'a str>,
    notes: &'a str,
    default_note: &'a str,
}

impl Member<'_> {
    fn save<'p>(
        &self,
        state: &Obj<'p>,
        now: &str,
        existing: Option<Obj<'p>>,
        validate: Option<Obj<'p>>,
    ) -> PyResult<Obj<'p>> {
        let py = state.py();
        let create = existing.is_none();
        let row = if let Some(row) = existing {
            if get(&row, "role")?.eq(HEAD)? {
                return Err(error("Het gezinshoofd kan niet van rol veranderen"));
            }
            row
        } else {
            let suffix = match self.tg {
                Some(tg) => tg.to_string(),
                None => py.import("secrets")?.call_method1("token_hex", (4,))?.extract()?,
            };
            let uuid = py.import("uuid")?.getattr("uuid4")?;
            map!(py,"member_id"=>format!("{}-{suffix}",self.kind),"principal_id"=>uuid.call0()?.str()?,
                "principal_binding_id"=>uuid.call0()?.str()?,"notes"=>self.default_note,
                TG=>py.None(),"added_at"=>now,"home_location"=>"")
        };
        row.set_item("display_name", self.name)?;
        row.set_item("role", self.kind)?;
        row.set_item("status", "active")?;
        row.set_item("updated_at", now)?;
        if let Some(tg) = self.tg {
            row.set_item(TG, tg)?;
        }
        if let Some(loc) = self.location {
            row.set_item("home_location", loc)?;
        }
        if !self.notes.is_empty() {
            row.set_item("notes", self.notes)?;
        }
        state::household_normalize(&row, now)?;
        if create {
            if let Some(check) = validate.filter(|v| !v.is_none()) {
                check.call1((state,))?;
            }
            state.get_item("members")?.call_method1("append", (&row,))?;
        }
        Ok(row)
    }
}

#[pyfunction]
fn household_redeem<'p>(
    s: &Obj<'p>,
    inv: &Obj<'p>,
    tg: i64,
    first_name: &str,
    username: Option<&str>,
    now: &str,
) -> PyResult<Option<Obj<'p>>> {
    let py = s.py();
    let kind = role(&text(inv, "role")?).unwrap_or("gast");
    let mut name = required(inv, "label")?;
    if name.is_empty() {
        name = if first_name.is_empty() {
            format!("Lid {tg}")
        } else {
            checked(PyString::new(py, first_name).as_any(), "Naam", 64)?
        };
    }
    let loc = clip(text(inv, "home_location")?.trim(), 120).to_owned();
    let mut notes = text(inv, "notes")?;
    if let Some(user) = username.filter(|u| !u.is_empty()) {
        if !notes.is_empty() {
            notes.push_str(" · ");
        }
        notes += &format!("@{}", clip(user.trim_start_matches('@'), 40));
    }
    let mut owner = "het gezinshoofd".to_string();
    let mut existing = None;
    let mut unbound = Vec::new();
    for m in rows(s, "members")? {
        let sender = get(&m, TG)?;
        if get(&m, "role")?.eq(HEAD)? {
            if id(&sender) == Some(tg) {
                return Ok(None);
            }
            let label = text(&m, "display_name")?;
            if !label.is_empty() {
                owner = label;
            }
        } else if id(&sender) == Some(tg) {
            if existing.is_some() {
                return Ok(None);
            }
            existing = Some(m);
        } else if sender.is_none()
            && get(&m, "role")?.eq(kind)?
            && lower(&m, "display_name")?.trim() == name.to_lowercase()
        {
            unbound.push(m);
        }
    }
    // Never rebind a second person when the same name was used twice.
    if existing.is_none() {
        if unbound.len() > 1 {
            return Ok(None);
        }
        existing = unbound.pop();
    }
    let default_note = match kind {
        "gezin" => "Uitgenodigd gezinslid",
        "familie_extern" => "Uitgenodigd familielid (eigen woonplaats)",
        "bekende" => "Bekende van het gezin",
        _ => "Uitgenodigde gast",
    };
    let member = Member {
        kind,
        name: &name,
        tg: Some(tg),
        location: (!loc.is_empty()).then_some(loc.as_str()),
        notes: notes.trim(),
        default_note,
    }
    .save(s, now, existing, None)?;
    inv.set_item("status", "redeemed")?;
    inv.set_item("redeemed_by_telegram_id", tg)?;
    inv.set_item("redeemed_at", now)?;
    touch(s, now)?;
    let eva = required(&s.get_item(PROFILE)?, "display_name")?;
    let welcome=match kind {
        "gezin"=>format!("Hoi {name}! Welkom thuis — je bent nu gekoppeld aan {eva} binnen het gezin. Zeg gerust gedag of vraag me alles wat je wilt weten."),
        "familie_extern"=>{
            let loc=text(&member,"home_location")?;
            let tip=if loc.is_empty() {" Tip: stuur `/woonplaats <Jouw plaats>` zodat ik weer en routes precies op jouw woonplaats afstem.".into()}
                else {format!(" Je woonplaats staat op {loc}.")};
            format!("Hoi {name}! Wat leuk dat we gekoppeld zijn — ik ben {eva}. Je hebt bij mij je eigen persoonlijke assistent en geheugen.{tip}")
        }
        _=>format!("Hoi {name}! Leuk je te ontmoeten — {owner} heeft je gekoppeld aan {eva}. Waar kan ik je mee helpen?"),
    };
    Ok(Some(map!(py,"admitted"=>true,"member"=>member.call_method0("copy")?,
        "invite_id"=>inv.get_item("invite_id")?,"welcome_text"=>welcome)))
}

fn revoke(s: &Obj<'_>, needle: &str, pending: bool) -> PyResult<bool> {
    for inv in rows(s, "invites")? {
        if (!pending || get(&inv, "status")?.eq("pending")?)
            && (lower(&inv, "invite_id")? == needle || lower(&inv, "label")? == needle)
        {
            inv.set_item("status", "revoked")?;
            return Ok(true);
        }
    }
    Ok(false)
}

fn upsert<'p>(s: &Obj<'p>, data: &Obj<'p>, now: &str, needle: &str, owner: &Obj<'p>) -> PyResult<()> {
    let name = checked(&data.get_item("display_name")?, "Naam", 64)?;
    let kind = role(&text(data, "role")?)?;
    let sender = get(data, TG)?;
    let tg = id(&sender);
    if !sender.is_none() && tg.is_none() {
        return Err(error("Ongeldig Telegram-gebruikersnummer"));
    }
    if sender.eq(owner)? {
        return Err(error("Het gezinshoofd-account kan niet worden overschreven"));
    }
    let fresh = get(data, "require_new")?.is_truthy()?;
    let folded = PyString::new(s.py(), &name).call_method0("casefold")?;
    let mut existing = None;
    for m in rows(s, "members")? {
        if fresh {
            for k in ["member_id", "display_name"] {
                let key = spaces(&text(&m, k)?);
                if PyString::new(s.py(), &key).call_method0("casefold")?.eq(&folded)? {
                    return Err(error("De naam is inmiddels in gebruik."));
                }
            }
        }
        if (tg.is_some() && id(&get(&m, TG)?) == tg)
            || (!needle.is_empty()
                && (lower(&m, "member_id")? == needle || lower(&m, "principal_id")? == needle))
        {
            if fresh || existing.is_some() {
                return Err(error("De naam is inmiddels in gebruik."));
            }
            existing = Some(m);
        }
    }
    let loc = get(data, "home_location")?.extract::<String>().ok().map(|s| bounded(&s, 120));
    let notes = bounded(&text(data, "notes")?, 200);
    Member { kind, name: &name, tg, location: loc.as_deref(), notes: &notes, default_note: kind }.save(
        s,
        now,
        existing,
        Some(get(data, "validate_new_member")?),
    )?;
    Ok(())
}

#[pyfunction]
fn household_update<'p>(s: &Obj<'p>, data: &Obj<'p>, now: &str, owner: &Obj<'p>) -> PyResult<()> {
    let target = text(data, "target")?;
    let needle = target.trim().to_lowercase();
    let action = required(data, "action")?;
    match action.as_str() {
        "revoke_invite" => {
            if !revoke(s, &needle, false)? {
                return Err(error("Uitnodiging niet gevonden"));
            }
        }
        "upsert_member" => upsert(s, data, now, &needle, owner)?,
        action => {
            let mut found = None;
            for (i, m) in rows(s, "members")?.into_iter().enumerate() {
                if lower(&m, "member_id")? == needle
                    || lower(&m, "principal_id")? == needle
                    || lower(&m, "display_name")? == needle
                    || text(&m, TG)? == needle
                {
                    found = Some((i, m));
                    break;
                }
            }
            let Some((i, m)) = found else {
                if matches!(action, "pause_member" | "remove_member") && revoke(s, &needle, true)? {
                    return touch(s, now);
                }
                return Err(error(format!("Persoon '{target}' niet gevonden")));
            };
            if action != "set_home_location" && get(&m, "role")?.eq(HEAD)? {
                return Err(error("Het gezinshoofd kan niet worden gepauzeerd of verwijderd"));
            }
            match action {
                "set_home_location" => {
                    m.set_item("home_location", bounded(&text(data, "home_location")?, 120))?
                }
                "pause_member" => m.set_item("status", "paused")?,
                "activate_member" => m.set_item("status", "active")?,
                "remove_member" => s.get_item("members")?.del_item(i)?,
                "set_role" => m.set_item("role", role(&text(data, "role")?)?)?,
                _ => return Err(error("Onbekende wijziging")),
            }
            m.set_item("updated_at", now)?;
        }
    }
    touch(s, now)
}
