//! Validate provider counters and redact error details at the SDK boundary.
//! Never access a response stream or retry from diagnostic code.
use pyo3::exceptions::{PyException, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyInt, PyString};
use sha2::{Digest, Sha256};
use std::collections::{HashSet, VecDeque};

mod hindsight;

type Obj<'p> = Bound<'p, PyAny>;
type Map<'p> = Bound<'p, PyDict>;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(provider_failure, m)?)?;
    m.add_function(wrap_pyfunction!(provider_http_failure, m)?)?;
    m.add_function(wrap_pyfunction!(provider_usage, m)?)?;
    m.add_function(wrap_pyfunction!(provider_validate_usage, m)?)?;
    hindsight::register(m)
}
fn get<'p>(row: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    if let Ok(d) = row.cast::<PyDict>() {
        if let Some(value) = d.get_item(key)? {
            return Ok(value);
        }
    }
    Ok(row.py().None().into_bound(row.py()))
}
fn optional<'p>(obj: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    match obj.getattr(key) {
        Ok(x) => Ok(x),
        Err(e) if e.is_instance_of::<pyo3::exceptions::PyAttributeError>(obj.py()) => {
            Ok(obj.py().None().into_bound(obj.py()))
        }
        Err(e) => Err(e),
    }
}
#[pyfunction]
fn provider_validate_usage(input: &Obj<'_>, output: &Obj<'_>, total: &Obj<'_>) -> PyResult<()> {
    for counter in [input, output, total] {
        if !counter.is_exact_instance_of::<PyInt>() || counter.lt(0)? {
            return Err(PyValueError::new_err("raw provider usage is invalid"));
        }
    }
    if !total.eq(input.add(output)?)? {
        return Err(PyValueError::new_err("raw provider usage total is incoherent"));
    }
    Ok(())
}

#[pyfunction]
fn provider_usage<'p>(cls: &Obj<'p>, usage: &Obj<'p>) -> PyResult<(Obj<'p>, Option<Obj<'p>>)> {
    if !usage.is_instance_of::<PyDict>() {
        return Err(PyValueError::new_err("provider usage is missing"));
    }
    let input = get(usage, "input_tokens")?;
    let output = get(usage, "output_tokens")?;
    let total = get(usage, "total_tokens")?;
    if ![&input, &output, &total].iter().all(|v| v.is_exact_instance_of::<PyInt>()) {
        return Err(PyValueError::new_err("provider usage is invalid"));
    }
    let receipt = cls.call1((&input, output, total))?;
    let cached = get(&get(usage, "input_tokens_details")?, "cached_tokens")?;
    let valid = cached.is_exact_instance_of::<PyInt>() && cached.ge(0)? && cached.le(input)?;
    Ok((receipt, valid.then_some(cached)))
}

fn fingerprint(value: &Obj<'_>) -> PyResult<Option<String>> {
    if !value.is_instance_of::<PyString>() {
        return Ok(None);
    }
    let bytes = value.call_method1("encode", ("utf-8", "surrogatepass"))?;
    Ok(Some(Sha256::digest(bytes.extract::<&[u8]>()?).iter().map(|b| format!("{b:02x}")).collect()))
}

fn code(s: &str) -> bool {
    matches!(
        s,
        "server_error"
            | "rate_limit_exceeded"
            | "invalid_prompt"
            | "invalid_request_error"
            | "subscription_sharing_usage_limit_exceeded"
            | "subscription_sharing_usage_unavailable"
    )
}
fn http_code(s: &str) -> bool {
    code(s)
        || matches!(
            s,
            "insufficient_quota"
                | "context_length_exceeded"
                | "model_not_found"
                | "invalid_api_key"
                | "unsupported_parameter"
                | "invalid_value"
        )
}
fn kind(s: &str) -> bool {
    matches!(
        s,
        "server_error"
            | "internal_error"
            | "api_error"
            | "invalid_request_error"
            | "rate_limit_error"
            | "authentication_error"
            | "permission_error"
            | "not_found_error"
            | "insufficient_quota"
            | "overloaded_error"
    )
}
fn label(d: &Map<'_>, key: &str, value: &Obj<'_>, allowed: fn(&str) -> bool) -> PyResult<()> {
    let known = value.extract::<&str>().is_ok_and(allowed);
    if value.is_none() || known {
        d.set_item(key, value)?;
    } else {
        d.set_item(key, "unrecognized")?;
    }
    d.set_item(format!("{key}_sha256"), if known { None } else { fingerprint(value)? })
}
#[pyfunction]
fn provider_failure<'p>(event: &Obj<'p>) -> PyResult<Option<Map<'p>>> {
    let name = get(event, "type")?;
    let Ok(tag) = name.extract::<&str>() else {
        return Ok(None);
    };
    if !matches!(tag, "error" | "response.failed" | "response.incomplete" | "response.cancelled") {
        return Ok(None);
    }
    let response = get(event, "response")?;
    let nested = get(if tag == "error" { event } else { &response }, "error")?;
    let error = if tag == "error" && !nested.is_instance_of::<PyDict>() { event } else { &nested };
    let d = PyDict::new(event.py());
    d.set_item("event_kind", tag)?;
    label(&d, "error_code", &get(error, "code")?, code)?;
    let reason = get(&get(&response, "incomplete_details")?, "reason")?;
    label(&d, "incomplete_reason", &reason, |v| {
        matches!(v, "max_output_tokens" | "content_filter" | "steered")
    })?;
    Ok(Some(d))
}

