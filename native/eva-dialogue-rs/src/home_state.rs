//! In-memory state transitions for the private home inventory. No network,
//! file access, client credentials or retained state. Python owns the file
//! lock and performs one atomic commit after all telemetry has been checked.
use super::{
    rooms::{decay, finite, room_ingest, rounded},
    Obj,
};
use pyo3::exceptions::{PyPermissionError, PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyFloat, PyInt, PyList};
use std::collections::BTreeMap;

const API: &str = "eva.application.home_proprioception";
const CONTRACT: &str = "EvaHomeProprioceptionState/v1";
type Map<'p> = Bound<'p, PyDict>;

macro_rules! record {
    ($py:expr, $($k:literal=>$v:expr),+ $(,)?)=>{{
        let d=PyDict::new($py); $(d.set_item($k,$v)?;)+ d
    }};
}
fn err(message: &str) -> PyErr {
    PyValueError::new_err(message.to_owned())
}
fn denied(message: &str) -> PyErr {
    PyPermissionError::new_err(message.to_owned())
}
fn absence(py: Python<'_>) -> Obj<'_> {
    py.None().into_bound(py)
}
fn get<'p>(d: &Map<'p>, k: &str) -> PyResult<Obj<'p>> {
    Ok(d.get_item(k)?.unwrap_or_else(|| absence(d.py())))
}
fn obj<'p>(d: &Map<'p>, k: &str) -> PyResult<Map<'p>> {
    Ok(d.as_any().get_item(k)?.cast_into::<PyDict>()?)
}
fn text(d: &Map<'_>, k: &str, fallback: &str) -> PyResult<String> {
    let raw = get(d, k)?;
    if raw.is_truthy()? {
        raw.str()?.extract()
    } else {
        Ok(fallback.to_owned())
    }
}
fn stamp<'p>(now: &Obj<'p>) -> PyResult<Obj<'p>> {
    now.py().import(API)?.call_method1("_iso", (now,))
}
fn hash(py: Python<'_>, s: &str) -> PyResult<String> {
    let raw = pyo3::types::PyBytes::new(py, s.as_bytes());
    py.import("hashlib")?.call_method1("sha256", (raw,))?.call_method0("hexdigest")?.extract()
}
fn cut(s: &str, n: usize) -> String {
    s.chars().take(n).collect()
}

#[pyfunction]
fn home_slug(value: &str, limit: usize) -> String {
    let mut out = String::new();
    let mut gap = false;
    for c in value.chars().flat_map(char::to_lowercase) {
        if c.is_ascii_alphanumeric() {
            if gap && !out.is_empty() {
                out.push('_')
            }
            gap = false;
            out.push(c);
            if out.len() >= limit {
                break;
            }
        } else {
            gap = true
        }
    }
    if out.is_empty() {
        out.push_str("apparaat")
    }
    out.truncate(limit);
    out
}
#[pyfunction]
fn home_label(raw: &str, fallback: &str, limit: usize) -> String {
    let mut out = String::new();
    let mut space = false;
    for c in raw.chars() {
        if c.is_ascii_alphanumeric() || "_.():/-".contains(c) {
            if out.is_empty() && ".:-".contains(c) {
                continue;
            }
            if space && !out.is_empty() {
                out.push(' ')
            }
            out.push(c);
            space = false;
        } else {
            space = true
        }
    }
    let trimmed = out.trim_end_matches([' ', '.', ':', '-']);
    cut(if trimmed.is_empty() { fallback } else { trimmed }, limit)
}

