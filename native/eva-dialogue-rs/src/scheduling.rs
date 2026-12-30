//! Private recurring work and local automation policy. Dates use the host's
//! zoneinfo and Eva's cron engine. No DB or file I/O, no retained Python state.
use super::Obj;
use pyo3::exceptions::{PyOverflowError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyInt, PyList, PyString};
use std::collections::{BTreeSet, HashSet};

type Dict<'p> = Bound<'p, PyDict>;
const MINUTE: i64 = 60_000_000;
const STAMPS: &str = "eva.contracts.timestamps";

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("SCHEDULING_VERSION", 1)?;
    m.add_function(wrap_pyfunction!(schedule_normalize, m)?)?;
    m.add_function(wrap_pyfunction!(schedule_window, m)?)?;
    m.add_function(wrap_pyfunction!(schedule_receipt, m)?)?;
    m.add_function(wrap_pyfunction!(schedule_annotate, m)?)?;
    m.add_function(wrap_pyfunction!(schedule_next, m)?)?;
    m.add_function(wrap_pyfunction!(schedule_expired, m)?)?;
    m.add_function(wrap_pyfunction!(automation_times, m)?)?;
    m.add_function(wrap_pyfunction!(automation_rows, m)?)?;
    m.add_function(wrap_pyfunction!(automation_due, m)?)?;
    m.add_function(wrap_pyfunction!(automation_update, m)?)?;
    m.add_function(wrap_pyfunction!(automation_claim, m)?)?;
    m.add_function(wrap_pyfunction!(automation_finish, m)?)?;
    Ok(())
}

fn invalid(s: &'static str) -> PyErr {
    PyValueError::new_err(s)
}

fn elapsed(end: &Obj<'_>, start: &Obj<'_>) -> PyResult<i64> {
    let span = end.sub(start)?;
    let days = span.getattr("days")?.extract::<i64>()?;
    let seconds = span.getattr("seconds")?.extract::<i64>()?;
    let micros = span.getattr("microseconds")?.extract::<i64>()?;
    Ok((days * 86400 + seconds) * 1_000_000 + micros)
}

fn delta(py: Python<'_>, micros: i64) -> PyResult<Obj<'_>> {
    py.import("datetime")?
        .call_method1("timedelta", (0, 0, micros))
}

fn minutes(raw: &Obj<'_>) -> PyResult<i64> {
    if raw.is_exact_instance_of::<PyInt>() {
        if let Ok(n @ 1..=43200) = raw.extract::<i64>() {
            return Ok(n);
        }
    }
    Err(invalid("invalid repeat interval"))
}

fn grace(rule: &Dict<'_>) -> PyResult<Option<i64>> {
    rule.get_item("grace_minutes")?
        .filter(|v| !v.is_none())
        .as_ref()
        .map(minutes)
        .transpose()
}

fn clock_time(text: &str) -> bool {
    let b = text.as_bytes();
    b.len() == 5
        && b[2] == b':'
        && b[0].is_ascii_digit()
        && b[1].is_ascii_digit()
        && &b[..2] <= &b"23"[..]
        && matches!(b[3], b'0'..=b'5')
        && b[4].is_ascii_digit()
}

fn zone_name(name: &str) -> bool {
    if name == "UTC" {
        return true;
    }
    let Some((head, rest)) = name.split_once('/') else {
        return false;
    };
    name.len() <= 128
        && !head.is_empty()
        && head.bytes().all(|c| c.is_ascii_alphabetic())
        && rest.split('/').all(|part| {
            !part.is_empty()
                && part
                    .bytes()
                    .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'_' | b'+' | b'-'))
        })
}

struct Daily<'p> {
    expr: String,
    name: String,
    zone: Obj<'p>,
}

impl<'p> Daily<'p> {
    fn parse(rule: &Dict<'p>) -> PyResult<Self> {
        let field = |key| {
            rule.get_item(key)?
                .and_then(|v| v.extract::<String>().ok())
                .ok_or_else(|| invalid("daily work needs HH:MM and an IANA timezone"))
        };
        let time = field("daily_at")?;
        let name = field("timezone")?;
        if !clock_time(&time) || !zone_name(&name) {
            return Err(invalid("daily work needs HH:MM and an IANA timezone"));
        }
        let zone = rule
            .py()
            .import("eva.application.cron_schedule")?
            .call_method1("resolve_timezone", (&name,))?;
        Ok(Self {
            expr: format!("{} {} * * *", &time[3..], &time[..2]),
            name,
            zone,
        })
    }

