//! Prefer the controller's high-quality still. A scheduled capture is bound to an exact source.
use super::*;
use regex::Regex;
use std::collections::HashSet;
use std::sync::LazyLock;
static FRIENDLY: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\s+(?:person\s+detected|persoon\s+gedetecteerd|person|persoon|motion|beweging|(?:high|low|medium)\s+resolution\s+channel)$").expect("camera suffix")
});
static SENSOR: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)_?(?:person_detected|persoon_gedetecteerd|person|persoon|motion|beweging)(_\d+)?$")
        .expect("sensor suffix")
});

#[pyfunction]
fn jpeg_dimensions(data: &[u8]) -> (u16, u16) {
    if !data.starts_with(&[255, 216]) {
        return (0, 0);
    }
    let mut i = 2;
    while i + 3 < data.len() {
        if data[i] != 255 {
            i += 1;
            continue;
        }
        while data.get(i) == Some(&255) {
            i += 1
        }
        let Some(&marker) = data.get(i) else { break };
        i += 1;
        if matches!(marker, 1 | 0xd0..=0xd9) {
            continue;
        }
        let Some(header) = data.get(i..i + 2) else { break };
        let size = u16::from_be_bytes([header[0], header[1]]) as usize;
        if size < 2 || size > data.len() - i {
            break;
        }
        if matches!(marker,0xc0..=0xc3|0xc5..=0xc7|0xc9..=0xcb|0xcd..=0xcf) {
            if size < 7 {
                break;
            }
            return (
                u16::from_be_bytes([data[i + 5], data[i + 6]]),
                u16::from_be_bytes([data[i + 3], data[i + 4]]),
            );
        }
        if marker == 0xda {
            break;
        }
        i += size;
    }
    (0, 0)
}

#[pyfunction]
fn camera_hint(entity: &str, friendly: &str) -> String {
    let name = friendly.split_whitespace().collect::<Vec<_>>().join(" ");
    let label = FRIENDLY.replace(&name, "");
    if !label.trim().is_empty() {
        return label.trim().to_owned();
    }
    let raw = entity.trim();
    let name = raw.split_once('.').map_or(raw, |x| x.1);
    let Some(captures) = SENSOR.captures(name) else { return name.to_owned() };
    let stem = name[..captures.get(0).map_or(0, |m| m.start())].trim_matches('_');
    format!("{stem}{}", captures.get(1).map_or("", |m| m.as_str())).trim_matches('_').to_owned()
}

#[pyfunction]
fn camera_rtsp(py: Python, url: &str, expected: &str) -> PyResult<Option<String>> {
    let url = url.trim();
    let host = expected.trim().to_lowercase();
    if host.is_empty() || url.is_empty() || url.chars().any(|c| c.is_whitespace() || c < ' ' || c == '\u{7f}')
    {
        return Ok(None);
    }
    let parsed = py.import("urllib.parse")?.call_method1("urlsplit", (url,));
    let Ok(parsed) = parsed else { return Ok(None) };
    let scheme = attr(&parsed, "scheme")?.to_lowercase();
    let path = attr(&parsed, "path")?;
    if !matches!(scheme.as_str(), "rtsp" | "rtsps")
        || !path.starts_with('/')
        || attr(&parsed, "netloc")?.contains('@')
        || attr(&parsed, "hostname")?.trim().to_lowercase() != host
        || !parsed.getattr("username")?.is_none()
        || !parsed.getattr("password")?.is_none()
    {
        return Ok(None);
    }
    let Ok(port) = parsed.getattr("port") else { return Ok(None) };
    let mut net = if host.contains(':') { format!("[{host}]") } else { host };
    if !port.is_none() {
        let n = port.extract::<u16>()?;
        if n == 0 {
            return Ok(None);
        }
        net.push_str(&format!(":{n}"));
    }
    Ok(Some(format!("{scheme}://{net}{path}")))
}
fn tokens(value: &str) -> impl Iterator<Item = &str> {
    value.split(|c: char| !c.is_ascii_alphanumeric()).filter(|w| {
        w.len() >= 2
            && !matches!(
                *w,
                "camera"
                    | "high"
                    | "low"
                    | "medium"
                    | "resolution"
                    | "channel"
                    | "pro"
                    | "poe"
                    | "de"
                    | "het"
                    | "van"
                    | "bij"
            )
    })
}