#[pyfunction]
fn home_state<'p>(raw: &Obj<'p>, now: &Obj<'p>) -> PyResult<Map<'p>> {
    let py = raw.py();
    let clean = || -> PyResult<Map<'p>> {
        Ok(record!(py,"contract"=>CONTRACT,"revision"=>1,"updated_at"=>stamp(now)?,
        "last_scan_at"=>py.None(),"scanned_subnets"=>PyList::empty(py),"devices"=>PyDict::new(py),
        "rooms"=>PyDict::new(py),"organs"=>PyDict::new(py)))
    };
    let Ok(state) = raw.cast::<PyDict>() else { return clean() };
    if !get(state, "contract")?.eq(CONTRACT)? {
        return clean();
    }
    for key in ["devices", "rooms", "organs"] {
        if !get(state, key)?.is_instance_of::<PyDict>() {
            state.set_item(key, PyDict::new(py))?;
        }
    }
    for (_, room) in obj(state, "rooms")?.iter() {
        let Ok(room) = room.cast::<PyDict>() else { continue };
        for (k, max) in
            [("motion_energy", 1.), ("occupancy_probability", 1.), ("signal_variance", 1_000_000.)]
        {
            let value = get(room, k)?;
            if value.is_instance_of::<PyFloat>() && (0.0..=max).contains(&value.extract::<f64>()?) {
                continue;
            }
            room.set_item(k, finite(&value, 0., 0., max)?)?;
        }
    }
    Ok(state.clone())
}
#[pyfunction]
fn home_match<'p>(devices: &Map<'p>, query: &str) -> PyResult<Option<Map<'p>>> {
    let needle = query.trim().to_lowercase();
    if needle.is_empty() {
        return Ok(None);
    }
    if let Ok(exact) = get(devices, &needle)?.cast_into::<PyDict>() {
        return Ok(Some(exact));
    }
    let mut found = None;
    for (key, row) in devices.iter() {
        let Ok(dev) = row.cast_into::<PyDict>() else { continue };
        if key.extract::<&str>()?.contains(&needle) || text(&dev, "ip", "")?.to_lowercase() == needle {
            if found.is_some() {
                return Ok(None);
            }
            found = Some(dev);
        }
    }
    Ok(found)
}
fn number(raw: &Obj<'_>, default: i32) -> PyResult<i32> {
    if raw.is_truthy()? {
        raw.py().get_type::<PyInt>().call1((raw,))?.extract()
    } else {
        Ok(default)
    }
}
fn labels(row: &Map<'_>, key: &str, n: usize) -> PyResult<Vec<String>> {
    let raw = get(row, key)?;
    if !raw.is_truthy()? {
        return Ok(Vec::new());
    }
    raw.try_iter()?.take(n).map(|v| v?.str()?.extract()).collect()
}
fn tls(port: i32, protocols: &[String]) -> bool {
    matches!(port, 443 | 8443) || protocols.iter().any(|s| s == "https")
}
fn known(status: &str) -> bool {
    matches!(status, "approved" | "ignored" | "pending_consent")
}
fn clear_pin(device: &Map<'_>) -> PyResult<()> {
    for k in ["approved_ip", "approved_port"] {
        device.set_item(k, device.py().None())?;
    }
    device.set_item("approved_tls", false)
}

