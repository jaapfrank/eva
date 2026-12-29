//! Mutate an already locked snapshot. Only the manager persists a successful mutation.
use super::*;
use pyo3::types::PyString;
use sha2::{Digest, Sha256};
mod grants;
mod spoken;

fn rows<'p>(state: &Map<'p>, key: &str) -> PyResult<Vec<Map<'p>>> {
    let raw = get(state, key)?;
    let mut list = vec![];
    if raw.is_truthy()? {
        for item in raw.try_iter()? {
            if let Ok(row) = item?.cast_into::<PyDict>() {
                list.push(row)
            }
        }
    }
    Ok(list)
}

#[pyfunction]
fn stage_conjure(state: &Map, kind: &str, ts: &str, expires: &str, limit: usize) -> PyResult<()> {
    let mut cards = vec![dict!(state.py(), card_kind = kind, conjured_at = ts, expires_at = expires)];
    for c in rows(state, "conjured_cards")? {
        if cards.len() >= limit {
            break;
        }
        if !get(&c, "card_kind")?.eq(kind)? {
            cards.push(c)
        }
    }
    state.set_item("conjured_cards", cards)?;
    state.set_item("active_card_focus", kind)
}

#[pyfunction]
fn stage_dismiss(state: &Map, target: &str, allow_private: bool, private: &Obj) -> PyResult<Vec<String>> {
    let all = matches!(target, "" | "all" | "*");
    if !all && !allow_private && private.contains(target)? {
        return Err(PyPermissionError::new_err("Privé-gezinskaart kan niet vanaf een gedeeld scherm worden gesloten"));
    }
    let mut kept = vec![];
    let mut kinds = vec![];
    for card in rows(state, "conjured_cards")? {
        let kind = get(&card, "card_kind")?;
        if if all { !allow_private && private.contains(&kind)? } else { !kind.eq(target)? } {
            kinds.push(card.as_any().get_item("card_kind")?.str()?.extract::<String>()?);
            kept.push(card)
        }
    }
    if all {
        let mut spots = vec![];
        if !allow_private {
            for c in rows(state, "spotlights")? {
                if get(&c, "privacy_level")?.eq(PRIVATE)? {
                    spots.push(c)
                }
            }
        }
        state.set_item("spotlights", spots)?;
    }
    if all || get(state, "active_card_focus")?.eq(target)? {
        state.set_item("active_card_focus", kinds.first().map_or("none", String::as_str))?;
    }
    state.set_item("conjured_cards", kept)?;
    Ok(kinds)
}

#[pyfunction]
fn stage_hide_spotlight(state: &Map, id: &str, allow_private: bool) -> PyResult<()> {
    let mut kept = vec![];
    for c in rows(state, "spotlights")? {
        if !get(&c, "card_id")?.eq(id)? {
            kept.push(c)
        } else if !allow_private && get(&c, "privacy_level")?.eq(PRIVATE)? {
            return Err(PyPermissionError::new_err(
                "Privé-gezinskaart kan niet vanaf een gedeeld of afgeschermd scherm worden gesloten",
            ));
        }
    }
    state.set_item("spotlights", kept)
}

