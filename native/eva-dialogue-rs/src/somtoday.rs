//! Read-only portal policy. The browser remains the sole owner of DOM handles,
//! authentication and publication. Never persist an assessment title.
use super::Obj;
use pyo3::exceptions::{PyException, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString};
use std::collections::{HashMap, HashSet};

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(somtoday_origin, m)?)?;
    m.add_function(wrap_pyfunction!(somtoday_table, m)?)?;
    m.add_function(wrap_pyfunction!(somtoday_read, m)?)?;
    m.add_function(wrap_pyfunction!(somtoday_week, m)?)?;
    m.add_function(wrap_pyfunction!(somtoday_lessons, m)?)?;
    m.add_function(wrap_pyfunction!(somtoday_date, m)?)?;
    m.add_function(wrap_pyfunction!(somtoday_task, m)?)?;
    m.add_function(wrap_pyfunction!(somtoday_pending, m)?)?;
    m.add_function(wrap_pyfunction!(somtoday_grades, m)?)
}

#[pyfunction]
fn somtoday_origin(url: &Obj<'_>) -> PyResult<bool> {
    if !url.getattr("scheme")?.eq("https")? || !url.getattr("username")?.is_none()
        || !url.getattr("password")?.is_none() { return Ok(false); }
    let port = url.getattr("port")?;
    Ok((port.is_none() || port.eq(443)?) && matches!(url.getattr("hostname")?.extract::<&str>(),
        Ok("somtoday.nl" | "leerling.somtoday.nl" | "elo.somtoday.nl" | "ouder.somtoday.nl")))
}

fn valid(api: &Obj<'_>, name: &str, rows: &Obj<'_>) -> PyResult<bool> {
    let doc = PyDict::new(api.py());
    doc.set_item("sections", vec![name])?;
    doc.set_item(name, rows)?;
    api.get_item("valid_snapshot")?.call1((doc,))?.is_truthy()
}

#[pyfunction]
fn somtoday_table<'p>(api: &Obj<'p>, section: &str, headers: &Obj<'p>, rows: &Obj<'p>)
    -> PyResult<Option<Bound<'p, PyList>>> {
    let fields = api.get_item("FIELDS")?.get_item(section)?;
    let required = fields.get_item(0)?;
    let optional = fields.get_item(1)?;
    let labels = api.get_item("COLUMNS")?;
    let mut keys = HashSet::new();
    let mut columns = vec![];
    for (i, header) in headers.try_iter()?.enumerate() {
        let name = header?.call_method0("strip")?.call_method0("casefold")?;
        let key = labels.call_method1("get", (name,))?;
        if required.contains(&key)? || optional.contains(&key)? || (section != "grades" && key.eq("time")?) {
            let key: String = key.extract()?;
            if !keys.insert(key.clone()) { return Ok(None); }
            columns.push((i, key));
        }
    }
    if !required.le(keys)? || !rows.is_truthy()? || rows.len()? > 80 { return Ok(None); }
    let result = PyList::empty(api.py());
    let separator = PyString::new(api.py(), " ");
    for row in rows.try_iter()? {
        let row = row?;
        if row.len()? != headers.len()? { return Ok(None); }
        let values = PyDict::new(api.py());
        for (i, key) in &columns {
            let value = row.get_item(*i)?;
            if value.call_method0("strip")?.is_truthy()? {
                values.set_item(key, separator.call_method1("join", (value.call_method0("split")?,))?)?;
            }
        }
        if !required.le(values.call_method0("keys")?)? { return Ok(None); }
        if values.contains("time")? {
            let time = values.call_method1("pop", ("time",))?;
            values.set_item("when", format!("{} {}", values.as_any().get_item("when")?, time))?;
        }
        result.append(values)?;
    }
    Ok(valid(api, section, &result)?.then_some(result))
}

