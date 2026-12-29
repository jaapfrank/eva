//! Exact HA target selection against one fresh, authorized catalog. No I/O or cache.
use super::relevance::{folded, separator};
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyTuple};
use std::collections::{BTreeSet, HashMap, HashSet};
use unicode_normalization::{char::canonical_combining_class, UnicodeNormalization};

type Words = BTreeSet<String>;
type Dict<'p> = Bound<'p, PyDict>;
type Item<'p> = Bound<'p, PyAny>;
fn invalid(message: &str) -> PyErr {
    PyValueError::new_err(message.to_owned())
}
fn text(row: &Dict<'_>, key: &str) -> Option<String> {
    row.get_item(key).ok()??.extract().ok()
}
fn name(value: &str) -> bool {
    value.as_bytes().first().is_some_and(u8::is_ascii_lowercase)
        && value.bytes().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'_')
}
fn entity(s: &str) -> bool {
    s.split_once('.').is_some_and(|(domain, id)| {
        name(domain) && !id.is_empty() && id.bytes().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'_')
    })
}

fn generic(s: &str) -> bool {
    matches!(s, "apparaat" | "apparaten" | "lamp" | "lampen" | "licht" | "lichten" | "verlichting" | "schakelaar")
}
fn normalize(py: Python<'_>, value: &str) -> PyResult<String> {
    let s = folded(py, value)?;
    Ok(if s.is_ascii() { s } else { s.nfkd().collect() })
}
fn key(s: &str) -> String {
    s.chars().filter(|c| !separator(*c)).collect()
}
fn words(s: &str) -> Words {
    let plain;
    let s = if s.is_ascii() {
        s
    } else {
        plain = s.chars().filter(|c| canonical_combining_class(*c) == 0).collect::<String>();
        &plain
    };
    s.split(|c: char| !c.is_ascii_alphanumeric())
        .filter_map(|s| match s {
            "" | "aan" | "de" | "een" | "het" | "in" | "op" | "uit" | "van" => None,
            "kachel" | "radiator" | "terrasverwarmer" | "verwarming" => Some("heater"),
            "stekker" | "stopcontact" => Some("socket"),
            s => Some(s),
        })
        .map(str::to_owned)
        .collect()
}
#[pyfunction]
fn ha_all_lights(py: Python<'_>, target: &str) -> PyResult<bool> {
    let mut tokens = words(&normalize(py, target)?);
    tokens.retain(|s| !generic(s));
    Ok(tokens.len() == 1
        && tokens.first().is_some_and(|s| matches!(s.as_str(), "alle" | "allemaal" | "overal" | "alles")))
}

struct Row {
    id: String,
    display: String,
    state: Option<String>,
    attributes: bool,
    full: String,
    slug: String,
    label: String,
    terms: Words,
}
impl Row {
    fn exact(&self, k: &str) -> bool {
        self.full == k || self.slug == k || self.label == k
    }
    fn binary(&self) -> bool {
        self.attributes && matches!(self.state.as_deref(), Some("on" | "off"))
    }
    fn output<'p>(&self, py: Python<'p>) -> PyResult<Dict<'p>> {
        let d = PyDict::new(py);
        d.set_item("entity_id", &self.id)?;
        d.set_item("friendly_name", &self.display)?;
        d.set_item("state", &self.state)?;
        Ok(d)
    }
}
fn catalog(payload: &Item<'_>, domains: &HashSet<&str>) -> PyResult<Vec<Row>> {
    let py = payload.py();
    let mut rows = Vec::new();
    for row in payload.try_iter()? {
        let row = row?.cast_into::<PyDict>()?;
        let Some(id) = text(&row, "entity_id") else { continue };
        let Some((domain, _)) = id.split_once('.') else { continue };
        if !domains.contains(domain) {
            continue;
        }
        let attrs = row.get_item("attributes")?.and_then(|v| v.cast_into::<PyDict>().ok());
        let display = attrs
            .as_ref()
            .and_then(|d| text(d, "friendly_name"))
            .filter(|v| !v.is_empty())
            .unwrap_or_else(|| id.clone());
        let ident = normalize(py, &id)?;
        let friendly = normalize(py, &display)?;
        let full = key(&ident);
        let slug = key(ident.split_once('.').map_or(&ident, |(_, slug)| slug));
        let label = key(&friendly);
        let terms = words(&format!("{ident} {friendly}"));
        rows.push(Row {
            id,
            display,
            state: text(&row, "state"),
            attributes: attrs.is_some(),
            full,
            slug,
            label,
            terms,
        });
    }
    Ok(rows)
}

