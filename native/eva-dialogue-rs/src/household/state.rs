use super::*;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(
        m,
        household_role,
        household_clean,
        household_state,
        household_status,
        household_sender,
        household_bindings,
        household_profile,
        household_default
    );
    Ok(())
}

#[pyfunction]
fn household_role(raw: Option<&str>) -> PyResult<&'static str> {
    role(raw.unwrap_or_default())
}

#[pyfunction]
fn household_clean(value: &Obj<'_>, label: &str, maximum: usize) -> PyResult<String> {
    checked(value, label, maximum)
}

pub(super) fn household_normalize(m: &Obj<'_>, now: &str) -> PyResult<bool> {
    let py = m.py();
    let mut dirty = false;
    let raw = text(m, "role")?;
    let owner = raw.trim().eq_ignore_ascii_case(HEAD);
    let kind = if owner { HEAD } else { role(&raw).unwrap_or("gast") };
    if !get(m, "role")?.eq(kind)? {
        m.set_item("role", kind)?;
        dirty = true;
    }
    let mut mid = text(m, "member_id")?.trim().to_owned();
    if mid.is_empty() {
        mid = if owner {
            "owner".into()
        } else {
            format!("{kind}-{}", py.import("secrets")?.call_method1("token_hex", (4,))?)
        };
        m.set_item("member_id", &mid)?;
        dirty = true;
    }
    let derive = py.import(API)?.getattr("_canonical_uuid_or_derive")?;
    for (field, tag, key) in [
        ("principal_id", "person", "EVA_RUNTIME_PRINCIPAL_ID"),
        ("principal_binding_id", "binding", "EVA_DASHBOARD_PRINCIPAL_BINDING_ID"),
    ] {
        let old = get(m, field)?;
        let env = if owner {
            py.import("os")?.call_method1("getenv", (key, ""))?.extract::<String>()?
        } else {
            String::new()
        };
        let raw = if env.trim().is_empty() { old.clone() } else { PyString::new(py, env.trim()).into_any() };
        let kwargs = PyDict::new(py);
        kwargs.set_item("namespace_tag", tag)?;
        kwargs.set_item("seed", &mid)?;
        let desired = derive.call((raw,), Some(&kwargs))?;
        if !old.eq(&desired)? {
            m.set_item(field, desired)?;
            dirty = true;
        }
    }
    if !get(m, "home_location")?.is_instance_of::<PyString>() {
        m.set_item("home_location", "")?;
        dirty = true;
    }
    for k in ["added_at", "updated_at"] {
        m.call_method1("setdefault", (k, now))?;
    }
    Ok(dirty)
}

fn anchor<'p>(py: Python<'p>, owner: &Obj<'p>, now: &str) -> PyResult<Obj<'p>> {
    Ok(map!(py,"member_id"=>"owner-jaap","display_name"=>"Jaap","role"=>HEAD,TG=>owner,
        "status"=>"active","home_location"=>"","notes"=>"Gezinshoofd & eigenaar","added_at"=>now,"updated_at"=>now))
}

#[pyfunction]
fn household_default<'p>(owner: &Obj<'p>, now: &str) -> PyResult<Obj<'p>> {
    let py = owner.py();
    let api = py.import(API)?;
    let profile = api.getattr("DEFAULT_EVA_PROFILE")?.call_method0("copy")?;
    profile.set_item("household_rules", profile.get_item("household_rules")?.call_method0("copy")?)?;
    let members = vec![
        anchor(py, owner, now)?,
        map!(py,"member_id"=>"family-lola","display_name"=>"Lola",
        "role"=>"gezin",TG=>api.getattr("DEFAULT_LOLA_TELEGRAM_ID")?,"status"=>"active",
        "home_location"=>"","notes"=>"Kerngezin","added_at"=>now,"updated_at"=>now),
    ];
    for m in &members {
        household_normalize(m, now)?;
    }
    Ok(map!(py,"contract"=>"EvaHouseholdHeadState/v1","revision"=>1,"updated_at"=>now,
        "telegram_bot_username"=>"",PROFILE=>profile,PREVIOUS=>py.None(),"members"=>members,"invites"=>PyList::empty(py)))
}

pub(super) fn expired(inv: &Obj<'_>, now: &Obj<'_>) -> bool {
    let parse =
        || inv.py().import(API)?.call_method1("_parse_iso", (inv.get_item("expires_at")?.str()?,))?.le(now);
    parse().unwrap_or(true)
}

#[pyfunction]
fn household_state<'p>(store: &Obj<'p>, data: &Obj<'p>, now: &Obj<'p>, stamp: &str) -> PyResult<bool> {
    let mut members = rows(data, "members")?;
    members.retain(|m| m.is_instance_of::<PyDict>());
    let explicit = store.getattr("_explicit_owner_telegram_id")?;
    let mut has_owner = false;
    for m in &members {
        if get(m, "role")?.eq(HEAD)? && (explicit.is_none() || get(m, TG)?.eq(&explicit)?) {
            has_owner = true;
            break;
        }
    }
    let mut dirty = !has_owner;
    if !has_owner {
        members.insert(0, anchor(data.py(), &store.getattr("owner_telegram_id")?, stamp)?);
    }
    let mut first = true;
    for m in &members {
        dirty |= household_normalize(m, stamp)?;
        if first && get(m, "role")?.eq(HEAD)? {
            first = false;
            let pid = get(m, "principal_id")?;
            if !get(data, "owner_principal_id")?.eq(&pid)? {
                data.set_item("owner_principal_id", pid)?;
                dirty = true;
            }
        }
    }
    data.set_item("members", members)?;
    for inv in rows(data, "invites")? {
        if inv.is_instance_of::<PyDict>() && get(&inv, "status")?.eq("pending")? && expired(&inv, now) {
            inv.set_item("status", "expired")?;
            dirty = true;
        }
    }
    Ok(dirty)
}

