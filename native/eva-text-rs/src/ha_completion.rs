//! Home Assistant REST evidence. Track each mutation until a later live observation.
//! Use Python's Decimal and datetime values throughout so comparisons remain lossless.
use pyo3::exceptions::{PyRecursionError, PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyInt, PyList, PySet, PyString};
use std::collections::{HashMap, HashSet};

type V<'p> = Bound<'p, PyAny>;
type Rows<'p> = HashMap<String, V<'p>>;
const CONFIG: &str = "/api/config/automation/config/";
const STATE: &str = "/api/states/";
const GET_EVENTS: &str = "/api/services/calendar/get_events?return_response";
const CREATE: &str = "/api/services/calendar/create_event";
const START: &str = "start_date_time";
const END: &str = "end_date_time";
const REQUEST: &str = "home_assistant_request";

pub(super) trait Fields<'p> {
    fn field(&self, k: &str) -> PyResult<V<'p>>;
    fn text(&self, k: &str) -> PyResult<String> {
        Ok(self.field(k)?.extract().unwrap_or_default())
    }
    fn flag(&self, k: &str, b: bool) -> PyResult<bool> {
        let v = self.field(k)?;
        Ok(v.is_instance_of::<PyBool>() && v.is_truthy()? == b)
    }
}
impl<'p> Fields<'p> for V<'p> {
    fn field(&self, k: &str) -> PyResult<V<'p>> {
        if let Ok(d) = self.cast::<PyDict>() {
            Ok(d.get_item(k)?.unwrap_or_else(|| self.py().None().into_bound(self.py())))
        } else {
            self.call_method1("get", (k,))
        }
    }
}

fn name(s: &str) -> bool {
    !s.is_empty() && s.bytes().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'_')
}
fn state_id(entity: &str) -> bool {
    entity.split_once('.').is_some_and(|(d, n)| {
        !d.is_empty() && d.bytes().all(|c| c.is_ascii_lowercase() || c == b'_') && name(n) && n.len() <= 140
    })
}

fn setting<'p>(path: &str, body: &V<'p>, decimal: &V<'p>) -> PyResult<Option<(String, V<'p>)>> {
    let id = body.text("entity_id")?;
    if !state_id(&id) {
        return Ok(None);
    }
    let wanted = PyDict::new(body.py());
    wanted.set_item("entity_id", &id)?;
    let fields = body.len()? - 1;
    match path {
        "/api/services/climate/set_temperature" | "/api/services/climate/set_hvac_mode"
            if id.starts_with("climate.") =>
        {
            let mode = body.contains("hvac_mode")?;
            if path.ends_with("temperature") {
                let t = body.field("temperature")?;
                if !t.is_instance(decimal)? || fields != 1 + usize::from(mode) {
                    return Ok(None);
                }
                let attrs = PyDict::new(body.py());
                attrs.set_item("temperature", t)?;
                wanted.set_item("attributes", attrs)?;
            } else if !mode || fields != 1 {
                return Ok(None);
            }
            if mode {
                let s = body.text("hvac_mode")?;
                if !matches!(s.as_str(), "heat" | "off" | "auto" | "cool" | "heat_cool" | "dry" | "fan_only") {
                    return Ok(None);
                }
                wanted.set_item("state", s)?;
            }
        }
        "/api/services/media_player/volume_set" if id.starts_with("media_player.") => {
            let v = body.field("volume_level")?;
            if fields != 1 || !v.is_instance(decimal)? || v.lt(0)? || v.gt(1)? {
                return Ok(None);
            }
            let attrs = PyDict::new(body.py());
            attrs.set_item("volume_level", v)?;
            wanted.set_item("attributes", attrs)?;
        }
        _ => return Ok(None),
    }
    Ok(Some((format!("{STATE}{id}"), wanted.into_any())))
}

