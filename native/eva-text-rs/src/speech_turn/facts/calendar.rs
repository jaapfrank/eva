//! Closed calendar calculations for admitted turns, after context selection.
//! No agenda, user details, external clock or inferred year. Use the same
//! local civil day as the public clock. Let datetime.date validate dates,
//! ISO week years and ordinal arithmetic across DST and leap days.
use super::{full, LazyLock, Regex, DAYS};
use pyo3::exceptions::{PyOverflowError, PyValueError};
use pyo3::prelude::*;

const MONTHS: [&str; 12] = [
    "januari",
    "februari",
    "maart",
    "april",
    "mei",
    "juni",
    "juli",
    "augustus",
    "september",
    "oktober",
    "november",
    "december",
];
const SMALL: [&str; 15] = [
    "nul", "een", "twee", "drie", "vier", "vijf", "zes", "zeven", "acht", "negen", "tien", "elf", "twaalf",
    "dertien", "veertien",
];

#[derive(Clone, Copy)]
enum Day {
    Date(i32, i32, i32),
    StartOfWeek(i32, i32),
    Offset(i32),
}

enum Query {
    Day(Day),
    Week(Day),
    Between(Day, Day),
    Until(Day),
    Since(Day),
}

fn digits(s: &str, width: usize) -> Option<i32> {
    (s.len() == width && s.bytes().all(|b| b.is_ascii_digit()))
        .then(|| s.parse().ok())
        .flatten()
}

fn offset(s: &str) -> Option<i32> {
    let (amount, unit) = s.split_once(' ')?;
    let n = if amount == "één" {
        1
    } else if let Some(i) = SMALL.iter().position(|&w| w == amount) {
        i as i32
    } else {
        digits(amount, amount.len().min(4))?
    };
    match (n, unit) {
        (1, "dag") | (2..=9999, "dagen") => Some(n),
        (1, "week") | (2..=9999, "weken") => Some(n * 7),
        _ => None,
    }
}

fn day(s: &str) -> Option<Day> {
    let d = match s {
        "eergisteren" => Day::Offset(-2),
        "gisteren" => Day::Offset(-1),
        "vandaag" => Day::Offset(0),
        "morgen" => Day::Offset(1),
        "overmorgen" => Day::Offset(2),
        _ if s.starts_with("over ") => Day::Offset(offset(&s[5..])?),
        _ if s.ends_with(" geleden") => Day::Offset(-offset(s.strip_suffix(" geleden")?)?),
        _ if s.contains('-') => {
            let (y, md) = s.split_once('-')?;
            let (m, d) = md.split_once('-')?;
            Day::Date(digits(y, 4)?, digits(m, 2)?, digits(d, 2)?)
        }
        _ => {
            let (d, rest) = s.split_once(' ')?;
            let (m, y) = rest.split_once(' ')?;
            let month = MONTHS.iter().position(|&name| name == m)? as i32 + 1;
            Day::Date(digits(y, 4)?, month, digits(d, d.len().min(2))?)
        }
    };
    Some(d)
}

fn parse(text: &str) -> Option<Query> {
    static ASK: LazyLock<Regex> = LazyLock::new(|| {
        full(concat!(
            r"(?P<focus>(?:op )?welke (?:week)?dag(?: van de week)?|welke datum|",
            r"wat (?:is|was) de datum|(?:in )?welke week|welk weeknummer|wat (?:is|was) het weeknummer) ",
            r"(?:(?:is|was|valt|viel|heeft)(?: het)? )?(?:op |van )?(?P<day>.+)"
        ))
    });
    static INTERVAL: LazyLock<Regex> = LazyLock::new(|| {
        full(r"hoe ?veel dagen (?:(?:zitten|liggen|zijn) er )?(?:nog )?(tussen|tot|sinds) (.+)")
    });
    static START: LazyLock<Regex> =
        LazyLock::new(|| full(r"wanneer (?:begint|begon|start) week ([0-9]{1,2}) (?:van |in )?([0-9]{4})"));
    let s = text.trim_end_matches(['?', '.']).trim_end();
    let s = s
        .strip_prefix("eva, ")
        .or_else(|| s.strip_prefix("eva "))
        .unwrap_or(s);
    if let Some(m) = ASK.captures(s) {
        let target = day(&m["day"])?;
        return Some(match &m["focus"] {
            "welke week"
            | "in welke week"
            | "welk weeknummer"
            | "wat is het weeknummer"
            | "wat was het weeknummer" => Query::Week(target),
            _ => Query::Day(target),
        });
    }
    if let Some(m) = INTERVAL.captures(s) {
        return Some(match &m[1] {
            "tot" => Query::Until(day(&m[2])?),
            "sinds" => Query::Since(day(&m[2])?),
            "tussen" => {
                let (a, b) = m[2].split_once(" en ")?;
                Query::Between(day(a)?, day(b)?)
            }
            _ => return None,
        });
    }
    let m = START.captures(s)?;
    Some(Query::Day(Day::StartOfWeek(
        m[2].parse().ok()?,
        m[1].parse().ok()?,
    )))
}

