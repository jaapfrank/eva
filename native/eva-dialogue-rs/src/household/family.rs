//! Project resolution and bounded personal board evidence.
mod day;
mod moments;
use super::travel::fold;
use super::*;
use std::cmp::Reverse;
use std::collections::BTreeMap;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    day::register(m)?;
    moments::register(m)?;
    expose!(
        m,
        household_board_for,
        household_local_plans,
        household_project_matches,
        household_project_view,
        household_openings,
        household_draft_signal
    );
    Ok(())
}

#[pyfunction]
fn household_board_for<'p>(board: &Obj<'p>, name: &str) -> PyResult<Obj<'p>> {
    let py = board.py();
    let result = PyDict::new(py);
    if !get(board, "contract")?.eq("EvaFamilyBoard/v1")? {
        return Ok(result.into_any());
    }
    let person = fold(py, name)?;
    for (field, key) in [("focus_items", "label"), ("pinned_note", "text")] {
        let pinned = field == "pinned_note";
        let entries = if pinned { vec![get(board, field)?] } else { rows(board, field)? };
        let mut items = Vec::new();
        for row in entries {
            if !row.is_instance_of::<PyDict>()
                || row.call_method1("get", ("done", false))?.extract::<bool>().ok() != Some(false)
            {
                continue;
            }
            let who = fold(py, text(&row, "for_whom")?.trim())?;
            if who != "gezin" && who != person {
                continue;
            }
            let label = text(&row, key)?;
            if label.trim().is_empty() {
                continue;
            }
            let detail = if pinned { String::new() } else { text(&row, "detail")? };
            let updated = row.call_method1("get", ("updated_at", ""))?.str()?.to_string();
            items.push(map!(py,"text"=>clip(label.trim(),200),"detail"=>clip(detail.trim(),140),
                "for"=>if who=="gezin"{"family"}else{"self"},"updated"=>clip(&updated,25)));
            if items.len() == 5 {
                break;
            }
        }
        if !items.is_empty() {
            result.set_item(field, items)?;
        }
    }
    Ok(result.into_any())
}

