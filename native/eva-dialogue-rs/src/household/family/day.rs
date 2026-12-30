//! Per-turn selection only. The host owns store reads, deadlines and delivery keys.
use super::*;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(m, household_turn_topic, household_personal_day, household_receipt);
    Ok(())
}

#[pyfunction]
fn household_turn_topic<'p>(
    message: &Obj<'p>,
    openings: &Obj<'p>,
    ids: &Obj<'p>,
    default_id: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    if !openings.is_truthy()? {
        return Ok(None);
    }
    let folded = message.call_method0("casefold")?.extract::<String>()?;
    let words: BTreeSet<_> = folded
        .split(|c: char| !c.is_ascii_lowercase() && !('à'..='ÿ').contains(&c))
        .filter(|s| !s.is_empty())
        .collect();
    for row in openings.try_iter()? {
        let row = row?;
        if get(&row, "project")?.extract::<bool>().ok() == Some(true)
            && !ids.contains(row.call_method1("get", ("project_id", default_id))?)?
        {
            continue;
        }
        for term in rows(&row, "terms")? {
            if term.extract::<String>().is_ok_and(|s| words.contains(s.as_str())) {
                return Ok(Some(row));
            }
        }
    }
    Ok(None)
}

type DayRows<'p> = (Vec<Obj<'p>>, Vec<Obj<'p>>);

#[pyfunction]
fn household_personal_day<'p>(
    candidates: &Obj<'p>,
    principal: &Obj<'p>,
    before: &Obj<'p>,
    now: &Obj<'p>,
    through: &Obj<'p>,
    receipts: bool,
) -> PyResult<DayRows<'p>> {
    let mut upcoming: Vec<(Obj<'p>, Obj<'p>)> = Vec::with_capacity(5);
    let mut proofs = Vec::new();
    for row in candidates.try_iter()? {
        let row = row?;
        if !row.getattr("principal_id")?.eq(principal)?
            || !row.getattr("execution_mode")?.eq("deterministic")?
            || !row.getattr("created_at")?.le(before)?
        {
            continue;
        }
        let kind = row.getattr("trigger_kind")?;
        let timer = kind.eq("one_shot")? || kind.eq("cron")?;
        if !timer && !kind.eq("calendar")? {
            continue;
        }
        let status = row.getattr("status")?;
        let active = status.eq("active")?;
        if timer && active {
            let at = row.getattr("fire_at")?;
            if at.is_truthy()? && now.lt(&at)? && at.le(through)? {
                // Stable first four, including ties in the store's original order.
                let mut pos = 0;
                while pos < upcoming.len() && !at.lt(&upcoming[pos].0)? {
                    pos += 1;
                }
                if pos < 4 {
                    upcoming.insert(pos, (at, row.clone()));
                    upcoming.truncate(4);
                }
            }
        }
        if receipts && (active || status.eq("completed")?) && !row.getattr("last_fired_at")?.is_none() {
            proofs.push(row);
        }
    }
    Ok((upcoming.into_iter().map(|(_, row)| row).collect(), proofs))
}

#[pyfunction]
fn household_receipt<'p>(
    notes: &Obj<'p>,
    authorized: &Obj<'p>,
    principal: &Obj<'p>,
    since: &Obj<'p>,
    before: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    for note in notes.try_iter()? {
        let note = note?;
        if !note.getattr("principal_id")?.eq(principal)? || !note.getattr("channel")?.eq("telegram")? {
            continue;
        }
        let outcome = note.getattr("outcome")?;
        if !outcome.eq("pending")? && !outcome.eq("executed")? && !outcome.eq("expired_ignored")? {
            continue;
        }
        let created = note.getattr("created_at")?;
        if since.le(&created)?
            && created.le(before)?
            && authorized.contains((
                note.getattr("tenant_id")?,
                note.getattr("installation_id")?,
                note.getattr("notification_id")?,
            ))?
        {
            return Ok(Some(note));
        }
    }
    Ok(None)
}
