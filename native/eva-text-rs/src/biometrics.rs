//! Stateless speaker features and candidate scoring. The host retains the
//! active household boundary, locks, consent checks and atomic publication.
use super::audio::wyoming::Object;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

#[path = "../../eva-native-rs/src/enroll.rs"]
mod enroll;
#[path = "../../eva-native-rs/src/neural.rs"]
mod neural;
#[path = "../../eva-native-rs/src/speaker.rs"]
mod speaker;
#[path = "../../eva-native-rs/src/voiceprint.rs"]
mod voiceprint;

fn valid_clip(pcm: &[u8]) -> bool {
    (6400..=320000).contains(&pcm.len()) && pcm.len() % 2 == 0
}

#[pyfunction(name = "voiceprint")]
fn features(py: Python<'_>, pcm: &[u8]) -> PyResult<Vec<f64>> {
    if !valid_clip(pcm) {
        return Err(PyValueError::new_err("invalid PCM frame size"));
    }
    py.detach(|| voiceprint::extract(pcm))
        .map(Vec::from)
        .ok_or_else(|| {
            PyValueError::new_err("Onvoldoende stemgeluid gedetecteerd in audiofragment")
        })
}

fn household<'a>(snapshot: &'a [u8], ids: &'a [u8]) -> Option<neural::Household<'a>> {
    if !(1..=8 * 1024 * 1024).contains(&snapshot.len()) || !(2..=16384).contains(&ids.len()) {
        return None;
    }
    neural::Household::read(snapshot, ids)
}

#[pyfunction]
fn speaker_spaces(py: Python<'_>, snapshot: &[u8], ids: &[u8]) -> Option<Vec<&'static str>> {
    py.detach(|| {
        let mask = household(snapshot, ids)?.spaces()?;
        Some(
            neural::SPACES
                .iter()
                .enumerate()
                .filter_map(|(i, (name, _))| (mask & (1 << i) != 0).then_some(*name))
                .collect(),
        )
    })
}

#[pyfunction(signature=(snapshot,ids,space,features,pitch,mode,dsp=None,audio=None))]
fn speaker_score(
    py: Python<'_>,
    snapshot: &[u8],
    ids: &[u8],
    space: &str,
    features: Vec<f64>,
    pitch: f64,
    mode: u8,
    dsp: Option<Vec<f64>>,
    audio: Option<&[u8]>,
) -> Option<(i32, f64, f64)> {
    if !neural::SPACES.contains(&(space, features.len()))
        || !matches!(mode, 0 | 1 | 3)
        || (mode == 3 && (dsp.is_none() || space == "dsp64"))
        || dsp.as_ref().is_some_and(|v| v.len() != 64)
        || (pitch != 0. && !(65.0..=380.0).contains(&pitch))
        || audio.is_some_and(|pcm| space != "dsp64" || mode != 1 || !valid_clip(pcm))
        || !features
            .iter()
            .chain(dsp.iter().flatten())
            .all(|x| x.is_finite() && x.abs() <= 1.00000001)
    {
        return None;
    }
    py.detach(|| {
        let state = household(snapshot, ids)?;
        let [index, score, gap] =
            state.compare(space, &features, pitch, mode, dsp.as_deref(), audio)?;
        Some((index as i32, score, gap))
    })
}

#[pyfunction(signature=(vector,previous,examples,count))]
fn enroll_vectors(
    py: Python<'_>,
    vector: Vec<f64>,
    previous: Option<Vec<f64>>,
    examples: Vec<Vec<f64>>,
    count: usize,
) -> PyResult<(Vec<f64>, Vec<f64>, i32)> {
    let dim = vector.len();
    let invalid = || PyValueError::new_err("invalid speaker enrollment");
    if !matches!(dim, 64 | 192 | 256 | 512)
        || !(1..=32).contains(&count)
        || previous.is_none() != examples.is_empty()
        || examples.len() > 10
        || previous.iter().chain(&examples).any(|row| row.len() != dim)
    {
        return Err(invalid());
    }
    py.detach(move || {
        let mut data = vector;
        for row in previous.into_iter().chain(examples) {
            data.extend(row);
        }
        let mut output = vec![0.; dim * 2];
        let index = enroll::update(&data, dim, count, &mut output).ok_or_else(invalid)?;
        let exemplar = output.split_off(dim);
        Ok((output, exemplar, index))
    })
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("BIOMETRICS_VERSION", 1)?;
    m.add_function(wrap_pyfunction!(features, m)?)?;
    m.add_function(wrap_pyfunction!(speaker_spaces, m)?)?;
    m.add_function(wrap_pyfunction!(speaker_score, m)?)?;
    m.add_function(wrap_pyfunction!(enroll_vectors, m)?)
}