fn unique<'a>(mut rows: impl Iterator<Item = &'a Row>) -> PyResult<Option<&'a Row>> {
    let first = rows.next();
    if rows.next().is_some() {
        Err(invalid("ambiguous"))
    } else {
        Ok(first)
    }
}
fn sorted<'p>(py: Python<'p>, mut rows: Vec<&Row>) -> PyResult<Bound<'p, PyTuple>> {
    rows.sort_by(|a, b| a.id.cmp(&b.id));
    PyTuple::new(py, rows.into_iter().map(|r| r.output(py)).collect::<PyResult<Vec<_>>>()?)
}

// A binary control needs a unique match. A recorder request alone may
// expand to a bounded light group. Automations rank by unused term count.
#[pyfunction]
fn ha_binary<'p>(target: &str, domain: &str, payload: &Item<'p>, history: bool) -> PyResult<Bound<'p, PyTuple>> {
    let py = payload.py();
    let query = normalize(py, target)?;
    let k = key(&query);
    let mut tokens = words(&query);
    if k.is_empty() || tokens.is_empty() {
        return Err(invalid(&format!("Home Assistant {domain} target is empty")));
    }
    let rows = catalog(payload, &HashSet::from([domain]))?;
    let available = rows.iter().filter(|r| r.binary());
    let selected = unique(available.clone().filter(|r| r.exact(&k))).and_then(|exact| match exact {
        Some(_) => Ok(exact),
        None => unique(available.clone().filter(|r| tokens.is_subset(&r.terms))),
    });
    if let Ok(Some(row)) = selected {
        return PyTuple::new(py, [row.output(py)?]);
    }
    if history && domain == "light" && tokens.iter().any(|s| generic(s)) {
        tokens.retain(|s| !generic(s));
        if tokens.len() == 1 {
            let group: Vec<_> = available.filter(|r| tokens.is_subset(&r.terms)).collect();
            if (2..=8).contains(&group.len()) {
                return sorted(py, group);
            }
        }
    }
    Err(invalid(&format!("Home Assistant {domain} target is unknown or ambiguous")))
}

#[pyfunction]
fn ha_automation_targets<'p>(
    requests: Vec<(String, Vec<String>)>,
    payload: &Item<'p>,
) -> PyResult<Bound<'p, PyTuple>> {
    let py = payload.py();
    let domains = requests.iter().flat_map(|(_, d)| d.iter().map(String::as_str)).collect();
    let rows = catalog(payload, &domains)?;
    let mut found = Vec::new();
    for (target, admitted) in &requests {
        let query = normalize(py, target)?;
        let k = key(&query);
        let tokens = words(&query);
        if k.is_empty() || tokens.is_empty() || admitted.is_empty() || admitted.iter().any(|d| !name(d)) {
            return Err(invalid("Home Assistant automation target is invalid"));
        }
        let mut best = None;
        let mut score = usize::MAX;
        for r in rows.iter().filter(|r| {
            r.attributes
                && r.state.is_some()
                && r.id.split_once('.').is_some_and(|(dom, _)| admitted.iter().any(|d| d == dom))
        }) {
            let current = if r.exact(&k) {
                0
            } else if tokens.is_subset(&r.terms) {
                1 + r.terms.len() - tokens.len()
            } else {
                continue;
            };
            if current < score {
                score = current;
                best = Some(r)
            } else if current == score {
                best = None
            }
        }
        let row = best.ok_or_else(|| invalid("Home Assistant automation target is unknown or ambiguous"))?;
        found.push(row.output(py)?);
    }
    PyTuple::new(py, found)
}