fn binary(path: &str) -> Option<(&str, &str)> {
    let (domain, op) = path.strip_prefix("/api/services/")?.split_once('/')?;
    matches!(op, "turn_on" | "turn_off").then_some((domain, op))
}
fn targets<'p>(path: &str, body: &V<'p>) -> PyResult<Vec<(String, V<'p>)>> {
    let mut out = Vec::new();
    if let Some((domain, service)) = binary(path) {
        let ids = body.field("entity_id")?;
        let items: Vec<_> = if let Ok(l) = ids.cast::<PyList>() { l.iter().collect() } else { vec![ids] };
        for item in items {
            let Ok(id) = item.extract::<&str>() else { continue };
            let Some((d, n)) = id.split_once('.') else { continue };
            if (domain == d || domain == "homeassistant")
                && name(n)
                && matches!(d, "light" | "switch" | "input_boolean" | "automation" | "fan" | "media_player")
            {
                out.push((format!("{STATE}{id}"), PyString::new(body.py(), service).into_any()));
            }
        }
    }
    Ok(out)
}

fn exact(path: &str, method: &str, body: &V<'_>) -> PyResult<Option<String>> {
    if !body.is_instance_of::<PyDict>() || body.len()? == 0 {
        return Ok(None);
    }
    if path.strip_prefix(CONFIG).is_some_and(|n| {
        (1..=140).contains(&n.len()) && n.bytes().all(|c| c.is_ascii_alphanumeric() || matches!(c, b'_' | b'-'))
    }) || (path.strip_prefix(STATE).is_some_and(state_id) && body.field("state")?.is_instance_of::<PyString>())
    {
        return Ok(Some(path.into()));
    }
    if method == "POST" && body.len()? == 1 && body.field("entity_id")?.is_instance_of::<PyString>() {
        return Ok(targets(path, body)?.into_iter().next().map(|(p, _)| p));
    }
    Ok(None)
}

#[pyfunction]
fn ha_exact_readback_path(args: &V<'_>, decode: &V<'_>, decimal: &V<'_>) -> PyResult<Option<String>> {
    let method = args.text("method")?;
    let path = args.text("path")?;
    if args.text("transport")? != "rest"
        || !matches!(method.as_str(), "POST" | "PUT" | "PATCH")
        || path.is_empty()
        || args.field("target_query")?.is_truthy()?
    {
        return Ok(None);
    }
    let body = decode.call1((args.field("body_json")?,))?;
    if method == "POST" && body.is_instance_of::<PyDict>() {
        if let Some((p, _)) = setting(&path, &body, decimal)? {
            return Ok(Some(p));
        }
    }
    exact(&path, &method, &body)
}

// Parsed requests are private to the verifier, so merge partial updates in place.
fn patch<'p>(previous: Option<&V<'p>>, changes: V<'p>, depth: usize) -> PyResult<V<'p>> {
    if depth > 512 {
        return Err(PyRecursionError::new_err("nested HA patch"));
    }
    if let (Some(Ok(d)), Ok(c)) = (previous.map(|p| p.cast::<PyDict>()), changes.cast::<PyDict>()) {
        if !c.is_empty() {
            for (k, v) in c.iter() {
                d.set_item(&k, patch(d.get_item(&k)?.as_ref(), v, depth + 1)?)?;
            }
            return Ok(d.clone().into_any());
        }
    }
    Ok(changes)
}

fn fields_match(wanted: &V<'_>, actual: &V<'_>, depth: usize) -> PyResult<bool> {
    if depth > 512 {
        return Err(PyRecursionError::new_err("nested HA payload"));
    }
    if !wanted.get_type().is(&actual.get_type()) {
        return Ok(false);
    }
    if let Ok(d) = wanted.cast::<PyDict>() {
        if !d.is_empty() {
            for (k, v) in d.iter() {
                if !actual.contains(&k)? || !fields_match(&v, &actual.get_item(&k)?, depth + 1)? {
                    return Ok(false);
                }
            }
            return Ok(true);
        }
    }
    if let Ok(l) = wanted.cast::<PyList>() {
        if l.len() != actual.len()? {
            return Ok(false);
        }
        for (i, v) in l.iter().enumerate() {
            if !fields_match(&v, &actual.get_item(i)?, depth + 1)? {
                return Ok(false);
            }
        }
        return Ok(true);
    }
    wanted.eq(actual)
}
fn valid_state(row: &V<'_>) -> PyResult<bool> {
    Ok(!matches!(row.text("state")?.trim().to_lowercase().as_str(), "" | "unknown" | "unavailable"))
}