    fn next(&self, after: &Obj<'p>) -> PyResult<Obj<'p>> {
        after
            .py()
            .import("eva_dialogue_rs")?
            .call_method1("cron_next", (&self.expr, &self.name, after))
    }

    fn day(&self, at: &Obj<'p>) -> PyResult<Obj<'p>> {
        at.call_method1("astimezone", (&self.zone,))?
            .call_method0("date")
    }

    fn on_date(&self, day: &Obj<'p>) -> PyResult<Obj<'p>> {
        let py = day.py();
        let dt = py.import("datetime")?;
        let midnight = dt
            .getattr("datetime")?
            .call_method1(
                "combine",
                (day, dt.getattr("time")?.getattr("min")?, &self.zone),
            )?
            .call_method1("astimezone", (dt.getattr("UTC")?,))?;
        self.next(&midnight.sub(delta(py, 1_000_000)?)?)
    }

    // Only the two most recent dates can contain the final missed slot.
    // Avoid iterating a long outage, including for the grace cutoff.
    fn through(
        &self,
        due: &Obj<'p>,
        first: &Obj<'p>,
        cursor: &Obj<'p>,
    ) -> PyResult<(i64, Obj<'p>)> {
        if cursor.lt(due)? {
            return Ok((0, due.clone()));
        }
        let mut day = self.day(cursor)?;
        if day.le(first)? {
            return Ok((1, due.clone()));
        }
        let mut latest = self.on_date(&day)?;
        if latest.gt(cursor)? {
            day = day.sub(delta(day.py(), 1440 * MINUTE)?)?;
            latest = if day.eq(first)? {
                due.clone()
            } else {
                self.on_date(&day)?
            };
        }
        Ok((
            day.sub(first)?.getattr("days")?.extract::<i64>()? + 1,
            latest,
        ))
    }
}

#[pyfunction]
pub(super) fn schedule_normalize<'p>(request: &Dict<'p>) -> PyResult<Dict<'p>> {
    if request.contains("grace_minutes")? {
        return Err(invalid("use the interval object to set a grace period"));
    }
    let Some(interval) = request.get_item("repeat_minutes")?.filter(|i| !i.is_none()) else {
        return Ok(request.clone());
    };
    let Ok(rule) = interval.cast::<PyDict>() else {
        minutes(&interval)?;
        return Ok(request.clone());
    };
    for key in ["website_url", "website_action", "after_login"] {
        if request.get_item(key)?.is_some_and(|v| !v.is_none()) {
            return Err(invalid("structured repetition requires independent work"));
        }
    }
    if rule.contains("daily_at")? {
        if rule.len() != 3 || !rule.contains("grace_minutes")? {
            return Err(invalid(
                "daily work needs a time, timezone and nullable grace period",
            ));
        }
        let py = request.py();
        grace(rule)?;
        let daily = Daily::parse(rule)?;
        let raw = request
            .get_item("run_at")?
            .filter(|v| v.is_instance_of::<PyString>())
            .ok_or_else(|| invalid("daily work needs a UTC start"))?;
        let due = parse_stamp(&raw)?;
        let first = daily
            .day(&due)
            .and_then(|d| daily.on_date(&d))
            .map_err(|e| {
                if e.is_instance_of::<PyOverflowError>(py) {
                    invalid("daily start is outside the supported calendar")
                } else {
                    e
                }
            })?;
        if !first.eq(&due)? {
            return Err(invalid("UTC start must match the requested local time"));
        }
        return Ok(request.clone());
    }
    let (Some(step), Some(limit)) = (rule.get_item("minutes")?, rule.get_item("grace_minutes")?)
    else {
        return Err(invalid(
            "catch-up requires an independent interval and positive grace in minutes",
        ));
    };
    if rule.len() != 2 {
        return Err(invalid("invalid repeat interval"));
    }
    let output = request.copy()?;
    output.set_item("repeat_minutes", minutes(&step)?)?;
    output.set_item("grace_minutes", minutes(&limit)?)?;
    Ok(output)
}

fn parse_stamp<'p>(stamp: &Obj<'p>) -> PyResult<Obj<'p>> {
    stamp
        .py()
        .import(STAMPS)?
        .call_method1("parse_utc_timestamp", (stamp,))
}

