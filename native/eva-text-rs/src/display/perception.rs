//! Shared local and remote vision requests. The image URI is built once, then
//! referenced by the request without making another Python string per provider.
use super::*;
use base64::{engine::general_purpose::STANDARD, Engine};
use serde_json::Value;
use std::net::IpAddr;

#[pyfunction]
fn vision_origin(raw: &str, origin: bool, loopback: bool, py: Python) -> PyResult<bool> {
    let parsed = py.import("urllib.parse")?.call_method1("urlsplit", (raw,))?;
    if attr(&parsed, "scheme")? != "http"
        || !attr(&parsed, "query")?.is_empty()
        || !attr(&parsed, "fragment")?.is_empty()
        || attr(&parsed, "netloc")?.contains('@')
        || parsed.getattr("port").is_err()
        || (origin && !matches!(attr(&parsed, "path")?.as_str(), "" | "/"))
    {
        return Ok(false);
    }
    let host = attr(&parsed, "hostname")?;
    Ok(host == "localhost"
        || match host.parse::<IpAddr>() {
            Ok(IpAddr::V4(ip)) => ip.is_loopback() || (!loopback && ip.is_private()),
            Ok(IpAddr::V6(ip)) => ip.is_loopback() || (!loopback && ip.is_unique_local()),
            Err(_) => false,
        })
}

#[pyfunction]
fn vision_uri(data: &[u8], mime: &str) -> String {
    let mut uri = String::with_capacity(13 + mime.len() + data.len().div_ceil(3) * 4);
    uri.push_str("data:");
    uri.push_str(mime);
    uri.push_str(";base64,");
    STANDARD.encode_string(data, &mut uri);
    uri
}

