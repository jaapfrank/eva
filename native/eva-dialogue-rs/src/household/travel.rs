//! Weather observations and route estimates. All HTTP and cache access stays in the adapter.
use super::*;
use pyo3::types::PyFloat;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(
        m,
        household_weather,
        household_cached_weather,
        household_route,
        household_trip,
        household_slot_due
    );
    Ok(())
}

pub(super) fn mapping(d: &Obj<'_>) -> PyResult<bool> {
    Ok(d.is_instance_of::<PyDict>()
        || d.is_instance(&d.py().import("collections.abc")?.getattr("Mapping")?)?)
}
fn first<'p>(d: &Obj<'p>, key: &str) -> PyResult<Option<Obj<'p>>> {
    if !mapping(d)? {
        return Ok(None);
    }
    let a = get(d, key)?;
    if a.is_instance_of::<PyList>() && !a.is_empty()? {
        Ok(Some(a.get_item(0)?))
    } else {
        Ok(None)
    }
}
fn number(v: &Obj<'_>) -> Option<f64> {
    if !(v.is_exact_instance_of::<PyInt>() || v.is_exact_instance_of::<PyFloat>()) {
        return None;
    }
    v.extract::<f64>().ok().filter(|n| n.is_finite())
}
fn decimal(py: Python<'_>, v: f64) -> PyResult<f64> {
    py.import("builtins")?.call_method1("round", (v, 1))?.extract()
}
#[pyfunction]
fn household_weather<'p>(data: &Obj<'p>, location: &str, now: f64) -> PyResult<(Obj<'p>, Obj<'p>)> {
    let py = data.py();
    let missing = || error("missing weather observation");
    if !mapping(data)? {
        return Err(missing());
    }
    let current = get(data, "current")?;
    if !mapping(&current)? {
        return Err(missing());
    }
    let temp = number(&get(&current, "temperature_2m")?).map(|n| decimal(py, n)).transpose()?;
    let code = get(&current, "weather_code")?;
    let code = code.is_exact_instance_of::<PyInt>().then(|| code.extract::<u8>().ok()).flatten();
    let condition = match code {
        Some(0) => "onbewolkt",
        Some(1) => "vrijwel onbewolkt",
        Some(2) => "half bewolkt",
        Some(3) => "bewolkt",
        Some(45) => "mistig",
        Some(48) => "rijpmist",
        Some(51) => "lichte motregen",
        Some(53) => "motregen",
        Some(55) => "stevige motregen",
        Some(61) => "lichte regen",
        Some(63) => "regen",
        Some(65) => "stevige regen",
        Some(71) => "lichte sneeuw",
        Some(73) => "sneeuw",
        Some(75) => "zware sneeuwval",
        Some(80) => "lichte regenbuien",
        Some(81) => "regenbuien",
        Some(82) => "fikse buien",
        Some(95) => "onweer",
        _ => "",
    };
    if temp.is_none() && condition.is_empty() {
        return Err(missing());
    }
    let daily = get(data, "daily")?;
    let maximum = first(&daily, "temperature_2m_max")?.as_ref().and_then(number);
    let rain = first(&daily, "precipitation_probability_max")?
        .as_ref()
        .and_then(number)
        .filter(|n| (0.0..=100.0).contains(n))
        .map(|n| n.round_ties_even() as u8);
    let mut parts = Vec::new();
    if let Some(t) = temp {
        parts.push(format!("{}°C", t.into_pyobject(py)?.str()?));
    }
    if !condition.is_empty() {
        parts.push(condition.to_owned());
    }
    if let Some(t) = maximum {
        parts.push(format!("max {}°C", py.import("builtins")?.call_method1("round", (t,))?));
    }
    if let Some(p) = rain {
        parts.push(format!("regenkans {p}%"));
    }
    let report = map!(py,"available"=>true,"location"=>location,"temperature_c"=>temp,"condition_nl"=>condition,
        "rain_prob_pct"=>rain,"summary_nl"=>parts.join(", "),"source"=>"open_meteo","ts"=>now);
    let record = map!(py,"location"=>location,"ts"=>now,
        "current"=>map!(py,"temperature_2m"=>temp,"weather_code"=>code.filter(|_|!condition.is_empty())),
        "daily"=>map!(py,"temperature_2m_max"=>vec![maximum],"precipitation_probability_max"=>vec![rain]));
    Ok((report, record))
}
#[pyfunction]
fn household_cached_weather<'p>(hit: &Obj<'p>, location: &str, now: f64) -> PyResult<Option<Obj<'p>>> {
    if !hit.is_instance_of::<PyDict>() {
        return Ok(None);
    }
    let Some(stamp) = number(&get(hit, "ts")?).filter(|ts| (0.0..1200.0).contains(&(now - ts))) else {
        return Ok(None);
    };
    let label = text(hit, "location")?;
    Ok(household_weather(hit, if label.is_empty() { location } else { &label }, stamp).ok().map(|(r, _)| r))
}

fn profile(mode: &str) -> (&'static str, &'static str, f64, f64) {
    match mode.trim().to_ascii_lowercase().as_str() {
        "fiets" | "cycling" | "bike" => ("cycling", "op de fiets", 17.5, 1.20),
        "lopen" | "wandelen" | "foot" => ("foot", "lopend", 4.8, 1.18),
        _ => ("driving", "met de auto", 65., 1.28),
    }
}
pub(super) fn fold(py: Python<'_>, s: &str) -> PyResult<String> {
    PyString::new(py, s).call_method0("casefold")?.extract()
}