#[pyfunction]
#[pyo3(signature = (due, rule, now, *, created_at=None))]
pub(super) fn schedule_next<'p>(
    due: &Obj<'p>,
    rule: &Obj<'p>,
    now: &Obj<'p>,
    created_at: Option<&Obj<'p>>,
) -> PyResult<Obj<'p>> {
    // Recovery must not swallow slots missed after the original admission.
    let admitted = created_at.map(parse_stamp).transpose()?;
    let now = admitted.as_ref().unwrap_or(now);
    if let Ok(map) = rule.cast::<PyDict>() {
        return Daily::parse(map)?.next(if due.gt(now)? { due } else { now });
    }
    let step = minutes(rule)? * MINUTE;
    let count = 1 + elapsed(now, due)?.max(0) / step;
    due.add(delta(due.py(), count * step)?)
}

struct Window<'p> {
    count: i64,
    latest: Obj<'p>,
    stale: i64,
}

impl<'p> Window<'p> {
    fn calculate(due: &Obj<'p>, request: &Dict<'p>, now: &Obj<'p>) -> PyResult<Self> {
        let py = due.py();
        let rule = request.as_any().get_item("repeat_minutes")?;
        if let Ok(map) = rule.cast::<PyDict>() {
            let daily = Daily::parse(map)?;
            let first = daily.day(due)?;
            let (count, latest) = daily.through(due, &first, now)?;
            let stale = if let Some(limit) = grace(map)? {
                // Equality at the deadline is still within the grace period.
                let cutoff = now.sub(delta(py, limit * MINUTE + 1)?)?;
                daily.through(due, &first, &cutoff)?.0
            } else {
                0
            };
            return Ok(Self {
                count: count.max(1),
                latest,
                stale,
            });
        }
        let step = minutes(&rule)? * MINUTE;
        let span = elapsed(now, due)?.max(0);
        let count = 1 + span / step;
        let latest = due.add(delta(py, (count - 1) * step)?)?;
        let stale = grace(request)?.map_or(0, |limit| {
            ((span - limit * MINUTE).max(0) + step - 1) / step
        });
        Ok(Self {
            count,
            latest,
            stale,
        })
    }

    fn record(&self, due: &Obj<'p>) -> PyResult<Dict<'p>> {
        let py = due.py();
        let stamp = py
            .import(STAMPS)?
            .getattr("format_required_utc_timestamp")?;
        let out = PyDict::new(py);
        out.set_item("from_utc", stamp.call1((due,))?)?;
        out.set_item("latest_utc", stamp.call1((&self.latest,))?)?;
        out.set_item("due_count", self.count)?;
        out.set_item("expired_count", self.stale)?;
        out.set_item(
            "decision",
            if self.stale == self.count {
                "skipped"
            } else {
                "catch_up"
            },
        )?;
        Ok(out)
    }
}

#[pyfunction]
fn schedule_window<'p>(due: &Obj<'p>, request: &Dict<'p>, now: &Obj<'p>) -> PyResult<Dict<'p>> {
    Window::calculate(due, request, now)?.record(due)
}

/// Only missed minutes produce a receipt. A normal polling delay must
/// leave the original task and its replay payload unchanged.
#[pyfunction]
pub(super) fn schedule_receipt<'p>(due: &Obj<'p>, request: &Dict<'p>, now: &Obj<'p>) -> PyResult<Dict<'p>> {
    let out = PyDict::new(due.py());
    if let Some(rule) = request.get_item("repeat_minutes")? {
        if rule.is_truthy()? && elapsed(now, due)? >= MINUTE {
            out.set_item("catch_up", schedule_window(due, request, now)?)?;
        }
    }
    Ok(out)
}

