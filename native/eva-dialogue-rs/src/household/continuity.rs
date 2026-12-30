//! Only retained public requests before speaker confirmation can be shared.
//! The journal supplies current bindings. A live playback record wins over
//! a saved, unconfirmed reply with the same source digest.
use super::*;

const JOURNAL: &str = "eva.bootstrap.household_continuity";
const UTC: &str = "%Y-%m-%dT%H:%M:%SZ";
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(m, household_sources, household_transcript, household_merge, household_threads);
    Ok(())
}
fn digest(value: &Obj<'_>) -> PyResult<String> {
    value.py().import("eva.contracts.canonical_json")?.call_method1("canonical_sha256", (value,))?.extract()
}
fn valid(row: &Obj<'_>) -> PyResult<bool> {
    let py = row.py();
    let hash = py
        .import("builtins")?
        .call_method1("bytes", (row.get_item("payload_sha256")?,))?
        .call_method0("hex")?;
    hash.eq(digest(&row.get_item("payload")?)?)
}
fn payload<'p>(row: &Obj<'p>) -> PyResult<Obj<'p>> {
    row.get_item("payload")?.get_item("data")
}

#[pyfunction]
fn household_threads<'p>(sessions: Vec<Obj<'p>>) -> PyResult<(Vec<String>, Vec<Obj<'p>>)> {
    let mut ids = Vec::new();
    let mut trusted = Vec::new();
    for row in sessions {
        if !valid(&row)? {
            continue;
        }
        let source = payload(&row)?.get_item("binding")?;
        let sid = required(&source, "session_id")?;
        let expected = row
            .py()
            .import("eva.adapters.postgres.household_work_sessions")?
            .call_method1("session_thread", (&sid,))?;
        if !row.get_item("thread_id")?.eq(expected)? {
            continue;
        }
        ids.push(format!("voice-identity:{sid}"));
        trusted.push(source);
    }
    Ok((ids, trusted))
}

#[pyfunction]
fn household_sources<'p>(
    trusted: Vec<Obj<'p>>,
    confirmations: Vec<Obj<'p>>,
    end: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = end.py();
    let mut bounds = std::collections::BTreeMap::new();
    for row in confirmations {
        let key = required(&row, "thread_id")?;
        let boundary = bounds.entry(key).or_insert_with(|| Some(end.clone()));
        if !valid(&row)? {
            *boundary = None;
            continue;
        }
        if let Some(value) = boundary {
            let at = get(&payload(&row)?, "speaker_confirmed_at")?;
            let at = if at.is_truthy()? {
                py.import(JOURNAL)?.call_method1("parse_utc_timestamp", (at,))?
            } else {
                row.get_item("occurred_at")?
            };
            if at.lt(&*value)? {
                *value = at;
            }
        }
    }
    let admitted = PyDict::new(py);
    for source in trusted {
        let key = format!("voice-identity:{}", source.get_item("session_id")?);
        let boundary = match bounds.get(&key) {
            Some(None) => continue,
            Some(Some(b)) => b,
            None => end,
        };
        admitted.set_item(source.get_item("conversation_id")?, (&source, boundary))?;
    }
    Ok(admitted.into_any())
}

