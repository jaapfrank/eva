//! Bind spoken quantities to a saved skill without sending the turn to a model.
use super::*;
use pyo3::types::{PyFloat, PyInt, PyList};

fn contains(value: &str, keys: &[&str]) -> bool {
    keys.iter().any(|k| value.contains(k))
}
#[pyfunction]
fn voice_skill<'p>(caps: &Bound<'p, PyAny>, low: &str) -> PyResult<Option<Dict<'p>>> {
    for item in caps.try_iter()? {
        let row = item?.cast_into::<PyDict>()?;
        let id = text(&row, "capability_id").to_lowercase();
        let title = text(&row, "title").to_lowercase();
        let mut words = id.split('_').filter(|w| w.chars().count() >= 4);
        if (!id.is_empty() && low.contains(&id))
            || (!title.is_empty() && low.contains(&title))
            || (id.contains("stroomkosten")
                && re!(r"\b\d+(?:[.,]\d+)?\s*(?:w|watt)\b").is_match(low)
                && re!(r"\b(?:kwh|stroom|kost)\b").is_match(low))
            || (words.clone().nth(1).is_some() && words.all(|w| low.contains(w)))
        {
            return Ok(Some(row));
        }
    }
    Ok(None)
}

#[pyfunction]
fn voice_skill_inputs<'p>(
    py: Python<'p>,
    raw: &str,
    low: &str,
    keys: Vec<String>,
) -> PyResult<Option<Dict<'p>>> {
    if let Some(obj) = re!(r"\{[^{}]+\}").find(raw) {
        if let Ok(value) = py.import("json")?.call_method1("loads", (obj.as_str(),)) {
            if let Ok(data) = value.cast_into::<PyDict>() {
                if !data.is_empty() {
                    return Ok(Some(data));
                }
            }
        }
    }
    let out = PyDict::new(py);
    if keys.is_empty() {
        return Ok(Some(out));
    }
    let number = |s: &str| py.get_type::<PyFloat>().call1((s.replace(',', "."),))?.extract::<f64>();
    let watts = re!(r"(\d+(?:[.,]\d+)?)\s*(?:watt|w)\b").captures(low).map(|m| number(&m[1])).transpose()?;
    let price = re!(r"(?:€\s*)?(\d+(?:[.,]\d+)?)\s*(?:euro|eur|€)?\s*(?:per|/)\s*kwh\b")
        .captures(low)
        .or_else(|| re!(r"€\s*(\d+(?:[.,]\d+)?)").captures(low))
        .map(|m| number(&m[1]))
        .transpose()?;
    let insert = |key: &str, val: f64| {
        if val.fract() == 0.0 {
            out.set_item(key, py.get_type::<PyInt>().call1((val,))?)
        } else {
            out.set_item(key, val)
        }
    };
    let mut used = Vec::new();
    for key in &keys {
        let k = key.to_lowercase();
        if let Some(w) = watts.filter(|_| contains(&k, &["watt", "vermogen", "power"])) {
            insert(key, w)?;
            used.push(w);
        } else if let Some(v) = price.filter(|_| contains(&k, &["kwh", "prijs", "tarief", "price", "euro"])) {
            out.set_item(key, v)?;
            used.push(v);
        }
    }
    let mut values = re!(r"\d+(?:[.,]\d+)?").find_iter(low);
    for key in keys {
        if out.contains(&key)? {
            continue;
        }
        loop {
            let Some(m) = values.next() else {
                return Ok(None);
            };
            let v = number(m.as_str())?;
            if !used.contains(&v) {
                insert(&key, v)?;
                break;
            }
        }
    }
    Ok(Some(out))
}

fn monetary(key: &str) -> bool {
    contains(key, &["euro", "kost", "prijs"])
}
fn scalar(v: &Bound<'_, PyAny>) -> bool {
    !v.is_instance_of::<PyDict>() && !v.is_instance_of::<PyList>()
}
fn numeric(v: &Bound<'_, PyAny>) -> bool {
    v.is_instance_of::<PyInt>() || v.is_instance_of::<PyFloat>()
}

