//! CASTV2_1_0. Lengths are checked before allocating and the read loop shares one deadline.
use super::*;
use pyo3::{
    exceptions::{PyConnectionError, PyTimeoutError},
    types::PyFloat,
};
const CAP: usize = 65536;
const APP: &str = "84912283";
const RECEIVER: &str = "urn:x-cast:com.google.cast.receiver";
const HEARTBEAT: &str = "urn:x-cast:com.google.cast.tp.heartbeat";
const CONNECTION: &str = "urn:x-cast:com.google.cast.tp.connection";
const MEDIA: &str = "urn:x-cast:com.google.cast.media";
const DASHCAST: &str = "urn:x-cast:es.offd.dashcast";

fn varint(bytes: &[u8], p: &mut usize) -> PyResult<u64> {
    let mut value = 0;
    for shift in (0..64).step_by(7) {
        let b = *bytes.get(*p).ok_or_else(|| val("truncated varint"))?;
        *p += 1;
        if shift == 63 && b > 1 {
            return Err(val("varint overflow"));
        }
        value |= u64::from(b & 127) << shift;
        if b < 128 {
            return Ok(value);
        }
    }
    Err(val("varint overflow"))
}

#[pyfunction]
fn cast_frame<'p>(
    source: &str,
    destination: &str,
    namespace: &str,
    payload: &Obj<'p>,
) -> PyResult<Bound<'p, PyBytes>> {
    let py = payload.py();
    let data = py.import("json")?.call_method(
        "dumps",
        (payload,),
        Some(&kw!(py, separators = (",", ":"), ensure_ascii = false)),
    )?;
    let mut bytes = vec![0, 0, 0, 0, 8, 0];
    for (field, s) in [(2, source), (3, destination), (4, namespace), (6, data.extract::<&str>()?)] {
        if s.len() > CAP {
            return Err(val("Cast V2 frame exceeds maximum allowed size"));
        }
        if field == 6 {
            bytes.extend_from_slice(&[40, 0]);
        }
        bytes.push((field << 3) | 2);
        let mut size = s.len();
        while size >= 128 {
            bytes.push((size as u8) | 128);
            size >>= 7;
        }
        bytes.push(size as u8);
        bytes.extend_from_slice(s.as_bytes());
    }
    let size = bytes.len() - 4;
    if size > CAP {
        return Err(val("Cast V2 frame exceeds maximum allowed size"));
    }
    bytes[..4].copy_from_slice(&(size as u32).to_be_bytes());
    Ok(PyBytes::new(py, &bytes))
}

#[pyfunction]
fn cast_decode<'p>(py: Python<'p>, body: &[u8]) -> PyResult<Map<'p>> {
    if body.len() > CAP {
        return Err(val("Cast V2 body exceeds maximum allowed size"));
    }
    let mut pos = 0;
    let out = kw!(
        py,
        protocol_version = 0,
        source_id = "",
        destination_id = "",
        namespace = "",
        payload_type = 0,
        payload = PyDict::new(py)
    );
    while pos < body.len() {
        let tag = varint(body, &mut pos)?;
        let field = tag >> 3;
        match tag & 7 {
            0 => {
                let n = varint(body, &mut pos)?;
                if field == 1 || field == 5 {
                    out.set_item(if field == 1 { "protocol_version" } else { "payload_type" }, n)?
                }
            }
            2 => {
                let len = varint(body, &mut pos)?;
                if len > (body.len() - pos) as u64 {
                    return Err(val("truncated Cast V2 length-delimited field"));
                }
                let end = pos + len as usize;
                let data = String::from_utf8_lossy(&body[pos..end]);
                pos = end;
                match field {
                    2 => out.set_item("source_id", data.as_ref())?,
                    3 => out.set_item("destination_id", data.as_ref())?,
                    4 => out.set_item("namespace", data.as_ref())?,
                    6 => {
                        let parsed = py.import("json")?.call_method1("loads", (data.as_ref(),));
                        match parsed {
                            Ok(v) if v.is_instance_of::<PyDict>() => out.set_item("payload", v)?,
                            _ => out.set_item("payload", kw!(py, raw = clip(&data, 256)))?,
                        }
                    }
                    _ => {}
                }
            }
            t => return Err(PyValueError::new_err(format!("unsupported Cast V2 protobuf wire type {t}"))),
        }
    }
    Ok(out)
}