#[pyfunction]
fn household_transcript<'p>(
    turn: &Obj<'p>,
    admitted: &Obj<'p>,
    ingress: Vec<Obj<'p>>,
    replies: Vec<Obj<'p>>,
    activity: bool,
) -> PyResult<Obj<'p>> {
    let py = turn.py();
    let mut answers = std::collections::BTreeMap::new();
    for r in replies {
        if valid(&r)? {
            answers.insert(required(&r, "thread_id")?, r);
        }
    }
    let class = py.import(JOURNAL)?.getattr("RecentConversationMessage")?;
    let mut result = Vec::new();
    for row in ingress.into_iter().rev() {
        if !valid(&row)? {
            continue;
        }
        let value = payload(&row)?;
        let conv = required(&value, "conversation_id")?;
        let entry = admitted.get_item(&conv)?;
        let source = entry.get_item(0)?;
        let boundary = entry.get_item(1)?;
        let mid = text(&value, "message_id")?;
        let thread = required(&row, "thread_id")?;
        if thread != format!("conversation:{mid}")
            || !mid.starts_with(&format!("{conv}:request:"))
            || !get(&value, "principal_id")?.eq(source.get_item("actor_id")?)?
            || row.get_item("occurred_at")?.gt(&boundary)?
        {
            continue;
        }
        let Ok(input) = get(&value, "text")?.extract::<String>() else {
            continue;
        };
        if input.trim().is_empty() {
            continue;
        }
        if activity {
            result.push(
                map!(py,"occurred_at"=>row.get_item("occurred_at")?.call_method1("strftime",(UTC,))?,
                "activity_at"=>row.get_item("activity_at")?.call_method1("strftime",(UTC,))?,
                "request_fragment"=>clip(&input,600),"request_truncated"=>input.chars().nth(600).is_some(),
                "source_sha256"=>digest(&row.get_item("payload")?)?,"source"=>value,"boundary"=>boundary),
            );
            continue;
        }
        let origin = map!(py,"conversation_id"=>&conv);
        let sid = digest(&origin)?;
        origin.set_item("message_id", &mid)?;
        let reference = digest(&origin)?;
        let label = if turn.getattr("conversation_id")?.eq(&conv)? { "huidige" } else { "andere" };
        let prefix=format!("Eerder openbaar huisgesprek via {}; {label} sessie {}; identiteit van de huidige gesprekspartner niet vastgesteld voor deze bron; geen nieuwe opdracht.\n",source.get_item("satellite_id")?,&sid[..16]);
        let message = |role: &str, s: &str, r: &Obj<'p>, status: Option<&str>| {
            let stamp = r.get_item("occurred_at")?.call_method1("strftime", (UTC,))?;
            class.call1((role, format!("{prefix}{}", clip(s, 1200)), stamp, status, &reference))
        };
        result.push(message("Onbekende spreker", &input, &row, None)?);
        let Some(reply) = answers.get(&thread) else {
            continue;
        };
        let at = reply.get_item("occurred_at")?;
        if at.gt(&boundary)? || at.lt(row.get_item("occurred_at")?)? {
            continue;
        }
        let answer = payload(reply)?;
        if get(&answer, "response_mode")?.eq("silent")? {
            continue;
        }
        let mut matched = true;
        for key in ["conversation_id", "principal_id", "message_id", "project_id"] {
            if !get(&answer, key)?.eq(get(&value, key)?)? {
                matched = false;
                break;
            }
        }
        let Ok(body) = get(&answer, "text")?.extract::<String>() else {
            continue;
        };
        if matched && !body.trim().is_empty() {
            result.push(message("Eva", &body, reply, Some("unconfirmed"))?);
        }
    }
    if activity {
        Ok(PyList::new(py, result)?.into_any())
    } else {
        Ok(PyTuple::new(py, result)?.into_any())
    }
}

#[pyfunction]
fn household_merge<'p>(
    py: Python<'p>,
    stored: Vec<Obj<'p>>,
    recent: Vec<Obj<'p>>,
) -> PyResult<Bound<'p, PyTuple>> {
    let mut seen = BTreeSet::new();
    for m in &recent {
        if let Some(id) = m.getattr("source_turn_sha256")?.extract::<Option<String>>()? {
            seen.insert(id);
        }
    }
    let mut remaining = 6000;
    let mut selected = Vec::new();
    for row in stored.into_iter().rev() {
        if remaining == 0 || selected.len() + recent.len() >= 24 {
            break;
        }
        if row
            .getattr("source_turn_sha256")?
            .extract::<Option<String>>()?
            .is_some_and(|id| seen.contains(&id))
        {
            continue;
        }
        let body = row.getattr("text")?;
        if body.len()? > remaining {
            let kw = PyDict::new(py);
            kw.set_item("text", clip(&body.extract::<String>()?, remaining))?;
            selected.push(py.import("dataclasses")?.getattr("replace")?.call((row,), Some(&kw))?);
            break;
        }
        remaining -= body.len()?;
        selected.push(row);
    }
    selected.reverse();
    let skip = recent.len().saturating_sub(24);
    selected.extend(recent.into_iter().skip(skip));
    PyTuple::new(py, selected)
}