// Room membership is authoritative only after direct names (including an
// explicitly targeted diagnostic light) and Dutch compounds have failed.
#[pyfunction(signature=(target,payload,inventory))]
fn ha_light_targets<'p>(
    target: &str,
    payload: &Item<'p>,
    inventory: Option<&Dict<'p>>,
) -> PyResult<Bound<'p, PyTuple>> {
    let py = payload.py();
    let rows = catalog(payload, &HashSet::from(["light"]))?;
    let query = normalize(py, target)?;
    let k = key(&query);
    let mut tokens = words(&query);
    tokens.retain(|s| !generic(s));
    let mut direct = unique(rows.iter().filter(|r| r.exact(&k)))?;
    if direct.is_none() {
        if tokens.is_empty() {
            return Err(invalid("missing"));
        }
        let plain = tokens.iter().map(String::as_str).collect::<String>();
        direct = unique(rows.iter().filter(|r| r.exact(&plain)))?;
    }
    if direct.is_none() {
        let compounds: Vec<_> = ["verlichting", "lichten", "lampen", "licht", "lamp"]
            .iter()
            .filter_map(|suffix| k.strip_suffix(*suffix))
            .filter(|n| n.chars().count() >= 2)
            .collect();
        direct = unique(rows.iter().filter(|r| compounds.iter().any(|&c| r.slug == c || r.label == c)))?;
    }
    if let Some(row) = direct {
        if !row.binary() {
            return Err(invalid("unavailable"));
        }
        return PyTuple::new(py, [row.output(py)?]);
    }
    let mut eligible = HashSet::new();
    let mut members = HashSet::new();
    if let Some(inv) = inventory {
        let mut area = None;
        for record in inv.as_any().get_item("areas")?.try_iter()? {
            let a = record?.cast_into::<PyDict>()?;
            let id = a.as_any().get_item("area_id")?.extract::<String>()?;
            if tokens == words(&normalize(py, &text(&a, "name").unwrap_or_default())?)
                || tokens == words(&normalize(py, &id)?)
            {
                if area.replace(id).is_some() {
                    return Err(invalid("ambiguous"));
                }
            }
        }
        for record in inv.as_any().get_item("entities")?.try_iter()? {
            let e = record?.cast_into::<PyDict>()?;
            if text(&e, "domain").as_deref() != Some("light")
                || e.get_item("disabled")?.is_some_and(|v| v.is_truthy().unwrap_or(true))
                || matches!(text(&e, "entity_category").as_deref(), Some("config" | "diagnostic"))
            {
                continue;
            }
            let id = e.as_any().get_item("entity_id")?.extract::<String>()?;
            if area.is_some() && text(&e, "area_id") == area {
                members.insert(id.clone());
            }
            eligible.insert(id);
        }
    }
    let mut selected = Vec::new();
    if !members.is_empty() {
        // Resolve all member IDs against the same snapshot. A friendly-name
        // collision must not depend on catalog order or silently drop a light.
        let mut named: HashMap<&str, Option<&Row>> = HashMap::new();
        for r in rows.iter().filter(|r| r.binary() && eligible.contains(&r.id)) {
            for n in [&r.full, &r.slug, &r.label] {
                named
                    .entry(n)
                    .and_modify(|prior| {
                        if !prior.is_some_and(|p| std::ptr::eq(p, r)) {
                            *prior = None
                        }
                    })
                    .or_insert(Some(r));
            }
        }
        for r in rows.iter().filter(|r| members.contains(&r.id)) {
            if !r.binary() || !named.get(r.full.as_str()).is_some_and(|x| x.is_some()) {
                return Err(invalid("unavailable"));
            }
            selected.push(r);
        }
    } else {
        for r in rows.iter().filter(|r| inventory.is_none() || eligible.contains(&r.id)) {
            if !tokens.is_subset(&r.terms) {
                continue;
            }
            if !matches!(r.state.as_deref(), Some("on" | "off")) {
                return Err(invalid("unavailable"));
            }
            if r.attributes {
                selected.push(r);
            }
        }
    }
    if !members.is_empty() && selected.len() != members.len() {
        return Err(invalid("unavailable"));
    }
    match selected.len() {
        0 => Err(invalid("missing")),
        1..=32 => sorted(py, selected),
        _ => Err(invalid("too_many")),
    }
}