// Browser failures are isolated to the open section. Any profile mismatch
// invalidates the combined result, including sections already collected.
#[pyfunction]
fn somtoday_read<'p>(api: &Obj<'p>, page: &Obj<'p>, student: &Obj<'p>, parent: bool)
    -> PyResult<Bound<'p, PyDict>> {
    let py = api.py();
    let visible = || api.get_item("student_visible")?.call1((page, student))?.is_truthy();
    let result = PyDict::new(py);
    let sections = PyList::empty(py);
    result.set_item("sections", &sections)?;
    let names = if parent { vec!["Rooster".into(), "Cijfers".into()] }
        else { api.get_item("LABELS")?.call_method0("keys")?.try_iter()?
            .map(|n| n?.extract::<String>()).collect::<PyResult<Vec<_>>>()? };
    for label in names {
        if !parent && !visible()? { return Ok(PyDict::new(py)); }
        let read = || -> PyResult<bool> {
            if parent {
                if !api.get_item("_open_parent_tab")?.call1((page, student, &label))?.is_truthy()? { return Ok(true); }
                let reader = if label == "Rooster" { "_calendar" } else { "_results" };
                let rows = api.get_item(reader)?.call1((page, student))?;
                if !visible()? { return Ok(false); }
                for (key, values) in rows.cast::<PyDict>()?.iter() {
                    if valid(api, key.extract()?, &values)? {
                        sections.append(&key)?;
                        result.set_item(key, values)?;
                    }
                }
            } else {
                let rows = api.get_item("read_section")?.call1((page, &label, student))?;
                if rows.is_truthy()? {
                    sections.append(&label)?;
                    result.set_item(label, rows)?;
                }
            }
            Ok(true)
        };
        match read() {
            Ok(false) => return Ok(PyDict::new(py)),
            Ok(true) => (),
            Err(e) if e.is_instance_of::<PyException>(py) => continue,
            Err(e) => return Err(e),
        }
    }
    if visible()? { Ok(result) } else { Ok(PyDict::new(py)) }
}

fn day_at<'p>(monday: &Obj<'p>, delta: &Obj<'p>, i: usize) -> PyResult<Obj<'p>> {
    monday.add(delta.call1((i,))?)
}

#[pyfunction]
fn somtoday_week(numbers: &Obj<'_>, monday: &Obj<'_>, delta: &Obj<'_>) -> PyResult<bool> {
    if !matches!(numbers.len()?, 5 | 7) { return Ok(false); }
    for (i, value) in numbers.try_iter()?.enumerate() {
        if !value?.eq(day_at(monday, delta, i)?.getattr("day")?.str()?)? { return Ok(false); }
    }
    Ok(true)
}

fn unpack<'p, const N: usize>(value: &Obj<'p>) -> PyResult<[Obj<'p>; N]> {
    value.try_iter()?.collect::<PyResult<Vec<_>>>()?.try_into()
        .map_err(|_| PyValueError::new_err("unexpected number of visible school fields"))
}

#[pyfunction]
fn somtoday_lessons<'p>(api: &Obj<'p>, columns: &Obj<'p>, monday: &Obj<'p>) -> PyResult<Bound<'p, PyList>> {
    let delta = api.get_item("timedelta")?;
    let clean = api.get_item("_clean")?;
    let clock = api.get_item("_CLOCK")?;
    let rows = PyList::empty(api.py());
    for (i, column) in columns.try_iter()?.enumerate() {
        let day = day_at(monday, &delta, i)?.call_method0("isoformat")?;
        for entry in column?.try_iter()? {
            let [subject, badge, room, lesson] = unpack(&entry?)?;
            if !badge.is_truthy()? { continue; }
            let time = clock.call_method1("search", (badge.call_method0("strip")?,))?;
            if time.is_none() || !subject.is_truthy()? { continue; }
            let row = PyDict::new(api.py());
            row.set_item("subject", clean.call1((subject,))?)?;
            row.set_item("when", format!("{} {}", day, time.get_item(0)?.call_method1("zfill", (5,))?))?;
            if room.is_truthy()? && lesson.is_truthy()? { row.set_item("room", clean.call1((room,))?)?; }
            rows.append(row)?;
        }
    }
    Ok(rows)
}

#[pyfunction]
fn somtoday_date(value: &Obj<'_>, day: &Obj<'_>, delta: i64) -> PyResult<bool> {
    const DAYS: [&str; 7] = ["maandag","dinsdag","woensdag","donderdag","vrijdag","zaterdag","zondag"];
    const MONTHS: [&str; 12] = ["januari","februari","maart","april","mei","juni","juli","augustus",
        "september","oktober","november","december"];
    let mut parts = value.call_method0("casefold")?.call_method1("replace", (".", ""))?
        .call_method1("replace", (",", ""))?.call_method0("split")?.extract::<Vec<String>>()?;
    if parts.len() == 4 && day.getattr("year")?.str()?.as_any().eq(&parts[3])? { parts.pop(); }
    let [wd, num, name] = parts.as_slice() else { return Ok(false); };
    let Some(weekday) = DAYS.get(day.call_method0("weekday")?.extract::<usize>()?) else { return Ok(false); };
    let month_num: usize = day.getattr("month")?.extract()?;
    let Some(month) = MONTHS.get(month_num.wrapping_sub(1)) else { return Ok(false); };
    let date: u8 = day.getattr("day")?.extract()?;
    let relative = match delta { -1 => "gisteren", 0 => "vandaag", 1 => "morgen", _ => "" };
    Ok((wd == *weekday || wd == &weekday[..2] || wd == relative)
        && (*num == date.to_string() || *num == format!("{date:02}"))
        && (name == *month || name == &month[..3] || (month_num == 9 && name == "sept")))
}