/// Annotate only a frozen reservation. Website instructions must retain
/// their terminal marker, and the task budget counts UTF-8 bytes.
#[pyfunction]
pub(super) fn schedule_annotate<'p>(
    task: &Bound<'p, PyString>,
    reserved: &Dict<'p>,
    marker: &str,
) -> PyResult<Bound<'p, PyString>> {
    let Some(info) = reserved.get_item("catch_up")?.filter(|v| !v.is_none()) else {
        return Ok(task.clone());
    };
    let text = task.to_str()?;
    if text.ends_with(marker) {
        return Ok(task.clone());
    }
    let count = info.get_item("due_count")?;
    let first = info.get_item("from_utc")?;
    let window = if count.eq(1)? {
        format!("het moment van {first}")
    } else {
        let last = info.get_item("latest_utc")?;
        format!("{count} geplande momenten van {first} tot en met {last}")
    };
    let mut note = format!("\nInhaalronde voor {window}. ");
    let expired = info.get_item("expired_count")?;
    if expired.is_truthy()? {
        note.push_str(&format!(
            "Aantal verlopen momenten aan het begin van de periode is {expired}. "
        ));
    }
    note.push_str("Controleer wat nog relevant is en wat al is afgehandeld. Geef één actuele uitkomst. Herhaal geen eerdere acties. Voer verlopen acties niet uit.");
    if text.len() + note.len() > 16_384 {
        return Ok(task.clone());
    }
    Ok(PyString::new(task.py(), &format!("{text}{note}")))
}

#[pyfunction]
pub(super) fn schedule_expired<'p>(
    due: &Obj<'p>,
    request: &Dict<'p>,
    cursor: &Obj<'p>,
    now: &Obj<'p>,
) -> PyResult<Option<Dict<'p>>> {
    let rule = request.get_item("repeat_minutes")?;
    let policy = rule
        .as_ref()
        .and_then(|v| v.cast::<PyDict>().ok())
        .unwrap_or(request);
    let Some(limit) = grace(policy)? else {
        return Ok(None);
    };
    let mut window = Window::calculate(due, request, cursor)?;
    if elapsed(now, &window.latest)? <= limit * MINUTE {
        return Ok(None);
    }
    window.stale = window.count;
    Ok(Some(window.record(due)?))
}

// Local automation store. Validation precedes mutation, so a malformed plan
// cannot silently disappear or trigger a different command during a rewrite.
#[pyfunction]
fn automation_times(py: Python<'_>, raw: &str) -> PyResult<Vec<String>> {
    let mut times = BTreeSet::new();
    for piece in raw
        .split(|c: char| c.is_whitespace() || matches!(c, ',' | ';' | '\u{1c}'..='\u{1f}'))
        .filter(|s| !s.is_empty())
    {
        // Keep the input grammar's Unicode decimal digits for the units.
        let mut text = String::new();
        for (i, c) in piece.chars().rev().enumerate() {
            if i >= 5 {
                return Ok(vec![]);
            }
            if i == 3 && !c.is_ascii() && piece.starts_with('2') {
                // In the 20..23 range the original grammar admits ASCII [0-3] only.
                return Ok(vec![]);
            }
            if !c.is_ascii() && (i == 0 || i == 3) {
                let Ok(v) = py.import("builtins")?.call_method1("int", (c.to_string(),)) else {
                    return Ok(vec![]);
                };
                text.insert_str(0, &v.extract::<u8>()?.to_string());
            } else {
                text.insert(0, c);
            }
        }
        if text.len() == 4 {
            text.insert(0, '0');
        }
        if !clock_time(&text) {
            return Ok(vec![]);
        }
        times.insert(text);
        if times.len() > 6 {
            return Ok(vec![]);
        }
    }
    Ok(times.into_iter().collect())
}