type Obj<'p> = Bound<'p, PyAny>;

fn parsed(text: &str) -> Option<Query> {
    if text.len() > 240 || text.chars().any(char::is_control) {
        return None;
    }
    parse(
        &text
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ")
            .to_lowercase(),
    )
}

fn fixed_date<'p>(date: &Obj<'p>, day: Day) -> PyResult<Option<Obj<'p>>> {
    match day {
        Day::Date(y, m, d) => date.call1((y, m, d)).map(Some),
        Day::StartOfWeek(y, w) => date.call_method1("fromisocalendar", (y, w, 1)).map(Some),
        Day::Offset(_) => Ok(None),
    }
}

fn invalid_date(py: Python<'_>, err: &PyErr) -> bool {
    err.is_instance_of::<PyValueError>(py) || err.is_instance_of::<PyOverflowError>(py)
}

/// Recognize a previous calendar question without consulting today's clock.
/// None is unrelated text. A malformed civil date must not fall through to
/// the broader historical question grammar.
pub(crate) fn calendar_request(py: Python<'_>, text: &str) -> PyResult<Option<bool>> {
    // The history scanner has already lowercased the message. Avoid
    // normalizing every unrelated conversational line a second time.
    if !text.contains("dag") && !text.contains("week") && !text.contains("datum") {
        return Ok(None);
    }
    let Some(query) = parsed(text) else {
        return Ok(None);
    };
    let date = py.import("datetime")?.getattr("date")?;
    let (a, b) = match query {
        Query::Between(a, b) => (a, Some(b)),
        Query::Day(a) | Query::Week(a) | Query::Until(a) | Query::Since(a) => (a, None),
    };
    for day in std::iter::once(a).chain(b) {
        if let Err(err) = fixed_date(&date, day) {
            if invalid_date(py, &err) {
                return Ok(Some(false));
            }
            return Err(err);
        }
    }
    Ok(Some(true))
}

fn calculate(query: Query, today: &Obj<'_>) -> PyResult<Option<String>> {
    let py = today.py();
    let date = py.import("datetime")?.getattr("date")?;
    let ordinal = |d: &Obj<'_>| d.call_method0("toordinal")?.extract::<i32>();
    let mut local = None;
    let mut resolve = |value: Day| -> PyResult<Obj<'_>> {
        if let Day::Offset(delta) = value {
            let start = match local {
                Some(v) => v,
                None => {
                    let value = ordinal(&today.call0()?)?;
                    local = Some(value);
                    value
                }
            };
            date.call_method1("fromordinal", (start + delta,))
        } else {
            fixed_date(&date, value)?.ok_or_else(|| PyValueError::new_err("invalid calendar day"))
        }
    };
    let answer = match query {
        Query::Day(value) | Query::Week(value) => {
            let d = resolve(value)?;
            let month = d.getattr("month")?.extract::<usize>()?;
            let stamp = format!(
                "{} {} {}",
                d.getattr("day")?,
                MONTHS[month - 1],
                d.getattr("year")?
            );
            if matches!(query, Query::Week(_)) {
                let week = d.call_method0("isocalendar")?;
                format!(
                    "{stamp} valt in week {} van {}.",
                    week.getattr("week")?,
                    week.getattr("year")?
                )
            } else {
                let weekday = DAYS[d.call_method0("weekday")?.extract::<usize>()?];
                format!("{}{} {stamp}.", weekday[..1].to_uppercase(), &weekday[1..])
            }
        }
        Query::Between(_, _) | Query::Until(_) | Query::Since(_) => {
            let today = Day::Offset(0);
            let (a, b) = match query {
                Query::Between(a, b) => (a, b),
                Query::Until(b) => (today, b),
                Query::Since(a) => (a, today),
                _ => unreachable!(),
            };
            let delta = ordinal(&resolve(b)?)? - ordinal(&resolve(a)?)?;
            if delta < 0 && !matches!(query, Query::Between(_, _)) {
                return Ok(None);
            }
            let n = delta.abs();
            format!("{n} {}.", if n == 1 { "dag" } else { "dagen" })
        }
    };
    Ok(Some(answer))
}

#[pyfunction]
pub(super) fn voice_calendar(text: &str, recent: &Obj<'_>, today: &Obj<'_>) -> PyResult<Option<String>> {
    let Some(query) = parsed(text) else {
        return Ok(None);
    };
    if crate::prompt_rules::needs_context(recent)? {
        return Ok(None);
    }
    match calculate(query, today) {
        Err(err) if invalid_date(today.py(), &err) => Ok(None),
        result => result,
    }
}