#[pyfunction]
fn home_merge<'p>(
    state: &Map<'p>,
    devices_seen: &Obj<'p>,
    networks: &Obj<'p>,
    now: &Obj<'p>,
) -> PyResult<()> {
    let py = state.py();
    let api = py.import(API)?;
    let safe = api.getattr("is_safe_lan_ipv4")?;
    let guard = record!(py,"allow_docker_bridge"=>false);
    let at = stamp(now)?;
    let devices = obj(state, "devices")?;
    let organs = obj(state, "organs")?;
    for raw in devices_seen.try_iter()? {
        let item = raw?.cast_into::<PyDict>()?;
        let ip = text(&item, "ip", "")?.trim().to_owned();
        if !safe.call((&ip,), Some(&guard))?.is_truthy()? {
            continue;
        }
        let port = number(&get(&item, "port")?, 80)?;
        if !(1..=65535).contains(&port) {
            continue;
        }
        let id = home_slug(&text(&item, "device_id", &ip)?, 60);
        if id.len() < 3 {
            continue;
        }
        let old = get(&devices, &id)?.cast_into::<PyDict>().unwrap_or_else(|_| PyDict::new(py));
        let name = text(&item, "display_name", "")?;
        let mut room = get(&old, "room_id")?;
        if !room.is_truthy()? {
            room = api.call_method1("infer_room_from_label", (&name,))?
        }
        let protocols = labels(&item, "protocols", 8)?;
        let mut consent = text(&old, "consent_status", "")?;
        if !known(&consent) {
            consent = "pending_consent".into()
        }
        let pinned = |k: &str, previous: &str| -> PyResult<Obj<'p>> {
            let value = get(&old, k)?;
            if value.is_truthy()? {
                Ok(value)
            } else {
                get(&old, previous)
            }
        };
        let approved_tls = get(&old, "approved_tls")?.is_truthy()?;
        // Never transfer an approval to an endpoint that moved or dropped TLS.
        if consent == "approved"
            && (!pinned("approved_ip", "ip")?.eq(&ip)?
                || !pinned("approved_port", "port")?.eq(port)?
                || approved_tls && !tls(port, &protocols))
        {
            consent = "pending_consent".into();
            clear_pin(&old)?;
            if organs.contains(&id)? {
                organs.del_item(&id)?
            }
        }
        let rtt = finite(&get(&item, "rtt_ms")?, 1., 0., 30_000.)?;
        let previous = match old.get_item("rtt_ms")? {
            Some(v) => finite(&v, 1., 0., 30_000.)?,
            None => rtt,
        };
        let row = record!(py,"device_id"=>&id,"kind"=>home_slug(&text(&item,"kind","generic_lan_device")?,36),
            "display_name"=>home_label(&name,&id,64),"manufacturer"=>home_label(&text(&item,"manufacturer","")?,"Onbekend",40),
            "model"=>home_label(&text(&item,"model","")?,"",40),"ip"=>ip,"port"=>port,"protocols"=>protocols,
            "capabilities"=>labels(&item,"capabilities",12)?,"auth_requirement"=>text(&item,"auth_requirement","none")?,
            "room_id"=>&room,"consent_status"=>&consent,"approved_ip"=>get(&old,"approved_ip")?,
            "approved_port"=>get(&old,"approved_port")?,"approved_tls"=>get(&old,"approved_tls")?.is_truthy()?,
            "rtt_ms"=>rounded(py,rtt,2)?,"rtt_jitter_ms"=>rounded(py,(rtt-previous).abs(),3)?,
            "owner_prompt_nl"=>cut(&text(&item,"owner_prompt_nl","")?,320),
            "first_seen_at"=>old.get_item("first_seen_at")?.unwrap_or_else(||at.clone()),"last_seen_at"=>&at);
        devices.set_item(&id, row)?;
        if consent == "approved" {
            room_ingest(state, room.extract()?, &id, "wifi_rtt_ms", PyFloat::new(py, rtt).as_any(), now)?;
        }
    }
    state.set_item("last_scan_at", at)?;
    state.set_item("scanned_subnets", py.get_type::<PyList>().call1((networks,))?)
}

