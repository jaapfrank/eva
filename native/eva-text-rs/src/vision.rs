//! Stage projections operate on the loaded store. The host owns the file lock,
//! clock, viewer authorization, validation and the atomic write.
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyInt, PyList};
use std::collections::HashSet;

type Row<'p> = Bound<'p, PyDict>;
type Obj<'p> = Bound<'p, PyAny>;

fn field<'p>(row: &Row<'p>, key: &str) -> PyResult<Obj<'p>> {
    Ok(row.get_item(key)?.unwrap_or_else(|| row.py().None().into_bound(row.py())))
}

fn text(row: &Row<'_>, key: &str) -> PyResult<String> {
    let v = field(row, key)?;
    if v.is_truthy()? { v.str()?.extract() } else { Ok(String::new()) }
}

fn sequence<'p>(row: &Row<'p>, key: &str) -> PyResult<Obj<'p>> {
    let v = field(row, key)?;
    Ok(if v.is_truthy()? { v } else { PyList::empty(row.py()).into_any() })
}

// Retain the host's exact UTC-offset parser. Malformed expiration dates are
// expired, not permanent cards or grants.
#[pyfunction]
fn expire_stage(store: &Row<'_>, now: &Obj<'_>, parse: &Obj<'_>, valid: &Obj<'_>) -> PyResult<bool> {
    let fresh = |row: &Row<'_>| -> PyResult<bool> {
        parse.call1((row.as_any().get_item("expires_at")?.str()?,))?.gt(now)
    };
    let mut dirty = false;
    let mut seen = HashSet::new();
    for key in ["spotlights", "conjured_cards"] {
        let kept = PyList::empty(store.py());
        for item in sequence(store, key)?.try_iter()? {
            let item = item?;
            let Ok(row) = item.cast::<PyDict>() else { continue };
            if !fresh(row).unwrap_or(false) {
                dirty = true;
                continue;
            }
            if key == "conjured_cards" {
                let kind = text(row, "card_kind")?;
                if !valid.contains(&kind)? || !seen.insert(kind) {
                    dirty = true;
                    continue;
                }
            }
            kept.append(row)?;
        }
        store.set_item(key, kept)?;
    }
    for key in ["live_utterance", "stage_animation"] {
        let v = field(store, key)?;
        if !v.is_none() && !v.cast::<PyDict>().is_ok_and(|r| fresh(r).unwrap_or(false)) {
            store.set_item(key, store.py().None())?;
            dirty = true;
        }
    }
    for item in sequence(store, "device_grants")?.try_iter()? {
        let item = item?;
        let Ok(grant) = item.cast::<PyDict>() else { continue };
        if field(grant, "status")?.eq("active")? && !fresh(grant).unwrap_or(false) {
            grant.set_item("status", "expired")?;
            dirty = true;
        }
    }
    Ok(dirty)
}

#[pyfunction]
fn stage_cards<'p>(store: &Row<'p>, private: bool, valid: &Obj<'p>, restricted: &Obj<'p>)
    -> PyResult<(Bound<'p, PyList>, Vec<String>, Option<Row<'p>>, Option<Row<'p>>, usize)> {
    let visible = |row: &Row<'p>| -> PyResult<bool> {
        Ok(private || !field(row, "privacy_level")?.eq("private_household")?)
    };
    let mut hidden = 0;
    let spots = PyList::empty(store.py());
    for item in sequence(store, "spotlights")?.try_iter()? {
        let item = item?;
        let Ok(row) = item.cast::<PyDict>() else { continue };
        if visible(row)? { spots.append(row)?; } else { hidden += 1; }
    }
    let mut cards = Vec::new();
    for item in sequence(store, "conjured_cards")?.try_iter()? {
        let item = item?;
        let Ok(row) = item.cast::<PyDict>() else { continue };
        let kind = text(row, "card_kind")?;
        if valid.contains(&kind)? && (private || !restricted.contains(&kind)?)
            && (kind != "custom_spotlight" || !spots.is_empty()) {
            cards.push(kind);
        }
    }
    if !spots.is_empty() && !cards.iter().any(|k| k == "custom_spotlight") {
        cards.insert(0, "custom_spotlight".to_owned());
    }
    let overlay = |key| -> PyResult<Option<Row<'p>>> {
        let Ok(row) = field(store, key)?.cast_into::<PyDict>() else { return Ok(None) };
        Ok(visible(&row)?.then_some(row))
    };
    let utterance = if let Some(row) = overlay("live_utterance")? {
        let safe = PyDict::new(store.py());
        for key in ["utterance_id", "speaker_text", "eva_text", "created_at"] {
            safe.set_item(key, text(&row, key)?)?;
        }
        Some(safe)
    } else { None };
    Ok((spots, cards, utterance, overlay("stage_animation")?, hidden))
}

