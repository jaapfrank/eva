//! Request-independent cooldowns and ordering for already admitted routes.
//! Python owns exception classes, cancellation, budget and subscription gates.
use super::*;
use std::sync::Mutex;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<ProviderCooldowns>()?;
    m.add_function(wrap_pyfunction!(provider_failure_policy, m)?)?;
    m.add_function(wrap_pyfunction!(provider_ready_order, m)?)?;
    Ok(())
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