fn organ<'p>(device: &Map<'p>, now: &Obj<'p>, source: Option<(&str, &str)>) -> PyResult<Map<'p>> {
    let py = device.py();
    let id = text(device, "device_id", "")?;
    let kind = text(device, "kind", "")?;
    let row = record!(py,"organ_id"=>format!("organ_{id}"),"device_id"=>id,"driver_kind"=>&kind,
        "status"=>"ready","last_checked_at"=>stamp(now)?);
    let (tag, digest, summary) = if let Some((code, summary)) = source {
        row.set_item("source_code", code)?;
        ("custom_sandbox", hash(py, code)?, summary.to_owned())
    } else {
        (
            "native_builtin",
            hash(py, &format!("native:{kind}:v1"))?,
            format!("Native micro-driver gereed voor {}", text(device, "display_name", "")?),
        )
    };
    row.set_item("organ_type", tag)?;
    row.set_item("code_sha256", digest)?;
    row.set_item("last_result_summary", summary)?;
    Ok(row)
}
fn device_tls(device: &Map<'_>, port: i32) -> PyResult<bool> {
    let protocols = get(device, "protocols")?;
    Ok(matches!(port, 443 | 8443) || protocols.is_truthy()? && protocols.contains("https")?)
}
fn same_device(current: &Map<'_>, prior: &Map<'_>) -> PyResult<bool> {
    for key in [
        "device_id",
        "kind",
        "ip",
        "port",
        "approved_ip",
        "approved_port",
        "approved_tls",
        "consent_status",
        "room_id",
    ] {
        if !get(current, key)?.eq(get(prior, key)?)? {
            return Ok(false);
        }
    }
    let port = number(&get(current, "port")?, 80)?;
    Ok(device_tls(current, port)? == device_tls(prior, port)?)
}
fn approved<'p>(state: &Map<'p>, id: &str, register: bool) -> PyResult<Map<'p>> {
    let Ok(device) = get(&obj(state, "devices")?, id)?.cast_into::<PyDict>() else {
        return Err(err(&format!("Apparaat '{id}' niet gevonden")));
    };
    if !get(&device, "consent_status")?.eq("approved")? {
        if register {
            return Err(denied(
                "Kan geen digitaal orgaan activeren zonder toestemming van het gezinshoofd",
            ));
        }
        return Err(denied(&format!("Apparaat '{id}' is nog niet goedgekeurd door het gezinshoofd")));
    }
    Ok(device)
}
fn recheck<'p>(state: &Map<'p>, prior: &Map<'p>, reason: &str) -> PyResult<Map<'p>> {
    let id = text(prior, "device_id", "")?;
    let Ok(current) = get(&obj(state, "devices")?, &id)?.cast_into::<PyDict>() else {
        return Err(denied(reason));
    };
    if !same_device(&current, prior)? || !get(&current, "consent_status")?.eq("approved")? {
        return Err(denied(reason));
    }
    Ok(current)
}
#[pyfunction]
fn home_edit<'p>(
    state: &Map<'p>,
    query: &str,
    status: &Obj<'p>,
    room: &Obj<'p>,
    now: &Obj<'p>,
    expected: &Obj<'p>,
) -> PyResult<String> {
    let consent = status.extract::<String>().unwrap_or_default();
    if !status.is_none() && !known(&consent) {
        return Err(err("Ongeldige toestemmingsstatus"));
    }
    let clean = if !status.is_none() && !room.is_truthy()? {
        String::new()
    } else {
        home_slug(room.extract()?, 36)
    };
    if status.is_none() && clean.len() < 2 {
        return Err(err("Ongeldige kamernaam"));
    }
    let Some(device) = home_match(&obj(state, "devices")?, query)? else {
        let suffix = if status.is_none() { "" } else { ". Gebruik eerst /netwerk om te scannen." };
        return Err(err(&format!("Apparaat '{query}' niet gevonden{suffix}")));
    };
    if !expected.is_none() && !same_device(&device, expected.cast::<PyDict>()?)? {
        return Err(denied("Apparaat gewijzigd tijdens koppelen"));
    }
    let id = text(&device, "device_id", "")?;
    if !clean.is_empty() {
        device.set_item("room_id", clean)?;
    }
    if status.is_none() {
        return Ok(id);
    }
    let organs = obj(state, "organs")?;
    device.set_item("consent_status", &consent)?;
    if consent == "approved" {
        let port = number(&get(&device, "port")?, 80)?;
        device.set_item("approved_ip", device.as_any().get_item("ip")?)?;
        device.set_item("approved_port", port)?;
        device.set_item("approved_tls", device_tls(&device, port)?)?;
        let current = get(&organs, &id)?;
        if !current.is_instance_of::<PyDict>()
            || !current.call_method1("get", ("organ_type",))?.eq("custom_sandbox")?
        {
            organs.set_item(&id, organ(&device, now, None)?)?;
        }
    } else {
        clear_pin(&device)?;
        if consent == "ignored" && organs.contains(&id)? {
            organs.del_item(&id)?;
        }
    }
    Ok(id)
}
#[pyfunction]
fn home_approved<'p>(state: &Map<'p>, id: &str) -> PyResult<Map<'p>> {
    approved(state, id, true)?.copy()
}
#[pyfunction]
fn home_register_driver<'p>(
    state: &Map<'p>,
    before: &Map<'p>,
    code: &str,
    summary: &str,
    now: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let device =
        recheck(state, before, "Toestemming voor apparaat is ingetrokken tijdens orgaanregistratie")?;
    let result = organ(&device, now, Some((code, summary)))?;
    obj(state, "organs")?.set_item(device.as_any().get_item("device_id")?, &result)?;
    Ok(result)
}
#[pyfunction]
fn home_endpoint(device: &Map<'_>) -> PyResult<(String, i32, bool)> {
    let ip = text(device, "ip", "")?;
    let port = number(&get(device, "port")?, 80)?;
    let secure = device_tls(device, port)?;
    let pin = get(device, "approved_ip")?;
    if pin.is_truthy()? && !pin.eq(&ip)? {
        return Err(denied("Apparaat-IP wijkt af van het goedgekeurde IP-adres; herkoppel vereist."));
    }
    let port_pin = get(device, "approved_port")?;
    if port_pin.is_truthy()? && !port_pin.eq(port)? {
        return Err(denied("Apparaatpoort wijkt af van de goedgekeurde poort; herkoppel vereist."));
    }
    if get(device, "approved_tls")?.is_truthy()? && !secure {
        return Err(denied("TLS-verplichting voor dit apparaat geschonden; herkoppel vereist."));
    }
    Ok((ip, port, secure))
}
#[pyfunction]
fn home_poll_start<'p>(
    state: &Map<'p>,
    id: &str,
    now: &Obj<'p>,
) -> PyResult<(Map<'p>, Map<'p>, Option<String>)> {
    let device = approved(state, id, false)?;
    home_endpoint(&device)?;
    let existing = get(&obj(state, "organs")?, id)?;
    let driver = match existing.cast::<PyDict>() {
        Ok(d) => d.copy()?,
        Err(_) => organ(&device, now, None)?,
    };
    let code = if get(&driver, "organ_type")?.eq("custom_sandbox")? {
        let source = text(&driver, "source_code", "")?;
        if !get(&driver, "code_sha256")?.eq(hash(state.py(), &source)?)? {
            return Err(PyRuntimeError::new_err(
                "SHA-256 integriteitscontrole van digitaal orgaan gefaald",
            ));
        }
        Some(source)
    } else {
        None
    };
    Ok((device.copy()?, driver, code))
}