#[pyfunction]
fn stage_home<'p>(status: &Row<'p>, owner: bool) -> PyResult<(Vec<Row<'p>>, Vec<Row<'p>>)> {
    let mut rooms = Vec::new();
    let mut cast = Vec::new();
    let mut source = field(status, "rooms")?;
    if !source.is_truthy()? {
        let spatial = field(status, "spatial_presence")?;
        source = match spatial.cast::<PyDict>() {
            Ok(row) => sequence(row, "rooms")?,
            Err(_) => PyList::empty(status.py()).into_any(),
        };
    }
    for item in source.try_iter()?.take(8) {
        let item = item?;
        let Ok(row) = item.cast::<PyDict>() else { continue };
        let safe = PyDict::new(status.py());
        safe.set_item("room_id", row.call_method1("get", ("room_id", "algemeen"))?)?;
        for key in ["occupancy_probability", "motion_energy"] {
            safe.set_item(key, row.call_method1("get", (key, 0.0))?)?;
        }
        rooms.push(safe);
    }
    if !owner { return Ok((rooms, cast)); }
    for item in sequence(status, "devices")?.try_iter()? {
        let item = item?;
        let Ok(row) = item.cast::<PyDict>() else { continue };
        let mut port = field(row, "approved_port")?;
        if !port.is_truthy()? { port = field(row, "port")?; }
        let mut matched = (port.is_instance_of::<PyInt>() && port.eq(8009)?)
            || sequence(row, "open_ports")?.contains(8009)?
            || text(row, "kind")?.to_lowercase().contains("cast")
            || text(row, "protocol_family")?.to_lowercase().contains("cast");
        if !matched {
            for protocol in sequence(row, "protocols")?.try_iter()? {
                if protocol?.str()?.extract::<String>()?.to_lowercase().contains("cast") {
                    matched = true;
                    break;
                }
            }
        }
        if matched {
            let safe = PyDict::new(status.py());
            let mut label = field(row,"display_name")?;
            if !label.is_truthy()? { label = field(row,"label")?; }
            if !label.is_truthy()? { label = field(row,"device_id")?; }
            for key in ["device_id", "room_id", "consent_status"] {
                safe.set_item(key, field(row, key)?)?;
            }
            safe.set_item("label", label)?;
            cast.push(safe);
        }
    }
    Ok((rooms, cast))
}

// Rank by direct title and term matches. Keep at most three records, even
// for a large household index. Earlier entries win ties.
#[pyfunction]
fn camera_context<'p>(items: &Row<'p>, query: &str) -> PyResult<Vec<String>> {
    const STOP: &[&str] = &["het","een","van","voor","wat","waar","hoe","wie","kan","kun",
        "mijn","onze","ons","met","naar","over","even","eva","wil","heb","hebt","zijn",
        "niet","wel","ook","nog","dan"];
    let query = query.to_lowercase();
    let terms: Vec<_> = query.split(|c: char| !c.is_alphanumeric() && c != '_')
        .filter(|w| w.chars().count() >= 3 && !STOP.contains(w)).collect();
    let mut titles = Vec::new();
    let mut best: Vec<(usize,Row<'p>)> = Vec::with_capacity(3);
    for (_, value) in items.iter() {
        let Ok(row) = value.cast_into::<PyDict>() else { continue };
        let raw = text(&row, "title")?;
        let title = raw.trim_matches(super::space);
        if !title.is_empty() && titles.len() < 12 { titles.push(title.to_owned()); }
        if terms.is_empty() { continue; }
        let category = text(&row, "category")?;
        let category = if category.is_empty() { "huisinfo" } else { category.trim_matches(super::space) };
        let content = text(&row, "content")?;
        let hay = format!("{title} {category} {}", content.trim_matches(super::space)).to_lowercase();
        let mut score = terms.iter().filter(|w| hay.contains(**w)).count();
        if !title.is_empty() && query.contains(&title.to_lowercase()) { score += 4; }
        if score == 0 { continue; }
        let pos = best.partition_point(|(n,_)| *n >= score);
        if pos < 3 {
            if best.len() == 3 { best.pop(); }
            best.insert(pos, (score,row));
        }
    }
    if best.is_empty() && !titles.is_empty() {
        return Ok(vec![format!("Beschikbare items in Gezins-Kennisbank (direct opvraagbaar met `beheer_gezins_kennisbank`): {}", titles.join(", "))]);
    }
    best.into_iter().map(|(_,row)| {
        let category: String = row.call_method1("get", ("category","huisinfo"))?.str()?.extract()?;
        let title: String = field(&row, "title")?.str()?.extract()?;
        let content: String = text(&row, "content")?.chars().take(420).collect();
        Ok(format!("Gezins-Kennisbank ({category} · {title}): {content}"))
    }).collect()
}

pub(super) fn register(m: &Bound<'_,PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(camera_context, m)?)?;
    m.add_function(wrap_pyfunction!(expire_stage, m)?)?;
    m.add_function(wrap_pyfunction!(stage_cards, m)?)?;
    m.add_function(wrap_pyfunction!(stage_home, m)?)
}