#[pyfunction]
#[pyo3(signature = (raw, name, days, local, upcoming, member_id = ""))]
fn household_local_plans<'p>(
    raw: &Obj<'p>,
    name: &str,
    days: Vec<String>,
    local: &Obj<'p>,
    upcoming: bool,
    member_id: &str,
) -> PyResult<Vec<Obj<'p>>> {
    let py = raw.py();
    let person = fold(py, name)?;
    let member_id = fold(py, member_id.trim())?;
    let mut by_name = Vec::new();
    let mut by_id = Vec::new();
    let mut counts = BTreeMap::new();
    for m in rows(raw, "members")? {
        let id = get(&m, "id")?;
        if !id.is_truthy()? {
            continue;
        }
        let key = fold(py, text(&m, "id")?.trim())?;
        *counts.entry(key.clone()).or_insert(0) += 1;
        if !member_id.is_empty() && key == member_id {
            by_id.push((key, id));
        } else if !person.is_empty() && fold(py, text(&m, "name")?.trim())? == person {
            by_name.push((key, id));
        }
    }
    // A linked ID takes precedence over a stale name, even if the ID itself is ambiguous.
    let candidates = if by_id.is_empty() { by_name } else { by_id };
    let target = match candidates.as_slice() {
        [(key, id)] if !key.is_empty() && counts.get(key) == Some(&1) => Some(id),
        _ => None,
    };
    let when = if upcoming {
        let api = py.import("eva.bootstrap.personal_day")?;
        Some((
            api.getattr("event_start")?,
            local.getattr("tzinfo")?,
            local.call_method1("astimezone", (api.getattr("UTC")?,))?,
        ))
    } else {
        None
    };
    let mut out = Vec::new();
    for item in rows(raw, "custom_events")? {
        let who = get(&item, "member_id")?;
        let family = who.eq("gezin")?;
        if !family {
            let Some(v) = target else { continue };
            if !who.eq(v)? {
                continue;
            }
        }
        let date = text(&item, "date")?;
        if !days.contains(&date) {
            continue;
        }
        let time = if get(&item, "all_day")?.is_truthy()? {
            String::new()
        } else {
            clip(&text(&item, "start_time")?, 5).to_owned()
        };
        if let Some((start, zone, now)) = &when {
            if !time.is_empty() {
                let at = start.call1((map!(py,"start_iso"=>format!("{date}T{time}")), zone))?;
                if at.is_none() || at.le(now)? {
                    continue;
                }
            }
        }
        let title = text(&item, "title")?;
        if title.trim().is_empty() {
            continue;
        }
        let row = map!(py,"date"=>&date,"time"=>&time,"title"=>clip(title.trim(),100),"for"=>if family{"family"}else{"self"});
        // Stable top five, even when the file contains many historical events.
        let pos = out.partition_point(|(d, t, _): &(String, String, Obj<'p>)| (d, t) <= (&date, &time));
        if pos < 5 {
            out.insert(pos, (date, time, row));
            out.truncate(5);
        }
    }
    Ok(out.into_iter().map(|(_, _, e)| e).collect())
}

fn word(c: char) -> bool {
    c == '_' || c.is_alphanumeric()
}
#[pyfunction]
fn household_project_matches<'p>(
    message: &str,
    candidates: &Obj<'p>,
) -> PyResult<(Option<BTreeSet<String>>, String)> {
    let py = candidates.py();
    let s = spaces(&fold(py, message)?);
    let mut spans = BTreeMap::new();
    for row in candidates.call_method0("items")?.try_iter()? {
        let row = row?;
        let key = row.get_item(0)?.extract::<String>()?;
        for term in row.get_item(1)?.try_iter()? {
            let label = spaces(&fold(py, &term?.extract::<String>()?)?);
            if label.is_empty() {
                continue;
            }
            for (left, _) in s.match_indices(&label) {
                let right = left + label.len();
                if s[..left].chars().next_back().is_some_and(word)
                    || s[right..].chars().next().is_some_and(word)
                {
                    continue;
                }
                spans.entry((left, Reverse(right))).or_insert_with(BTreeSet::new).insert(key.clone());
            }
        }
    }
    let mut found = BTreeSet::new();
    if spans.is_empty() {
        return Ok((Some(found), s));
    }
    let api = py.import("eva.bootstrap.family_projects")?;
    let greeting = api.getattr("_GREETING")?.call_method1("match", (&s,))?;
    let greet = if greeting.is_none() {
        None
    } else {
        Some(greeting.call_method0("group")?.extract::<String>()?.len())
    };
    let mut covered = 0;
    let mut cut = 0;
    for ((left, Reverse(right)), ids) in spans {
        if right <= covered {
            continue;
        }
        covered = right;
        if ids.len() != 1 {
            return Ok((None, s));
        }
        let suffix = s[right..].trim_start();
        let has = |rule: &str| api.getattr(rule)?.call_method1("search", (suffix,))?.is_truthy();
        let heading = suffix.starts_with(':') && (has("_PROJECT")? || has("_CONTINUE")?);
        if greet == Some(left)
            || (left == 0
                && !heading
                && api.getattr("_ADDRESS")?.call_method1("match", (&s[right..],))?.is_truthy()?)
        {
            cut = right;
        } else {
            found.extend(ids);
        }
    }
    Ok((Some(found), s[cut..].to_owned()))
}