#[pyfunction]
fn household_trip<'p>(
    py: Python<'p>,
    origin: &str,
    destination: &str,
    mode: &str,
) -> PyResult<Option<Obj<'p>>> {
    let a = bounded(origin, 160);
    let b = bounded(destination, 160);
    if a.is_empty() || b.is_empty() {
        return Ok(None);
    }
    let (p, label, _, _) = profile(mode);
    let x = fold(py, &a)?;
    let y = fold(py, &b)?;
    if x == y {
        return Ok(Some(map!(py,"ok"=>true,"origin"=>a,"destination"=>b,"mode"=>p,"mode_nl"=>label,
        "duration_min"=>0,"distance_km"=>0.0,"via_summary"=>"zelfde locatie","estimated_offline"=>false)));
    }
    Ok(Some(map!(py,"origin"=>a,"destination"=>b,"mode"=>p,"key"=>format!("{p}:{x}->{y}"))))
}
fn haversine(a: &Obj<'_>, b: &Obj<'_>) -> PyResult<f64> {
    let coord = |d: &Obj<'_>, k: &str| d.get_item(k)?.extract::<f64>();
    let (p, q) = (coord(a, "lat")?, coord(b, "lat")?);
    let lon = (coord(b, "lon")? - coord(a, "lon")?).to_radians();
    let x = ((q - p).to_radians() / 2.).sin().powi(2)
        + p.to_radians().cos() * q.to_radians().cos() * (lon / 2.).sin().powi(2);
    Ok(12742. * x.sqrt().min(1.).asin())
}
fn osrm(payload: &Obj<'_>) -> PyResult<(f64, i64, String)> {
    let py = payload.py();
    let rt = first(payload, "routes")?.ok_or_else(|| error("missing route"))?;
    let quantity = |d: &Obj<'_>, k: &str, default: f64| -> PyResult<f64> {
        let v = get(d, k)?;
        if !v.is_truthy()? {
            return Ok(default);
        }
        let n = py.import("builtins")?.call_method1("float", (v,))?.extract::<f64>()?;
        if !n.is_finite() || n < 0. {
            return Err(error("invalid route"));
        }
        Ok(n)
    };
    let mins = (quantity(&rt, "duration", 60.)? / 60.).ceil().max(1.) as i64;
    let distance = decimal(py, quantity(&rt, "distance", 0.)? / 1000.)?;
    let mut roads = Vec::new();
    for leg in rows(&rt, "legs")? {
        if !mapping(&leg)? {
            continue;
        }
        let mut steps = Vec::new();
        for step in rows(&leg, "steps")? {
            if mapping(&step)? {
                steps.push((quantity(&step, "distance", 0.)?, step));
            }
        }
        steps.sort_by(|a, b| b.0.total_cmp(&a.0));
        for (_, s) in steps {
            let mut name = text(&s, "ref")?;
            if name.is_empty() {
                name = text(&s, "name")?;
            }
            let n = name.trim().to_owned();
            if !n.is_empty() && n.chars().count() <= 36 && !roads.contains(&n) {
                roads.push(n);
            }
            if roads.len() >= 2 {
                break;
            }
        }
    }
    Ok((distance, mins, if roads.is_empty() { String::new() } else { format!("via {}", roads.join(", ")) }))
}
#[pyfunction]
fn household_route<'p>(
    trip: &Obj<'p>,
    a: &Obj<'p>,
    b: &Obj<'p>,
    payload: &Obj<'p>,
    now: f64,
) -> PyResult<Obj<'p>> {
    let py = trip.py();
    let (p, label, speed, detour) = profile(&required(trip, "mode")?);
    let (distance, minutes, via, offline) = match osrm(payload) {
        Ok((km, t, via)) => (km, t, via, false),
        Err(_) => {
            let km = decimal(py, haversine(a, b)? * detour)?.max(0.3);
            (km, (km / speed * 60.).ceil().max(2.) as i64, String::new(), true)
        }
    };
    let location = |d: &Obj<'p>, k: &str| -> PyResult<Obj<'p>> {
        let v = get(d, "label")?;
        if v.is_truthy()? {
            Ok(v)
        } else {
            trip.get_item(k)
        }
    };
    Ok(map!(py,"ok"=>true,"origin"=>location(a,"origin")?,"destination"=>location(b,"destination")?,
        "mode"=>p,"mode_nl"=>label,"duration_min"=>minutes,"distance_km"=>distance,
        "via_summary"=>via,"estimated_offline"=>offline,"ts"=>now))
}
pub(super) fn clock(s: &str) -> Option<(u16, u16)> {
    let (h, m) = s.split_once(':')?;
    if !(1..=2).contains(&h.len()) || m.len() != 2 || !h.bytes().chain(m.bytes()).all(|b| b.is_ascii_digit())
    {
        return None;
    }
    let pair = (h.parse().ok()?, m.parse().ok()?);
    (pair.0 < 24 && pair.1 < 60).then_some(pair)
}
#[pyfunction]
fn household_slot_due(now: &Obj<'_>, cfg: &str, weekly: bool) -> PyResult<bool> {
    let s = cfg.trim().to_ascii_uppercase();
    let time = if weekly {
        let day = now.call_method0("weekday")?.extract::<usize>()?;
        let mut parts = s.split_whitespace();
        if parts.next() != ["MO", "TU", "WE", "TH", "FR", "SA", "SU"].get(day).copied() {
            return Ok(false);
        }
        let v = parts.next().unwrap_or_default();
        if parts.next().is_some() {
            return Ok(false);
        }
        v
    } else {
        &s
    };
    let Some((h, m)) = clock(time) else { return Ok(false) };
    let minutes = now.getattr("hour")?.extract::<u16>()? * 60 + now.getattr("minute")?.extract::<u16>()?;
    let due = h * 60 + m;
    Ok((due..=due + 15).contains(&minutes))
}