fn checked(path: &str, wanted: &V<'_>, actual: Option<&V<'_>>) -> PyResult<Option<bool>> {
    let id = path.rsplit('/').next().unwrap_or_default();
    let actual = actual.filter(|a| !a.is_none());
    if wanted.is_none() {
        return Ok(actual.map(|_| false));
    }
    if wanted.is_instance_of::<PyString>() {
        let Some(row) = actual else { return Ok(None) };
        if !row.is_instance_of::<PyDict>() || row.text("entity_id")? != id {
            return Ok(Some(false));
        }
        let py = row.py();
        let before = PyDict::new(py);
        before.set_item("entity_id", id)?;
        return Ok(Some(
            py.import("eva.providers.home_effects")?
                .getattr("_matches")?
                .call1((before, row, wanted, PyDict::new(py)))?
                .is_truthy()?,
        ));
    }
    let Some(row) = actual else { return Ok(Some(false)) };
    if !row.is_instance_of::<PyDict>()
        || (if path.starts_with(STATE) { !valid_state(row)? } else { !row.call_method1("get", ("id", id))?.eq(id)? })
    {
        return Ok(Some(false));
    }
    if !wanted.is_truthy()? {
        return Ok(None);
    }
    Ok(Some(fields_match(wanted, row, 0)?))
}

// Preserve urllib's treatment of escaping, netloc and query delimiters.
fn resource(path: &V<'_>) -> PyResult<(String, bool, bool)> {
    let url = path.py().import("urllib.parse")?;
    let parsed = url.getattr("urlsplit")?.call1((path,))?;
    let decoded: String = url.getattr("unquote")?.call1((parsed.getattr("path")?,))?.extract()?;
    let config = decoded.strip_prefix(CONFIG).is_some_and(|id| !matches!(id, "" | "." | "..") && !id.contains('/'))
        && !parsed.getattr("scheme")?.is_truthy()?
        && !parsed.getattr("netloc")?.is_truthy()?
        && !parsed.getattr("fragment")?.is_truthy()?;
    Ok((decoded, config, parsed.getattr("query")?.is_truthy()?))
}

fn complete(result: &V<'_>) -> PyResult<bool> {
    Ok(result.flag("truncated", false)?
        && !result.contains("selection_error")?
        && result.field("next_offset")?.is_none())
}
fn object_len(raw: &V<'_>) -> PyResult<Option<usize>> {
    let py = raw.py();
    match py.import("json")?.getattr("loads")?.call1((raw,)) {
        Ok(value) => Ok(value.cast::<PyDict>().ok().map(|d| d.len())),
        Err(e) if e.is_instance_of::<PyTypeError>(py) || e.is_instance_of::<PyValueError>(py) => Ok(None),
        Err(e) => Err(e),
    }
}

fn batch<'p>(args: &V<'p>, inv: &V<'p>, expected: &Rows<'p>, observed: &mut Rows<'p>, decode: &V<'p>) -> PyResult<()> {
    let requested = args.field("automation_ids")?;
    let rows = inv.field("automations")?;
    if !args.field("offset")?.eq(0)? || !requested.is_instance_of::<PyList>() {
        return Ok(());
    }
    let Ok(items) = rows.cast::<PyList>() else { return Ok(()) };
    let mut duplicates = HashSet::new();
    let mut seen = HashSet::new();
    let mut valid = HashMap::new();
    for row in items.iter() {
        if !row.is_instance_of::<PyDict>() {
            continue;
        }
        let Ok(id) = row.field("automation_id")?.extract::<String>() else { continue };
        let path = format!("{CONFIG}{id}");
        if !expected.contains_key(&path) || !requested.contains(&id)? {
            continue;
        }
        if !seen.insert(path.clone()) {
            duplicates.insert(path.clone());
        }
        let cover = row.field("coverage")?;
        if row.flag("configuration_read", true)?
            && cover.is_instance_of::<PyDict>()
            && cover.flag("complete", true)?
            && (!row.contains("truncated")? || row.flag("truncated", false)?)
        {
            let raw = row.field("configuration_json")?;
            if object_len(&raw)?.is_some() {
                valid.insert(path, raw);
            }
        }
    }
    for (path, raw) in valid {
        let value =
            if duplicates.contains(&path) { args.py().None().into_bound(args.py()) } else { decode.call1((raw,))? };
        observed.insert(path, value);
    }
    Ok(())
}

