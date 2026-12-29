//! Classify the current utterance and expose only a candidate, never identity authority.
use super::audio::wyoming::Object;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyFloat, PyTuple};
use serde::Deserialize;
use std::collections::BTreeMap;

fn verdict<'p>(py: Python<'p>, status: &str, reason: Option<&str>) -> PyResult<Bound<'p, PyDict>> {
    let out = PyDict::new(py);
    out.set_item("status", status)?;
    if let Some(reason) = reason {
        out.set_item("reason", reason)?;
    }
    out.set_item(
        "evidence_kind",
        "voice_similarity_candidate_not_authentication",
    )?;
    Ok(out)
}

// Sustained, VAD-confirmed whispers must not be discarded as ambient noise.
// None means continue with speaker inference. Missing DSP features fail closed.
#[pyfunction(signature=(present,seconds,frames,pitched,ratio))]
fn speaker_signal(
    py: Python<'_>,
    present: bool,
    seconds: Option<f64>,
    frames: Option<i64>,
    pitched: i64,
    ratio: f64,
) -> PyResult<Option<Bound<'_, PyDict>>> {
    let sustained = seconds.is_some_and(|s| s >= 0.35);
    let status = if !present && seconds.is_some() {
        ("no_speech", "silero_vad_no_speech")
    } else if let Some(n) = frames {
        if sustained || !(n < 10 || pitched < 5 || ratio < 0.20) {
            return Ok(None);
        }
        ("no_speech", "non_speech_ambient_audio")
    } else if sustained {
        ("unknown_voice", "unvoiced_silero_speech")
    } else {
        ("no_speech", "insufficient_voiced_audio")
    };
    let out = verdict(py, status.0, Some(status.1))?;
    out.set_item("voiced_frames", frames.unwrap_or(0))?;
    let rounded = |x| PyFloat::new(py, x).call_method1("__round__", (3,));
    if let Some(seconds) = seconds.filter(|_| !present) {
        out.set_item("speech_seconds", rounded(seconds)?)?;
    } else if frames.is_some() {
        out.set_item("pitched_frames", pitched)?;
        out.set_item("voicing_ratio", rounded(ratio)?)?;
    }
    Ok(Some(out))
}

#[pyfunction]
fn speaker_result<'p>(
    hit: (i32, f64, f64),
    active: &Bound<'p, PyTuple>,
    allowed: &Bound<'p, PyDict>,
    space: &str,
) -> PyResult<Bound<'p, PyDict>> {
    let py = active.py();
    let (index, score, gap) = hit;
    let minimum = if space == "dsp64" { 0.82 } else { 0.56 };
    let reason = match index {
        -4 => return verdict(py, "unconfigured", None),
        -3 => Some("ambiguous_household"),
        -2 => Some("f0_pitch_mismatch"),
        _ if (index as usize) < active.len()
            && (minimum..=1.).contains(&score)
            && (0.085..=2.).contains(&gap) =>
        {
            let mid = active.get_item(index as usize)?;
            let out = verdict(py, "household_voice_candidate", None)?;
            out.set_item("member_id", &mid)?;
            out.set_item(
                "display_name",
                allowed
                    .as_any()
                    .get_item(mid)?
                    .get_item("display_name")?
                    .str()?,
            )?;
            out.set_item("space", space)?;
            let ppm = |v: f64| (v * 1_000_000.).round_ties_even() as i64;
            out.set_item("similarity_ppm", ppm(score))?;
            out.set_item("margin_ppm", ppm(gap))?;
            return Ok(out);
        }
        _ => None,
    };
    verdict(py, "unknown_voice", reason)
}

// Read summary metadata in file order. Skip all vectors and exemplars while
// parsing, without building a Python list of floats for each enrollment.
#[derive(Deserialize)]
struct Snapshot<'a> {
    contract: &'a str,
    #[serde(borrow)]
    profiles: BTreeMap<String, &'a serde_json::value::RawValue>,
}
#[derive(Deserialize)]
struct Profile {
    updated_at: Option<String>,
    #[serde(default, deserialize_with = "space_stats")]
    spaces: (Vec<String>, u64),
}
fn space_stats<'de, D: serde::Deserializer<'de>>(d: D) -> Result<(Vec<String>, u64), D::Error> {
    struct Stats;
    #[derive(Deserialize)]
    struct Space {
        #[serde(default)]
        samples: u64,
    }
    impl<'de> serde::de::Visitor<'de> for Stats {
        type Value = (Vec<String>, u64);
        fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
            f.write_str("speaker feature spaces")
        }
        fn visit_map<A: serde::de::MapAccess<'de>>(
            self,
            mut map: A,
        ) -> Result<Self::Value, A::Error> {
            let mut names = Vec::new();
            let mut total = 0u64;
            while let Some((name, space)) = map.next_entry::<String, Object<Space>>()? {
                names.push(name);
                total = total.saturating_add(space.0.samples);
            }
            Ok((names, total))
        }
    }
    d.deserialize_map(Stats)
}
type Counts = (Vec<String>, u64, Option<String>);
#[pyfunction]
fn speaker_profile_stats(
    py: Python<'_>,
    snapshot: &[u8],
    active: Vec<String>,
) -> BTreeMap<String, Counts> {
    py.detach(|| {
        let Ok(Object(data)) = serde_json::from_slice::<Object<Snapshot>>(snapshot) else {
            return BTreeMap::new();
        };
        if data.contract != "EvaLocalVoiceprints/v1" {
            return BTreeMap::new();
        }
        active
            .into_iter()
            .filter_map(|id| {
                let Object(profile): Object<Profile> =
                    serde_json::from_str(data.profiles.get(&id)?.get()).ok()?;
                Some((id, (profile.spaces.0, profile.spaces.1, profile.updated_at)))
            })
            .collect()
    })
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(speaker_signal, m)?)?;
    m.add_function(wrap_pyfunction!(speaker_result, m)?)?;
    m.add_function(wrap_pyfunction!(speaker_profile_stats, m)?)
}