#[pyfunction]
fn cast_url(url: &Obj) -> PyResult<String> {
    let invalid = || val("Ongeldige HoloStage Cast-URL");
    let raw = url.extract::<&str>().map_err(|_| invalid())?;
    if !(10..=512).contains(&raw.len()) || !raw.bytes().all(|c| c.is_ascii_graphic()) {
        return Err(invalid());
    }
    let parts = url.py().import("urllib.parse")?.call_method1("urlsplit", (raw,))?;
    if !matches!(parts.getattr("scheme")?.extract::<&str>()?, "http" | "https")
        || !parts.getattr("hostname")?.is_truthy()?
        || !parts.getattr("username")?.is_none()
        || !parts.getattr("password")?.is_none()
    {
        return Err(val("HoloStage Cast-URL moet http:// of https:// zijn zonder inloggegevens in de URL"));
    }
    if attr(&parts, "path")?.trim_end_matches('/') != "/internal/v1/dashboard/holostage" {
        return Err(val(
            "HoloStage Cast-URL mag uitsluitend naar /internal/v1/dashboard/holostage verwijzen",
        ));
    }
    let decoded = url
        .py()
        .import("urllib.parse")?
        .call_method1("unquote", (parts.getattr("query")?,))?
        .extract::<String>()?;
    if any(
        &decoded.to_ascii_lowercase(),
        &["token=", "secret=", "password=", "authorization=", "key=", "stg_"],
    ) {
        return Err(val(
            "Geheime tokens mogen nooit in een Cast-queryparameter staan (gebruik #fragment pairing)",
        ));
    }
    let fragment = attr(&parts, "fragment")?;
    if fragment.len() > 96 || !fragment.bytes().all(|c| c.is_ascii_alphanumeric() || matches!(c, b'_' | b'-'))
    {
        return Err(val("Ongeldig HoloStage Cast-fragment"));
    }
    Ok(raw.to_owned())
}

#[pyfunction]
fn cast_endpoint<'p>(
    status: &Map<'p>,
    id: &str,
    app: &str,
    validator: &Obj<'p>,
) -> PyResult<(Map<'p>, String)> {
    let mut found = None;
    for d in rows(status, "devices")? {
        if get(&d, "device_id")?.eq(id)? {
            found = Some(d);
            break;
        }
    }
    let d = found.ok_or_else(|| val("Cast-apparaat niet gevonden in ontdekte thuisapparaten"))?;
    if !get(&d, "consent_status")?.eq("approved")? {
        return Err(deny(
            "Keur dit Cast-/Google TV-apparaat eerst goed op het dashboard voordat Eva ernaar cast",
        ));
    }
    let host = text(&d, "approved_ip", "")?.trim().to_owned();
    if host.is_empty() {
        return Err(deny(
            "Cast-apparaat mist een vastgepind goedgekeurd IP-adres; keur het apparaat opnieuw goed",
        ));
    }
    let live = text(&d, "ip", &text(&d, "ip_address", "")?)?;
    if !live.trim().is_empty() && live.trim() != host {
        return Err(deny(
            "IP-adres van Cast-apparaat wijkt af van goedgekeurd adres; herbevestig goedkeuring",
        ));
    }
    if !validator.call((&host,), Some(&kw!(d.py(), allow_docker_bridge = false)))?.is_truthy()? {
        return Err(val("Cast-apparaat heeft geen veilig lokaal RFC1918 IPv4-adres"));
    }
    let port = get(&d, if truth(&d, "approved_port")? { "approved_port" } else { "port" })?;
    let mut cast = port.is_instance_of::<PyInt>() && port.eq(8009)?;
    for k in ["kind", "protocol_family"] {
        cast |= text(&d, k, "")?.to_lowercase().contains("cast")
    }
    for k in ["open_ports", "protocols", "capabilities"] {
        let vals = get(&d, k)?;
        if vals.is_truthy()? {
            for x in vals.try_iter()? {
                let x = x?;
                cast |= if k == "open_ports" {
                    x.is_instance_of::<PyInt>() && x.eq(8009)?
                } else {
                    x.str()?.to_str()?.to_lowercase().contains("cast")
                }
            }
        }
    }
    if !cast {
        return Err(val("Gekozen apparaat ondersteunt geen Google Cast (:8009)"));
    }
    if !(6..=12).contains(&app.len()) || !app.bytes().all(|b| b.is_ascii_alphanumeric()) {
        return Err(val("Ongeldige Cast Receiver App-ID"));
    }
    Ok((d, host))
}