fn readback<'p>(
    name: &str,
    args: &V<'p>,
    out: &V<'p>,
    expected: &Rows<'p>,
    observed: &mut Rows<'p>,
    decode: &V<'p>,
) -> PyResult<()> {
    if out.text("status")? != "verified"
        || args.field("snapshot_sha256")?.is_truthy()?
        || !args.call_method1("get", ("offset", 0))?.eq(0)?
    {
        return Ok(());
    }
    let py = args.py();
    match name {
        REQUEST => {
            let r = out.field("result")?;
            if args.text("transport")? != "rest"
                || args.text("method")? != "GET"
                || args.field("body_json")?.is_truthy()?
                || !r.is_instance_of::<PyDict>()
                || !r.flag("success", true)?
                || r.flag("request_sent", false)?
                || !r.call_method1("get", ("http_status", 200))?.eq(200)?
            {
                return Ok(());
            }
            let raw_path = args.field("path")?;
            if !raw_path.is_instance_of::<PyString>() {
                raw_path.hash()?;
                return Ok(());
            }
            let (mut path, config, query) = resource(&raw_path)?;
            if !config {
                path = raw_path.extract()?;
            }
            if !expected.contains_key(&path) || !complete(&r)? {
                return Ok(());
            }
            let pointer = args.field("response_pointer")?;
            let raw = r.field("response_json")?;
            if pointer.eq("")? && args.field("offset")?.eq(0)? && !query {
                let total = r.field("total")?;
                if let Some(len) = object_len(&raw)? {
                    if total.is_exact_instance_of::<PyInt>() && total.eq(len)? {
                        observed.insert(path, decode.call1((raw,))?);
                    }
                }
            } else if pointer.eq("/state")? {
                let entity =
                    py.import("eva.providers.home_assistant_receipts")?.getattr("state_read_target")?.call1((args,))?;
                if entity.is_truthy()? {
                    let row = PyDict::new(py);
                    row.set_item("entity_id", entity)?;
                    row.set_item("state", decode.call1((raw,))?)?;
                    observed.insert(path, row.into_any());
                }
            }
        }
        "read_home_assistant_inventory" => {
            let inv = out.field("inventory")?;
            if !inv.is_instance_of::<PyDict>() {
                return Ok(());
            }
            match args.text("section")?.as_str() {
                "automation_configurations" => batch(args, &inv, expected, observed, decode)?,
                "entities" if inv.text("section")? == "entities" && inv.contains("items")? => {
                    let mut seen = HashSet::new();
                    for item in inv.field("items")?.try_iter()? {
                        let row = item?;
                        if !row.is_instance_of::<PyDict>() {
                            continue;
                        }
                        let Ok(id) = row.field("entity_id")?.extract::<String>() else { continue };
                        let path = format!("{STATE}{id}");
                        if expected.contains_key(&path) {
                            let value = if seen.insert(path.clone()) { row } else { py.None().into_bound(py) };
                            observed.insert(path, value);
                        }
                    }
                }
                _ => (),
            }
        }
        "read_home_assistant_state" => {
            let row = out.field("state")?;
            let target = args.field("target")?;
            if row.is_instance_of::<PyDict>()
                && row.text("source")? == "home_assistant_state"
                && target.is_instance_of::<PyString>()
                && row.field("entity_id")?.eq(&target)?
            {
                let path = format!("{STATE}{}", target.extract::<&str>()?);
                if expected.contains_key(&path) {
                    observed.insert(path, row);
                }
            }
        }
        _ => (),
    }
    Ok(())
}

type Period<'p> = (V<'p>, V<'p>);
type Page<'p> = (Period<'p>, V<'p>);
fn parse<'p>(v: V<'p>) -> PyResult<V<'p>> {
    v.py().import("datetime")?.getattr("datetime")?.call_method1("fromisoformat", (v,))
}
fn period<'p>(fields: &V<'p>) -> PyResult<Option<Period<'p>>> {
    let (a, b) = (fields.field(START)?, fields.field(END)?);
    if !a.is_instance_of::<PyString>() || !b.is_instance_of::<PyString>() {
        return Ok(None);
    }
    let (a, b) = (parse(a)?, parse(b)?);
    Ok(a.lt(&b)?.then_some((a, b)))
}
fn local<'p>(v: &V<'p>) -> PyResult<V<'p>> {
    let kw = PyDict::new(v.py());
    kw.set_item("tzinfo", v.py().None())?;
    v.call_method("replace", (), Some(&kw))
}

