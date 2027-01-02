//! Transient, per-microphone state. No audio, identities or transcripts in either gate.
use pyo3::prelude::*;
use std::collections::{HashSet, VecDeque};

mod context;
mod facts;
pub(crate) use facts::{calendar::closed_calendar, closed_room, room_request, task_status_request, RoomRequest};
const INPUTS: usize = 512;

fn valid_id(id: &str, client: bool) -> bool {
    !id.is_empty()
        && id.len() <= if client { 64 } else { 128 }
        && id.bytes().all(|c| c.is_ascii_alphanumeric() || matches!(c, b'-' | b'_') || client && c == b'.')
}

#[pyfunction]
fn voice_client_id(raw: &Bound<'_, PyAny>) -> String {
    raw.extract::<String>().ok().filter(|s| valid_id(s, true)).unwrap_or_default()
}

#[pyclass(module = "eva_text_rs")]
#[derive(Default)]
struct VoiceInputs {
    used: HashSet<String>,
    preview_id: String,
    previews: u8,
    times: VecDeque<f64>,
    audio_count: u8,
}
#[pymethods]
impl VoiceInputs {
    #[new]
    fn new() -> Self {
        Self::default()
    }
    fn __contains__(&self, id: &str) -> bool {
        self.used.contains(id)
    }
    fn __len__(&self) -> usize {
        self.used.len()
    }
    fn claim(&mut self, id: &str) -> bool {
        if self.used.len() >= INPUTS || !self.used.insert(id.to_owned()) {
            return false;
        }
        self.previews = 0;
        self.audio_count = 0;
        true
    }
    fn audio(&mut self, id: &str) -> bool {
        if !valid_id(id, false) || self.audio_count >= 2 || self.used.len() >= INPUTS || self.used.contains(id) {
            return false;
        }
        self.audio_count += 1;
        true
    }
    fn preview(&mut self, id: &str, server_audio: bool, now: f64) -> bool {
        if !valid_id(id, false) || self.used.len() >= INPUTS || self.used.contains(id) {
            return false;
        }
        if server_audio {
            while self.times.front().is_some_and(|t| *t <= now - 30.) {
                self.times.pop_front();
            }
            if self.preview_id != id {
                self.preview_id = id.to_owned();
                self.previews = 0;
            }
        }
        if self.previews >= 12 || self.times.len() >= 60 {
            return false;
        }
        self.previews += 1;
        if server_audio {
            self.times.push_back(now);
        }
        true
    }
}

#[pyfunction]
fn voice_input_valid(id: &Bound<'_, PyAny>, words: &Bound<'_, PyAny>) -> bool {
    id.extract::<String>().is_ok_and(|s| valid_id(&s, false))
        && words.extract::<String>().is_ok_and(|s| s.len() <= 4096 && !s.trim_matches(super::space).is_empty())
}

#[pyclass(module = "eva_text_rs")]
struct VoiceSampleGate {
    #[pyo3(get)]
    required_since: f64,
    #[pyo3(get)]
    confirmed_at: f64,
    #[pyo3(get, set)]
    claimed_at: f64,
    untagged_since: f64,
    #[pyo3(get)]
    saturated: bool,
    #[pyo3(get)]
    inconclusive: HashSet<String>,
    retired: HashSet<String>,
    observed: Option<Py<PyAny>>,
}

#[pymethods]
impl VoiceSampleGate {
    #[new]
    fn new(required_since: f64) -> Self {
        Self {
            required_since,
            confirmed_at: -1.,
            claimed_at: -1.,
            untagged_since: -1.,
            saturated: false,
            inconclusive: HashSet::new(),
            retired: HashSet::new(),
            observed: None,
        }
    }

    fn reject_input(&mut self, turn: &str) {
        if self.inconclusive.len() >= INPUTS && !self.inconclusive.contains(turn) {
            self.saturated = true;
        } else {
            self.inconclusive.insert(turn.to_owned());
        }
    }
    fn publish(&mut self, turn: &str, decision: &str, now: f64) {
        if decision != "hold" {
            self.confirmed_at = if decision == "confirm" { now } else { -1. };
        }
        if matches!(decision, "hold" | "quiet") {
            self.reject_input(turn);
        } else {
            self.inconclusive.remove(turn);
        }
    }
    fn accepts(&self, turn: &str) -> bool {
        !self.saturated && turn.chars().count() <= 256 && !self.retired.contains(turn)
    }
    fn retire(&mut self, session: &str, input: &str, now: f64) {
        if !valid_id(input, false) {
            self.required_since = now;
            return;
        }
        let turn = format!("{session}:{input}");
        self.inconclusive.remove(&turn);
        if self.retired.len() >= INPUTS && !self.retired.contains(&turn) {
            self.saturated = true;
        } else {
            self.retired.insert(turn);
            self.untagged_since = now;
        }
    }
    fn rejected(&self, turn: Option<&str>) -> bool {
        self.saturated || turn.is_some_and(|t| self.inconclusive.contains(t))
    }
    fn current(&self, sample: f64, turn: Option<&str>) -> bool {
        !self.saturated
            && sample >= self.required_since
            && turn.map_or(sample >= self.untagged_since, |t| !self.retired.contains(t))
    }
    fn before_wait(&mut self, pending: bool, turn: Option<&str>) -> Option<&'static str> {
        if turn.is_some_and(|t| self.retired.contains(t)) {
            return Some("turn_retired");
        }
        if turn.is_none() {
            self.required_since = self.required_since.max(self.untagged_since);
        }
        if self.saturated || (!pending && self.rejected(turn)) {
            Some("inconclusive")
        } else {
            None
        }
    }
    fn observe(&mut self, probe: &Bound<'_, PyAny>, stamp: f64) {
        if !self.observed.as_ref().is_some_and(|p| p.is(probe)) {
            self.required_since = self.required_since.max(stamp);
            self.observed = Some(probe.clone().unbind());
        }
    }
}

#[pyfunction]
fn voice_binding_barrier(
    now: f64,
    last: f64,
    replacing: bool,
    same_client: bool,
    tagged: bool,
    stamp: f64,
) -> Option<f64> {
    // A wake sample is available once, and only to the same device.
    if !replacing && same_client && !tagged && (0.0..=8.0).contains(&(now - stamp)) {
        return None;
    }
    Some(last.max(if replacing { now } else { now - 8. }))
}

#[pyfunction]
fn voice_kind(status: &str, ambiguous: bool, identified: bool) -> u8 {
    match status {
        "no_speech" => 3,
        "unknown_voice" if ambiguous => 2,
        "household_voice_candidate" if identified => 1,
        _ => 0,
    }
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<VoiceInputs>()?;
    m.add_class::<VoiceSampleGate>()?;
    m.add_function(wrap_pyfunction!(voice_client_id, m)?)?;
    m.add_function(wrap_pyfunction!(voice_input_valid, m)?)?;
    m.add_function(wrap_pyfunction!(voice_binding_barrier, m)?)?;
    m.add_function(wrap_pyfunction!(voice_kind, m)?)?;
    facts::register(m)?;
    context::register(m)
}