fn fields(d: &Dict<'_>, keys: &[&str]) -> bool {
    d.len() == keys.len() && keys.iter().all(|k| d.contains(*k).unwrap_or(false))
}
fn binary_id(s: &str) -> bool {
    entity(s) && (s.starts_with("light.") || s.starts_with("switch."))
}
fn unique_ids(d: &Dict<'_>, min: usize, max: usize) -> Option<Vec<String>> {
    let list = d.get_item("entity_ids").ok()??.cast_into::<PyList>().ok()?;
    if !(min..=max).contains(&list.len()) {
        return None;
    }
    let ids = list.extract::<Vec<String>>().ok()?;
    let mut seen = HashSet::new();
    if ids.iter().any(|id| !binary_id(id) || !seen.insert(id)) {
        return None;
    }
    Some(ids)
}
#[pyfunction]
fn ha_light_group(command: &Item<'_>) -> PyResult<(String, Vec<String>)> {
    let d = command.getattr("arguments")?.cast_into::<PyDict>()?;
    if !fields(&d, &["domain", "entity_ids", "service"]) {
        return Err(invalid("light group command fields differ"));
    }
    let err = || invalid("light group command target binding differs");
    let service = text(&d, "service").ok_or_else(err)?;
    let state = match service.as_str() {
        "turn_on" => "on",
        "turn_off" => "off",
        _ => return Err(err()),
    };
    let ids = unique_ids(&d, 2, 32).ok_or_else(err)?;
    let expected = PyDict::new(command.py());
    expected.set_item("entity_ids", &ids)?;
    expected.set_item("state", state)?;
    if text(&d, "domain").as_deref() != Some("light")
        || ids.iter().any(|s| !s.starts_with("light."))
        || !command.getattr("tool_name")?.eq(format!("home_assistant.light_group.{service}"))?
        || !command.getattr("expected_proof")?.eq(expected)?
    {
        return Err(err());
    }
    Ok((service, ids))
}

#[pyfunction]
fn ha_command_fields<'p>(d: &Dict<'p>) -> PyResult<(String, String, String, Dict<'p>)> {
    if !fields(d, &["domain", "entity_id", "service", "service_data"]) {
        return Err(invalid("Home Assistant command has wrong fields"));
    }
    let domain = text(d, "domain").filter(|s| name(s)).ok_or_else(|| invalid("Home Assistant domain is invalid"))?;
    let service =
        text(d, "service").filter(|s| name(s)).ok_or_else(|| invalid("Home Assistant service is invalid"))?;
    let id =
        text(d, "entity_id").filter(|s| entity(s)).ok_or_else(|| invalid("Home Assistant entity ID is invalid"))?;
    let data = d
        .as_any()
        .get_item("service_data")?
        .cast_into::<PyDict>()
        .map_err(|_| invalid("Home Assistant service_data must be an object"))?;
    Ok((domain, service, id, data))
}