fn calendar_page<'p>(args: &V<'p>, r: &V<'p>, body: &V<'p>, decode: &V<'p>) -> PyResult<Option<Page<'p>>> {
    if !args.field("response_pointer")?.eq("")?
        || !args.field("offset")?.eq(0)?
        || !complete(r)?
        || !r.field("http_status")?.is_exact_instance_of::<PyInt>()
        || r.flag("service_request_sent", false)?
        || !body.is_instance_of::<PyDict>()
        || body.len()? != 2 + usize::from(body.contains("entity_id")?)
    {
        return Ok(None);
    }
    let Some(window) = period(body)? else { return Ok(None) };
    let discovery = args.field("target_query")?.is_truthy()?;
    let entity = if discovery {
        let info = r.field("discovery")?;
        if body.contains("entity_id")?
            || !r.flag("service_request_sent", true)?
            || !info.is_instance_of::<PyDict>()
            || info.text("service")? != "calendar.get_events"
        {
            return Ok(None);
        }
        info.field("entity_id")?
    } else {
        body.field("entity_id")?
    };
    let entities: Vec<_> = if !discovery && entity.is_instance_of::<PyList>() {
        entity.cast::<PyList>()?.iter().collect()
    } else {
        vec![entity]
    };
    let mut ids = HashSet::new();
    for id in entities {
        let Ok(s) = id.extract::<String>() else { return Ok(None) };
        if !s.strip_prefix("calendar.").is_some_and(name) || !ids.insert(s) {
            return Ok(None);
        }
    }
    if ids.is_empty() {
        return Ok(None);
    }
    let page = decode.call1((r.field("response_json")?,))?;
    let total = r.field("total")?;
    if !page.is_instance_of::<PyDict>() || !total.is_exact_instance_of::<PyInt>() || !total.eq(page.len()?)? {
        return Ok(None);
    }
    let data = page.field("service_response")?;
    if !data.is_instance_of::<PyDict>() || data.len()? != ids.len() {
        return Ok(None);
    }
    for id in ids {
        let row = data.field(&id)?;
        if !row.is_instance_of::<PyDict>() {
            return Ok(None);
        }
        let events = row.field("events")?;
        let Ok(items) = events.cast::<PyList>() else { return Ok(None) };
        if !items.iter().all(|v| v.is_instance_of::<PyDict>()) {
            return Ok(None);
        }
    }
    Ok(Some((window, data)))
}

fn event_matches(event: &V<'_>, wanted: &V<'_>, window: &Period<'_>) -> PyResult<bool> {
    if event.text("status")? != "confirmed" {
        return Ok(false);
    }
    for k in ["summary", "description", "location"] {
        if wanted.contains(k)? && !event.field(k)?.eq(wanted.get_item(k)?)? {
            return Ok(false);
        }
    }
    for (key, field) in [(START, "start"), (END, "end")] {
        let text = event.field(field)?;
        if !text.is_instance_of::<PyString>() {
            return Ok(false);
        }
        let when = parse(wanted.get_item(key)?)?;
        let mut observed = parse(text)?;
        if when.getattr("tzinfo")?.is_none() {
            let offset = observed.call_method0("utcoffset")?;
            if !window.0.call_method0("utcoffset")?.eq(&offset)? || !window.1.call_method0("utcoffset")?.eq(&offset)? {
                return Ok(false);
            }
            observed = local(&observed)?;
        }
        if !when.eq(observed)? {
            return Ok(false);
        }
    }
    Ok(true)
}