#[pyfunction]
fn somtoday_task<'p>(clean: &Obj<'p>, subject: &Obj<'p>, day: &Obj<'p>, kind: &Obj<'p>, lines: &Obj<'p>)
    -> PyResult<Option<Bound<'p, PyDict>>> {
    let mut seen = HashSet::new();
    let mut parts = Vec::new();
    for line in lines.try_iter()? {
        let line: String = line?.call_method0("strip")?.extract()?;
        if !line.is_empty() && seen.insert(line.clone()) { parts.push(line); }
    }
    let text = clean.call1((parts.join(" • "), 1200))?;
    if !text.is_truthy()? || !kind.is_truthy()? { return Ok(None); }
    let row = PyDict::new(subject.py());
    row.set_item("subject", clean.call1((subject,))?)?;
    row.set_item("when", day.call_method0("isoformat")?)?;
    row.set_item("kind", clean.call1((kind,))?)?;
    row.set_item("detail", text)?;
    Ok(Some(row))
}

#[pyfunction]
fn somtoday_pending(pattern: &Obj<'_>, labels: &Obj<'_>, total: usize) -> PyResult<Option<usize>> {
    if !labels.is_truthy()? { return Ok(Some(0)); }
    let tally = pattern.call_method1("fullmatch", (labels.get_item(0)?.call_method0("strip")?,))?;
    if tally.is_none() || labels.len()? != 1 { return Ok(None); }
    let int = pattern.py().import("builtins")?.getattr("int")?;
    let pending = int.call1((tally.get_item(2)?,))?.sub(int.call1((tally.get_item(1)?,))?)?;
    if pending.lt(0)? || pending.gt(20)? { return Ok(None); }
    let pending = pending.extract::<usize>()?;
    Ok((total <= 24 - pending).then_some(pending))
}

fn usable(name: &Obj<'_>, value: &Obj<'_>) -> PyResult<bool> {
    Ok(name.is_truthy()? && value.is_truthy()?
        && !matches!(value.call_method0("strip")?.extract::<&str>()?, "-" | "–"))
}

#[pyfunction]
fn somtoday_grades<'p>(api: &Obj<'p>, rows: &Bound<'p, PyList>, items: &Obj<'p>, averages: bool) -> PyResult<()> {
    let clean = api.get_item("_clean")?;
    if !averages {
        let result_row = api.get_item("_ResultRow")?;
        let digest = api.get_item("_snapshot")?.getattr("grade_digest")?;
        let date = api.get_item("_GRADE_DATE")?;
        for entry in items.try_iter()? {
            let [subject, result, weight, subtitle] = unpack(&entry?)?;
            if !usable(&subject, &result)? { continue; }
            let row = result_row.call0()?;
            row.set_item("subject", clean.call1((subject,))?)?;
            row.set_item("result", clean.call1((result,))?)?;
            if weight.is_truthy()? { row.set_item("weight", clean.call1((weight,))?)?; }
            if subtitle.is_truthy()? {
                let parts = subtitle.call_method1("partition", ("•",))?;
                let label = parts.get_item(0)?.call_method0("strip")?;
                let title = parts.get_item(2)?;
                if title.call_method0("strip")?.is_truthy()? {
                    let folded = clean.call1((title, 180))?.call_method0("casefold")?;
                    row.setattr("title_digest", digest.call1((folded,))?)?;
                }
                if date.call_method1("fullmatch", (&label,))?.is_truthy()? { row.set_item("when", label)?; }
            }
            rows.append(row)?;
        }
        return Ok(());
    }

    // Only a unique displayed subject may carry a portal average. Include
    // blank/dash rows in the ambiguity check; never infer or recompute a grade.
    let mut counts = HashMap::new();
    let mut values = Vec::new();
    for entry in items.try_iter()? {
        let [name, value] = unpack(&entry?)?;
        if !name.is_truthy()? { continue; }
        let subject = clean.call1((&name,))?;
        let key = subject.call_method0("casefold")?.extract::<String>()?;
        *counts.entry(key.clone()).or_insert(0usize) += 1;
        if usable(&name, &value)? { values.push((key, subject, value)); }
    }
    let mut subjects: HashMap<String, Vec<_>> = HashMap::new();
    for row in rows.iter() {
        let key = row.get_item("subject")?.call_method0("casefold")?.extract::<String>()?;
        subjects.entry(key).or_default().push(row);
    }
    for (key, subject, value) in values {
        if counts[&key] != 1 { continue; }
        let average = clean.call1((value,))?;
        if let Some(matches) = subjects.get(&key) {
            for row in matches { row.set_item("average", &average)?; }
        } else {
            let row = PyDict::new(api.py());
            row.set_item("subject", subject)?;
            row.set_item("average", average)?;
            rows.append(row)?;
        }
    }
    Ok(())
}
