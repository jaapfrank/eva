//! Recorder evidence reduction for Eva's Home Assistant adapter. Never infer
//! missing states. Keep only the 32 newest matching transitions for the wire.
use super::Obj;
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedStr;
use pyo3::types::{PyDict, PyList, PyString, PyTuple};
use std::collections::VecDeque;

struct Row<'py> {
    at: i64,
    member: usize,
    value: PyBackedStr,
    stamp: Obj<'py>,
}

struct Clock<'py> {
    parse: Obj<'py>,
    origin: Obj<'py>,
    zone: Obj<'py>,
    options: Bound<'py, PyDict>,
}

impl<'py> Clock<'py> {
    fn parse(&self, stamp: &Obj<'py>) -> PyResult<Obj<'py>> {
        let local = stamp.call_method1("replace", ("Z", "+00:00"))?;
        let parsed = self.parse.call1((local,)).map_err(|e| {
            if e.is_instance_of::<PyValueError>(stamp.py()) {
                let err = invalid("timestamp is invalid");
                err.set_cause(stamp.py(), Some(e));
                err
            } else {
                e
            }
        })?;
        if parsed.getattr("tzinfo")?.is_none() || parsed.call_method0("utcoffset")?.is_none() {
            return Err(invalid("timestamp has no time zone"));
        }
        Ok(parsed)
    }

    fn instant(&self, time: &Obj<'py>) -> PyResult<i64> {
        // Preserve microseconds across UTC offsets and repeated local hours.
        let delta = time.sub(&self.origin)?;
        let py = time.py();
        let days = delta.getattr(pyo3::intern!(py, "days"))?.extract::<i64>()?;
        let seconds = delta
            .getattr(pyo3::intern!(py, "seconds"))?
            .extract::<i64>()?;
        let micros = delta
            .getattr(pyo3::intern!(py, "microseconds"))?
            .extract::<i64>()?;
        Ok((days * 86400 + seconds) * 1_000_000 + micros)
    }

    fn series(&self, raw: Obj<'py>, id: &Obj<'py>, member: usize) -> PyResult<Vec<Row<'py>>> {
        let outer = raw
            .cast::<PyList>()
            .map_err(|_| invalid("response is invalid"))?;
        if outer.len() > 1 {
            return Err(invalid("response is invalid"));
        }
        if outer.is_empty() {
            return Ok(Vec::new());
        }
        let rows = outer.get_item(0)?;
        let bad_size =
            || PyRuntimeError::new_err("Home Assistant entity history is invalid or too large");
        let series = rows.cast::<PyList>().map_err(|_| bad_size())?;
        if series.len() > 10_000 {
            return Err(bad_size());
        }
        let mut out = Vec::with_capacity(series.len());
        for entry in series.iter() {
            let item = entry
                .cast::<PyDict>()
                .map_err(|_| invalid("item is invalid"))?;
            if let Some(key) = item.get_item("entity_id")? {
                if !key.eq(id)? {
                    return Err(invalid("item is invalid"));
                }
            }
            let evidence = || invalid("item lacks state evidence");
            let value = item
                .get_item("state")?
                .filter(|s| s.is_instance_of::<PyString>())
                .ok_or_else(evidence)?;
            let stamp = item
                .get_item("last_changed")?
                .filter(|s| s.is_instance_of::<PyString>())
                .ok_or_else(evidence)?;
            let at = self.instant(&self.parse(&stamp)?)?;
            out.push(Row {
                at,
                member,
                value: value.extract()?,
                stamp,
            });
        }
        out.sort_by_key(|row| row.at);
        Ok(out)
    }

    fn render(
        &self,
        output: &Bound<'py, PyList>,
        stamp: &Obj<'py>,
        before: &str,
        after: &str,
        duration: Option<i64>,
    ) -> PyResult<()> {
        let changed = self
            .parse(stamp)?
            .call_method1("astimezone", (&self.zone,))?
            .call_method("isoformat", (), Some(&self.options))?;
        let item = kw!(output.py(), "changed_at"=>changed, "from"=>before);
        if let Some(seconds) = duration {
            item.set_item("stable_for_seconds", seconds)?;
        }
        item.set_item("to", after)?;
        output.append(item)
    }
}