// Match each submitted appointment once, on the most recent covering page.
// A match already present before submission cannot establish a new event.
fn appointments_verified<'p>(appointments: &[(V<'p>, usize)], pages: &[Page<'p>]) -> PyResult<bool> {
    let Some((first, _)) = appointments.first() else { return Ok(true) };
    let claimed = PySet::empty(first.py())?;
    for (appointment, boundary) in appointments {
        let id = appointment.get_item("entity_id")?;
        let when = parse(appointment.get_item(START)?)?;
        let naive = when.getattr("tzinfo")?.is_none();
        let offsets = PySet::empty(appointment.py())?;
        let mut found = None;
        for (index, (window, data)) in pages.iter().enumerate() {
            if !data.contains(&id)? {
                continue;
            }
            let (a, b) = if naive { (local(&window.0)?, local(&window.1)?) } else { window.clone() };
            if !a.le(&when)? || !when.lt(&b)? {
                continue;
            }
            if naive {
                offsets.add(window.0.call_method0("utcoffset")?)?;
                offsets.add(window.1.call_method0("utcoffset")?)?;
                if offsets.len() != 1 {
                    return Ok(false);
                }
            }
            found = None;
            let mut count = 0;
            for item in data.get_item(&id)?.get_item("events")?.try_iter()? {
                let event = item?;
                if event_matches(&event, appointment, window)? {
                    if index < *boundary {
                        return Ok(false);
                    }
                    count += 1;
                    found = Some(event);
                }
            }
            if count != 1 {
                found = None;
            }
        }
        let Some(event) = found else { return Ok(false) };
        let key = (id, event.get_item("summary")?, parse(event.get_item("start")?)?, parse(event.get_item("end")?)?);
        if claimed.contains(key.clone())? {
            return Ok(false);
        }
        claimed.add(key)?;
    }
    Ok(true)
}

fn refused_period<'p>(result: &V<'p>, body: &V<'p>, decode: &V<'p>) -> PyResult<Option<Period<'p>>> {
    if !result.flag("success", false)?
        || !result.flag("service_request_sent", false)?
        || !result.flag("external_state_verified", false)?
        || result.text("error_code")? != "target_absent_or_ambiguous"
    {
        return Ok(None);
    }
    let info = result.field("discovery")?;
    if !info.is_instance_of::<PyDict>() || info.text("service")? != "calendar.get_events" {
        return Ok(None);
    }
    let fields = decode.call1((body,))?;
    if !fields.is_instance_of::<PyDict>() || fields.len()? != 2 {
        return Ok(None);
    }
    period(&fields)
}

fn successful(r: &V<'_>) -> PyResult<bool> {
    if !r.flag("success", true)? || r.flag("request_sent", false)? {
        return Ok(false);
    }
    let status = r.call_method1("get", ("http_status", 200))?;
    Ok(status.ge(200)? && status.lt(300)?)
}

