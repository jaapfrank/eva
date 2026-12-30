//! Select only still-visible alerts. Keep camera and messaging credentials
//! outside this layer. Avoid materializing the audio field when pruning clips.
use super::*;
use base64::{engine::general_purpose::STANDARD, Engine};
use pyo3::types::{PyBytes, PyList};
use serde::Deserialize;

#[derive(Deserialize)]
struct Deadline {
    expires_epoch: f64,
}
#[pyfunction]
fn clip_expired(wire: &[u8], now: f64) -> bool {
    serde_json::from_slice::<Deadline>(wire)
        .map_or(true, |d| !d.expires_epoch.is_finite() || d.expires_epoch <= now)
}
#[derive(Deserialize)]
struct Audio<'a> {
    audio_b64: &'a str,
    #[serde(default)]
    mime_type: Option<String>,
    expires_epoch: f64,
}
#[pyfunction]
fn read_voice_clip<'p>(py: Python<'p>, wire: &[u8], now: f64) -> Option<(Bound<'p, PyBytes>, String)> {
    let data: Audio = serde_json::from_slice(wire).ok()?;
    if data.expires_epoch <= now || data.audio_b64.is_empty() {
        return None;
    }
    let bytes = STANDARD.decode(data.audio_b64).ok()?;
    let mime = data.mime_type.filter(|s| !s.is_empty()).unwrap_or_else(|| "audio/mpeg".to_owned());
    Some((PyBytes::new(py, &bytes), mime))
}
#[pyfunction]
fn voice_clip_token(raw: &str) -> Option<String> {
    let s = raw.trim();
    let s = s.strip_suffix(".mp3").unwrap_or(s);
    let s = s.strip_suffix(".wav").unwrap_or(s);
    ((24..=48).contains(&s.len()) && s.bytes().all(|c| c.is_ascii_alphanumeric() || matches!(c, b'-' | b'_')))
        .then(|| s.to_owned())
}
fn prefix(s: &str, n: usize) -> String {
    s.chars().take(n).collect()
}
fn string(data: &Dict<'_>, k: &str) -> String {
    field(data, k)
        .filter(|v| v.is_truthy().unwrap_or(false))
        .and_then(|v| v.str().ok()?.extract().ok())
        .unwrap_or_default()
}
#[pyfunction]
fn voice_alert<'p>(id: &str, now: i64, fields: &Dict<'p>) -> PyResult<Dict<'p>> {
    let py = fields.py();
    let entry = PyDict::new(py);
    entry.set_item("id", id)?;
    entry.set_item("notification_id", id)?;
    entry.set_item("created_ms", now)?;
    entry.set_item("kind", text(fields, "kind"))?;
    entry.set_item("title", prefix(&text(fields, "title"), 120))?;
    entry.set_item("text", prefix(&text(fields, "text"), 600))?;
    entry.set_item("outcome", "succeeded")?;
    for (key, n) in [("principal_id", 64), ("topic_key", 120)] {
        if flag(fields, key) {
            entry.set_item(key, prefix(string(fields, key).trim(), n))?;
        }
    }
    if let Some(tier) = field(fields, "tier") {
        entry.set_item("tier", py.get_type::<pyo3::types::PyInt>().call1((tier,))?)?;
    }
    for key in ["wait_until_greeted", "chime", "open_followup_mic"] {
        if flag(fields, key) {
            entry.set_item(key, true)?;
        }
    }
    if let Some(actions) = field(fields, "actions").filter(|v| v.is_truthy().unwrap_or(false)) {
        let items = PyList::empty(py);
        for item in actions.try_iter()? {
            let Ok(row) = item?.cast_into::<PyDict>() else {
                continue;
            };
            if !flag(&row, "action") || !flag(&row, "label") {
                continue;
            }
            let out = PyDict::new(py);
            out.set_item("action", string(&row, "action"))?;
            out.set_item("label", string(&row, "label"))?;
            items.append(out)?;
            if items.len() == 4 {
                break;
            }
        }
        entry.set_item("actions", items)?;
    }
    Ok(entry)
}

#[pyfunction]
fn voice_alerts<'p>(
    data: &Bound<'p, PyAny>,
    since: i64,
    now: i64,
    guest: bool,
    internal: bool,
) -> PyResult<Bound<'p, PyList>> {
    let out = PyList::empty(data.py());
    let values = if let Ok(map) = data.cast::<PyDict>() { field(map, "items") } else { Some(data.clone()) };
    let Some(rows) = values.and_then(|v| v.cast_into::<PyList>().ok()) else {
        return Ok(out);
    };
    let mut selected = Vec::new();
    for row in rows.iter().rev() {
        let Ok(item) = row.cast_into::<PyDict>() else {
            continue;
        };
        let kind = text(&item, "kind");
        if guest
            && kind != "safety_override"
            && !field(&item, "tier").is_some_and(|v| v.eq(4).unwrap_or(false))
        {
            continue;
        }
        let floor = if since > 0 && matches!(kind.as_str(), "escalation_card" | "safety_override") {
            since.min(now.saturating_sub(1800000))
        } else {
            since
        };
        let stamp = if flag(&item, "created_ms") {
            data.py()
                .get_type::<pyo3::types::PyInt>()
                .call1((field(&item, "created_ms"),))?
                .extract::<i64>()?
        } else {
            0
        };
        if stamp < floor {
            continue;
        }
        let projection = item.copy()?;
        if !internal && projection.contains("principal_id")? {
            projection.del_item("principal_id")?;
        }
        selected.push(projection);
        if selected.len() == 24 {
            break;
        }
    }
    for entry in selected.into_iter().rev() {
        out.append(entry)?;
    }
    Ok(out)
}

#[pyfunction]
fn replace_alert<'p>(
    items: &Bound<'p, PyList>,
    id: &str,
    entry: Option<&Dict<'p>>,
) -> PyResult<Bound<'p, PyList>> {
    let out = PyList::empty(items.py());
    let mut kept = Vec::new();
    for item in items.iter().rev() {
        let row = item.cast::<PyDict>()?;
        let key = if flag(row, "notification_id") { "notification_id" } else { "id" };
        if string(row, key) != id {
            kept.push(item);
        }
        if kept.len() == if entry.is_some() { 23 } else { 24 } {
            break;
        }
    }
    for row in kept.into_iter().rev() {
        out.append(row)?;
    }
    if let Some(row) = entry {
        out.append(row)?;
    }
    Ok(out)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(voice_clip_token, m)?)?;
    m.add_function(wrap_pyfunction!(clip_expired, m)?)?;
    m.add_function(wrap_pyfunction!(read_voice_clip, m)?)?;
    m.add_function(wrap_pyfunction!(voice_alert, m)?)?;
    m.add_function(wrap_pyfunction!(voice_alerts, m)?)?;
    m.add_function(wrap_pyfunction!(replace_alert, m)?)?;
    Ok(())
}