fn invalid(message: &str) -> PyErr {
    PyRuntimeError::new_err(format!("Home Assistant history {message}"))
}

fn push<T>(queue: &mut VecDeque<T>, value: T) {
    if queue.len() == 32 {
        queue.pop_front();
    }
    queue.push_back(value);
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub(super) fn recorder_matches<'py>(
    py: Python<'py>,
    payloads: &Bound<'py, PyList>,
    ids: &Bound<'py, PyTuple>,
    target: &str,
    start: &Obj<'py>,
    end: &Obj<'py>,
    zone: &Obj<'py>,
    group: bool,
) -> PyResult<Bound<'py, PyList>> {
    if payloads.len() != ids.len() || (!group && ids.len() != 1) {
        return Err(PyRuntimeError::new_err(
            "Home Assistant group history response is incomplete",
        ));
    }
    let datetime = py.import("datetime")?;
    let dt = datetime.getattr("datetime")?;
    let clock = Clock {
        parse: dt.getattr("fromisoformat")?,
        origin: dt.call(
            (1970, 1, 1),
            Some(&kw!(py,"tzinfo"=>datetime.getattr("UTC")?)),
        )?,
        zone: zone.clone(),
        options: kw!(py,"timespec"=>"seconds"),
    };
    let from = clock.instant(start)?;
    let until = clock.instant(end)?;
    let accept = |state: &str| target == "any" || state == target;
    let output = PyList::empty(py);
    if !group {
        let rows = clock.series(payloads.get_item(0)?, &ids.get_item(0)?, 0)?;
        let mut matches = VecDeque::new();
        for pair in rows.windows(2) {
            let change = &pair[1];
            if (from..until).contains(&change.at)
                && *change.value != *pair[0].value
                && accept(&change.value)
            {
                push(&mut matches, pair);
            }
        }
        for pair in matches {
            clock.render(
                &output,
                &pair[1].stamp,
                &pair[0].value,
                &pair[1].value,
                None,
            )?;
        }
        return Ok(output);
    }
    let names = ids.extract::<Vec<String>>()?;
    let mut on = vec![false; ids.len()];
    let mut changes = Vec::new();
    for (i, payload) in payloads.iter().enumerate() {
        let mut rows = clock.series(payload, &ids.get_item(i)?, i)?.into_iter();
        let first = rows.next().ok_or_else(|| {
            PyRuntimeError::new_err("Home Assistant group member has no history evidence")
        })?;
        on[i] = &*first.value == "on";
        changes.extend(rows.filter(|r| (from..until).contains(&r.at)));
    }
    // Preserve the timestamp, entity and state tie breakers of sorted tuples.
    changes.sort_unstable_by(|a, b| {
        a.at.cmp(&b.at)
            .then_with(|| names[a.member].cmp(&names[b.member]))
            .then_with(|| a.value.as_bytes().cmp(b.value.as_bytes()))
    });
    let mut active = on.iter().filter(|v| **v).count();
    let mut pending: Option<(&Row<'py>, &str, &str)> = None;
    let mut matches = VecDeque::new();
    let mut settle = |row: &'_ Row<'py>, before: &'static str, after: &'static str, next: i64| {
        let seconds = (next - row.at) / 1_000_000;
        if seconds >= 30 && accept(after) {
            push(&mut matches, (row.stamp.clone(), before, after, seconds));
        }
    };
    for row in &changes {
        let was = active > 0;
        active -= usize::from(on[row.member]);
        on[row.member] = &*row.value == "on";
        active += usize::from(on[row.member]);
        if was == (active > 0) {
            continue;
        }
        if let Some((prior, before, after)) = pending {
            settle(prior, before, after, row.at);
        }
        pending = Some(if was {
            (row, "on", "off")
        } else {
            (row, "off", "on")
        });
    }
    if let Some((last, before, after)) = pending {
        settle(last, before, after, until);
    }
    for (stamp, before, after, seconds) in matches {
        clock.render(&output, &stamp, before, after, Some(seconds))?;
    }
    Ok(output)
}