#[pyfunction]
fn ha_rest_change_verified<'p>(receipts: &V<'p>, decode: &V<'p>, decimal: &V<'p>) -> PyResult<Option<bool>> {
    let py = receipts.py();
    let failed = PySet::empty(py)?;
    let pending = PySet::empty(py)?;
    let (mut appointments, mut pages) = (Vec::new(), Vec::new());
    let (mut expected, mut observed, mut power) = (Rows::new(), Rows::new(), Rows::new());
    let mut unsupported = false;
    for item in receipts.try_iter()? {
        let receipt = item?;
        let call = receipt.getattr("call")?;
        let args = call.getattr("arguments")?;
        let out = receipt.getattr("output")?;
        let name = call.getattr("name")?.extract::<String>().unwrap_or_default();
        let method = args.text("method")?;
        let rest = name == REQUEST && args.text("transport")? == "rest";
        unsupported |= name == REQUEST && !rest;
        if !rest || !matches!(method.as_str(), "POST" | "PUT" | "PATCH" | "DELETE") {
            if !expected.is_empty() {
                readback(&name, &args, &out, &expected, &mut observed, decode)?;
            }
            continue;
        }
        let path = args.field("path")?;
        let post = method == "POST";
        if post && path.eq("/api/template")? {
            continue;
        }
        let raw = args.call_method1("get", ("body_json", ""))?;
        let query = args.call_method1("get", ("target_query", ""))?;
        let key = (&method, &path, &raw, &query);
        let r = out.field("result")?;
        let verified = out.text("status")? == "verified" && r.is_instance_of::<PyDict>();
        let events = post && path.eq(GET_EVENTS)?;
        if events && verified && query.eq("*")? {
            if let Some(window) = refused_period(&r, &raw, decode)? {
                pending.add(window)?;
                continue;
            }
        }
        if !verified || !successful(&r)? {
            failed.add(key)?;
            continue;
        }
        failed.discard(key)?;
        let (target, config, _) = resource(&path)?;
        if !config && !target.starts_with(STATE) {
            // Only a POST can invoke a service outside a state or configuration resource.
            if !post {
                unsupported = true;
                continue;
            }
            let single = !query.is_truthy()?;
            let create = path.eq(CREATE)?;
            let needs_body = events || create || single || binary(&target).is_some();
            let fields = if needs_body && (events || create || raw.is_truthy()?) {
                decode.call1((&raw,))?
            } else {
                py.None().into_bound(py)
            };
            let is_dict = fields.is_instance_of::<PyDict>();
            if create && is_dict && (fields.contains(START)? || fields.contains(END)?) {
                let allowed = [START, END, "summary", "description", "location", "entity_id"];
                if period(&fields)?.is_none()
                    || !fields.field("summary")?.is_truthy()?
                    || !fields.field("entity_id")?.is_truthy()?
                    || fields
                        .cast::<PyDict>()?
                        .keys()
                        .iter()
                        .any(|k| !allowed.contains(&k.extract::<&str>().unwrap_or_default()))
                    || r.flag("service_request_sent", false)?
                    || !r.field("http_status")?.is_exact_instance_of::<PyInt>()
                {
                    return Ok(Some(false));
                }
                appointments.push((fields.clone(), pages.len()));
            }
            if events {
                if let Some(page) = calendar_page(&args, &r, &fields, decode)? {
                    pending.discard(page.0.clone())?;
                    pages.push(page);
                }
            }
            let original = path.extract::<&str>().unwrap_or_default();
            if single && is_dict {
                if let Some((id, values)) = setting(original, &fields, decimal)? {
                    let previous = expected.get(&id);
                    if let Some(service) = previous.filter(|v| v.is_instance_of::<PyString>()) {
                        power.insert(id.clone(), service.clone());
                    }
                    let merged = patch(previous, values, 0)?;
                    observed.remove(&id);
                    expected.insert(id, merged);
                    continue;
                }
            }
            unsupported |= !single || exact(original, &method, &fields)?.is_none();
            if is_dict {
                for (id, service) in targets(&target, &fields)? {
                    observed.remove(&id);
                    if let Some(row) = expected.get(&id).filter(|v| v.is_instance_of::<PyDict>()) {
                        if row.contains("state")? {
                            row.del_item("state")?;
                        }
                        power.insert(id, service);
                    } else {
                        expected.insert(id, service);
                    }
                }
            }
            continue;
        }
        power.remove(&target);
        observed.remove(&target);
        if method == "DELETE" {
            expected.insert(target, py.None().into_bound(py));
            continue;
        }
        let mut values = if raw.is_truthy()? { decode.call1((raw,))? } else { PyDict::new(py).into_any() };
        if !values.is_instance_of::<PyDict>() {
            return Ok(Some(false));
        }
        if method == "PATCH" {
            if let Some(previous) = expected.get(&target).filter(|v| v.is_instance_of::<PyDict>()) {
                values = if values.len()? == 0 { previous.clone() } else { patch(Some(previous), values, 0)? };
            }
        }
        if let Some(id) = target.strip_prefix(STATE) {
            if id.is_empty()
                || id.contains('/')
                || !values.call_method1("get", ("entity_id", id))?.eq(id)?
                || !valid_state(&values)?
            {
                return Ok(Some(false));
            }
            values.set_item("entity_id", id)?;
        }
        expected.insert(target, values);
    }
    let mut conclusive = !expected.is_empty() && !unsupported;
    let mut valid = true;
    for (path, wanted) in expected.iter().chain(&power) {
        match checked(path, wanted, observed.get(path))? {
            None => conclusive = false,
            Some(ok) => valid &= ok,
        }
    }
    if !failed.is_empty() || !pending.is_empty() || !appointments_verified(&appointments, &pages)? || !valid {
        return Ok(Some(false));
    }
    Ok(conclusive.then_some(true))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(ha_exact_readback_path, m)?)?;
    m.add_function(wrap_pyfunction!(ha_rest_change_verified, m)?)?;
    Ok(())
}
