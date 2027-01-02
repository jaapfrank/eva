//! A family view is scoped to one authorized reader and one turn. The host
//! owns file, journal and feedback reads, and rechecks the binding after I/O.
use crate::Obj;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyList, PySlice, PyTuple};
use std::collections::HashSet;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(family_facts, m)?)?;
    m.add_function(wrap_pyfunction!(family_project_scope, m)?)?;
    m.add_function(wrap_pyfunction!(family_history, m)?)?;
    m.add_function(wrap_pyfunction!(family_topic, m)?)?;
    m.add_function(wrap_pyfunction!(family_review, m)?)?;
    m.add_function(wrap_pyfunction!(family_reminders, m)?)?;
    m.add_function(wrap_pyfunction!(family_reminder_receipt, m)?)
}

fn get<'p>(row: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    row.call_method1("get", (key,))
}

#[pyfunction]
fn family_facts<'p>(
    interests: &Obj<'p>, primary: &Obj<'p>, snapshots: &Obj<'p>,
) -> PyResult<Bound<'p, PyDict>> {
    let py = interests.py();
    let out = PyDict::new(py);
    if interests.is_truthy()? {
        out.set_item("interests", interests.get_item(PySlice::new(py, 0, 5, 1))?)?;
    }
    let others = PyList::empty(py);
    for row in snapshots.try_iter()? {
        let row = row?;
        if row.get_item("project_id")?.eq(primary)? {
            out.set_item("project", row)?;
        } else {
            others.append(row)?;
        }
    }
    if !others.is_empty() {
        out.set_item("projects", others)?;
    }
    Ok(out)
}

// A named source outranks a previous delivery. An ambiguous selection
// cannot fall back to a checkout, even when two revisions are identical.
#[pyfunction]
fn family_project_scope(
    facts: &Obj<'_>, key: &Obj<'_>, continuation: bool, recent: &Obj<'_>, delivered: &Obj<'_>,
) -> PyResult<&'static str> {
    // Delivery proves what was offered, not what a later "yes" refers to.
    // A competing question, reminder, or withdrawal breaks implicit linkage.
    if continuation {
        for row in recent.try_iter()? {
            let row = row?;
            if row.getattr("occurred_at")?.lt(delivered)? {
                continue;
            }
            let role = row.getattr("role")?;
            let text = row.getattr("text")?;
            let user = role.eq("Gebruiker")? || role.eq("user")?;
            if role.eq("Eva via persoonlijke herinnering")?
                || (!user && text.contains("?")?)
                || (user && crate::dispatch_rules::dispatch_feedback(&text)?.is_some())
            {
                return Ok("unavailable");
            }
        }
    }
    let primary = get(facts, "project")?;
    let others = get(facts, "projects")?;
    let count = if others.is_none() { 0 } else { others.len()? };
    let one = match (!primary.is_none(), count) {
        (true, 0) => primary,
        (false, 1) => others.get_item(0)?,
        (false, 0) if continuation && !key.is_none() => return Ok("resume"),
        _ => return Ok("unavailable"),
    };
    Ok(if one.get_item("project_id")?.eq(key)? { "selected" } else { "unavailable" })
}

// A validated project proposal can predate an intervening conversation.
// Reserve one place for it without moving it ahead of a newer correction.
#[pyfunction]
fn family_history<'p>(recent: &Obj<'p>, extra: &Obj<'p>, protect: bool) -> PyResult<Bound<'p, PyTuple>> {
    let when = extra.getattr("occurred_at")?;
    let text = extra.getattr("text")?;
    let mut rows = Vec::new();
    let mut seen = false;
    for row in recent.try_iter()? {
        let row = row?;
        let stamp = row.getattr("occurred_at")?;
        let same = stamp.eq(&when)? && row.getattr("text")?.eq(&text)?;
        seen |= same;
        rows.push((stamp.extract::<String>()?, same, row));
    }
    if !seen {
        rows.push((when.extract()?, true, extra.clone()));
        rows.sort_by(|a, b| a.0.cmp(&b.0));
    }
    let start = rows.len().saturating_sub(11);
    if protect && !rows[start..].iter().any(|r| r.1) {
        if let Some(pos) = rows.iter().position(|r| r.1) {
            rows.swap(pos, start);
        }
    }
    PyTuple::new(recent.py(), rows.into_iter().skip(start).map(|r| r.2))
}