fn row_valid(row: &Dict<'_>, dt: &Obj<'_>) -> PyResult<bool> {
    let Some(step) = row
        .get_item("interval_minuten")?
        .filter(|v| v.is_exact_instance_of::<PyInt>())
    else {
        return Ok(false);
    };
    let Ok(step) = step.extract::<i64>() else {
        return Ok(false);
    };
    if (step != 0 && !(5..=1440).contains(&step))
        || !row
            .get_item("enabled")?
            .is_some_and(|v| v.is_exact_instance_of::<PyBool>())
    {
        return Ok(false);
    }
    let Some(raw) = row.get_item("dagelijks_om")? else {
        return Ok(false);
    };
    let Ok(times) = raw.cast::<PyList>() else {
        return Ok(false);
    };
    if times.len() > 6
        || (times.is_empty() && step == 0)
        || times
            .iter()
            .any(|t| !t.extract::<String>().is_ok_and(|s| clock_time(&s)))
    {
        return Ok(false);
    }
    for key in ["updated_at", "last_run_at", "last_run_slot"] {
        let Some(v) = row.get_item(key)? else {
            continue;
        };
        if v.eq("")? {
            continue;
        }
        if !v.is_instance_of::<PyString>() {
            return Ok(false);
        }
        if key == "last_run_slot" {
            if dt.call_method1("strptime", (&v, "%Y-%m-%dT%H:%M")).is_err() {
                return Ok(false);
            }
        } else {
            let Ok(stamp) = dt.call_method1("fromisoformat", (&v,)) else {
                return Ok(false);
            };
            if stamp.getattr("tzinfo")?.is_none() {
                return Ok(false);
            }
        }
    }
    Ok(true)
}

#[pyfunction]
fn automation_rows<'p>(raw: &Dict<'p>) -> PyResult<Option<Bound<'p, PyList>>> {
    if !raw
        .as_any()
        .call_method1("get", ("contract",))?
        .eq("EvaScheduledAutomations/v1")?
    {
        return Ok(None);
    }
    let Some(data) = raw.get_item("automations")? else {
        return Ok(None);
    };
    let Ok(rows) = data.cast_into::<PyList>() else {
        return Ok(None);
    };
    if rows.len() > 24 {
        return Ok(None);
    }
    let mut identities = HashSet::with_capacity(rows.len());
    let dt = raw.py().import("datetime")?.getattr("datetime")?;
    for item in rows.iter() {
        let Ok(row) = item.cast::<PyDict>() else {
            return Ok(None);
        };
        let Some(id) = row
            .get_item("automation_id")?
            .and_then(|v| v.extract::<String>().ok())
        else {
            return Ok(None);
        };
        if !(1..=48).contains(&id.len())
            || !id
                .bytes()
                .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || matches!(c, b'_' | b'-'))
            || !identities.insert(id)
            || !row_valid(row, &dt)?
        {
            return Ok(None);
        }
    }
    Ok(Some(rows))
}

fn instant<'p>(dt: &Obj<'p>, row: &Obj<'p>, key: &str) -> PyResult<Option<Obj<'p>>> {
    let stamp = row.call_method1("get", (key,))?;
    if !stamp.is_truthy()? {
        return Ok(None);
    }
    let parsed = dt.call_method1("fromisoformat", (&stamp,))?;
    let utc = dt.py().import("datetime")?.getattr("UTC")?;
    match parsed.call_method1("astimezone", (utc,)) {
        Err(e) if e.is_instance_of::<PyOverflowError>(dt.py()) => Ok(None),
        r => r.map(Some),
    }
}

#[pyfunction]
fn automation_due<'p>(
    rows: &Bound<'p, PyList>,
    now: &Obj<'p>,
    zone: &Obj<'p>,
) -> PyResult<Vec<(Obj<'p>, String)>> {
    if rows.is_empty() {
        return Ok(vec![]);
    }
    let py = rows.py();
    let dt = py.import("datetime")?.getattr("datetime")?;
    let seconds = now.getattr("second")?.extract::<i64>()?;
    let mut slots = Vec::with_capacity(7);
    // Walk elapsed minutes rather than wall time. Seven ticks cover all 24
    // jobs at four starts per tick plus one tick for scheduler jitter.
    for n in 0..7 {
        let at = now.sub(delta(py, n * MINUTE + seconds * 1_000_000)?)?;
        let label = at
            .call_method1("astimezone", (zone,))?
            .call_method1("strftime", ("%Y-%m-%dT%H:%M",))?
            .extract::<String>()?;
        slots.push((at, label));
    }
    let mut due = Vec::new();
    for row in rows.iter() {
        if !row.get_item("enabled")?.is_truthy()? {
            continue;
        }
        let times = row.get_item("dagelijks_om")?;
        let previous = row.call_method1("get", ("last_run_slot", ""))?;
        let earliest = if let Some(t) = instant(&dt, &row, "updated_at")? {
            let offset = t.getattr("second")?.extract::<i64>()? * 1_000_000
                + t.getattr("microsecond")?.extract::<i64>()?;
            Some(t.sub(delta(py, offset)?)?)
        } else {
            None
        };
        let mut selected = None;
        for (at, label) in &slots {
            if let Some(start) = &earliest {
                if at.lt(start)? {
                    break;
                }
            }
            let local = label
                .rsplit_once('T')
                .ok_or_else(|| invalid("invalid local date"))?
                .1;
            if times.contains(local)? && previous.lt(label)? {
                selected = Some(label.clone());
                break;
            }
        }
        let step = row.get_item("interval_minuten")?.extract::<i64>()?;
        if selected.is_none() && (5..=1440).contains(&step) {
            let last = instant(&dt, &row, "last_run_at")?;
            if last
                .as_ref()
                .map(|t| elapsed(now, t))
                .transpose()?
                .is_none_or(|span| span >= step * MINUTE)
            {
                selected = Some(slots[0].1.clone());
            }
        }
        if let Some(slot) = selected {
            due.push((row, slot));
        }
    }
    Ok(due)
}