#[pyfunction]
fn voice_metrics<'p>(out: &Dict<'p>, fmt: &Bound<'p, PyAny>) -> PyResult<Bound<'p, PyList>> {
    let py = out.py();
    let result = PyList::empty(py);
    for (key, value) in out.iter().take(6) {
        let key: String = key.str()?.extract()?;
        if !scalar(&value) || matches!(key.as_str(), "samenvatting_nl" | "message_nl" | "summary_nl") {
            continue;
        }
        let label: String = key.replace('_', " ").into_pyobject(py)?.call_method0("capitalize")?.extract()?;
        let mut val: String =
            if numeric(&value) { fmt.call1((value, 2))?.extract()? } else { value.str()?.extract()? };
        if monetary(&key.to_lowercase()) {
            val.insert_str(0, "€ ");
        }
        let row = PyDict::new(py);
        row.set_item("label", label.chars().take(40).collect::<String>())?;
        row.set_item("waarde", val.chars().take(48).collect::<String>())?;
        row.set_item("hint", "")?;
        result.append(row)?;
    }
    Ok(result)
}

#[pyfunction]
fn voice_skill_reply<'p>(
    cid: &str,
    params: &Dict<'p>,
    out: &Dict<'p>,
    fmt: &Bound<'p, PyAny>,
) -> PyResult<String> {
    for k in ["samenvatting_nl", "message_nl", "summary_nl", "antwoord"] {
        let msg = text(out, k);
        if !msg.trim().is_empty() {
            return Ok(msg.trim().to_owned());
        }
    }
    let py = out.py();
    let lower = PyDict::new(py);
    for (k, v) in out.iter() {
        lower.set_item(k.str()?.extract::<String>()?.to_lowercase(), v)?;
    }
    let costs = |period: &str| {
        lower
            .iter()
            .find(|(k, _)| k.extract::<String>().is_ok_and(|s| s.contains(period) && monetary(&s)))
            .map(|(_, v)| v)
            .filter(|v| !v.is_none())
    };
    let num = |v: Bound<'p, PyAny>, d: i32| fmt.call1((v, d))?.extract::<String>();
    if let (Some(day), Some(year)) = (costs("dag"), costs("jaar")) {
        let arg = |keys: &[&str]| {
            params
                .iter()
                .find(|(k, _)| k.extract::<String>().is_ok_and(|s| contains(&s.to_lowercase(), keys)))
                .map(|(_, v)| v)
                .filter(|v| !v.is_none())
        };
        let intro = match (arg(&["watt", "vermogen"]), arg(&["kwh", "prijs"])) {
            (Some(w), Some(p)) => {
                format!("Volgens mijn {cid} kost {} watt bij € {} per kWh ", num(w, 1)?, num(p, 2)?)
            }
            _ => format!("Ik heb {cid} meteen gedraaid: dat kost "),
        };
        let month = if let Some(v) = costs("maand") {
            format!(", ongeveer € {} per maand", num(v, 2)?)
        } else {
            String::new()
        };
        return Ok(format!(
            "{intro}ongeveer € {} per dag{month} en € {} per jaar bij continu gebruik.",
            num(day, 2)?,
            num(year, 2)?
        )
        .replace('\x60', ""));
    }
    let mut pairs = Vec::new();
    for (k, v) in out.iter().take(5) {
        if !scalar(&v) {
            continue;
        }
        let label = k.str()?.extract::<String>()?.replace('_', " ");
        let mut val = v.str()?.extract::<String>()?;
        if numeric(&v) || re!(r"\A-?\d+\.\d+\z").is_match(&val) {
            val = num(v, 2)?;
        }
        pairs.push(format!("{label}: {val}"));
    }
    let name = cid.replace('_', " ");
    if !pairs.is_empty() {
        return Ok(format!("Uitgerekend met {name}: {}.", pairs.join(", ")));
    }
    let kw = PyDict::new(py);
    kw.set_item("ensure_ascii", false)?;
    let raw = py.import("json")?.call_method("dumps", (out,), Some(&kw))?.extract::<String>()?;
    Ok(format!("Ik heb {name} uitgevoerd: {raw}."))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(voice_skill, m)?)?;
    m.add_function(wrap_pyfunction!(voice_skill_inputs, m)?)?;
    m.add_function(wrap_pyfunction!(voice_metrics, m)?)?;
    m.add_function(wrap_pyfunction!(voice_skill_reply, m)?)?;
    Ok(())
}
