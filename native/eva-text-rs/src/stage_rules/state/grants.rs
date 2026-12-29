//! Never include the stored token digest in a grant returned to a client.
use super::*;

fn permissions(form: &str, private: bool, voice: bool) -> (bool, bool) {
    let private = private && form != "tv_cast";
    (private, voice && form == "pocket" && private)
}

fn summary<'p>(g: &Map<'p>, model: &Obj<'p>) -> PyResult<Obj<'p>> {
    let d = PyDict::new(g.py());
    for k in ["grant_id", "label", "room_id", "created_at", "expires_at"] {
        d.set_item(k, g.as_any().get_item(k)?.str()?)?
    }
    for k in ["form_factor", "status"] {
        d.set_item(k, g.as_any().get_item(k)?)?
    }
    for k in ["allow_private_cards_when_alone", "allow_owner_voice"] {
        d.set_item(k, truth(g, k)?)?
    }
    as_json(&model.call((), Some(&d))?)
}

#[pyfunction]
fn stage_grants<'p>(state: &Map<'p>, limit: usize, model: &Obj<'p>) -> PyResult<Vec<Obj<'p>>> {
    let data = get(state, "device_grants")?;
    let mut visible = vec![];
    if data.is_truthy()? {
        for item in data.try_iter()?.take(limit) {
            if let Ok(g) = item?.cast::<PyDict>() {
                visible.push(summary(g, model)?)
            }
        }
    }
    Ok(visible)
}

#[pyfunction]
fn stage_pair<'p>(state: &Map<'p>, record: &Map<'p>, limit: usize, model: &Obj<'p>) -> PyResult<Obj<'p>> {
    let form = text(record, "form_factor", "")?;
    let (private, voice) =
        permissions(&form, truth(record, "allow_private_cards_when_alone")?, truth(record, "allow_owner_voice")?);
    record.set_item("allow_private_cards_when_alone", private)?;
    record.set_item("allow_owner_voice", voice)?;
    let mut grants = rows(state, "device_grants")?;
    let mut active = 0;
    for g in &grants {
        if !get(g, "status")?.eq("active")? {
            continue;
        }
        if form == "tv_cast" && get(g, "form_factor")?.eq("tv_cast")? && get(g, "label")?.eq(get(record, "label")?)? {
            g.set_item("status", "revoked")?;
        } else {
            active += 1
        }
    }
    if active >= limit {
        return Err(PyValueError::new_err(format!("Maximaal {limit} actieve schermkoppelingen toegestaan")));
    }
    grants.insert(0, record.clone());
    grants.truncate(limit.saturating_mul(2));
    state.set_item("device_grants", grants)?;
    summary(record, model)
}

#[pyfunction]
fn stage_authenticate<'p>(state: &Map<'p>, candidate: &str, compare: &Obj<'p>) -> PyResult<Option<Map<'p>>> {
    for g in rows(state, "device_grants")? {
        if !get(&g, "status")?.eq("active")? || !compare.call1((text(&g, "token_sha256", "")?, candidate))?.is_truthy()? {
            continue;
        }
        let form = get(&g, "form_factor")?;
        let (private, voice) = permissions(
            form.extract::<&str>().unwrap_or_default(),
            truth(&g, "allow_private_cards_when_alone")?,
            truth(&g, "allow_owner_voice")?,
        );
        let out = dict!(state.py(), form_factor = form, allow_private_cards_when_alone = private, allow_owner_voice = voice);
        for k in ["grant_id", "label", "room_id", "expires_at"] {
            out.set_item(k, g.as_any().get_item(k)?)?
        }
        return Ok(Some(out));
    }
    Ok(None)
}

#[pyfunction]
fn stage_grant_edit<'p>(state: &Map<'p>, id: &str, model: &Obj<'p>, voice: Option<bool>) -> PyResult<Option<Obj<'p>>> {
    let mut revoked = false;
    for g in rows(state, "device_grants")? {
        if !get(&g, "grant_id")?.eq(id)? {
            continue;
        }
        if let Some(on) = voice {
            if !get(&g, "status")?.eq("active")? {
                break;
            }
            if !get(&g, "form_factor")?.eq("pocket")? || !truth(&g, "allow_private_cards_when_alone")? {
                return Err(PyValueError::new_err(
                    "Live eigenaarsspraak kan alleen op een privé Eva Pocket-koppeling worden ingesteld",
                ));
            }
            g.set_item("allow_owner_voice", on)?;
            return Ok(Some(summary(&g, model)?));
        }
        g.set_item("status", "revoked")?;
        revoked = true;
    }
    if revoked {
        Ok(None)
    } else {
        Err(PyValueError::new_err(if voice.is_some() {
            "Actieve schermkoppeling niet gevonden"
        } else {
            "Schermkoppeling niet gevonden"
        }))
    }
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(stage_grants, m)?)?;
    m.add_function(wrap_pyfunction!(stage_pair, m)?)?;
    m.add_function(wrap_pyfunction!(stage_authenticate, m)?)?;
    m.add_function(wrap_pyfunction!(stage_grant_edit, m)?)
}
