//! Match the calendar in local wall time. Delegate only timezone transitions
//! to the host's ZoneInfo so all runtimes follow the same timezone database.
use super::Obj;
use pyo3::exceptions::{PyOverflowError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyFrozenSet};

struct Schedule {
    masks: [u64; 5],
    dom_wild: bool,
    dow_wild: bool,
}

// Keep the full Python integer grammar (including decimal Unicode and huge steps).
fn number<'py>(py: Python<'py>, s: &str) -> PyResult<Obj<'py>> {
    py.import("builtins")?.getattr("int")?.call1((s,))
}

fn field(py: Python<'_>, raw: &str, lo: u32, hi: u32, weekday: bool) -> PyResult<u64> {
    let mut mask = 0u64;
    for piece in raw.split(',') {
        let token = piece.trim();
        if token.is_empty() {
            return Err(PyValueError::new_err(format!(
                "Empty cron token in {}",
                raw.into_pyobject(py)?.repr()?
            )));
        }
        let (base, step) = match token.split_once('/') {
            Some((b, s)) => {
                let n = number(py, s)?;
                if n.le(0)? {
                    return Err(PyValueError::new_err(format!(
                        "Invalid cron step: {}",
                        n.str()?
                    )));
                }
                (b, if n.gt(hi)? { hi + 1 } else { n.extract()? })
            }
            None => (token, 1),
        };
        let (start, end) = if base == "*" {
            (lo, hi)
        } else {
            let (left, right) = match base.split_once('-') {
                Some((l, r)) => (number(py, l)?, number(py, r)?),
                None => {
                    let n = number(py, base)?;
                    let end = if base != token {
                        hi.into_pyobject(py)?.into_any()
                    } else {
                        n.clone()
                    };
                    (n, end)
                }
            };
            if left.lt(lo)? || right.gt(hi)? || left.gt(&right)? {
                return Err(PyValueError::new_err(format!(
                    "Cron range {}-{} outside {lo}..{hi}",
                    left.str()?,
                    right.str()?
                )));
            }
            (left.extract()?, right.extract()?)
        };
        for v in (start..=end).step_by(step as usize) {
            mask |= 1u64 << if weekday { (v + 6) % 7 } else { v };
        }
    }
    Ok(mask)
}

impl Schedule {
    fn parse(py: Python<'_>, expr: &str) -> PyResult<Self> {
        let fields = expr
            .split(|c: char| c.is_whitespace() || matches!(c, '\u{1c}'..='\u{1f}'))
            .filter(|f| !f.is_empty())
            .collect::<Vec<_>>();
        let [mi, hr, dom, mo, dow] = fields.as_slice() else {
            return Err(PyValueError::new_err(
                "Cron expression must have exactly 5 fields: min hour dom mon dow",
            ));
        };
        Ok(Self {
            masks: [
                field(py, mi, 0, 59, false)?,
                field(py, hr, 0, 23, false)?,
                field(py, dom, 1, 31, false)?,
                field(py, mo, 1, 12, false)?,
                field(py, dow, 0, 7, true)?,
            ],
            dom_wild: *dom == "*",
            dow_wild: *dow == "*",
        })
    }
    fn matches(&self, day: u32, month: u32, dow: u32) -> bool {
        let dom_ok = self.masks[2] & (1 << day) != 0;
        let dow_ok = self.masks[4] & (1 << dow) != 0;
        (self.masks[3] & (1 << month) != 0)
            && match (self.dom_wild, self.dow_wild) {
                (true, _) => dow_ok,
                (_, true) => dom_ok,
                _ => dom_ok || dow_ok,
            }
    }
}
fn members(mask: u64) -> impl Iterator<Item = u32> {
    (0..60).filter(move |v| mask & (1u64 << v) != 0)
}
#[pyfunction]
pub(super) fn cron_parse<'py>(
    py: Python<'py>,
    expr: &str,
    factory: &Obj<'py>,
) -> PyResult<Obj<'py>> {
    let s = Schedule::parse(py, expr)?;
    let set = |i: usize| PyFrozenSet::new(py, members(s.masks[i]).collect::<Vec<_>>());
    factory.call1((
        set(0)?,
        set(1)?,
        set(2)?,
        set(3)?,
        set(4)?,
        s.dom_wild,
        s.dow_wild,
    ))
}
fn last_day(y: u32, m: u32) -> u32 {
    match m {
        4 | 6 | 9 | 11 => 30,
        2 if y % 4 == 0 && (y % 100 != 0 || y % 400 == 0) => 29,
        2 => 28,
        _ => 31,
    }
}

#[pyfunction]
pub(super) fn cron_next<'py>(
    py: Python<'py>,
    expr: &str,
    tz_name: &Obj<'py>,
    after: &Obj<'py>,
) -> PyResult<Obj<'py>> {
    let s = Schedule::parse(py, expr)?;
    let api = py.import("eva.application.cron_schedule")?;
    let tz = api.call_method1("resolve_timezone", (tz_name,))?;
    let utc = api.getattr("timezone")?.getattr("utc")?;
    let opts = kw!(py,"tzinfo"=>&utc);
    let after = if after.getattr("tzinfo")?.is_truthy()? {
        after.call_method1("astimezone", (&utc,))?
    } else {
        after.call_method("replace", (), Some(&opts))?
    };
    let local = after.call_method1("astimezone", (&tz,))?;
    let mut y: u32 = local.getattr("year")?.extract()?;
    let mut m: u32 = local.getattr("month")?.extract()?;
    let mut d: u32 = local.getattr("day")?.extract()?;
    let mut wd: u32 = local.call_method0("weekday")?.extract()?;
    let mut start: u32 = local.getattr("hour")?.extract::<u32>()? * 60
        + local.getattr("minute")?.extract::<u32>()?;
    let until = y + 8;
    let wall = api.getattr("datetime")?;
    let zone = kw!(py,"tzinfo"=>&tz,"fold"=>0);
    while y <= until {
        if s.matches(d, m, wd) {
            for h in members(s.masks[1]) {
                for minute in members(s.masks[0]) {
                    if h * 60 + minute < start {
                        continue;
                    }
                    let candidate = wall.call((y, m, d, h, minute), Some(&zone))?;
                    let mut stamp = candidate.call_method1("astimezone", (&utc,))?;
                    let actual = stamp.call_method1("astimezone", (&tz,))?;
                    if !actual.getattr("hour")?.eq(h)? || !actual.getattr("minute")?.eq(minute)? {
                        // The wall clock skipped this time. Snap to the post-gap hour.
                        stamp = wall
                            .call(
                                (
                                    actual.getattr("year")?,
                                    actual.getattr("month")?,
                                    actual.getattr("day")?,
                                    actual.getattr("hour")?,
                                    0,
                                ),
                                Some(&zone),
                            )?
                            .call_method1("astimezone", (&utc,))?;
                    }
                    if stamp.gt(&after)? {
                        return Ok(stamp);
                    }
                }
            }
        }
        start = 0;
        wd = (wd + 1) % 7;
        d += 1;
        if d > last_day(y, m) {
            d = 1;
            m += 1;
            if m > 12 {
                m = 1;
                y += 1;
                if y > 9999 {
                    if s.masks[3] & (1 << 12) != 0 {
                        return Err(PyOverflowError::new_err("date value out of range"));
                    }
                    break;
                }
            }
        }
    }
    Err(PyValueError::new_err(format!(
        "No valid future cron fire time found for {}",
        expr.into_pyobject(py)?.repr()?
    )))
}
