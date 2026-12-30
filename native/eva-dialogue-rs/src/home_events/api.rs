//! API request admission and bounded response selection. Preserve the full
//! source only if a page or a selected response omits recoverable evidence.
use super::*;
use pyo3::exceptions::{PyIndexError, PyKeyError};
fn api(py: Python<'_>) -> PyResult<Bound<'_, PyModule>> {
    py.import("eva.adapters.connectors.home_assistant_api")
}
fn decode_path<'p>(args: &Obj<'p>) -> PyResult<(Obj<'p>, String)> {
    let url = args.py().import("urllib.parse")?;
    let parsed = url.call_method1("urlsplit", (args.get_item("path")?,))?;
    let decoded = url.call_method1("unquote", (parsed.getattr("path")?,))?.extract()?;
    Ok((parsed, decoded))
}
#[pyfunction]
fn ha_api_arguments<'p>(arguments: &Obj<'p>) -> PyResult<(Map<'p>, Obj<'p>)> {
    let py = arguments.py();
    let bad = |s: &str| conflict(py, s);
    let args = py.import("builtins")?.call_method1("dict", (arguments,))?.cast_into::<PyDict>()?;
    let a = args.as_any();
    let required = ["transport", "method", "path", "body_json", "response_pointer", "offset", "limit"];
    if args.len() != required.len() + usize::from(args.contains("target_query")?)
        || required.iter().any(|k| !args.contains(*k).unwrap_or(false))
    {
        return Err(bad("Home Assistant API arguments differ"));
    }
    let query = a.call_method1("get", ("target_query", ""))?;
    if !query.is_instance_of::<PyString>() || (query.is_truthy()? && !bounded(&query, 200)?) {
        return Err(bad("Home Assistant target query is invalid"));
    }
    let transport = val(a, "transport")?;
    if !matches!(transport.as_str(), "rest" | "websocket")
        || !matches!(val(a, "method")?.as_str(), "GET" | "POST" | "PUT" | "PATCH" | "DELETE")
    {
        return Err(bad("Home Assistant API transport is invalid"));
    }
    let offset = get(a, "offset")?;
    let limit = get(a, "limit")?;
    if !offset.is_exact_instance_of::<PyInt>()
        || offset.lt(0)?
        || !limit.is_exact_instance_of::<PyInt>()
        || !integer(&limit, 1, 50)?
    {
        return Err(bad("Home Assistant response page is invalid"));
    }
    for k in ["path", "body_json", "response_pointer"] {
        let text = get(a, k)?;
        if !text.is_instance_of::<PyString>() || text.len()? > 100000 {
            return Err(bad("Home Assistant API text is invalid"));
        }
    }
    let pointer = val(a, "response_pointer")?;
    if !pointer.is_empty() && !pointer.starts_with('/') {
        return Err(bad("Response pointer must be a JSON Pointer"));
    }
    let path = val(a, "path")?;
    if transport == "rest" {
        let (parsed, decoded) = decode_path(a)?;
        if !path.starts_with("/api/")
            || parsed.getattr("scheme")?.is_truthy()?
            || parsed.getattr("netloc")?.is_truthy()?
            || parsed.getattr("fragment")?.is_truthy()?
            || decoded.contains(['\\', '%'])
            || decoded.split('/').any(|p| matches!(p, "." | ".."))
            || path.bytes().any(|c| c < 32)
        {
            return Err(bad("Home Assistant path must remain on the configured API"));
        }
    } else if !path.is_empty() {
        return Err(bad("WebSocket request path must be empty"));
    }
    let raw = get(a, "body_json")?;
    let body = if !raw.is_truthy()? {
        none(py)
    } else {
        match py.import("json")?.call_method1("loads", (raw,)) {
            Ok(v) => v,
            Err(e) if e.is_instance_of::<PyValueError>(py) => {
                let error = PyErr::from_value(
                    api(py)?
                        .call_method1("_InvalidRequestBody", ("Home Assistant request body must be JSON",))?,
                );
                error.set_cause(py, Some(e));
                return Err(error);
            }
            Err(e) => return Err(e),
        }
    };
    if transport == "websocket" {
        let kind = val(&body, "type")?;
        if body.is_instance_of::<PyDict>()
            && (body.contains("access_token")?
                || matches!(kind.as_str(), "auth" | "subscribe_events" | "subscribe_trigger"))
        {
            return Err(bad("WebSocket authentication and subscriptions remain host-owned"));
        }
        if kind.is_empty() || body.contains("id")? {
            return Err(PyErr::from_value(api(py)?.call_method1(
                "_InvalidWebSocketCommand",
                ("Use a single WebSocket command without an id",),
            )?));
        }
    }
    if query.is_truthy()? {
        py.import("eva.adapters.connectors.home_assistant_service_query")?
            .call_method1("service_path", (a, &body))?;
    }
    Ok((args, body))
}
#[pyfunction]
pub(super) fn ha_thumbnail(args: &Obj<'_>) -> PyResult<bool> {
    if !get(args, "transport")?.eq("rest")?
        || !get(args, "method")?.eq("GET")?
        || !get(args, "body_json")?.eq("")?
        || !args.call_method1("get", ("target_query", ""))?.eq("")?
    {
        return Ok(false);
    }
    let raw = val(args, "path")?;
    let (path, query) = raw.split_once('?').unwrap_or((&raw, ""));
    let Some((device, uuid)) =
        path.strip_prefix("/api/unifiprotect/thumbnail/").and_then(|s| s.split_once('/'))
    else {
        return Ok(false);
    };
    let hex = |text: &str, n: usize| {
        text.len() == n && text.bytes().all(|c| c.is_ascii_digit() || matches!(c, b'a'..=b'f'))
    };
    if !hex(device, 24)
        || uuid.len() != 36
        || uuid.split('-').count() != 5
        || !uuid.split('-').zip([8, 4, 4, 4, 12]).all(|(s, n)| hex(s, n))
    {
        return Ok(false);
    }
    if query.is_empty() {
        return Ok(true);
    }
    let mut keys = HashSet::new();
    for field in query.split('&') {
        let Some((k, v)) = field.split_once('=') else { return Ok(false) };
        if !matches!(k, "width" | "height")
            || !keys.insert(k)
            || !(1..=4).contains(&v.len())
            || v.starts_with('0')
            || !v.bytes().all(|b| b.is_ascii_digit())
            || !v.parse::<u16>().is_ok_and(|n| n <= 4096)
        {
            return Ok(false);
        }
    }
    Ok(true)
}
#[pyfunction]
fn ha_binary_response(mime: &str, data: &[u8]) -> bool {
    ["video/", "audio/", "multipart/", "binary/"].iter().any(|part| mime.starts_with(part))
        || matches!(
            mime,
            "application/octet-stream"
                | "application/mp4"
                | "application/ogg"
                | "application/zip"
                | "application/pdf"
                | "application/x-binary"
                | "application/x-matroska"
        )
        || [b"\x1aE\xdf\xa3".as_slice(), b"RIFF", b"OggS", b"\xff\xd8\xff", b"\x89PNG"]
            .iter()
            .any(|sig| data.starts_with(sig))
        || data.iter().any(|&v| matches!(v,0..=8|11|12|14..=31))
}
#[pyfunction]
fn ha_action_entities(node: &Obj<'_>) -> PyResult<Vec<String>> {
    let mut pending = vec![node.clone()];
    let mut seen = HashSet::new();
    let mut ids = Vec::new();
    while let Some(node) = pending.pop() {
        if let Ok(items) = node.cast::<PyList>() {
            pending.extend(items.iter().rev());
            continue;
        }
        if !node.is_instance_of::<PyDict>() {
            continue;
        }
        if node.call_method1("get", ("action", get(&node, "service")?))?.is_instance_of::<PyString>() {
            for d in [node.clone(), get(&node, "target")?, get(&node, "data")?, get(&node, "data_template")?]
            {
                let values = field(&d, "entity_id")?;
                let add = |v: &Obj<'_>, seen: &mut HashSet<String>, ids: &mut Vec<String>| {
                    if let Ok(s) = v.extract::<&str>() {
                        if !s.contains('{') {
                            for part in s.split(',').map(str::trim) {
                                if part.split_once('.').is_some_and(|(d, n)| token(d) && token(n))
                                    && seen.insert(part.into())
                                {
                                    ids.push(part.into());
                                }
                            }
                        }
                    }
                };
                if let Ok(list) = values.cast::<PyList>() {
                    for value in list.iter() {
                        add(&value, &mut seen, &mut ids);
                    }
                } else {
                    add(&values, &mut seen, &mut ids);
                }
            }
        }
        for k in ["parallel", "repeat", "else", "then", "default", "choose", "sequence"] {
            if node.contains(k)? {
                pending.push(node.get_item(k)?);
            }
        }
    }
    Ok(ids)
}
#[pyfunction]
fn ha_response_page<'p>(
    args: &Obj<'p>,
    status: &Obj<'p>,
    value: &Obj<'p>,
    profile: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let py = value.py();
    let json = py.import("json")?.getattr("dumps")?;
    let result = copy(status)?;
    let options = row!(py,"ensure_ascii"=>false,"allow_nan"=>false);
    let original = json.call((value,), Some(&options))?;
    result.set_item("response_sha256", sha_text(&original)?)?;
    result.set_item("external_state_verified", false)?;
    let pointer = val(args, "response_pointer")?;
    let offset = args.get_item("offset")?.extract::<usize>().unwrap_or(usize::MAX);
    let limit = args.get_item("limit")?.extract::<usize>()?;
    let mut retain = false;
    let page = (|| -> PyResult<()> {
        let mut selected = value.clone();
        for segment in pointer.split('/').skip(1) {
            let key = segment.replace("~1", "/").replace("~0", "~");
            selected = if selected.is_instance_of::<PyList>() {
                selected.get_item(py.import("builtins")?.call_method1("int", (key,))?)?
            } else {
                selected.get_item(key)?
            };
        }
        let mut original_page = pointer.is_empty();
        if selected.is_instance_of::<PyDict>() || selected.is_instance_of::<PyList>() {
            let n = selected.len()?;
            let end = offset.saturating_add(limit).min(n);
            result.set_item("total", n)?;
            result.set_item("next_offset", (end < n).then_some(end))?;
            if offset > 0 || end < n {
                retain = true;
                original_page = false;
                if let Ok(d) = selected.cast::<PyDict>() {
                    let page = PyDict::new(py);
                    for (k, v) in d.iter().skip(offset.min(n)).take(limit) {
                        page.set_item(k, v)?;
                    }
                    selected = page.into_any();
                } else {
                    selected = selected.cast::<PyList>()?.get_slice(offset.min(n), end).into_any();
                }
            }
        }
        let encoded = if original_page {
            original.clone()
        } else {
            json.call((selected,), Some(&row!(py,"ensure_ascii"=>false)))?
        };
        let long = encoded.len()? > 40000;
        result.set_item("truncated", long)?;
        if long {
            retain = true;
            result.set_item(
                "response_preview",
                encoded.get_item(pyo3::types::PySlice::new(py, 0, 40000, 1))?,
            )?;
            result.set_item(
                "guidance",
                "Use a narrower response_pointer or smaller page; preview is incomplete.",
            )?;
        } else {
            result.set_item("response_json", encoded)?;
        }
        Ok(())
    })();
    if let Err(e) = page {
        if !(e.is_instance_of::<PyKeyError>(py)
            || e.is_instance_of::<PyIndexError>(py)
            || e.is_instance_of::<PyTypeError>(py)
            || e.is_instance_of::<PyValueError>(py))
        {
            return Err(e);
        }
        result.set_item("selection_error","Response pointer does not exist; API call already completed. Do not repeat a write to change the selection.")?;
    }
    if retain || (!pointer.is_empty() && original.len()? > 40000) {
        options.set_item("sort_keys", true)?;
        options.set_item("separators", (",", ":"))?;
        let source = json.call((value,), Some(&options))?;
        if retain || source.len()? > 40000 {
            result.set_item("source_response_json", source)?;
        }
    }
    if !profile.is_none() {
        result.set_item("capability_profile", profile)?;
    }
    Ok(result)
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    exports!(m, ha_api_arguments, ha_thumbnail, ha_binary_response, ha_action_entities, ha_response_page)
}
