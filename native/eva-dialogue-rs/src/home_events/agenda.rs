//! Calendar bounds, source matching and completeness are evaluated on both
//! sides of the concurrent provider batch. Only the operator chooses family.
use super::controls::{completeness, ha_source_label, rejected};
use super::*;
fn fast(py: Python<'_>) -> PyResult<Bound<'_, PyModule>> {
    py.import("eva.providers.smart_home_fast_actions")
}
#[pyfunction]
fn ha_agenda_plan<'p>(
    args: &Map<'p>,
    today: &Obj<'p>,
    family: bool,
) -> PyResult<(Obj<'p>, Obj<'p>, usize, String, String)> {
    let py = args.py();
    let invalid = |keys: &[&str]| rejected(py, keys, None);
    let common = ["operation", "calendar_date", "calendar_limit"];
    for (key, value) in args.iter() {
        let key = key.extract::<String>()?;
        if !value.is_none()
            && !common.contains(&key.as_str())
            && (family || !matches!(key.as_str(), "calendar_query" | "target"))
        {
            if family {
                return Err(invalid(&common));
            }
            return Err(invalid(&["operation", "calendar_date", "calendar_limit", "target"]));
        }
    }
    let label = get(args.as_any(), "calendar_date")?;
    let limit = get(args.as_any(), "calendar_limit")?;
    let valid_limit = limit.is_none()
        || limit.is_exact_instance_of::<PyInt>() && integer(&limit, 1, if family { 5 } else { 15 })?;
    if family {
        let text = label.extract::<String>().unwrap_or_default();
        if !valid_limit
            || !label.is_none()
                && !(text.len() == 10
                    && text.bytes().enumerate().all(|(i, b)| {
                        if matches!(i, 4 | 7) {
                            b == b'-'
                        } else {
                            b.is_ascii_digit()
                        }
                    }))
        {
            return Err(invalid(&["calendar_date", "calendar_limit"]));
        }
        let (day, end) =
            calendar::ha_calendar_dates(&label, today, false).map_err(|_| invalid(&["calendar_date"]))?;
        if !day.is_none() && day.sub(today)?.getattr("days")?.extract::<i64>()?.abs() > 31 {
            return Err(invalid(&["calendar_date"]));
        }
        let n = limit.extract().unwrap_or(if day.is_none() { 1 } else { 5 });
        return Ok((day, end, n, String::new(), String::new()));
    }
    let target = get(args.as_any(), "target")?;
    if !valid_limit || !target.is_none() && (!target.is_instance_of::<PyString>() || target.len()? > 120) {
        return Err(invalid(&["calendar_date", "calendar_limit", "target"]));
    }
    let needle: String =
        fast(py)?.call_method1("_normalize_room_tokens", (target,))?.get_item(0)?.extract()?;
    let query = get(args.as_any(), "calendar_query")?;
    if !query.is_none() && !bounded(&query, 80)? {
        return Err(invalid(&["calendar_query"]));
    }
    let scope = || {
        rejected(py,&["target"],Some("Behoud de gevraagde periode. Kies één agenda als target en probeer opnieuw. Gebruik family_calendar voor de ingestelde gezinsagenda. Vraag alleen bij twijfel welke agenda."))
    };
    let dates = calendar::ha_calendar_dates(&label, today, !needle.is_empty());
    let (day,end)=match dates{
        Ok(value)=>value,
        Err(e) if e.is_instance(py,&fast(py)?.getattr("CalendarScopeRequired")?)=>return Err(scope()),
        Err(e) if e.is_instance_of::<PyValueError>(py)=>return Err(rejected(py,&["calendar_date"],Some("Controleer de datums en de volgorde. Splits lange periodes in maximaal 731 dagen per agenda. Zoeken kan tot 31 dagen terug en vijf jaar vooruit."))),
        Err(e)=>return Err(e)
    };
    if !query.is_none() && needle.is_empty() {
        return Err(scope());
    }
    let n = limit.extract().unwrap_or(if !end.is_none() {
        15
    } else if !day.is_none() {
        10
    } else {
        5
    });
    Ok((day, end, n, needle, query.extract().unwrap_or_default()))
}
#[pyfunction]
fn ha_family_result<'p>(result: &Map<'p>, entity: &Obj<'p>) -> PyResult<Map<'p>> {
    let py = result.py();
    let ok = result.as_any().get_item("ok")?.is_truthy()?;
    let checked = PyList::empty(py);
    let failed = PyList::empty(py);
    if entity.is_truthy()? {
        let names = if ok { &checked } else { &failed };
        names.append(ha_source_label(py, "", entity.extract()?)?)?;
    }
    let output = row!(py,"status"=>if ok{"verified"}else{"unavailable"},"completeness"=>if ok{"complete"}else{"unavailable"},
        "sources_checked"=>checked,"sources_unavailable"=>failed,"operation"=>"read_family_calendar");
    output.call_method1("update", (result,))?;
    Ok(output)
}
#[pyfunction]
fn ha_agenda_sources<'p>(
    rows: &Obj<'p>,
    needle: &str,
    day: &Obj<'p>,
    end: &Obj<'p>,
    zone: &Obj<'p>,
) -> PyResult<(List<'p>, usize, Map<'p>)> {
    let py = rows.py();
    let module = fast(py)?;
    let period = row!(py,"operation"=>"read_calendars");
    if !end.is_none() {
        period.set_item("start_date", day.call_method0("isoformat")?)?;
        period.set_item("end_date", end.call_method0("isoformat")?)?;
        period.set_item("timezone", zone.getattr("key")?)?
    } else if !day.is_none() {
        period.set_item("local_date", day.call_method0("isoformat")?)?
    }
    let missing = |reason: &str| -> PyResult<(List<'p>, usize, Map<'p>)> {
        period.set_item(
            "status",
            if reason == "invalid_calendar_list" { "unavailable" } else { "target_not_found" },
        )?;
        period.set_item("reason", reason)?;
        period.set_item("completeness", "unavailable")?;
        period.set_item("ok", false)?;
        for key in ["sources_checked", "sources_unavailable", "events"] {
            period.set_item(key, PyList::empty(py))?;
        }
        Ok((PyList::empty(py), 0, period.clone()))
    };
    let Ok(rows) = rows.cast::<PyList>() else { return missing("invalid_calendar_list") };
    let validate = module.getattr("configured_family_calendar_entity")?;
    let valid = PyList::empty(py);
    let family = if needle == "family_calendar" { validate.call0()? } else { none(py) };
    for row in rows.iter() {
        if !row.is_instance_of::<PyDict>() {
            continue;
        }
        let id = validate.call1((val(&row, "entity_id")?,))?;
        if !id.is_truthy()? || needle == "family_calendar" && !id.eq(&family)? {
            continue;
        }
        let label = ha_source_label(py, &val(&row, "name")?, id.extract()?)?;
        valid.append((id, label))?;
    }
    let skipped = if needle.is_empty() { rows.len() - valid.len() } else { 0 };
    let selected = if needle.is_empty() || needle == "family_calendar" {
        valid
    } else {
        module
            .call_method0("native_text")?
            .call_method1("ha_calendar", (valid, needle))?
            .cast_into::<PyList>()?
    };
    if !needle.is_empty() && selected.len() != 1 {
        return missing(if selected.is_empty() { "unknown_target" } else { "ambiguous_target" });
    }
    Ok((selected.get_slice(0, 12), skipped + selected.len().saturating_sub(12), period))
}
#[pyfunction]
fn ha_agenda_result<'p>(
    period: &Map<'p>,
    rows: &Obj<'p>,
    limit: usize,
    missing: usize,
    zone: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let py = period.py();
    let key = fast(py)?.getattr("calendar_sort_key")?;
    let checked = PyList::empty(py);
    let failed = PyList::empty(py);
    let mut truncated = false;
    let combined = PyList::empty(py);
    for row in rows.try_iter()? {
        let row = row?;
        let name = row.get_item(0)?;
        let result = row.get_item(1)?;
        truncated |= get(&result, "truncated")?.is_truthy()?;
        if !get(&result, "ok")?.is_truthy()? {
            failed.append(name)?;
            continue;
        }
        checked.append(&name)?;
        let events = get(&result, "events")?;
        if !events.is_truthy()? {
            continue;
        }
        for event in events.try_iter()? {
            let item = copy(&event?)?;
            item.set_item("calendar", &name)?;
            combined.append((key.call1((&item, zone))?, combined.len(), item))?
        }
    }
    combined.sort()?;
    truncated |= combined.len() > limit;
    let events = PyList::empty(py);
    for item in combined.iter().take(limit) {
        events.append(item.get_item(2)?)?;
    }
    let (status, level) =
        if truncated { ("partial", "partial") } else { completeness(checked.len(), failed.len() + missing) };
    let output = period.copy()?;
    output.call_method1("update",(row!(py,"status"=>status,"completeness"=>level,"ok"=>level=="complete","operation_kind"=>"read","calendars_checked"=>&checked,
        "sources_checked"=>&checked,"sources_unavailable"=>failed,"sources_not_checked_count"=>missing,"events"=>events,"truncated"=>truncated),))?;
    Ok(output)
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    exports!(m, ha_agenda_plan, ha_family_result, ha_agenda_sources, ha_agenda_result)
}