#[pyfunction]
fn automation_update<'p>(rows: &Bound<'p, PyList>, plan: &Dict<'p>) -> PyResult<Option<Obj<'p>>> {
    let id = plan.as_any().get_item("automation_id")?;
    let mut old = None;
    for (index, row) in rows.iter().enumerate() {
        if !row.get_item("automation_id")?.eq(&id)? {
            continue;
        }
        let mut unchanged = true;
        for (key, value) in plan.iter() {
            if !row.call_method1("get", (key,))?.eq(&value)? {
                unchanged = false;
                break;
            }
        }
        if unchanged {
            return Ok(Some(row));
        }
        old = Some((index, row));
        break;
    }
    if old.is_none() && rows.len() >= 24 {
        return Err(invalid(
            "Er staan al 24 automatiseringen. Verwijder er eerst één.",
        ));
    }
    plan.set_item("enabled", true)?;
    plan.set_item("last_run_at", "")?;
    plan.set_item("last_run_slot", "")?;
    plan.set_item("last_ok", plan.py().None())?;
    plan.set_item("last_summary", "")?;
    if let Some((index, row)) = old {
        for key in ["enabled", "last_run_at", "last_run_slot"] {
            if let Some(v) = row.cast::<PyDict>()?.get_item(key)? {
                plan.set_item(key, v)?;
            }
        }
        rows.del_item(index)?;
    }
    rows.insert(0, plan)?;
    Ok(None)
}

#[pyfunction]
fn automation_claim<'p>(
    rows: &Bound<'p, PyList>,
    id: &str,
    expected: &Obj<'p>,
    slot: &Obj<'p>,
    token: &str,
    stamp: &str,
) -> PyResult<Option<Obj<'p>>> {
    for row in rows.iter() {
        if !row.get_item("automation_id")?.eq(id)? {
            continue;
        }
        if !expected.is_none() && !row.eq(expected)? {
            return Ok(None);
        }
        if !slot.is_none() && slot.gt(row.call_method1("get", ("last_run_slot", ""))?)? {
            row.set_item("last_run_slot", slot)?;
        }
        row.set_item("run_id", token)?;
        row.set_item("last_run_at", stamp)?;
        row.set_item("last_ok", rows.py().None())?;
        row.set_item(
            "last_summary",
            "Uitvoering gestart, resultaat nog niet bevestigd.",
        )?;
        return Ok(Some(row));
    }
    Ok(None)
}

#[pyfunction]
fn automation_finish(
    rows: &Bound<'_, PyList>,
    id: &str,
    token: &str,
    stamp: &str,
    ok: bool,
    summary: &str,
) -> PyResult<bool> {
    for row in rows.iter() {
        if row.get_item("automation_id")?.eq(id)?
            && row.call_method1("get", ("run_id",))?.eq(token)?
        {
            row.del_item("run_id")?;
            row.set_item("last_run_at", stamp)?;
            row.set_item("last_ok", ok)?;
            row.set_item(
                "last_summary",
                summary.chars().take(200).collect::<String>(),
            )?;
            return Ok(true);
        }
    }
    Ok(false)
}