fn history_window(d: &Dict<'_>, prefix: &str) -> PyResult<(String, String)> {
    let period = text(d, "period")
        .filter(|s| matches!(s.as_str(), "yesterday" | "today" | "last_24_hours"))
        .ok_or_else(|| invalid(&format!("{prefix} period is invalid")))?;
    let transition = text(d, "transition_to")
        .filter(|s| matches!(s.as_str(), "on" | "off" | "any"))
        .ok_or_else(|| invalid(&format!("{prefix} transition is invalid")))?;
    Ok((period, transition))
}
#[pyfunction]
fn ha_read_args<'p>(d: &Dict<'p>, history: bool) -> PyResult<Dict<'p>> {
    if history {
        if !fields(d, &["entity_kind", "period", "target", "transition_to"]) {
            return Err(invalid("provider history read has wrong fields"));
        }
    } else if !fields(d, &["entity_kind", "target"]) {
        return Err(invalid("provider state read has wrong fields"));
    }
    let kind = text(d, "entity_kind")
        .filter(|s| matches!(s.as_str(), "light" | "switch"))
        .ok_or_else(|| invalid("provider read entity kind is invalid"))?;
    let target = text(d, "target")
        .filter(|s| s.chars().count() <= 160 && !s.trim_matches(super::space).is_empty())
        .ok_or_else(|| invalid("provider read target is invalid"))?;
    let out = PyDict::new(d.py());
    out.set_item("entity_kind", kind)?;
    out.set_item("target", target.trim_matches(super::space))?;
    if history {
        let (period, transition) = history_window(d, "provider history")?;
        out.set_item("period", period)?;
        out.set_item("transition_to", transition)?;
    }
    Ok(out)
}

#[pyfunction]
fn ha_read_state(command: &Item<'_>) -> PyResult<String> {
    let d = command.getattr("arguments")?.cast_into::<PyDict>()?;
    if !fields(&d, &["entity_id"]) {
        return Err(invalid("Home Assistant state read command has wrong fields"));
    }
    let id = text(&d, "entity_id")
        .filter(|s| entity(s))
        .ok_or_else(|| invalid("Home Assistant state read entity is invalid"))?;
    if !command.getattr("expected_proof")?.eq(&d)? {
        return Err(invalid("Home Assistant state read proof is invalid"));
    }
    Ok(id)
}

#[pyfunction]
fn ha_read_history<'p>(command: &Item<'p>) -> PyResult<(Bound<'p, PyTuple>, String, String, Item<'p>)> {
    let py = command.py();
    let d = command.getattr("arguments")?.cast_into::<PyDict>()?;
    if !fields(&d, &["entity_ids", "observed_at", "period", "transition_to"]) {
        return Err(invalid("Home Assistant history read command has wrong fields"));
    }
    let ids = unique_ids(&d, 1, 8).ok_or_else(|| invalid("Home Assistant history read entities are invalid"))?;
    let (period, transition) = history_window(&d, "Home Assistant history read")?;
    let err = || invalid("Home Assistant history read time is invalid");
    let stamp = text(&d, "observed_at").ok_or_else(err)?.replace('Z', "+00:00");
    let dt = py.import("datetime")?.getattr("datetime")?.call_method1("fromisoformat", (stamp,)).map_err(|_| err())?;
    if dt.getattr("tzinfo")?.is_none() || dt.call_method0("utcoffset")?.is_none() {
        return Err(invalid("Home Assistant history read time has no zone"));
    }
    let proof = PyDict::new(py);
    proof.set_item("entity_ids", &ids)?;
    if !command.getattr("expected_proof")?.eq(proof)? {
        return Err(invalid("Home Assistant history read proof is invalid"));
    }
    Ok((PyTuple::new(py, ids)?, period, transition, dt))
}