// Match one topic. Prefer the selected project over a generic keyword.
// Do not look up a second, older topic if the first was corrected or erased.
#[pyfunction]
fn family_topic<'p>(
    text: &str, openings: &Obj<'p>, primary: &Obj<'p>, ids: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    let words: HashSet<_> = text
        .split(|c: char| !c.is_ascii_lowercase() && !('à'..='ÿ').contains(&c))
        .filter(|s| !s.is_empty())
        .collect();
    let mut general = None;
    for option in openings.try_iter()? {
        let option = option?;
        let terms = get(&option, "terms")?;
        if !terms.is_truthy()? {
            continue;
        }
        let project = get(&option, "project")?.is(PyBool::new(option.py(), true));
        if project && (ids.len()? != 1 || !ids.contains(option.call_method1("get", ("project_id", primary))?)?) {
            continue;
        }
        for term in terms.try_iter()? {
            if term?.extract::<&str>().is_ok_and(|s| words.contains(s)) {
                if project {
                    return Ok(Some(option));
                }
                general.get_or_insert(option);
                break;
            }
        }
    }
    Ok(general)
}

type Review<'p> = (Obj<'p>, Obj<'p>, Obj<'p>, bool);

// Decide suppression before reading project checkouts or personal board dates.
#[pyfunction]
fn family_review<'p>(
    active: &Obj<'p>, responses: &Obj<'p>, unanswered: &Obj<'p>, overnight: bool, local: &Obj<'p>,
) -> PyResult<Vec<Review<'p>>> {
    let mut out = Vec::new();
    for row in active.try_iter()? {
        let row = row?;
        let option = row.get_item(0)?;
        let key = row.get_item(1)?;
        let feedback = responses.call_method1("get", (&key,))?;
        let replied = feedback.is_truthy()?;
        let mut deferred = false;
        if replied {
            if feedback.len()? != 4 {
                continue;
            }
            let kind = feedback.get_item(1)?;
            if kind.eq("mute")? {
                continue;
            }
            deferred = kind.eq("later")? && feedback.get_item(0)?
                .call_method1("astimezone", (local.getattr("tzinfo")?,))?
                .call_method0("date")?.eq(local.call_method0("date")?)?;
        }
        if get(&option, "needs_exchange")?.is_truthy()? && !deferred && !overnight {
            continue;
        }
        if !unanswered.is_none() && (!replied || feedback.get_item(0)?.lt(unanswered.get_item(0)?)?)
            && row.get_item(2)?.eq(unanswered.get_item(1)?)?
        {
            continue;
        }
        out.push((option, key, feedback, deferred));
    }
    Ok(out)
}

type Reminders<'p> = (Vec<Obj<'p>>, Vec<Obj<'p>>);

#[pyfunction]
fn family_reminders<'p>(
    candidates: &Obj<'p>, principal: &Obj<'p>, before: &Obj<'p>, now: &Obj<'p>, through: &Obj<'p>,
) -> PyResult<Reminders<'p>> {
    let mut upcoming: Vec<(Obj<'p>, Obj<'p>)> = Vec::new();
    let mut fired = Vec::new();
    for row in candidates.try_iter()? {
        let row = row?;
        if !row.getattr("principal_id")?.eq(principal)? || !row.getattr("execution_mode")?.eq("deterministic")?
            || row.getattr("created_at")?.gt(before)?
        {
            continue;
        }
        let kind = row.getattr("trigger_kind")?;
        let timed = kind.eq("one_shot")? || kind.eq("cron")?;
        let status = row.getattr("status")?;
        let active = status.eq("active")?;
        if timed && active {
            let at = row.getattr("fire_at")?;
            if !at.is_none() && at.gt(now)? && at.le(through)? {
                let mut pos = 0;
                while pos < upcoming.len() && upcoming[pos].0.le(&at)? {
                    pos += 1;
                }
                if pos < 4 {
                    upcoming.insert(pos, (at, row.clone()));
                    upcoming.truncate(4);
                }
            }
        }
        if (timed || kind.eq("calendar")?) && (active || status.eq("completed")?)
            && !row.getattr("last_fired_at")?.is_none()
        {
            fired.push(row);
        }
    }
    Ok((upcoming.into_iter().map(|(_, row)| row).collect(), fired))
}

#[pyfunction]
fn family_reminder_receipt<'p>(
    notes: &Obj<'p>, authorized: &Obj<'p>, principal: &Obj<'p>, before: &Obj<'p>, since: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    for note in notes.try_iter()?.take(8) {
        let note = note?;
        if !note.getattr("principal_id")?.eq(principal)? || !note.getattr("channel")?.eq("telegram")?
            || !matches!(note.getattr("outcome")?.extract::<&str>()?, "pending" | "executed" | "expired_ignored")
        {
            continue;
        }
        let at = note.getattr("created_at")?;
        if at.ge(since)? && at.le(before)? && authorized.contains((
            note.getattr("tenant_id")?, note.getattr("installation_id")?, note.getattr("notification_id")?,
        ))? {
            return Ok(Some(note));
        }
    }
    Ok(None)
}
