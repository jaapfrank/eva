//! Telegram installation and private /start handling. The bot token, request
//! transport and polling thread remain in the host, never in contact records.
use super::*;

fn entry<'p>(
    uid: &Obj<'p>,
    name: &str,
    role: &str,
    user: &str,
    principal: &str,
    binding: &str,
    now: &str,
) -> PyResult<Map<'p>> {
    Ok(row!(uid.py(),"telegram_user_id"=>uid,"name"=>name,"role"=>role,"username"=>user,
        "principal_id"=>principal,"principal_binding_id"=>binding,"linked_at"=>now))
}
fn number<'p>(d: &Map<'p>) -> PyResult<Obj<'p>> {
    d.py().get_type::<PyInt>().call1((d.as_any().get_item("telegram_user_id")?,))
}

#[pyfunction]
fn setup_contacts<'p>(bindings: &Bound<'p, PyList>, ids: &Map<'p>, now: &str) -> PyResult<Bound<'p, PyList>> {
    let out = PyList::empty(ids.py());
    for r in bindings.iter() {
        let Ok(d) = r.cast::<PyDict>() else { continue };
        if !get(d, "telegram_user_id")?.is_instance_of::<PyInt>() {
            continue;
        }
        let id = d.as_any().get_item("principal_id")?;
        let owner = id.eq(get(ids, "principal_id")?)?;
        let id = id.str()?.to_string();
        let name = if owner { "Eigenaar" } else { id.as_str() };
        let role = if owner { "owner" } else { "household" };
        let binding = text(d, "principal_binding_id", &raw(ids, "binding_id", "")?)?;
        out.append(entry(&number(d)?, name, role, "", &id, &binding, now)?)?;
    }
    Ok(out)
}

#[pyfunction]
fn setup_bindings<'p>(contacts: &Bound<'p, PyList>) -> PyResult<Map<'p>> {
    let py = contacts.py();
    let bindings = PyList::empty(py);
    for c in contacts.iter() {
        let d = c.cast::<PyDict>()?;
        let id = number(d)?;
        bindings.append(row!(py,"telegram_user_id"=>&id,"allowed_chat_ids"=>vec![id.str()?.to_string()],
            "principal_id"=>d.as_any().get_item("principal_id")?.str()?,
            "principal_binding_id"=>d.as_any().get_item("principal_binding_id")?.str()?))?;
    }
    Ok(row!(py,"contract"=>"EvaTelegramPrincipalBindings/v2","bindings"=>bindings))
}

#[pyfunction]
fn setup_link<'p>(
    contacts: &Bound<'p, PyList>,
    ids: &Map<'p>,
    uid: &Obj<'p>,
    name: &str,
    role: &str,
    user: &str,
    new_binding: &str,
    now: &str,
) -> PyResult<(Bound<'p, PyList>, Obj<'p>)> {
    let py = contacts.py();
    let out = PyList::empty(py);
    let owner = role == "owner";
    for c in contacts.iter() {
        let d = c.cast::<PyDict>()?;
        if number(d)?.eq(uid)? || (owner && get(d, "role")?.eq("owner")?) {
            continue;
        }
        out.append(c)?;
    }
    if role == "remove" {
        return Ok((out, py.None().into_bound(py)));
    }
    let (principal, binding) = if owner {
        (
            ids.as_any().get_item("principal_id")?.str()?.to_string(),
            ids.as_any().get_item("binding_id")?.str()?.to_string(),
        )
    } else {
        let mut slug = String::new();
        for word in name.to_lowercase().split(|c: char| !c.is_ascii_alphanumeric()).filter(|s| !s.is_empty())
        {
            if !slug.is_empty() {
                slug.push('-');
            }
            slug.push_str(word);
        }
        let slug = if slug.is_empty() { "lid".into() } else { limit(&slug, 24) };
        (format!("household:{slug}:{}", uid.str()?), new_binding.to_owned())
    };
    let linked = entry(uid, name, role, user, &principal, &binding, now)?;
    if owner {
        out.insert(0, &linked)?;
    } else {
        out.append(&linked)?;
    }
    Ok((out, linked.into_any()))
}