fn safe_id(id: &str) -> bool {
    if let Some(tail) = id.strip_prefix("req_") {
        return (1..=128).contains(&tail.len())
            && tail.bytes().all(|v| v.is_ascii_alphanumeric() || matches!(v, b'_' | b'-'));
    }
    match id.len() {
        32 => id.bytes().all(|v| v.is_ascii_hexdigit()),
        36 => id.bytes().enumerate().all(|(i, c)| {
            if matches!(i, 8 | 13 | 18 | 23) {
                c == b'-'
            } else {
                c.is_ascii_hexdigit()
            }
        }),
        _ => false,
    }
}

fn retry(d: &Map<'_>, value: &Obj<'_>) -> PyResult<()> {
    let py = d.py();
    d.set_item("retry_after_seconds", py.None())?;
    d.set_item("retry_after_at", py.None())?;
    d.set_item("retry_after_sha256", py.None())?;
    if !value.is_instance_of::<PyString>() {
        return Ok(());
    }
    if let Ok(s) = value.extract::<&str>() {
        let digits = |t: &str| !t.is_empty() && t.bytes().all(|b| b.is_ascii_digit());
        if s.len() <= 32 && (digits(s) || s.split_once('.').is_some_and(|(a, b)| digits(a) && digits(b))) {
            if let Ok(seconds) = s.parse::<f64>() {
                if (0.0..=604800.0).contains(&seconds) {
                    if seconds.fract() == 0.0 {
                        return d.set_item("retry_after_seconds", seconds as u32);
                    }
                    return d.set_item("retry_after_seconds", seconds);
                }
            }
        } else if value.len()? <= 128 {
            let timestamp = || -> PyResult<Obj<'_>> {
                let date = py.import("email.utils")?.call_method1("parsedate_to_datetime", (value,))?;
                if date.getattr("tzinfo")?.is_none() {
                    return Ok(py.None().into_bound(py));
                }
                let utc = py.import("datetime")?.getattr("timezone")?.getattr("utc")?;
                date.call_method1("astimezone", (utc,))?.call_method0("isoformat")
            };
            if let Ok(dt) = timestamp() {
                if !dt.is_none() {
                    return d.set_item("retry_after_at", dt);
                }
            }
        }
    }
    d.set_item("retry_after_sha256", fingerprint(value)?)
}

struct Http<'p> {
    status: Option<i32>,
    code: Obj<'p>,
    kind: Obj<'p>,
    request: Obj<'p>,
    retry: Obj<'p>,
}
impl<'p> Http<'p> {
    fn collect(&mut self, exc: &Obj<'p>) -> PyResult<()> {
        let py = exc.py();
        let raw = optional(exc, "status_code")?;
        if !raw.is_exact_instance_of::<PyInt>() {
            return Ok(());
        }
        let status = raw.extract::<i32>()?;
        if !(100..=599).contains(&status) || *self.status.get_or_insert(status) != status {
            return Ok(());
        }
        let mut body = optional(exc, "body")?;
        if body.is_instance_of::<PyString>()
            && body.len()? <= 8192
            && body.call_method1("encode", ("utf-8", "replace"))?.len()? <= 8192
        {
            body = py
                .import("json")?
                .call_method1("loads", (&body,))
                .unwrap_or_else(|_| py.None().into_bound(py));
        }
        if body.is_instance_of::<PyDict>() {
            let fields = body.call_method1("get", ("error", &body))?;
            if self.code.is_none() {
                self.code = get(&fields, "code")?;
            }
            if self.kind.is_none() {
                self.kind = get(&fields, "type")?;
            }
        }
        if !self.request.is_truthy()? {
            self.request = optional(exc, "request_id")?;
        }
        let mut headers = optional(exc, "headers")?;
        if headers.is_none() {
            headers = optional(&optional(exc, "response")?, "headers")?;
        }
        if !headers.is_none() {
            if !self.request.is_truthy()? {
                self.request = headers.call_method1("get", ("x-request-id",))?;
            }
            if !self.retry.is_truthy()? {
                self.retry = headers.call_method1("get", ("retry-after",))?;
            }
        }
        Ok(())
    }
}
#[pyfunction]
fn provider_http_failure<'p>(error: &Obj<'p>) -> PyResult<Option<Map<'p>>> {
    let py = error.py();
    let none = || py.None().into_bound(py);
    let mut http = Http { status: None, code: none(), kind: none(), request: none(), retry: none() };
    let group = py.import("builtins")?.getattr("BaseExceptionGroup")?;
    let mut queue = VecDeque::from([error.clone()]);
    let mut seen = HashSet::new();
    while seen.len() < 8 {
        let Some(exc) = queue.pop_front() else {
            break;
        };
        if !seen.insert(exc.as_ptr()) {
            continue;
        }
        let mut cause = exc.getattr("__cause__")?;
        if !cause.is_truthy()? {
            cause = exc.getattr("__context__")?;
        }
        if !cause.is_none() {
            queue.push_back(cause);
        }
        if exc.is_instance(&group)? {
            for sub in exc.getattr("exceptions")?.try_iter()?.take(8) {
                queue.push_back(sub?);
            }
        }
        if let Err(err) = http.collect(&exc) {
            if !err.is_instance_of::<PyException>(py) {
                return Err(err);
            }
        }
    }
    let Some(status) = http.status else {
        return Ok(None);
    };
    let d = PyDict::new(py);
    d.set_item("event_kind", "http_error")?;
    d.set_item("http_status", status)?;
    label(&d, "error_code", &http.code, http_code)?;
    label(&d, "error_type", &http.kind, kind)?;
    let id = http.request.extract::<&str>().ok().filter(|s| safe_id(s));
    d.set_item("provider_request_id", id)?;
    d.set_item("provider_request_id_sha256", if id.is_some() { None } else { fingerprint(&http.request)? })?;
    retry(&d, &http.retry)?;
    Ok(Some(d))
}
