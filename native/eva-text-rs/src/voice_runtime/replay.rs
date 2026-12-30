//! Legacy speculative handoffs only. A completed media turn uses VoiceInputs
//! and never enters this cache. Hold the host dedup lock for every transition.
use super::*;
use pyo3::types::{PyBytes, PyList, PyTuple};
use sha2::{Digest, Sha256};

const WINDOW: f64 = 6.;
const CAPACITY: usize = 32;
type Object<'p> = Bound<'p, PyAny>;
fn digest<'p>(py: Python<'p>, line: &str) -> Bound<'p, PyBytes> {
    let mut hash = Sha256::new();
    let mut first = true;
    for word in line.split(super::super::space).filter(|s| !s.is_empty()) {
        if !first {
            hash.update(b" ");
        }
        hash.update(word.as_bytes());
        first = false;
    }
    PyBytes::new(py, &hash.finalize())
}
fn table<'p>(service: &Object<'p>, name: &str) -> PyResult<Dict<'p>> {
    if let Some(dict) = service.getattr(name).ok().and_then(|v| v.cast_into::<PyDict>().ok()) {
        return Ok(dict);
    }
    let dict = PyDict::new(service.py());
    service.setattr(name, &dict)?;
    Ok(dict)
}
fn gate<'p>(service: &Object<'p>, sid: &str) -> Object<'p> {
    service
        .getattr("_voice_sample_gates")
        .ok()
        .and_then(|v| v.get_item(sid).ok())
        .unwrap_or_else(|| service.py().None().into_bound(service.py()))
}
fn recent<'p>(service: &Object<'p>, now: f64) -> PyResult<Dict<'p>> {
    let cache = table(service, "_voice_core_recent")?;
    let mut old = Vec::new();
    for (key, value) in cache.iter() {
        let age = now - value.get_item(0)?.extract::<f64>()?;
        if !(0.0..=WINDOW).contains(&age) {
            old.push(key);
        }
    }
    for key in old {
        cache.del_item(key)?;
    }
    Ok(cache)
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn voice_claim<'p>(
    service: &Object<'p>,
    sid: &str,
    mode: &str,
    member: &str,
    folded: &str,
    epoch: &Object<'p>,
    now: f64,
    event: &Object<'p>,
) -> PyResult<Dict<'p>> {
    let py = service.py();
    let key = (gate(service, sid), sid, mode, member, digest(py, folded)).into_pyobject(py)?;
    let result = PyDict::new(py);
    if let Some(hit) = recent(service, now)?.get_item(&key)? {
        if hit.get_item(2)?.is(epoch) && !hit.get_item(1)?.is_none() {
            result.set_item("cached", hit.get_item(1)?)?;
        }
        return Ok(result);
    }
    let pending = table(service, "_voice_core_inflight")?;
    if let Some(entry) = pending.get_item(&key)? {
        if entry.get_item(2)?.is(epoch) {
            result.set_item("event", entry.get_item(0)?)?;
            result.set_item("box", entry.get_item(1)?)?;
        }
    } else {
        let signal = event.call0()?;
        let replies = PyList::empty(py);
        pending.set_item(&key, (&signal, &replies, epoch))?;
        result.set_item("key", key)?;
        result.set_item("event", signal)?;
        result.set_item("box", replies)?;
    }
    Ok(result)
}

#[pyfunction]
fn voice_complete(
    service: &Object<'_>,
    key: &Bound<'_, PyTuple>,
    reply: &Object<'_>,
    error: &Object<'_>,
    now: f64,
) -> PyResult<()> {
    let pending = table(service, "_voice_core_inflight")?;
    let Some(entry) = pending.get_item(key)? else {
        return Ok(());
    };
    pending.del_item(key)?;
    entry.get_item(1)?.cast::<PyList>()?.append((reply, error))?;
    let failed = error.is_truthy()?;
    if (failed && !error.eq("unconfirmed")?) || (!failed && !reply.is_truthy()?) {
        return Ok(());
    }
    let sid = key.get_item(1)?.extract::<String>()?;
    if !key.get_item(0)?.is(gate(service, &sid)) {
        return Ok(());
    }
    let cache = recent(service, now)?;
    if cache.len() >= CAPACITY {
        if let Some(old) = cache.keys().iter().next() {
            cache.del_item(old)?;
        }
    }
    cache.set_item(key, (now, (!failed).then_some(reply), entry.get_item(2)?))
}

#[pyfunction]
fn voice_private_replay(service: &Object<'_>, sid: &str, folded: &str, now: f64) -> PyResult<bool> {
    let fingerprint = digest(service.py(), folded);
    let active = gate(service, sid);
    for cache in [table(service, "_voice_core_inflight")?, recent(service, now)?] {
        for (key, _) in cache.iter() {
            if key.get_item(0)?.is(&active)
                && key.get_item(1)?.eq(sid)?
                && !key.get_item(2)?.eq("guest")?
                && key.get_item(4)?.eq(&fingerprint)?
            {
                return Ok(true);
            }
        }
    }
    Ok(false)
}

#[pyfunction]
fn voice_forget(service: &Object<'_>, session: Option<&str>) -> PyResult<()> {
    let Some(cache) = service.getattr("_voice_core_recent").ok().and_then(|v| v.cast_into::<PyDict>().ok())
    else {
        return Ok(());
    };
    if let Some(sid) = session {
        for key in cache.keys().iter() {
            if key.get_item(1)?.eq(sid)? {
                cache.del_item(key)?;
            }
        }
    } else {
        cache.clear();
    }
    Ok(())
}

fn extends(short: &str, long: &str) -> bool {
    let Some(tail) = long.strip_prefix(short) else {
        return false;
    };
    let mut chars = tail.chars();
    let Some(first) = chars.next() else {
        return false;
    };
    (short.ends_with(['.', '!', '?']) && first.is_whitespace())
        || (matches!(first, '.' | '!' | '?')
            && chars.next().is_some_and(char::is_whitespace)
            && chars.next().is_some())
}

#[pyfunction]
fn speech_chain(heard: &str, active: &Bound<'_, PyAny>) -> PyResult<isize> {
    let mut candidate = -1;
    for (index, entry) in active.try_iter()?.enumerate() {
        let submitted = entry?.getattr("submitted")?;
        let previous = submitted.extract::<&str>()?;
        if heard == previous || extends(heard, previous) {
            return Ok(-2);
        }
        if candidate < 0 && extends(previous, heard) {
            candidate = index as isize;
        }
    }
    Ok(candidate)
}
#[pyfunction]
fn speech_can_extend(heard: &str, prompt: &str) -> bool {
    heard.chars().nth(47).is_some() && heard.split_whitespace().nth(6).is_some() && prompt.ends_with(heard)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(speech_chain, m)?)?;
    m.add_function(wrap_pyfunction!(speech_can_extend, m)?)?;
    m.add_function(wrap_pyfunction!(voice_claim, m)?)?;
    m.add_function(wrap_pyfunction!(voice_complete, m)?)?;
    m.add_function(wrap_pyfunction!(voice_private_replay, m)?)?;
    m.add_function(wrap_pyfunction!(voice_forget, m)?)?;
    Ok(())
}