#[pyfunction]
fn vision_body<'p>(
    uri: &Obj<'p>,
    model: &str,
    prompt: &str,
    instructions: &str,
    remote: bool,
) -> PyResult<Map<'p>> {
    let py = uri.py();
    let content = PyList::empty(py);
    let messages = PyList::empty(py);
    if remote {
        content.append(kw!(py, r#type = "input_text", text = prompt))?;
        content.append(kw!(py, r#type = "input_image", image_url = uri))?;
        messages.append(kw!(py, r#type = "message", role = "user", content = content))?;
        return Ok(kw!(
            py,
            model = model,
            instructions = instructions,
            store = false,
            stream = true,
            parallel_tool_calls = false,
            tool_choice = "none",
            tools = PyList::empty(py),
            reasoning = kw!(py, effort = "low"),
            prompt_cache_key = "eva-holostage-vision-v2",
            input = messages
        ));
    }
    if !instructions.is_empty() {
        messages.append(kw!(py, role = "system", content = instructions))?
    }
    content.append(kw!(py, r#type = "text", text = prompt))?;
    content.append(kw!(py, r#type = "image_url", image_url = kw!(py, url = uri)))?;
    messages.append(kw!(py, role = "user", content = content))?;
    Ok(kw!(
        py,
        model = model,
        messages = messages,
        max_tokens = if instructions.is_empty() { 256 } else { 280 },
        temperature = 0
    ))
}

fn failure(error: &Obj, category: &str, message: &str) -> PyErr {
    match error.call1((category, message)) {
        Ok(e) => PyErr::from_value(e),
        Err(e) => e,
    }
}

#[derive(Default)]
struct Stream {
    text: String,
    usage: [Option<i64>; 3],
}
impl Stream {
    fn line(&mut self, line: &[u8], error: &Obj) -> PyResult<()> {
        let Some(data) = line.strip_prefix(b"data: ") else { return Ok(()) };
        let data = data.strip_suffix(b"\r").unwrap_or(data);
        if data == b"[DONE]" {
            return Ok(());
        }
        let event: Value = serde_json::from_slice(data).map_err(|_| val("invalid visual observation"))?;
        match event["type"].as_str() {
            Some("response.output_text.delta") => {
                if let Some(part) = event["delta"].as_str() {
                    self.text.push_str(part)
                }
            }
            Some("response.completed") => {
                let usage = &event["response"]["usage"];
                for (index, key) in ["input_tokens", "output_tokens", "total_tokens"].into_iter().enumerate()
                {
                    if let Some(value) = usage[key].as_i64() {
                        self.usage[index] = Some(value)
                    }
                }
            }
            Some("error" | "response.failed") => {
                return Err(failure(error, "upstream", "De beeldanalyse kon niet worden voltooid."))
            }
            _ => (),
        }
        Ok(())
    }
}

#[pyfunction]
fn vision_read(
    stream: &Obj,
    limit: usize,
    error: &Obj,
) -> PyResult<(String, Option<i64>, Option<i64>, Option<i64>)> {
    let mut total = 0usize;
    let mut pending = Vec::new();
    let mut result = Stream::default();
    for chunk in stream.try_iter()? {
        let chunk = chunk?;
        let mut bytes = chunk.extract::<&[u8]>()?;
        total = total.saturating_add(bytes.len());
        if total > limit {
            return Err(failure(
                error,
                "response_too_large",
                "Het antwoord van de beeldanalyse overschreed de veiligheidsgrens.",
            ));
        }
        while let Some(end) = memchr::memchr(b'\n', bytes) {
            if pending.is_empty() {
                result.line(&bytes[..end], error)?
            } else {
                pending.extend_from_slice(&bytes[..end]);
                result.line(&pending, error)?;
                pending.clear()
            }
            bytes = &bytes[end + 1..]
        }
        pending.extend_from_slice(bytes);
    }
    if !pending.is_empty() {
        result.line(&pending, error)?
    }
    let summary = clip(&result.text.split_whitespace().collect::<Vec<_>>().join(" "), 950);
    if summary.is_empty() {
        return Err(failure(error, "empty", "Eva kon geen duidelijk beeld afleiden uit deze opname."));
    }
    let [input, output, total] = result.usage;
    Ok((summary, input, output, total))
}

#[pyfunction]
fn vision_analyze<'p>(
    bridge: &Obj<'p>,
    data: &[u8],
    mime: &str,
    digest: &str,
    hint: &str,
    api: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = bridge.py();
    let local = bridge.getattr("_local_url")?.is_truthy()? && bridge.getattr("_local_model")?.is_truthy()?;
    let credentials = !bridge.getattr("_credential_loader")?.is_none();
    let error = api.getattr("HoloStageVisionError")?;
    let unavailable = || {
        failure(
            &error,
            "unavailable",
            "Visuele camerawaarneming is momenteel niet beschikbaar op deze installatie.",
        )
    };
    if !local && !credentials {
        return Err(unavailable());
    }
    let uri = PyString::new(py, &vision_uri(data, mime));
    let hint = clip(&hint.split_whitespace().collect::<Vec<_>>().join(" "), 280);
    let prompt = if hint.is_empty() {
        "Beschrijf feitelijk wat je op dit camerabeeld ziet.".into()
    } else {
        format!("Beschrijf wat je op dit beeld ziet (let extra op: {hint}).")
    };
    let now = std::time::Instant::now();
    let observation = if local {
        Some(bridge.call_method1("_try_local_vision", (&uri, &prompt))?).filter(|o| !o.is_none())
    } else {
        None
    };
    let response = kw!(py, image_sha256 = digest, media_type = mime, sanitized_bytes = data.len());
    if let Some(summary) = observation {
        response.set_item("summary_nl", summary)?;
        response.set_item("backend", "local_vision")?;
        response.set_item("model", bridge.getattr("_local_model")?)?;
    } else {
        if !credentials {
            return Err(unavailable());
        }
        let result = bridge.call_method1("_analyze_via_stateless_codex", (uri, prompt))?;
        for (i, key) in
            ["summary_nl", "input_tokens", "output_tokens", "total_tokens"].into_iter().enumerate()
        {
            response.set_item(key, result.get_item(i)?)?
        }
        response.set_item("backend", "codex_stateless_vision")?;
        response.set_item("model", bridge.getattr("_codex_model")?)?;
    }
    response.set_item("latency_ms", (now.elapsed().as_secs_f64() * 10000.).round_ties_even() / 10.)?;
    api.call_method("VisualPerceptionReceipt", (), Some(&response))
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(vision_origin, m)?)?;
    m.add_function(wrap_pyfunction!(vision_uri, m)?)?;
    m.add_function(wrap_pyfunction!(vision_body, m)?)?;
    m.add_function(wrap_pyfunction!(vision_read, m)?)?;
    m.add_function(wrap_pyfunction!(vision_analyze, m)?)
}