fn receive(sock: &Obj, n: usize, deadline: f64) -> PyResult<Vec<u8>> {
    let mut bytes = Vec::with_capacity(n.min(CAP));
    let time = sock.py().import("time")?;
    while bytes.len() < n {
        let left = deadline - time.call_method0("monotonic")?.extract::<f64>()?;
        if left <= 0. {
            return Err(PyTimeoutError::new_err("Cast V2 sessie overschreed totale tijdslimiet"));
        }
        sock.call_method1("settimeout", (left.max(0.05),))?;
        let chunk = sock.call_method1("recv", (n - bytes.len(),))?;
        let data = chunk.extract::<&[u8]>()?;
        if data.is_empty() {
            return Err(PyConnectionError::new_err("Cast V2 verbinding voortijdig gesloten"));
        }
        bytes.extend_from_slice(data);
    }
    Ok(bytes)
}
#[pyfunction]
fn cast_receive<'p>(sock: &Obj<'p>, n: usize, deadline: f64) -> PyResult<Bound<'p, PyBytes>> {
    Ok(PyBytes::new(sock.py(), &receive(sock, n, deadline)?))
}

#[pyfunction]
fn cast_session<'p>(
    sock: &Obj<'p>,
    deadline: f64,
    device: &Map<'p>,
    id: &str,
    app: &str,
    url: Option<&str>,
) -> PyResult<Map<'p>> {
    let py = sock.py();
    let send = |to: &str, ns: &str, data: Map<'p>| -> PyResult<Bound<'p, PyBytes>> {
        let frame = cast_frame("sender-0", to, ns, &data)?;
        sock.call_method1("sendall", (&frame,))?;
        Ok(frame)
    };
    let connect = |to: &str| send(to, CONNECTION, kw!(py, r#type = "CONNECT", origin = PyDict::new(py)));
    let mut status = PyDict::new(py);
    let mut transport = None;
    connect("receiver-0")?;
    for launch in [false, true] {
        if launch && url.is_none() {
            break;
        }
        let request = if launch {
            kw!(py, r#type = "LAUNCH", appId = app, requestId = 2)
        } else {
            kw!(py, r#type = "GET_STATUS", requestId = 1)
        };
        send("receiver-0", RECEIVER, request)?;
        for _ in 0..if launch { 10 } else { 6 } {
            let head: [u8; 4] =
                receive(sock, 4, deadline)?.try_into().map_err(|_| val("Ongeldige Cast V2 framelengte"))?;
            let n = u32::from_be_bytes(head) as usize;
            if !(1..=CAP).contains(&n) {
                return Err(val("Ongeldige Cast V2 framelengte"));
            }
            let msg = cast_decode(py, &receive(sock, n, deadline)?)?;
            let ns = get(&msg, "namespace")?;
            let payload = get(&msg, "payload")?.cast_into::<PyDict>()?;
            let kind = get(&payload, "type")?;
            if ns.eq(HEARTBEAT)? && kind.eq("PING")? {
                send("receiver-0", HEARTBEAT, kw!(py, r#type = "PONG"))?;
                continue;
            }
            if !ns.eq(RECEIVER)? || !kind.eq("RECEIVER_STATUS")? {
                continue;
            }
            status = get(&payload, "status")?.cast_into::<PyDict>().unwrap_or_else(|_| PyDict::new(py));
            if !launch {
                break;
            }
            for row in rows(&status, "applications")? {
                if truth(&row, "transportId")? && text(&row, "appId", "")? == app {
                    transport = Some(text(&row, "transportId", "")?);
                    break;
                }
            }
            if transport.is_some() {
                break;
            }
        }
    }
    if let (Some(url), Some(to)) = (url, transport.as_deref()) {
        connect(to)?;
        if app == APP {
            let frame = send(to, DASHCAST, kw!(py, url = url, force = true))?;
            let time = py.import("time")?;
            if deadline - time.call_method0("monotonic")?.extract::<f64>()? > 0.45 {
                time.call_method1("sleep", (0.35,))?;
                if let Err(e) = sock.call_method1("sendall", (frame,)) {
                    if !e.is_instance_of::<PyOSError>(py) {
                        return Err(e);
                    }
                }
            }
        } else {
            let metadata =
                kw!(py, metadataType = 0, title = "Eva HoloStage", subtitle = "Gedeeld 3D huiskamerpodium");
            let media =
                kw!(py, contentId = url, streamType = "LIVE", contentType = "text/html", metadata = metadata);
            send(to, MEDIA, kw!(py, r#type = "LOAD", requestId = 3, autoplay = true, media = media))?;
        }
    }
    let mut apps = vec![];
    let values = get(&status, "applications")?;
    if values.is_truthy()? {
        for item in values.try_iter()?.take(4) {
            if let Ok(r) = item?.cast::<PyDict>() {
                apps.push(kw!(
                    py,
                    app_id = text(r, "appId", "")?,
                    display_name = clip(&text(r, "displayName", "")?, 64)
                ))
            }
        }
    }
    let volume = get(&status, "volume")?.cast_into::<PyDict>().unwrap_or_else(|_| PyDict::new(py));
    let level = get(&volume, "level")?;
    let rounded = if level.is_instance_of::<PyFloat>() || level.is_instance_of::<PyInt>() {
        Some(level.call_method0("__float__")?.call_method1("__round__", (2,))?)
    } else {
        None
    };
    Ok(kw!(
        py,
        contract = "EvaCastStageResult/v1",
        device_id = id,
        label = text(device, "display_name", &text(device, "label", id)?)?,
        room_id = text(device, "room_id", "woonkamer")?,
        app_id = app,
        launched = transport.is_some(),
        active_applications = apps,
        volume_level = rounded,
        muted = truth(&volume, "muted")?
    ))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    for (k, v) in [
        ("NS_RECEIVER", RECEIVER),
        ("NS_CONNECTION", CONNECTION),
        ("NS_HEARTBEAT", HEARTBEAT),
        ("NS_MEDIA", MEDIA),
        ("NS_DASHCAST", DASHCAST),
        ("DASHCAST_WEB_RECEIVER_APP_ID", APP),
    ] {
        m.add(k, v)?
    }
    m.add("MAX_CAST_FRAME_BYTES", CAP)?;
    m.add_function(wrap_pyfunction!(cast_frame, m)?)?;
    m.add_function(wrap_pyfunction!(cast_decode, m)?)?;
    m.add_function(wrap_pyfunction!(cast_url, m)?)?;
    m.add_function(wrap_pyfunction!(cast_endpoint, m)?)?;
    m.add_function(wrap_pyfunction!(cast_receive, m)?)?;
    m.add_function(wrap_pyfunction!(cast_session, m)?)
}