#[pyfunction]
fn camera_protect_match<'p>(
    cameras: &Bound<'p, PyList>,
    hint: &str,
    entity: &str,
) -> PyResult<Option<Map<'p>>> {
    static SEP: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[._]+").expect("separators"));
    let py = cameras.py();
    let raw = FRIENDLY.replace(hint.trim(), "");
    let mut keys = vec![];
    for term in [raw.trim(), entity.trim()] {
        if !term.is_empty() {
            keys.push(folded(&PyString::new(py, SEP.replace_all(term, " ").trim()))?)
        }
    }
    if keys.is_empty() {
        return if cameras.len() == 1 {
            Ok(Some(cameras.get_item(0)?.cast_into::<PyDict>()?))
        } else {
            Ok(None)
        };
    }
    let package = keys.iter().any(|x| any(x, &["package", "pakket"]));
    let needed = keys.iter().flat_map(|x| tokens(x)).collect::<HashSet<_>>();
    let mut high = 0;
    let mut pick = None;
    for item in cameras.iter() {
        let c = item.cast_into::<PyDict>()?;
        let name = folded(&PyString::new(py, &text(&c, "name", "")?))?;
        if package && !any(&name, &["package", "pakket"]) {
            continue;
        }
        let id = folded(&PyString::new(py, &text(&c, "id", "")?))?;
        let exact = keys.iter().any(|s| *s == name || *s == id);
        let score = if exact {
            usize::MAX
        } else {
            let words = tokens(&name).collect::<HashSet<_>>();
            let hits = keys
                .iter()
                .map(|q| {
                    if !name.is_empty() && q.contains(&name) {
                        40
                    } else if !q.is_empty() && name.contains(q) {
                        30
                    } else {
                        0
                    }
                })
                .sum::<usize>();
            hits + 15 * needed.intersection(&words).count()
        };
        if score > high {
            high = score;
            pick = Some(c)
        } else if score == high {
            pick = None
        }
    }
    Ok(pick)
}

fn request<'p>(
    hub: &Obj<'p>,
    base: &str,
    path: &str,
    headers: &Map<'p>,
    verify: bool,
    accept: &str,
) -> PyResult<(i64, Obj<'p>, Obj<'p>)> {
    let hdr = headers.copy()?;
    hdr.set_item("Accept", accept)?;
    hub.call_method(
        "_http_request",
        (base, "GET", path),
        Some(&kw!(hub.py(), headers = hdr, verify_tls = verify)),
    )?
    .extract()
}

fn camera_id(id: &str) -> bool {
    (1..=128).contains(&id.len()) && !matches!(id, "." | "..")
        && id.bytes().all(|c| c.is_ascii_alphanumeric() || matches!(c, b'.' | b'_' | b'-'))
}

fn camera_headers<'p>(hub: &Obj<'p>, sid: &str, cfg: &Map<'p>) -> PyResult<Obj<'p>> {
    let auth = hub.call_method1("_get_credentials", (sid,))?;
    hub.call_method1("_unifi_headers", (cfg, auth.get_item(0)?, auth.get_item(1)?))
}

// A selected camera is already bound to one controller. Never rediscover or
// choose a different camera if either still endpoint is unavailable.
#[pyfunction]
fn camera_snapshot<'p>(hub: &Obj<'p>, sid: &str, id: &str, preview: bool) -> PyResult<(Option<Obj<'p>>, String)> {
    let missing = || (None, "image/jpeg".to_owned());
    if sid.is_empty() || !camera_id(id) {
        return Ok(missing());
    }
    let cfg = hub.call_method1("_load_service_cfg", (sid,))?;
    if !cfg.is_truthy()? {
        if preview { return Ok(missing()); }
        return Err(pyo3::exceptions::PyRuntimeError::new_err("UniFi Protect configuratie niet gevonden"));
    }
    let cfg = cfg.cast::<PyDict>()?;
    let base = cfg.get_item("base_url")?.ok_or_else(|| val("missing camera endpoint"))?.extract::<String>()?;
    let verify = truth(cfg, "verify_tls")?;
    let auth = camera_headers(hub, sid, cfg)?;
    let hdr = auth.cast::<PyDict>()?;
    for path in [
        format!("/proxy/protect/integration/v1/cameras/{id}/snapshot"),
        format!("/proxy/protect/api/cameras/{id}/snapshot?force=true"),
    ] {
        let response = request(hub, base.trim_end_matches('/'), &path, hdr, verify, "image/jpeg, */*");
        let (status, headers, raw) = match response {
            Err(e) if preview && e.is_instance_of::<pyo3::exceptions::PyException>(hub.py()) => continue,
            other => other?,
        };
        if status == 200 && raw.len()? > 512 {
            let ct = headers.call_method1("get", ("content-type",))?;
            let mime = ct.extract::<&str>().unwrap_or("").split(';').next().unwrap_or("").trim();
            return Ok((Some(raw), if mime.is_empty() { "image/jpeg" } else { mime }.into()));
        }
    }
    Ok(missing())
}