#[pyfunction]
fn household_status<'p>(s: &Obj<'p>, now: &str) -> PyResult<Obj<'p>> {
    let py = s.py();
    let mut invites = Vec::new();
    for inv in rows(s, "invites")? {
        if !inv.is_instance_of::<PyDict>() {
            continue;
        }
        let public = pick(&inv, &["invite_id", "label", "role", "status", "created_at", "expires_at"])?;
        public.set_item("notes", inv.call_method1("get", ("notes", ""))?)?;
        for key in ["redeemed_by_telegram_id", "redeemed_at"] {
            public.set_item(key, get(&inv, key)?)?;
        }
        invites.push(public);
        if invites.len() == 20 {
            break;
        }
    }
    let members = rows(s, "members")?.iter().map(|m| m.call_method0("copy")).collect::<PyResult<Vec<_>>>()?;
    Ok(map!(py,"contract"=>"EvaHouseholdHeadView/v1","revision"=>revision(s)?,
        "updated_at"=>s.call_method1("get",("updated_at",now))?,"can_rollback_profile"=>!get(s,PREVIOUS)?.is_none(),
        "telegram_bot_username"=>s.call_method1("get",("telegram_bot_username",""))?,
        "telegram_privacy_mode"=>"strict_default_deny_256bit_invite_only",
        PROFILE=>s.get_item(PROFILE)?.call_method0("copy")?,"members"=>members,"invites"=>invites))
}

#[pyfunction]
fn household_sender<'p>(s: &Obj<'p>, sender: &Obj<'p>, provisioned: bool) -> PyResult<Obj<'p>> {
    let py = s.py();
    let mut found = None;
    if let Some(tg) = id(sender) {
        for m in rows(s, "members")? {
            if id(&get(&m, TG)?) != Some(tg) {
                continue;
            }
            if found.is_some() {
                found = None;
                break;
            }
            found = Some(m);
        }
    }
    if let Some(m) = found {
        return Ok(map!(py,"admitted"=>get(&m,"status")?.eq("active")?,"role"=>m.get_item("role")?,
            "display_name"=>m.get_item("display_name")?,"provisioned"=>provisioned));
    }
    let fallback = !provisioned && id(sender).is_some();
    Ok(map!(py,"admitted"=>fallback,"role"=>fallback.then_some("gezin"),
        "display_name"=>if fallback {"Gesprekspartner"} else {""},"provisioned"=>provisioned))
}

#[pyfunction]
fn household_bindings<'p>(s: &Obj<'p>) -> PyResult<Obj<'p>> {
    let mut active = BTreeSet::new();
    let mut paused = BTreeSet::new();
    let mut summary = Vec::new();
    for m in rows(s, "members")? {
        let Some(tg) = id(&get(&m, TG)?) else {
            continue;
        };
        if get(&m, "status")?.eq("active")? {
            active.insert(tg);
        } else {
            paused.insert(tg);
        }
        let row = pick(&m, &["member_id", "display_name", "role", TG, "status"])?;
        for k in ["principal_id", "principal_binding_id", "home_location"] {
            row.set_item(k, m.call_method1("get", (k, ""))?)?;
        }
        summary.push(row);
    }
    Ok(map!(s.py(),"contract"=>"EvaActiveTelegramBindings/v1","revision"=>revision(s)?,
        "active_telegram_user_ids"=>active.into_iter().collect::<Vec<_>>(),
        "paused_telegram_user_ids"=>paused.into_iter().collect::<Vec<_>>(),"members"=>summary))
}

#[pyfunction]
fn household_profile(s: &Obj<'_>, now: &str, changes: &Obj<'_>) -> PyResult<bool> {
    let current = s.get_item(PROFILE)?;
    let old = current.call_method0("copy")?;
    let next = if changes.is_none() {
        let previous = get(s, PREVIOUS)?;
        if !previous.is_instance_of::<PyDict>() {
            return Err(error("Er is geen eerdere versie om naar terug te keren"));
        }
        previous
    } else {
        let updated = old.call_method0("copy")?;
        for (k, name, limit) in [
            ("display_name", "Naam", 40),
            ("persona_summary", "Persoonlijkheid", 600),
            ("tone_guidelines", "Spreekstijl", 600),
        ] {
            let v = get(changes, k)?;
            if !v.is_none() {
                updated.set_item(k, checked(&v, name, limit)?)?;
            }
        }
        let rules = get(changes, "household_rules")?;
        if !rules.is_none() {
            if !(rules.is_instance_of::<PyTuple>() || rules.is_instance_of::<PyList>()) || rules.len()? > 24 {
                return Err(error("Maximaal 24 huisregels toegestaan"));
            }
            let mut list = Vec::new();
            for r in rules.try_iter()? {
                let v = r?.str()?;
                if !v.to_string().trim().is_empty() {
                    list.push(checked(v.as_any(), "Huisregel", 280)?);
                }
            }
            updated.set_item("household_rules", list)?;
        }
        if updated.eq(&old)? {
            return Ok(false);
        }
        updated
    };
    s.set_item(PREVIOUS, old)?;
    s.set_item(PROFILE, next)?;
    touch(s, now)?;
    Ok(true)
}
