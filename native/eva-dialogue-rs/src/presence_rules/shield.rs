//! All transitions run under the existing presence mutex. Visitor and voice
//! stores are read outside it; the final projection rechecks the shield.
use super::*;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(presence_visual, m)?)?;
    m.add_function(wrap_pyfunction!(presence_voice, m)?)?;
    m.add_function(wrap_pyfunction!(presence_shield, m)?)?;
    m.add_function(wrap_pyfunction!(presence_snapshot, m)?)?;
    m.add_function(wrap_pyfunction!(presence_classify, m)?)
}
const MANUAL: &str = "_manual_shield_lock";
const REASON: &str = "_shield_reason";
const UNTIL: &str = "_shield_until";
const GAZE: &str = "_gaze_engaged_until";
const CANDIDATE: &str = "_last_household_candidate";
const SEEN: &str = "_last_household_seen_at";
const VOICE: &str = "unknown_voice_present";
const OWNER: &str = "manual_owner_lock";

fn until<'p>(ts: &Obj<'p>, seconds: f64) -> PyResult<Obj<'p>> {
    let delta = ts.py().import("datetime")?.getattr("timedelta")?.call1((0, seconds))?;
    ts.call_method1("__add__", (delta,))
}
fn active(state: &Obj<'_>, k: &str, ts: &Obj<'_>) -> PyResult<bool> {
    let end = state.getattr(k)?;
    Ok(!end.is_none() && ts.lt(&end)?)
}
fn clear(state: &Obj<'_>) -> PyResult<()> {
    state.setattr(UNTIL, state.py().None())?;
    state.setattr(REASON, "")
}
fn remember(state: &Obj<'_>, candidate: &Obj<'_>, ts: &Obj<'_>) -> PyResult<()> {
    state.setattr(CANDIDATE, candidate)?;
    state.setattr(SEEN, ts)
}
fn identifier(value: &str, source: bool) -> String {
    let limit = if source { 72 } else { 40 };
    let mut out = String::with_capacity(limit);
    let mut gap = false;
    let normalized = if source { value.to_ascii_lowercase() } else { value.to_lowercase() };
    for c in normalized.chars() {
        if !(c.is_ascii_alphanumeric() || matches!(c, '_' | '-') || (source && matches!(c, '.' | ':'))) {
            gap = true;
            continue;
        }
        if gap && !out.is_empty() {
            out.push('_');
        }
        gap = false;
        if c != '_' || !out.is_empty() {
            out.push(c);
        }
    }
    out.truncate(out.trim_end_matches('_').len().min(limit));
    if source && (out.len() < 2 || !out.as_bytes()[0].is_ascii_alphanumeric()) {
        "camera.stage".to_owned()
    } else if out.is_empty() {
        "algemeen".to_owned()
    } else {
        out
    }
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn presence_visual<'p>(
    state: &Obj<'p>,
    faces: &Obj<'p>,
    source: &str,
    room: &str,
    ts: &Obj<'p>,
    stamp: &str,
    status: &Obj<'p>,
    evidence: &str,
    hold: f64,
) -> PyResult<Obj<'p>> {
    let result = state.getattr("_tracklets")?.call_method1(
        "observe",
        (
            faces,
            identifier(source, true),
            identifier(room, false),
            ts.call_method0("timestamp")?,
            stamp,
            status,
            evidence,
        ),
    )?;
    let reason = result.get_item(0)?;
    let candidate = result.get_item(1)?;
    if result.get_item(2)?.is_truthy()? {
        state.setattr(GAZE, until(ts, 8.)?)?;
    }
    if reason.is_truthy()? {
        state.setattr(UNTIL, until(ts, hold)?)?;
        state.setattr(REASON, reason)?;
    } else if !candidate.is_none() {
        remember(state, &candidate, ts)?;
    }
    result.get_item(3)
}

