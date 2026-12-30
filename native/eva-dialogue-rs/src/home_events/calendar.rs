//! One operator-selected source per read. Window comparisons use UTC instants,
//! page boundaries use local midnight. At most limit + 1 projections survive a page.
use super::*;
use pyo3::exceptions::{PyOSError, PyOverflowError, PyRecursionError};
use pyo3::types::PyBytes;
fn time(py: Python<'_>) -> PyResult<Bound<'_, PyModule>> {
    py.import("datetime")
}
fn iso<'p>(value: &Obj<'p>) -> PyResult<Obj<'p>> {
    value.call_method0("isoformat")
}
fn midnight<'p>(day: &Obj<'p>, zone: &Obj<'p>) -> PyResult<Obj<'p>> {
    let t = time(day.py())?;
    t.getattr("datetime")?.call_method1("combine", (day, t.getattr("time")?.getattr("min")?, zone))
}
fn days(py: Python<'_>, n: i64) -> PyResult<Obj<'_>> {
    time(py)?.call_method1("timedelta", (n,))
}
fn exact_date(v: &Obj<'_>) -> PyResult<bool> {
    Ok(v.get_type().is(&time(v.py())?.getattr("date")?))
}
fn check(first: &Obj<'_>, last: &Obj<'_>, today: &Obj<'_>, owner: bool) -> PyResult<()> {
    if !exact_date(first)? || !exact_date(last)? {
        return Err(err("Invalid calendar dates"));
    }
    let span = last.sub(first)?.getattr("days")?.extract::<i64>()?;
    let ymd = |v: &Obj<'_>| -> PyResult<(i64, i64, i64)> {
        Ok((v.getattr("year")?.extract()?, v.getattr("month")?.extract()?, v.getattr("day")?.extract()?))
    };
    let (year, month, day) = ymd(today)?;
    if !(0..731).contains(&span)
        || first.sub(today)?.getattr("days")?.lt(-31)?
        || last.eq(time(first.py())?.getattr("date")?.getattr("max")?)?
        || ymd(last)? > (year + 5, month, day)
    {
        return Err(err("Calendar interval outside the bounded selection"));
    }
    if !owner && (span >= 31 || last.sub(today)?.getattr("days")?.gt(31)?) {
        let module = first.py().import("eva.adapters.connectors.home_assistant_family_calendar")?;
        return Err(PyErr::from_value(
            module.call_method1("CalendarScopeRequired", ("Select one calendar for an extended window",))?,
        ));
    }
    Ok(())
}
#[pyfunction]
pub(super) fn ha_calendar_dates<'p>(
    label: &Obj<'p>,
    today: &Obj<'p>,
    owner: bool,
) -> PyResult<(Obj<'p>, Obj<'p>)> {
    let py = label.py();
    if label.is_none() {
        return Ok((none(py), none(py)));
    }
    let invalid = || err("Expected a date or date/date");
    let raw = label.extract::<&str>().map_err(|_| invalid())?;
    let (a, b) = raw.split_once('/').map_or((raw, None), |(a, b)| (a, Some(b)));
    let valid = |s: &str| {
        s.len() == 10
            && s.bytes()
                .enumerate()
                .all(|(i, c)| if i == 4 || i == 7 { c == b'-' } else { c.is_ascii_digit() })
    };
    if !valid(a) || b.is_some_and(|s| !valid(s)) {
        return Err(invalid());
    }
    let date = time(py)?.getattr("date")?;
    let start = date.call_method1("fromisoformat", (a,))?;
    let end = if let Some(b) = b { date.call_method1("fromisoformat", (b,))? } else { start.clone() };
    check(&start, &end, today, owner)?;
    Ok((start, if b.is_some() { end } else { none(py) }))
}
fn parse<'p>(v: Obj<'p>, zone: &Obj<'p>) -> PyResult<(Obj<'p>, bool)> {
    let invalid = || err("Invalid calendar event time");
    if !v.is_instance(&v.py().import("collections.abc")?.getattr("Mapping")?)? || v.len()? != 1 {
        return Err(invalid());
    }
    let t = time(v.py())?;
    if v.contains("date")? {
        let date = v.get_item("date")?;
        if date.is_instance_of::<PyString>() && date.len()? == 10 {
            return Ok((midnight(&t.getattr("date")?.call_method1("fromisoformat", (date,))?, zone)?, true));
        }
    } else if v.contains("dateTime")? {
        let raw = v.get_item("dateTime")?;
        if raw.is_instance_of::<PyString>() && raw.len()? <= 48 {
            let at = t.getattr("datetime")?.call_method1("fromisoformat", (raw,))?;
            if !at.call_method0("utcoffset")?.is_none() {
                return Ok((at.call_method1("astimezone", (zone,))?, false));
            }
        }
    }
    Err(invalid())
}
fn clean(v: Obj<'_>, limit: usize) -> PyResult<String> {
    if !v.is_instance_of::<PyString>() {
        return Ok(String::new());
    }
    let text = PyString::new(v.py(), " ").call_method1("join", (v.call_method0("split")?,))?;
    Ok(text.extract::<&str>()?.chars().take(limit).collect())
}
fn failure<'p>(py: Python<'p>, reason: &str) -> PyResult<Map<'p>> {
    Ok(row!(py,"ok"=>false,"reason"=>reason,"events"=>PyList::empty(py)))
}
struct Window<'p> {
    zone: Obj<'p>,
    utc: Obj<'p>,
    lower: Obj<'p>,
    cutoff: Obj<'p>,
    query: String,
    limit: usize,
    location: bool,
    overview: bool,
    targeted: bool,
    day: Obj<'p>,
    end_day: Obj<'p>,
}
impl<'p> Window<'p> {
    fn read(&self, request: &Obj<'p>, id: &str) -> PyResult<Map<'p>> {
        let py = request.py();
        let cancel = py.import("eva.application.cancellation")?.getattr("check_cancellation")?;
        let urlencode = py.import("urllib.parse")?.getattr("urlencode")?;
        let loads = py.import("json")?.getattr("loads")?;
        let mut pending = vec![(self.lower.clone(), self.cutoff.clone())];
        let mut calls = 0;
        let mut winners: Vec<(Obj<'p>, Map<'p>)> = Vec::new();
        let mut total = 0;
        while let Some((start, end)) = pending.pop() {
            cancel.call0()?;
            calls += 1;
            let params = urlencode.call1((row!(py,"start"=>iso(&start)?,"end"=>iso(&end)?),))?;
            let result = request.call1(("GET", format!("/api/calendars/{id}?{params}"), 2.0))?;
            if !result.get_item(0)?.eq(200)? {
                return failure(py, "family_calendar_unavailable");
            }
            let raw = result.get_item(1)?;
            if !raw.is_instance_of::<PyBytes>() {
                return Err(err("Invalid calendar payload"));
            }
            let overflow = raw.len()? > 262144;
            let rows = if overflow { PyList::empty(py).into_any() } else { loads.call1((raw,))? };
            if !rows.is_instance_of::<PyList>() {
                return Err(err("Invalid calendar response"));
            }
            if overflow || rows.len()? > 250 {
                let span = end
                    .call_method0("date")?
                    .sub(start.call_method0("date")?)?
                    .getattr("days")?
                    .extract::<i64>()?;
                if !self.targeted || span <= 31 || calls + pending.len() + 2 > 12 {
                    if !self.overview {
                        return failure(py, "family_calendar_invalid_response");
                    }
                    let out = failure(
                        py,
                        if overflow { "calendar_response_limit" } else { "calendar_event_limit" },
                    )?;
                    out.set_item("truncated", true)?;
                    return Ok(out);
                }
                let midpoint = start.add(days(py, span / 2)?)?;
                pending.push((midpoint.clone(), end));
                pending.push((start, midpoint));
                continue;
            }
            let low = start.call_method1("astimezone", (&self.utc,))?;
            let high = end.call_method1("astimezone", (&self.utc,))?;
            let page = !start.eq(&self.lower)?;
            for item in rows.try_iter()? {
                let item = item?;
                if !item.is_instance_of::<PyDict>() {
                    return Err(err("Invalid calendar event"));
                }
                let (begin, all) = parse(get(&item, "start")?, &self.zone)?;
                let (finish, all_end) = parse(get(&item, "end")?, &self.zone)?;
                let first = begin.call_method1("astimezone", (&self.utc,))?;
                let last = finish.call_method1("astimezone", (&self.utc,))?;
                if all != all_end || last.lt(&first)? {
                    return Err(err("Invalid calendar event range"));
                }
                if first.ge(&high)?
                    || ((!self.day.is_none() && last.le(&low)?)
                        || ((self.day.is_none() || page) && first.lt(&low)?))
                {
                    continue;
                }
                let title = clean(get(&item, "summary")?, 120)?;
                if !self.query.is_empty()
                    && !PyString::new(py, &title).call_method0("casefold")?.contains(&self.query)?
                {
                    continue;
                }
                total += 1;
                let mut i = winners.len();
                while i > 0 && first.lt(&winners[i - 1].0)? {
                    i -= 1
                }
                if i >= self.limit {
                    continue;
                }
                let format = |date: Obj<'p>| if all { iso(&date.call_method0("date")?) } else { iso(&date) };
                let projected = row!(py,"summary"=>if title.is_empty(){"(Afspraak zonder titel)"}else{title.as_str()},
                    "start_iso"=>format(begin)?,"end_iso"=>format(finish)?,"all_day"=>all);
                if self.location {
                    projected.set_item("location", clean(get(&item, "location")?, 160)?)?;
                }
                winners.insert(i, (first, projected));
                winners.truncate(self.limit);
            }
        }
        let out = row!(py,"ok"=>true,"events"=>PyList::new(py,winners.into_iter().map(|(_,e)|e))?);
        if self.overview || !self.day.is_none() {
            out.set_item("truncated", total > self.limit)?;
        }
        if !self.day.is_none() && self.end_day.is_none() {
            out.set_item("local_date", iso(&self.day)?)?;
        }
        Ok(out)
    }
}
#[pyfunction]
fn ha_calendar_read<'p>(options: &Obj<'p>) -> PyResult<Map<'p>> {
    let opt = |k: &str| options.get_item(k);
    let py = options.py();
    let id = val(options, "entity_id")?;
    if !id.strip_prefix("calendar.").is_some_and(|s| s.len() <= 120 && token(s)) {
        return failure(py, "family_calendar_not_configured");
    }
    let now = opt("now")?;
    let zone = now.getattr("tzinfo")?;
    let location = opt("include_location")?.is_truthy()?;
    let overview = opt("overview")?.is_truthy()?;
    let targeted = opt("targeted_owner")?.is_truthy()?;
    let max = if location {
        60
    } else if overview {
        15
    } else {
        5
    };
    let count = opt("days")?;
    let limit = opt("limit")?;
    if zone.is_none()
        || now.call_method0("utcoffset")?.is_none()
        || !count.is_exact_instance_of::<PyInt>()
        || !integer(&count, 1, 31)?
        || !limit.is_exact_instance_of::<PyInt>()
        || !integer(&limit, 1, max)?
    {
        return Err(err("Invalid calendar timezone, duration or result limit"));
    }
    let query = opt("query")?;
    if (targeted && (!overview || location)) || (!targeted && query.is_truthy()?) {
        return Err(err("Extended searches require a targeted owner overview"));
    }
    let day = opt("local_day")?;
    let end_day = opt("local_end_day")?;
    let end = if end_day.is_none() { &day } else { &end_day };
    if !day.is_none() || !end_day.is_none() {
        check(&day, end, &now.call_method0("date")?, targeted)?;
    }
    let (lower, cutoff) = if day.is_none() {
        (now.clone(), now.add(days(py, count.extract()?)?)?)
    } else {
        (midnight(&day, &zone)?, midnight(&end.add(days(py, 1)?)?, &zone)?)
    };
    let window = Window {
        zone,
        utc: time(py)?.getattr("UTC")?,
        lower,
        cutoff,
        day,
        end_day,
        location,
        targeted,
        overview,
        limit: limit.extract()?,
        query: PyString::new(py, " ")
            .call_method1("join", (query.call_method0("split")?,))?
            .call_method0("casefold")?
            .extract()?,
    };
    match window.read(&opt("request")?, &id) {
        Err(e) if e.is_instance_of::<PyOSError>(py) => failure(py, "family_calendar_unavailable"),
        Err(e)
            if e.is_instance_of::<PyValueError>(py)
                || e.is_instance_of::<PyOverflowError>(py)
                || e.is_instance_of::<PyRecursionError>(py) =>
        {
            failure(py, "family_calendar_invalid_response")
        }
        value => value,
    }
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    exports!(m, ha_calendar_dates, ha_calendar_read)
}
