//! Request-independent cooldowns and ordering for already admitted routes.
//! Python owns exception classes, cancellation, budget and subscription gates.
use super::*;
use pyo3::exceptions::{PyConnectionError, PyException, PyTimeoutError};
use std::sync::Mutex;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<ProviderCooldowns>()?;
    m.add_function(wrap_pyfunction!(provider_optional_category, m)?)?;
    m.add_function(wrap_pyfunction!(provider_failure_policy, m)?)?;
    m.add_function(wrap_pyfunction!(provider_ready_order, m)?)?;
    Ok(())
}

// SDK wrappers may expose a response status on the exception or its cause.
// Never inspect the message, request, credentials or body to choose a retry.
#[pyfunction]
fn provider_optional_category<'p>(
    original: &Obj<'p>,
    passthrough: &Obj<'p>,
) -> PyResult<Option<&'static str>> {
    let mut current = original.clone();
    let mut seen = HashSet::new();
    let (mut timeout, mut transport) = (false, false);
    while !current.is_none() && seen.len() < 10 && seen.insert(current.as_ptr()) {
        if current.is_instance(passthrough)? {
            return Ok(None);
        }
        let mut status = optional(&current, "status_code")?;
        if !status.is_exact_instance_of::<PyInt>() {
            status = optional(&optional(&current, "response")?, "status_code")?;
        }
        if status.is_exact_instance_of::<PyInt>() {
            match status.extract::<u16>().ok() {
                Some(429) => return Ok(Some("rate_limited")),
                Some(401..=403) => return Ok(Some("credentials_rejected")),
                Some(413) => return Ok(Some("request_too_large")),
                Some(408 | 500..=599) => return Ok(Some("unavailable")),
                Some(400..=499) => return Ok(Some("configuration")),
                _ => {}
            }
        }
        let name = current.get_type().getattr("__name__")?;
        let name = name.extract::<&str>().unwrap_or_default();
        if current.is_instance_of::<PyTimeoutError>()
            || matches!(
                name,
                "APITimeoutError"
                    | "ConnectTimeout"
                    | "PoolTimeout"
                    | "ReadTimeout"
                    | "TimeoutException"
                    | "WriteTimeout"
            )
        {
            timeout = true;
        } else if current.is_instance_of::<PyConnectionError>()
            || matches!(
                name,
                "APIConnectionError"
                    | "ConnectError"
                    | "NetworkError"
                    | "ProtocolError"
                    | "ProxyError"
                    | "ReadError"
                    | "RemoteProtocolError"
                    | "TransportError"
                    | "WriteError"
            )
        {
            transport = true;
        }
        current = cause(&current)?;
    }
    Ok(if timeout {
        Some("deadline")
    } else if transport {
        Some("unavailable")
    } else {
        original.is_instance_of::<PyException>().then_some("protocol")
    })
}

#[pyfunction]
fn provider_failure_policy(category: Option<&str>, message: &str) -> bool {
    if let Some(code) = category {
        return matches!(code, "rate_limited" | "unavailable" | "deadline" | "credentials_rejected");
    }
    let lower = message.to_lowercase();
    let contains = |markers: &[&str]| markers.iter().any(|marker| lower.contains(marker));
    !contains(&[
        "pauze",
        "attestation",
        "invalid response",
        "mixed an answer",
        "ended without a final answer",
        "streamed text phase",
        "deferred action",
        "archive binding",
        "event loop",
    ]) && contains(&[
        "credentials were rejected",
        "429",
        "502",
        "503",
        "504",
        "usage_limit",
        "rate limit",
        "rate_limit",
        "unavailable",
        "overloaded",
        "timeout",
        "deadline",
    ])
}

#[pyfunction]
fn provider_ready_order(candidates: Vec<(String, bool, f64)>) -> Vec<String> {
    let mut preferred = Vec::new();
    let mut others = Vec::new();
    let mut cooling = Vec::new();
    for (id, matching, remaining) in candidates {
        if remaining > 0. {
            cooling.push((id, remaining));
        } else if matching {
            preferred.push(id);
        } else {
            others.push(id);
        }
    }
    if preferred.is_empty() && others.is_empty() {
        cooling.sort_by(|a, b| a.1.total_cmp(&b.1));
        return cooling.into_iter().map(|(id, _)| id).collect();
    }
    preferred.extend(others);
    preferred
}

// At most 64 entries. Insertion order breaks ties when evicting an expiry.
// The clock stays outside the lock and belongs to the Python controller.
#[pyclass(frozen, module = "eva_dialogue_rs")]
struct ProviderCooldowns {
    items: Mutex<Vec<(String, f64, String)>>,
}

#[pymethods]
impl ProviderCooldowns {
    #[new]
    fn new() -> Self {
        Self { items: Mutex::default() }
    }

    fn mark(&self, id: String, seconds: f64, reason: String, now: f64) {
        let until = now + seconds.min(300.).max(1.);
        let mut items = self.items.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(row) = items.iter_mut().find(|row| row.0 == id) {
            if until > row.1 {
                *row = (id, until, reason);
            }
            return;
        }
        if items.len() >= 64 {
            items.retain(|row| row.1 > now);
            if items.len() >= 64 {
                if let Some((index, _)) = items.iter().enumerate().min_by(|a, b| a.1 .1.total_cmp(&b.1 .1)) {
                    items.remove(index);
                }
            }
        }
        items.push((id, until, reason));
    }

    fn clear(&self, id: &str) {
        self.items.lock().unwrap_or_else(|e| e.into_inner()).retain(|row| row.0 != id);
    }

    fn remaining(&self, id: &str, now: f64) -> f64 {
        let mut items = self.items.lock().unwrap_or_else(|e| e.into_inner());
        let Some(index) = items.iter().position(|row| row.0 == id) else { return 0. };
        let left = items[index].1 - now;
        if left <= 0. {
            items.remove(index);
            return 0.;
        }
        left
    }

    #[staticmethod]
    fn retry_after(error: &Obj<'_>, provider_type: &Obj<'_>, default: f64) -> PyResult<f64> {
        let mut current = error.clone();
        let mut visited = HashSet::new();
        while !current.is_none() && visited.len() < 6 && visited.insert(current.as_ptr()) {
            if current.is_instance(provider_type)? {
                let diag = current.getattr("diagnostic")?;
                if let Ok(row) = diag.cast::<PyDict>() {
                    if let Some(v) = row.get_item("retry_after_seconds")? {
                        if !v.is_instance_of::<PyBool>()
                            && (v.is_instance_of::<PyInt>() || v.is_instance_of::<PyFloat>())
                        {
                            return Ok(v.extract::<f64>()?.min(300.).max(5.));
                        }
                    }
                }
            }
            let cause = current.getattr("__cause__")?;
            current = if cause.is_truthy()? { cause } else { current.getattr("__context__")? };
        }
        Ok(default)
    }
}
