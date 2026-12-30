//! Bound date generation in the original event zone. The host calendar provides
//! Gregorian month lengths and timezone/DST conversions for each emitted date.
use super::*;
use std::collections::BTreeSet;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(ics_recurrences, m)?)
}

fn weekday(s: &str) -> Option<i32> {
    ["MO", "TU", "WE", "TH", "FR", "SA", "SU"].iter().position(|&w| s.ends_with(w)).map(|n| n as i32)
}

fn month_days(tokens: &[String], first: i32, last: i32, start: i32) -> BTreeSet<i32> {
    let mut days = BTreeSet::new();
    if tokens.is_empty() {
        days.insert(start.min(last));
    }
    for token in tokens {
        let Some(wd) = weekday(token) else { continue };
        let offset = &token[..token.len() - 2];
        let first_day = 1 + (wd - first).rem_euclid(7);
        let count = 1 + (last - first_day) / 7;
        if offset.is_empty() {
            days.extend((first_day..=last).step_by(7));
        } else if let Ok(n) = offset.parse::<i32>() {
            if n > 0 && n <= count {
                days.insert(first_day + 7 * (n - 1));
            } else if n < 0 && n >= -count {
                days.insert(first_day + 7 * (count + n));
            }
        }
    }
    days
}

fn ordinal(v: &Obj<'_>) -> PyResult<i32> {
    v.call_method0("toordinal")?.extract()
}

fn month_number(v: &Obj<'_>) -> PyResult<i32> {
    Ok(v.getattr("year")?.extract::<i32>()? * 12 + v.getattr("month")?.extract::<i32>()? - 1)
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn ics_recurrences<'p>(
    start: &Obj<'p>, freq: &str, interval: i32, count: usize, until: &Obj<'p>, days: Vec<String>,
    lower: &Obj<'p>, upper: &Obj<'p>, zone: &Obj<'p>,
) -> PyResult<Vec<Obj<'p>>> {
    let dt = start.py().import("datetime")?;
    let date = dt.getattr("date")?;
    let combine = dt.getattr("datetime")?.getattr("combine")?;
    let wall = start.call_method0("time")?;
    let event_zone = start.getattr("tzinfo")?;
    let event_zone = if event_zone.is_none() { zone } else { &event_zone };
    let from = lower.call_method1("astimezone", (event_zone,))?;
    let stop = ordinal(&upper.call_method1("astimezone", (event_zone,))?)? + 1;
    let initial = start.call_method1("astimezone", (zone,))?;
    let interval = interval.clamp(1, 100);
    let mut occurrences = Vec::new();
    let mut emitted = 0;
    let mut emit = |day: Obj<'p>| -> PyResult<bool> {
        let local = combine.call1((day, &wall, event_zone))?.call_method1("astimezone", (zone,))?;
        if local.lt(&initial)? { return Ok(true); }
        if !until.is_none() && local.gt(until)? { return Ok(false); }
        emitted += 1;
        if !local.lt(upper)? { return Ok(false); }
        if lower.le(&local)? { occurrences.push(local); }
        Ok((count == 0 || emitted < count) && occurrences.len() < 400)
    };
    // Never skip counted periods. COUNT includes valid starts before this window.
    let advance = |base: i32, goal: i32, step: i32| {
        if count == 0 { base + ((goal - base) / step - 1).max(0) * step } else { base }
    };
    match freq {
        "DAILY" | "WEEKLY" => {
            let weekly = freq == "WEEKLY";
            let mut offsets = BTreeSet::new();
            if weekly { offsets.extend(days.iter().filter_map(|s| weekday(s))); }
            let wd = if weekly { start.call_method0("weekday")?.extract::<i32>()? } else { 0 };
            if offsets.is_empty() { offsets.insert(wd); }
            let step = interval * if weekly { 7 } else { 1 };
            let mut base = advance(ordinal(start)? - wd, ordinal(&from)?, step);
            let periods = if weekly { 1500 } else { 5500 };
            'period: for _ in 0..periods {
                if base > stop { break; }
                for &offset in &offsets {
                    if !emit(date.call_method1("fromordinal", (base + offset,))?)? { break 'period; }
                }
                base += step;
            }
        }
        "MONTHLY" | "YEARLY" => {
            let yearly = freq == "YEARLY";
            let step = interval * if yearly { 12 } else { 1 };
            let start_day = start.getattr("day")?.extract::<i32>()?;
            let range = start.py().import("calendar")?.getattr("monthrange")?;
            let mut month = advance(month_number(start)?, month_number(&from)?, step);
            let periods = if yearly { 250 } else { 600 };
            'period: for _ in 0..periods {
                let (y, m) = (month / 12, month % 12 + 1);
                if ordinal(&date.call1((y, m, 1))?)? > stop { break; }
                let (first, last) = range.call1((y, m))?.extract::<(i32, i32)>()?;
                for day in month_days(if yearly { &[] } else { &days }, first, last, start_day) {
                    if !emit(date.call1((y, m, day))?)? { break 'period; }
                }
                month += step;
            }
        }
        _ => if initial.lt(upper)? { occurrences.push(initial); },
    }
    Ok(occurrences)
}