fn numeric(v: &Obj<'_>) -> bool {
    !v.is_instance_of::<PyBool>() && (v.is_instance_of::<PyInt>() || v.is_instance_of::<PyFloat>())
}
fn checked(v: &Obj<'_>) -> PyResult<f64> {
    let invalid = || err("Signaalwaarde moet een eindig getal zijn");
    if !numeric(v) {
        return Err(invalid());
    }
    let value = v.extract::<f64>()?;
    if !value.is_finite() {
        return Err(invalid());
    }
    if !(-500.0..=100_000.0).contains(&value) {
        return Err(err("Signaalwaarde valt buiten het toegestane sensorbereik (-500..100000)"));
    }
    Ok(value)
}
#[pyfunction]
fn home_sample<'p>(
    state: &Map<'p>,
    room: &str,
    source: &str,
    metric: &str,
    value: &Obj<'p>,
    now: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let number = checked(value)?;
    room_ingest(
        state,
        &home_slug(room, 36),
        &home_slug(source, 48),
        metric,
        PyFloat::new(state.py(), number).as_any(),
        now,
    )
}
#[pyfunction]
fn home_motion(rooms: &Map<'_>, now: &Obj<'_>) -> PyResult<f64> {
    let at = stamp(now)?;
    let mut peak = 0.0_f64;
    for (_, room) in rooms.iter() {
        if let Ok(room) = room.cast::<PyDict>() {
            peak = peak.max(decay(room, now, &at)?.0)
        }
    }
    Ok(peak)
}