#[pyfunction]
fn ha_partition_history<'p>(payload: &Item<'p>, ids: Vec<String>) -> PyResult<Vec<Bound<'p, PyList>>> {
    if !payload.is_instance_of::<PyList>() || payload.len()? != ids.len() {
        return Err(PyRuntimeError::new_err("Home Assistant group history response is incomplete"));
    }
    let err = || PyRuntimeError::new_err("Home Assistant group history item has no unique admitted entity");
    let mut groups = HashMap::new();
    for series in payload.try_iter()? {
        let series = series?.cast_into::<PyList>().map_err(|_| err())?;
        let first = series.get_item(0).map_err(|_| err())?.cast_into::<PyDict>().map_err(|_| err())?;
        let id = text(&first, "entity_id").ok_or_else(err)?;
        if !ids.contains(&id) || groups.insert(id, series).is_some() {
            return Err(err());
        }
    }
    ids.iter().map(|id| PyList::new(payload.py(), [groups.get(id).ok_or_else(err)?])).collect()
}

#[pyfunction]
fn ha_observed<'p>(expected: &Dict<'p>, state: &Dict<'p>) -> PyResult<Dict<'p>> {
    if !expected.contains("entity_id")?
        || expected.keys().iter().any(|k| !matches!(k.extract::<&str>(), Ok("entity_id" | "state" | "attributes")))
    {
        return Err(invalid("Home Assistant expected proof has wrong fields"));
    }
    let out = PyDict::new(state.py());
    out.set_item("entity_id", state.as_any().get_item("entity_id")?.str()?)?;
    if expected.contains("state")? {
        out.set_item("state", state.call_method1("get", ("state", ""))?.str()?)?;
    }
    if let Some(attrs) = expected.get_item("attributes")? {
        let err = || PyRuntimeError::new_err("Home Assistant attributes are invalid");
        let keys = attrs.cast::<PyDict>().map_err(|_| err())?;
        let actual = state.get_item("attributes")?.ok_or_else(err)?.cast_into::<PyDict>().map_err(|_| err())?;
        let selected = PyDict::new(state.py());
        for (k, _) in keys.iter() {
            selected.set_item(&k, actual.get_item(&k)?)?;
        }
        out.set_item("attributes", selected)?;
    }
    Ok(out)
}

#[pyfunction(signature=(value,domain=None))]
fn ha_entity(value: &str, domain: Option<&str>) -> bool {
    entity(value) && domain.is_none_or(|d| value.split_once('.').is_some_and(|(prefix, _)| d == prefix))
}
#[pyfunction]
fn ha_history_entities(ids: Vec<String>, group: bool, period: &str, transition: &str) -> PyResult<()> {
    if group {
        let mut seen = HashSet::new();
        if !(2..=8).contains(&ids.len()) || ids.iter().any(|id| !ha_entity(id, Some("light")) || !seen.insert(id)) {
            return Err(invalid("Home Assistant history group is invalid"));
        }
    } else if ids.len() != 1 || !binary_id(&ids[0]) {
        return Err(invalid("Home Assistant history entity is invalid"));
    }
    if !matches!(period, "yesterday" | "today" | "last_24_hours") {
        return Err(invalid("Home Assistant history period is invalid"));
    }
    if !matches!(transition, "on" | "off" | "any") {
        return Err(invalid("Home Assistant history transition is invalid"));
    }
    Ok(())
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(ha_entity, m)?)?;
    m.add_function(wrap_pyfunction!(ha_history_entities, m)?)?;
    m.add_function(wrap_pyfunction!(ha_binary, m)?)?;
    m.add_function(wrap_pyfunction!(ha_automation_targets, m)?)?;
    m.add_function(wrap_pyfunction!(ha_light_targets, m)?)?;
    m.add_function(wrap_pyfunction!(ha_all_lights, m)?)?;
    m.add_function(wrap_pyfunction!(ha_light_group, m)?)?;
    m.add_function(wrap_pyfunction!(ha_command_fields, m)?)?;
    m.add_function(wrap_pyfunction!(ha_read_args, m)?)?;
    m.add_function(wrap_pyfunction!(ha_read_state, m)?)?;
    m.add_function(wrap_pyfunction!(ha_read_history, m)?)?;
    m.add_function(wrap_pyfunction!(ha_partition_history, m)?)?;
    m.add_function(wrap_pyfunction!(ha_observed, m)?)
}