#[pyfunction]
fn presence_voice(
    state: &Obj<'_>,
    observation: &Obj<'_>,
    ts: &Obj<'_>,
    evidence: &str,
    hold: f64,
) -> PyResult<()> {
    let py = state.py();
    let status = text(observation, "status")?;
    if matches!(status.as_str(), "unverified" | "unknown_voice") {
        state.setattr(CANDIDATE, py.None())?;
        state.setattr(SEEN, py.None())?;
    }
    match status.as_str() {
        "unknown_voice" => {
            let current = state.getattr(UNTIL)?;
            let expiry = until(ts, hold)?;
            let reason = state.getattr(REASON)?.extract::<String>()?;
            let visual = !current.is_none() && ts.lt(&current)? && !matches!(reason.as_str(), "" | VOICE);
            if current.is_none() || current.lt(&expiry)? {
                state.setattr(UNTIL, expiry)?;
            }
            if !visual {
                state.setattr(REASON, VOICE)?;
            }
        }
        "household_voice_candidate" => {
            let item = PyDict::new(py);
            for k in ["member_id", "display_name", "similarity_ppm", "margin_ppm"] {
                item.set_item(k, observation.get_item(k)?)?;
            }
            item.set_item("evidence_kind", evidence)?;
            remember(state, item.as_any(), ts)?;
            // A recognized voice only cancels an automatic voice-only alarm.
            if !state.getattr(MANUAL)?.is_truthy()? && state.getattr(REASON)?.eq(VOICE)? {
                clear(state)?;
            }
        }
        _ => (),
    }
    Ok(())
}
#[pyfunction]
fn presence_shield(state: &Obj<'_>, ts: &Obj<'_>, manual: Option<bool>) -> PyResult<(bool, String)> {
    if let Some(locked) = manual {
        state.setattr(MANUAL, locked)?;
        if locked {
            state.setattr(REASON, OWNER)?;
        } else {
            clear(state)?;
        }
    }
    if state.getattr(MANUAL)?.is_truthy()? {
        return Ok((true, OWNER.to_owned()));
    }
    if active(state, UNTIL, ts)? {
        let reason = state.getattr(REASON)?.extract::<String>()?;
        return Ok((true, if reason.is_empty() { "bystander_present".to_owned() } else { reason }));
    }
    Ok((false, String::new()))
}
#[pyfunction]
fn presence_snapshot<'p>(
    state: &Obj<'p>,
    ts: &Obj<'p>,
    stamp: &str,
    summary: &Obj<'p>,
    visitors: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = state.py();
    let (shield, reason) = presence_shield(state, ts, None)?;
    let tracks = state.getattr("_tracklets")?.call_method1("prune", (ts.call_method0("timestamp")?,))?;
    let gaze = !shield && active(state, GAZE, ts)?;
    let mut candidate = None;
    if !shield {
        let last = state.getattr(SEEN)?;
        let item = state.getattr(CANDIDATE)?;
        if !last.is_none() && !item.is_none() {
            let age =
                ts.call_method1("__sub__", (last,))?.call_method0("total_seconds")?.extract::<f64>()?;
            if (0.0..=90.0).contains(&age) {
                candidate = Some(item.cast::<PyDict>()?.copy()?);
            }
        }
    }
    let visible = if shield { PyList::empty(py).into_any() } else { visitors.clone() };
    Ok(record!(py,"contract"=>"EvaBiometricPresenceState/v1","observed_at"=>stamp,
        "privacy_shield_active"=>shield,"privacy_shield_reason"=>reason,"gaze_to_talk_active"=>gaze,
        "chat_interrupt_policy"=>"never_spam_unknown_visitors","active_tracklets"=>tracks,
        "household_candidate"=>candidate,"speaker_biometrics"=>summary,"visitors_review"=>visible))
}

#[pyfunction]
fn presence_classify<'p>(
    rows: &Obj<'p>,
    visitor: &str,
    classification: &Obj<'p>,
    note: &str,
    model: &Obj<'p>,
) -> PyResult<Vec<Obj<'p>>> {
    let py = rows.py();
    let label: String = note.split_whitespace().collect::<Vec<_>>().join(" ").chars().take(160).collect();
    let kwargs = PyDict::new(py);
    kwargs.set_item("mode", "json")?;
    let mut found = false;
    let mut out = Vec::new();
    for row in rows.try_iter()? {
        let row = row?;
        if get(&row, "visitor_id")?.eq(visitor)? {
            let updated = row.cast::<PyDict>()?.copy()?;
            updated.set_item("classification", classification)?;
            updated.set_item("note_nl", &label)?;
            let checked = model.call_method1("model_validate", (updated,))?;
            out.push(checked.call_method("model_dump", (), Some(&kwargs))?);
            found = true;
        } else {
            out.push(row);
        }
    }
    if !found {
        return Err(invalid("Bezoekerskaartje niet gevonden"));
    }
    Ok(out)
}