// State files serialize keys in lexical order. Preserve the same tie-break
// at eviction as if every sample had been committed and read back separately.
fn order_full(parent: &Map<'_>, key: &str, limit: usize) -> PyResult<()> {
    let items = obj(parent, key)?;
    if items.len() < limit {
        return Ok(());
    }
    let mut sorted = BTreeMap::new();
    for (id, item) in items.iter() {
        sorted.insert(id.extract::<String>()?, item);
    }
    items.clear();
    for (id, item) in sorted {
        items.set_item(id, item)?;
    }
    Ok(())
}
type Signal = (String, String, f64);
#[pyfunction]
fn home_samples(rows: &Obj<'_>, before: &Map<'_>, custom: bool) -> PyResult<Vec<Signal>> {
    let room = text(before, "room_id", "algemeen")?;
    let id = text(before, "device_id", "")?;
    let mut result = Vec::new();
    if !rows.is_truthy()? {
        return Ok(result);
    }
    for row in rows.try_iter()?.take(if custom { 32 } else { 64 }) {
        let Ok(item) = row?.cast_into::<PyDict>() else { continue };
        let mut v = get(&item, if custom { "lqi" } else { "signal_strength" })?;
        if !custom && v.is_none() {
            v = get(&item, "lqi")?;
        }
        if !custom && v.is_none() {
            v = get(&item, "rssi")?;
        }
        if !numeric(&v) {
            continue;
        }
        let source = text(&item, "id", &id)?;
        let location = if custom { text(&item, "room_id", &room)? } else { room.clone() };
        let raw = if custom { source } else { cut(&source, 36) };
        result.push((home_slug(&location, 36), home_slug(&raw, 48), checked(&v)?));
    }
    Ok(result)
}
#[pyfunction]
fn home_poll_finish<'p>(
    state: &Map<'p>,
    before: &Map<'p>,
    driver: &Map<'p>,
    samples: Vec<Signal>,
    summary: &str,
    elapsed: &Obj<'p>,
    now: &Obj<'p>,
) -> PyResult<(Map<'p>, Vec<f64>)> {
    let py = state.py();
    let changed = "Apparaat of toestemming gewijzigd tijdens orgaan-puls";
    let device = recheck(state, before, changed)?;
    let id = text(&device, "device_id", "")?;
    let organs = obj(state, "organs")?;
    let current = get(&organs, &id)?;
    let custom = get(driver, "organ_type")?.eq("custom_sandbox")?;
    if let Ok(actual) = current.cast::<PyDict>() {
        for key in ["device_id", "organ_type", "driver_kind", "source_code", "code_sha256"] {
            if !get(actual, key)?.eq(get(driver, key)?)? {
                return Err(denied(changed));
            }
        }
    } else if custom {
        return Err(denied(changed));
    }
    if samples.len() > (if custom { 32 } else { 64 }) {
        return Err(err("Te veel signaalwaarden"));
    }
    let latency = checked(elapsed)?;
    let location = home_slug(&text(&device, "room_id", "algemeen")?, 36);
    let at = stamp(now)?;
    let mut peaks = Vec::with_capacity(samples.len() + 1);
    let mut peak = home_motion(&obj(state, "rooms")?, now)?;
    // All samples have the same timestamp. Unchanged rooms need only one
    // decay evaluation, and motion never decreases until time advances.
    for (room, source, kind, v) in samples
        .into_iter()
        .map(|(r, s, v)| (r, s, "zigbee_lqi", v))
        .chain(std::iter::once((location, home_slug(&id, 48), "wifi_rtt_ms", latency)))
    {
        let rooms = obj(state, "rooms")?;
        let evict = rooms.len() >= 32 && !rooms.contains(&room)?;
        if evict {
            order_full(state, "rooms", 32)?;
        }
        if let Ok(old) = get(&rooms, &room)?.cast_into::<PyDict>() {
            if get(&old, "sources")?.is_instance_of::<PyDict>() {
                order_full(&old, "sources", 24)?;
            }
        }
        let updated = room_ingest(state, &room, &source, kind, PyFloat::new(py, v).as_any(), now)?;
        peak = if evict {
            home_motion(&obj(state, "rooms")?, now)?
        } else {
            peak.max(get(&updated, "motion_energy")?.extract()?)
        };
        peaks.push(peak)
    }
    let summary = home_label(summary, "Apparaat", 160);
    let out = driver.copy()?;
    out.set_item("status", "ready")?;
    out.set_item("last_checked_at", at)?;
    out.set_item("last_latency_ms", latency)?;
    out.set_item("last_result_summary", &summary)?;
    organs.set_item(&id, out)?;
    let receipt = record!(py,"device_id"=>id,"status"=>"ready","latency_ms"=>latency,
        "signals_ingested"=>peaks.len(),"summary"=>summary);
    Ok((receipt, peaks))
}
pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    macro_rules! add{($($f:ident),+)=>{$(m.add_function(wrap_pyfunction!($f,m)?)?;)+}}
    add!(
        home_driver_ast,
        home_credentials_target,
        home_metadata,
        home_state,
        home_match,
        home_label,
        home_slug,
        home_merge,
        home_edit,
        home_approved,
        home_register_driver,
        home_endpoint,
        home_poll_start,
        home_poll_finish,
        home_motion,
        home_sample,
        home_samples
    );
    Ok(())
}