fn clean(s: &str, limit: usize) -> String {
    s.split_whitespace().collect::<Vec<_>>().join(" ").chars().take(limit).collect()
}
fn key(row: &Map, k: &str) -> PyResult<String> {
    let x = get(row, k)?;
    if x.is_truthy()? {
        folded(&x)
    } else {
        Ok(String::new())
    }
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn stage_shopping_add<'p>(
    state: &Map<'p>,
    label: &str,
    quantity: &str,
    by: &str,
    ts: &str,
    now: &Obj<'p>,
    limit: usize,
    model: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = state.py();
    let norm = folded(&PyString::new(py, label))?;
    let qty = clean(quantity, 32);
    let by = clean(by, 48);
    let by = if by.is_empty() { "gezin" } else { by.as_str() };
    let mut items = rows(state, "shopping_list")?;
    let mut oldest_checked = None;
    for (i, item) in items.iter().enumerate() {
        if key(item, "label")? == norm {
            item.set_item("checked", false)?;
            if !qty.is_empty() {
                item.set_item("quantity", &qty)?
            }
            item.set_item("added_by", by)?;
            item.set_item("updated_at", ts)?;
            let validated = model.call_method1("model_validate", (item,))?;
            state.set_item("shopping_list", items)?;
            return Ok(validated);
        }
        if oldest_checked.is_none() && truth(item, "checked")? {
            oldest_checked = Some(i)
        }
    }
    if items.len() >= limit && !items.is_empty() {
        items.remove(oldest_checked.unwrap_or(0));
    }
    let timestamp = now.call_method0("timestamp")?.str()?;
    let bytes = Sha256::digest(format!("{norm}:{timestamp}").as_bytes());
    let hash = bytes.iter().take(5).map(|x| format!("{x:02x}")).collect::<String>();
    let record = dict!(
        py,
        item_id = format!("shop_{hash}"),
        label = label,
        quantity = qty,
        checked = false,
        added_by = by,
        updated_at = ts
    );
    let item = model.call((), Some(&record))?;
    items.push(as_json(&item)?.cast_into::<PyDict>()?);
    state.set_item("shopping_list", items)?;
    Ok(item)
}

#[pyfunction]
fn stage_shopping_edit<'p>(state: &Map<'p>, target: &str, action: &str, ts: &str, model: &Obj<'p>) -> PyResult<Vec<Map<'p>>> {
    let needle = folded(&PyString::new(state.py(), target.trim()))?;
    let clear = action == "clear_checked";
    if !clear && needle.is_empty() {
        return Err(PyValueError::new_err("Kies een boodschap om bij te werken"));
    }
    let mut matched = false;
    let mut kept = vec![];
    for item in rows(state, "shopping_list")? {
        if clear {
            if !truth(&item, "checked")? {
                kept.push(item)
            }
        } else if key(&item, "item_id")? == needle || key(&item, "label")? == needle {
            matched = true;
            if action == "toggle" {
                item.set_item("checked", !truth(&item, "checked")?)?;
                item.set_item("updated_at", ts)?;
                kept.push(as_json(&model.call_method1("model_validate", (item,))?)?.cast_into::<PyDict>()?);
            }
        } else {
            kept.push(item)
        }
    }
    if !clear && !matched {
        return Err(PyValueError::new_err("Boodschap niet gevonden op de lijst"));
    }
    state.set_item("shopping_list", &kept)?;
    Ok(kept)
}

#[pyfunction]
fn stage_animation<'p>(
    py: Python<'p>,
    id: &str,
    effect: &str,
    label: &str,
    privacy: &str,
    ts: &str,
    expires: &str,
) -> PyResult<Map<'p>> {
    let e = match effect {
        SHOW | "celebration" | CINEMA | "pulse_energy" | "wave_greeting" => effect,
        _ => SHOW,
    };
    Ok(dict!(
        py,
        animation_id = id,
        effect = e,
        label_nl = clean(label, 96),
        privacy_level = privacy,
        created_at = ts,
        expires_at = expires
    ))
}

#[pyfunction]
fn stage_theme(value: &str) -> &str {
    actions::theme(value).unwrap_or("spotlight")
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(stage_conjure, m)?)?;
    m.add_function(wrap_pyfunction!(stage_dismiss, m)?)?;
    m.add_function(wrap_pyfunction!(stage_hide_spotlight, m)?)?;
    m.add_function(wrap_pyfunction!(stage_shopping_add, m)?)?;
    m.add_function(wrap_pyfunction!(stage_shopping_edit, m)?)?;
    m.add_function(wrap_pyfunction!(stage_animation, m)?)?;
    m.add_function(wrap_pyfunction!(stage_theme, m)?)?;
    grants::register(m)?;
    spoken::register(m)
}
