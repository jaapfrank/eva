//! Same admission policy as the audio library, available in the core even
//! on a machine without local audio hardware or the optional DSP library.
use super::gate::{eva_voice_gate_v1, eva_voice_publication_v1};
use pyo3::prelude::*;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("MICROPHONE_VERSION", 1)?;
    m.add_function(wrap_pyfunction!(sample_decision, m)?)?;
    m.add_function(wrap_pyfunction!(publication, m)?)?;
    m.add_function(wrap_pyfunction!(speaker_fresh, m)?)?;
    Ok(())
}

#[pyfunction]
fn speaker_fresh(stamp: f64, now: f64, ttl: f64) -> bool {
    super::gate::fresh(stamp, now, ttl)
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn sample_decision(
    latest: f64,
    required: f64,
    claimed: f64,
    source: u8,
    same_turn: bool,
    consume: bool,
    pending: bool,
    unresolved: bool,
    observed: bool,
    expired: bool,
) -> &'static str {
    let code = eva_voice_gate_v1(
        latest,
        required,
        claimed,
        source,
        same_turn.into(),
        consume.into(),
        pending.into(),
        unresolved.into(),
        observed.into(),
        expired.into(),
    );
    [
        "wait",
        "ready",
        "other_client",
        "probe_no_result",
        "probe_timeout",
        "sample_expired",
        "different_turn",
        "sample_already_used",
        "no_sample",
    ]
    .get(code as usize)
    .copied()
    .unwrap_or("probe_no_result")
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn publication(
    started: f64,
    latest: f64,
    probe: f64,
    now: f64,
    confirmed: f64,
    ttl: f64,
    kind: u8,
    bound: bool,
    continuing: bool,
    same_input: bool,
) -> &'static str {
    let code = eva_voice_publication_v1(
        started,
        latest,
        probe,
        now,
        confirmed,
        ttl,
        kind,
        bound.into(),
        continuing.into(),
        same_input.into(),
    );
    ["ignore", "cancel", "publish", "confirm", "hold", "quiet"]
        .get(code as usize)
        .copied()
        .unwrap_or("ignore")
}