#[pyfunction]
fn home_metadata<'p>(entries: &Map<'p>) -> PyResult<Map<'p>> {
    let out = PyDict::new(entries.py());
    for (id, entry) in entries.iter() {
        let Ok(d) = entry.cast::<PyDict>() else { continue };
        out.set_item(&id,record!(entries.py(),"device_id"=>&id,"has_credential"=>true,
            "credential_kind"=>text(d,"credential_kind","password_or_token")?,
            "has_username"=>get(d,"has_username")?.is_truthy()?,"require_tls"=>get(d,"require_tls")?.is_truthy()?,
            "updated_at"=>text(d,"updated_at","")?))?;
    }
    Ok(out)
}
#[pyfunction]
fn home_credentials_target(
    devices: &Map<'_>,
    query: &str,
    kind: &str,
) -> PyResult<(String, bool, bool, String)> {
    if let Some(device) = home_match(devices, query)? {
        let rtsp = get(&device, "auth_requirement")?.eq("rtsp_credentials")?
            || get(&device, "kind")?.eq("ip_camera_rtsp_onvif")?;
        let port = number(&get(&device, "port")?, 80)?;
        let effective = if rtsp && kind == "password_or_token" { "rtsp_credentials" } else { kind };
        return Ok((
            text(&device, "device_id", "")?,
            rtsp,
            device_tls(&device, port)?,
            effective.to_owned(),
        ));
    }
    let id = query.trim().to_lowercase();
    if devices.py().import(API)?.getattr("DEVICE_ID_PATTERN")?.call_method1("fullmatch", (&id,))?.is_none()
    {
        return Err(err(&format!(
            "Onbekend apparaat '{query}'. Scan eerst met /netwerk of geef een geldig apparaat-ID op."
        )));
    }
    let rtsp = id.starts_with("cam_");
    Ok((id, rtsp, false, kind.to_owned()))
}
fn allowed_module(name: &str) -> bool {
    matches!(name, "json" | "math" | "re" | "base64" | "hashlib" | "hmac" | "datetime")
}
fn forbidden_attr(name: &str) -> bool {
    name.starts_with('_')
        || matches!(
            name,
            "format"
                | "format_map"
                | "gi_frame"
                | "gi_code"
                | "gi_yieldfrom"
                | "cr_frame"
                | "cr_code"
                | "cr_await"
                | "ag_frame"
                | "ag_code"
                | "tb_frame"
                | "tb_next"
                | "f_globals"
                | "f_locals"
                | "f_back"
                | "f_builtins"
                | "f_code"
                | "codecs"
                | "sys"
                | "os"
                | "builtins"
                | "subclasses"
                | "mro"
        )
}
fn forbidden_name(name: &str) -> bool {
    name.starts_with("__")
        || matches!(
            name,
            "eval"
                | "exec"
                | "compile"
                | "open"
                | "__import__"
                | "input"
                | "breakpoint"
                | "globals"
                | "locals"
                | "vars"
                | "dir"
                | "getattr"
                | "setattr"
                | "delattr"
                | "hasattr"
                | "memoryview"
                | "type"
                | "object"
                | "super"
                | "classmethod"
                | "staticmethod"
                | "property"
                | "help"
                | "credits"
                | "license"
        )
}
#[pyfunction]
fn home_driver_ast<'p>(source: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = source.py();
    if !source.is_instance_of::<pyo3::types::PyString>() || !source.call_method0("strip")?.is_truthy()? {
        return Err(err("Orgaan-code mag niet leeg zijn"));
    }
    if source.len()? > 24576 {
        return Err(err("Orgaan-code overschrijdt de maximale grootte (24 KB)"));
    }
    let ast = py.import("ast")?;
    let tree = ast.call_method1("parse", (source, "<digital_organ>"))?;
    let mut has_probe = false;
    for node in ast.call_method1("walk", (&tree,))?.try_iter()? {
        let node = node?;
        let kind = node.get_type().getattr("__name__")?.extract::<String>()?;
        match kind.as_str() {
            "GeneratorExp" | "Yield" | "YieldFrom" | "AsyncFunctionDef" | "Await" | "AsyncFor"
            | "AsyncWith" | "ClassDef" | "Global" | "Nonlocal" => {
                return Err(err(&format!("Niet-toegestane Python-constructie in digitaal orgaan: {kind}")))
            }
            "Import" | "ImportFrom" => {
                let from = kind == "ImportFrom";
                if from {
                    let module = node.getattr("module")?;
                    if !node.getattr("level")?.eq(0)?
                        || !allowed_module(&module.extract::<String>().unwrap_or_default())
                    {
                        return Err(err(&format!(
                            "Niet-toegestane from-import in digitaal orgaan: '{module}'"
                        )));
                    }
                }
                for alias in node.getattr("names")?.try_iter()? {
                    let name = alias?.getattr("name")?.extract::<String>()?;
                    if from && (name == "*" || forbidden_attr(&name)) {
                        return Err(err(&format!(
                            "Niet-toegestane symbool-import in digitaal orgaan: '{name}'"
                        )));
                    }
                    if !from && !allowed_module(&name) {
                        return Err(err(&format!("Niet-toegestane import in digitaal orgaan: '{name}'")));
                    }
                }
            }
            "Name" => {
                let name = node.getattr("id")?.extract::<String>()?;
                if forbidden_name(&name) {
                    return Err(err(&format!("Verboden identifier in digitaal orgaan: '{name}'")));
                }
            }
            "Attribute" => {
                let name = node.getattr("attr")?.extract::<String>()?;
                if forbidden_attr(&name) {
                    return Err(err(&format!("Verboden attribuut in digitaal orgaan: '{name}'")));
                }
            }
            "FunctionDef" => {
                if node.getattr("decorator_list")?.is_truthy()? {
                    return Err(err("Decorators zijn niet toegestaan in digitale organen"));
                }
                has_probe |= node.getattr("name")?.eq("organ_probe")?;
            }
            _ => {}
        }
    }
    py.import("eva.application.restricted_steps")?
        .call_method1("validate_steps", (&tree, "organ_probe"))?;
    if !has_probe {
        return Err(err("Digitaal orgaan moet een functie \x60organ_probe(channel)\x60 definiëren"));
    }
    Ok(tree)
}