#[pyfunction]
fn setup_magic_start<'p>(state: &Map<'p>, d: &Map<'p>, bot: &str) -> PyResult<(String, String)> {
    let role = clean(d, "role", "owner")?.to_lowercase();
    if !matches!(role.as_str(), "owner" | "household") {
        return Err(bad(d.py(), "rol moet 'owner' of 'household' zijn"));
    }
    let default = if role == "owner" {
        raw(&section(state, "profile")?, "owner_name", "Jaap")?
    } else {
        "Gezinslid".into()
    };
    let name = words(&raw(d, "person_name", &default)?, 60);
    let cfg = section(&section(state, "modules")?, "telegram")?;
    cfg.set_item("enabled", true)?;
    cfg.set_item("bot_username", bot)?;
    cfg.set_item("verified", true)?;
    Ok((role, if name.is_empty() { default } else { name }))
}

#[pyfunction]
fn setup_magic_update<'p>(
    rows: &Obj<'p>,
    session: &Obj<'p>,
    offset: &Obj<'p>,
) -> PyResult<(Obj<'p>, Option<Map<'p>>)> {
    let py = rows.py();
    let token = session.getattr("token")?.str()?.to_string();
    let bot = session.getattr("bot_username")?.str()?.to_string();
    let plain = format!("/start {token}");
    let addressed = format!("/start@{bot} {token}");
    let mut next = offset.clone();
    for row in rows.try_iter()? {
        let row = row?;
        let Ok(d) = row.cast::<PyDict>() else { continue };
        let id = get(d, "update_id")?;
        if !id.is_exact_instance_of::<PyInt>() {
            continue;
        }
        next = id.add(1)?;
        let Ok(msg) = section(d, "message") else { continue };
        let Ok(chat) = section(&msg, "chat") else { continue };
        let Ok(sender) = section(&msg, "from") else { continue };
        let uid = get(&sender, "id")?;
        if !get(&chat, "type")?.eq("private")?
            || !uid.is_exact_instance_of::<PyInt>()
            || !get(&chat, "id")?.is_exact_instance_of::<PyInt>()
            || !uid.eq(get(&chat, "id")?)?
        {
            continue;
        }
        let command = text(&msg, "text", "")?;
        if command.trim() != plain && command.trim() != addressed {
            continue;
        }
        let name = session.getattr("person_name")?.str()?.to_string();
        let name = if name.is_empty() { text(&sender, "first_name", "")?.trim().to_owned() } else { name };
        return Ok((
            next,
            Some(row!(py,"uid"=>uid,"person_name"=>name,"role"=>session.getattr("role")?,
            "tg_username"=>text(&sender,"username","")?.trim())),
        ));
    }
    Ok((next, None))
}

#[pyfunction]
fn setup_magic_status<'p>(
    session: &Obj<'p>,
    now: f64,
    contacts: &Obj<'p>,
    active: bool,
) -> PyResult<Map<'p>> {
    let out = row!(session.py(),"status"=>"idle","contacts"=>contacts,"telegram_service_active"=>active);
    if !session.is_none() {
        if session.getattr("status")?.eq("waiting")? && session.getattr("expires_at")?.le(now)? {
            session.setattr("status", "expired")?;
        }
        for key in [
            "status",
            "person_name",
            "role",
            "bot_username",
            "deep_link",
            "qr_svg",
            "linked_contact",
            "error",
        ] {
            out.set_item(key, session.getattr(key)?)?;
        }
    }
    Ok(out)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(setup_contacts, m)?)?;
    m.add_function(wrap_pyfunction!(setup_bindings, m)?)?;
    m.add_function(wrap_pyfunction!(setup_link, m)?)?;
    m.add_function(wrap_pyfunction!(setup_magic_start, m)?)?;
    m.add_function(wrap_pyfunction!(setup_magic_update, m)?)?;
    m.add_function(wrap_pyfunction!(setup_magic_status, m)?)
}