type Photo<'p> = (Obj<'p>, String, String);
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn camera_protect_capture<'p>(
    hub: &Obj<'p>,
    hint: &str,
    entity: &str,
    minimum: i64,
    timeout: f64,
    reader: &Obj<'p>,
    required: Option<(String, String)>,
) -> PyResult<Option<Photo<'p>>> {
    let py = hub.py();
    let api = py.import("eva.operations.protect_highres_capture")?;
    for service in hub.call_method0("list_services")?.try_iter()? {
        let d = service?.cast_into::<PyDict>()?;
        if !get(&d, "service_kind")?.eq("unifi_protect")? || !truth(&d, "has_credential")? {
            continue;
        }
        let sid = text(&d, "service_id", "")?;
        if required.as_ref().is_some_and(|(id, _)| *id != sid) {
            continue;
        }
        let Ok(cfg) = hub.call_method1("_load_service_cfg", (&sid,))?.cast_into::<PyDict>() else { continue };
        let base = text(&cfg, "base_url", "")?.trim_end_matches('/').to_owned();
        if base.is_empty() {
            continue;
        }
        let verify = truth(&cfg, "verify_tls")?;
        let Ok(auth) = camera_headers(hub, &sid, &cfg) else { continue };
        let headers = auth.cast::<PyDict>()?;
        let accept = headers.copy()?;
        accept.set_item("Accept", "application/json")?;
        let cameras = api
            .call_method(
                "_list_protect_cameras_cached",
                (hub, &sid, &cfg, accept),
                Some(&kw!(py, verify_tls = verify)),
            )?
            .cast_into::<PyList>()?;
        let selected = if let Some((_, key)) = &required {
            let mut found = None;
            for row in cameras.iter() {
                let row = row.cast_into::<PyDict>()?;
                if get(&row, "id")?.eq(key)? && get(&row, "name")?.eq(hint)? {
                    if found.is_some() {
                        found = None;
                        break;
                    }
                    found = Some(row)
                }
            }
            found
        } else {
            camera_protect_match(&cameras, hint, entity)?
        };
        let Some(cam) = selected else { continue };
        let id = text(&cam, "id", "")?.trim().to_owned();
        if !camera_id(&id) {
            continue;
        }
        let label = text(&cam, "name", &id)?;
        let path = format!("/proxy/protect/integration/v1/cameras/{id}");
        let flags = get(&cam, "featureFlags")?;
        let supports = match flags.cast::<PyDict>() {
            Ok(d) => d.call_method1("get", ("supportFullHdSnapshot", true))?.is_truthy()?,
            Err(_) => true,
        };
        if supports && reader.is_none() {
            if let Ok((200, response, data)) = request(
                hub,
                &base,
                &format!("{path}/snapshot?highQuality=true"),
                headers,
                verify,
                "image/jpeg, */*",
            ) {
                if data.len()? > 512
                    && data.extract::<&[u8]>()?.starts_with(&[255, 216, 255])
                    && api.call_method1("image_dimensions", (&data,))?.get_item(0)?.ge(minimum)?
                {
                    let ct = response.call_method1("get", ("content-type",))?;
                    let raw = ct
                        .extract::<&str>()
                        .unwrap_or_default()
                        .split(';')
                        .next()
                        .unwrap_or("")
                        .trim()
                        .to_lowercase();
                    let mime =
                        if matches!(raw.as_str(), "" | "image/jpg") { "image/jpeg".into() } else { raw };
                    return Ok(Some((api.call_method1("_fit_jpeg_within_limit", (data,))?, mime, label)));
                }
            }
        }
        let Ok((200, _, data)) =
            request(hub, &base, &format!("{path}/rtsps-stream"), headers, verify, "application/json")
        else {
            continue;
        };
        let Ok(info) = py.import("json")?.call_method1("loads", (data,)) else { continue };
        let Ok(info) = info.cast::<PyDict>() else { continue };
        let host = attr(&py.import("urllib.parse")?.call_method1("urlsplit", (&base,))?, "hostname")?;
        for key in ["high", "medium"] {
            let Some(url) = camera_rtsp(py, &text(info, key, "")?, &host)? else { continue };
            let read =
                if reader.is_none() { api.getattr("_capture_rtsp_frame_ffmpeg")? } else { reader.clone() };
            let data = read.call((url,), Some(&kw!(py, timeout_s = timeout)))?;
            if !data.is_none() {
                return Ok(Some((data, "image/jpeg".into(), label)));
            }
        }
    }
    Ok(None)
}
#[pyfunction]
fn camera_jpegs<'p>(data: &[u8], limit: usize, fit: &Obj<'p>) -> PyResult<Bound<'p, PyList>> {
    let py = fit.py();
    let result = PyList::empty(py);
    let mut rest = data;
    while result.len() < limit && rest.starts_with(&[255, 216, 255]) {
        let Some(end) = memchr::memmem::find(&rest[3..], &[255, 217]).map(|n| n + 5) else { break };
        let (frame, tail) = rest.split_at(end);
        rest = tail;
        if !(512..=4194304).contains(&frame.len()) {
            continue;
        }
        let image = fit.call1((PyBytes::new(py, frame),))?;
        if image.is_truthy()? && image.len()? <= 2000000 && !result.contains(&image)? {
            result.append(image)?
        }
    }
    Ok(result)
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(camera_snapshot, m)?)?;
    m.add_function(wrap_pyfunction!(camera_jpegs, m)?)?;
    m.add_function(wrap_pyfunction!(jpeg_dimensions, m)?)?;
    m.add_function(wrap_pyfunction!(camera_hint, m)?)?;
    m.add_function(wrap_pyfunction!(camera_rtsp, m)?)?;
    m.add_function(wrap_pyfunction!(camera_protect_match, m)?)?;
    m.add_function(wrap_pyfunction!(camera_protect_capture, m)?)
}
