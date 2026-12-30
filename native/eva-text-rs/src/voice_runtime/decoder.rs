//! Local recognizer protocol. Keep model-specific Python objects inside their
//! isolated process and release input buffers when the request scope ends.
use super::*;
use base64::{engine::general_purpose::STANDARD, Engine};
use pyo3::exceptions::PyValueError;
use pyo3::types::PyBytes;
use serde::Deserialize;

#[derive(Default, Deserialize)]
#[serde(default)]
struct Input<'a> {
    #[serde(borrow)]
    pcm_b64: &'a str,
    mode: String,
    language: String,
    initial_prompt: String,
    check_pair: bool,
}

/// Decode canonical base64 into its final immutable Python allocation.
/// A successful decode also certifies that the original string can go to the
/// strict recognizer unchanged. Legacy MIME input is handled by the host.
#[pyfunction]
fn speech_pcm<'p>(py: Python<'p>, encoded: &str) -> PyResult<Bound<'p, PyBytes>> {
    let invalid = || PyValueError::new_err("invalid speech audio");
    if encoded.len() % 4 != 0 || encoded.len() > 853_336 {
        return Err(invalid());
    }
    let padding = if encoded.ends_with("==") { 2 } else { usize::from(encoded.ends_with('=')) };
    let size = encoded.len() / 4 * 3 - padding;
    if size > 640_000 {
        return Err(invalid());
    }
    PyBytes::new_with(py, size, |raw| {
        let written = py.detach(|| STANDARD.decode_slice(encoded, raw)).map_err(|_| invalid())?;
        if written != size {
            return Err(invalid());
        }
        Ok(())
    })
}

#[pyfunction]
fn decoder_input<'p>(
    py: Python<'p>,
    line: &str,
) -> PyResult<(Bound<'p, PyBytes>, bool, bool, String, String)> {
    let req: Input =
        serde_json::from_str(line).map_err(|_| PyValueError::new_err("invalid speech envelope"))?;
    let full = req.mode == "transcribe";
    let lang = req.language.trim().to_lowercase().chars().take(4).collect::<String>();
    let prompt = if req.initial_prompt.is_empty() {
        if full {
            "Nederlands gesprek met Eva."
        } else {
            "Nederlands gesprek met Eva, niet even."
        }
    } else {
        req.initial_prompt.trim()
    };
    let raw = speech_pcm(py, req.pcm_b64)?;
    Ok((
        raw,
        full,
        req.check_pair,
        if lang.is_empty() { "nl".to_owned() } else { lang },
        prompt.to_owned(),
    ))
}

#[pyfunction]
fn preview_audio_valid(encoded: &str) -> bool {
    if !(21000..=171000).contains(&encoded.len()) {
        return false;
    }
    let Ok(raw) = STANDARD.decode(encoded) else {
        return false;
    };
    (16000..=128000).contains(&raw.len()) && raw.len() % 2 == 0 && raw.iter().any(|&b| b != 0)
}

#[pyfunction]
fn whisper_text(segments: &Bound<'_, PyAny>) -> PyResult<String> {
    let mut text = String::new();
    for segment in segments.try_iter()? {
        let seg = segment?;
        let score = |k: &str| seg.getattr(k).ok().and_then(|v| v.extract::<f64>().ok()).unwrap_or_default();
        if score("no_speech_prob") > 0.72 || score("avg_logprob") < -1.45 {
            continue;
        }
        let value = seg.getattr("text")?.extract::<Option<String>>()?.unwrap_or_default();
        let value = value.trim_matches(super::super::space);
        if !value.is_empty() {
            if !text.is_empty() {
                text.push(' ');
            }
            text.push_str(value);
        }
    }
    Ok(text)
}

const GREETINGS: [&str; 10] = ["he", "hee", "hey", "hoi", "hallo", "hé", "hè", "hei", "hi", "ey"];
#[pyfunction]
fn pronunciation_grammar() -> String {
    let mut phrases = GREETINGS.iter().map(|s| format!("{s} eva")).collect::<Vec<_>>();
    phrases.extend(
        [
            "hey emma",
            "ik heet eva",
            "even wachten",
            "geven",
            "leven",
            "zeven",
            "[unk]",
            "hey evert",
            "hey ever",
            "hey even",
            "zei eva",
            "zeg eva",
        ]
        .map(str::to_owned),
    );
    serde_json::to_string(&phrases).unwrap()
}

#[derive(Default, Deserialize)]
#[serde(default)]
struct Word<'a> {
    word: &'a str,
    conf: f64,
    start: Option<f64>,
    end: Option<f64>,
}
#[derive(Default, Deserialize)]
#[serde(default)]
struct Recognition<'a> {
    text: String,
    #[serde(borrow)]
    result: Vec<Word<'a>>,
}

#[pyfunction]
fn pronunciation_pair(raw: &str) -> bool {
    let Ok(data) = serde_json::from_str::<Recognition>(raw) else {
        return false;
    };
    let [first, second, ..] = data.result.as_slice() else {
        return false;
    };
    GREETINGS.contains(&first.word)
        && second.word == "eva"
        && second.conf >= 0.8
        && first.start.is_some_and(|t| t < 0.85)
        && second.end.is_some_and(|t| t <= 2.)
}

#[pyfunction]
fn vosk_result(raw: &str, peak: u16) -> PyResult<(String, f64, bool)> {
    let data: Recognition =
        serde_json::from_str(raw).map_err(|_| PyValueError::new_err("invalid grammar result"))?;
    let confidence = data.result.iter().filter(|w| w.word == "eva").map(|w| w.conf).fold(0., f64::max);
    let gram = data.text.trim();
    let decode = peak >= 3500 || (confidence >= 0.35 && gram.split_whitespace().any(|w| w == "eva"));
    Ok((gram.to_owned(), confidence, decode))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(speech_pcm, m)?)?;
    m.add_function(wrap_pyfunction!(decoder_input, m)?)?;
    m.add_function(wrap_pyfunction!(whisper_text, m)?)?;
    m.add_function(wrap_pyfunction!(preview_audio_valid, m)?)?;
    m.add_function(wrap_pyfunction!(pronunciation_grammar, m)?)?;
    m.add_function(wrap_pyfunction!(pronunciation_pair, m)?)?;
    m.add_function(wrap_pyfunction!(vosk_result, m)?)?;
    Ok(())
}