#[pyfunction]
fn household_project_view<'p>(
    facts: &Obj<'p>,
    key: &Obj<'p>,
    selections: &Obj<'p>,
) -> PyResult<(Obj<'p>, Obj<'p>)> {
    let view = facts.cast::<PyDict>()?.copy()?;
    for k in ["project", "projects"] {
        if view.contains(k)? {
            view.del_item(k)?;
        }
    }
    if key.is_none() {
        return Ok((view.into_any(), facts.py().None().into_bound(facts.py())));
    }
    let selected = selections.call_method1("get", (key,))?;
    if selected.is_truthy()? {
        for p in std::iter::once(get(facts, "project")?).chain(rows(facts, "projects")?) {
            if p.is_truthy()? && p.get_item("project_id")?.eq(key)? {
                if get(&p, "kind")?.eq("git")?
                    && get(&p, "status")?.eq("recent")?
                    && get(&p, "recent_local_commits")?.is_truthy()?
                {
                    view.set_item("project", p)?;
                }
                break;
            }
        }
    }
    Ok((view.into_any(), selected))
}
#[pyfunction]
fn household_openings<'p>(prefs: &Obj<'p>, selected: &Obj<'p>) -> PyResult<Vec<Obj<'p>>> {
    let py = prefs.py();
    let mut out = Vec::new();
    for option in rows(prefs, "openings")? {
        if !option.contains("project_id")? {
            out.push(option);
            continue;
        }
        let k = get(&option, "project_id")?;
        if get(&option, "project")?.extract::<bool>().ok() != Some(true) || !k.is_instance_of::<PyString>() {
            continue;
        }
        let item = selected.call_method1("get", (&k,))?;
        if !item.is_truthy()? || !get(&item, "kind")?.eq("git")? {
            continue;
        }
        let path = get(&item, "path")?;
        let branch = get(&item, "branch")?;
        if path.is_truthy()? && branch.is_truthy()? {
            let val = option.cast::<PyDict>()?.copy()?;
            let proof = py
                .import("eva.contracts.canonical_json")?
                .call_method1("canonical_sha256", (vec![k, path, branch],))?;
            val.set_item("_selection", proof)?;
            out.push(val.into_any());
        }
    }
    Ok(out)
}

fn dated(row: &Obj<'_>, k: &str, now: &Obj<'_>) -> PyResult<Option<String>> {
    let api = now.py().import("datetime")?;
    let at = api.getattr("datetime")?.call_method1("fromisoformat", (row.get_item(k)?,))?;
    if at.getattr("tzinfo")?.is_none() {
        return Ok(None);
    }
    let age = now.call_method1("__sub__", (&at,))?.call_method0("total_seconds")?.extract::<f64>()?;
    if !(0.0..=259200.0).contains(&age) {
        return Ok(None);
    }
    Ok(Some(at.call_method1("astimezone", (api.getattr("UTC")?,))?.call_method0("isoformat")?.extract()?))
}

type Signal<'p> = (String, String, Obj<'p>);
#[pyfunction]
fn household_draft_signal<'p>(
    snapshot: &Obj<'p>,
    active: &Obj<'p>,
    now: &Obj<'p>,
    required: &Obj<'p>,
) -> PyResult<Option<Signal<'p>>> {
    let py = snapshot.py();
    let mut best: Option<Signal<'p>> = None;
    for pair in snapshot.try_iter()? {
        let pair = pair?;
        let binding = pair.get_item(0)?;
        let data = pair.get_item(1)?;
        if !active.contains(&binding)? || get(&binding, "deferred")?.is_truthy()? || !data.is_truthy()? {
            continue;
        }
        let moment = data.get_item("family_moment")?;
        let facts = moment.get_item("facts")?;
        let project = get(&binding, "project")?.is_truthy()?;
        let (kind, stamp, entries) = if project {
            let p = get(&facts, "project")?;
            if p.is_none() {
                continue;
            }
            let commits = get(&p, "recent_local_commits")?;
            if !commits.is_truthy()? {
                continue;
            }
            ("project", "at", vec![commits.get_item(0)?])
        } else if get(&moment, "prepare")?.is_truthy()? {
            let board = get(&facts, "board")?;
            if board.is_none() {
                continue;
            }
            ("focus", "updated", rows(&board, "focus_items")?)
        } else {
            continue;
        };
        for row in entries {
            let Ok(Some(at)) = dated(&row, stamp, now) else { continue };
            let item = map!(py,"source"=>kind,"item"=>row.cast::<PyDict>()?.copy()?,"is_execution_permission"=>false);
            let mut evidence = vec![binding.get_item("scope")?, item.clone()];
            if project {
                item.set_item(
                    "project",
                    pick(&facts.get_item("project")?, &["project_id", "name", "branch"])?,
                )?;
            } else if get(&facts, "board_dates")?.is_truthy()? {
                evidence.push(facts.get_item("board_dates")?);
            }
            let proof = py
                .import("eva.contracts.canonical_json")?
                .call_method1("canonical_sha256", (evidence,))?
                .extract::<String>()?;
            if (required.is_none() || required.eq(&proof)?)
                && best.as_ref().is_none_or(|(t, p, _)| (&at, &proof) > (t, p))
            {
                best = Some((at, proof, item));
            }
        }
    }
    Ok(best)
}
