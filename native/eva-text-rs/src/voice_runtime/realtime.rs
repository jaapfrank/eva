//! Pure provider choices and bounded audio reuse. No credentials in this layer.
use super::*;
use pyo3::types::PyBytes;
use sha2::{Digest, Sha256};

fn voice_alias(name: &str) -> Option<&'static str> {
    Some(match name {
        "marin" => "juniper",
        "coral" => "breeze",
        "cedar" => "cove",
        "sage" => "spruce",
        "alloy" => "vale",
        "shimmer" => "maple",
        _ => return None,
    })
}
fn supported(name: &str) -> bool {
    matches!(name, "juniper" | "maple" | "spruce" | "ember" | "vale" | "breeze" | "arbor" | "sol" | "cove")
}
#[pyfunction]
fn codex_voice(name: &str) -> String {
    let name = name.trim().to_lowercase();
    if supported(&name) {
        name
    } else {
        voice_alias(&name).unwrap_or("juniper").to_owned()
    }
}
#[pyfunction]
fn realtime_choice(model: &str, voice: &str) -> (String, String) {
    let model = match model {
        "gpt-realtime-2.1-mini" => model,
        _ => "gpt-realtime-2.1",
    };
    let voice = if supported(voice) || voice_alias(voice).is_some() { voice } else { "juniper" };
    (model.to_owned(), voice.to_owned())
}
#[pyfunction]
fn voice_locale(language: &str) -> (Option<usize>, String, String) {
    let raw = language.trim().replace('_', "-");
    let lower = raw.to_lowercase();
    let short = lower.split('-').next().unwrap_or_default();
    let index = match short {
        "nl" => Some(0),
        "en" if lower == "en-gb" => Some(2),
        "en" => Some(1),
        "de" => Some(3),
        "fr" => Some(4),
        "es" => Some(5),
        _ if raw.is_empty() => Some(0),
        _ => None,
    };
    if index.is_some() {
        return (index, String::new(), String::new());
    }
    let mut code =
        raw.chars().filter(|c| c.is_ascii_alphanumeric() || *c == '-').take(16).collect::<String>();
    let mut short = short.chars().filter(char::is_ascii_lowercase).take(4).collect::<String>();
    if short.is_empty() {
        short.push_str("en");
    }
    if code.is_empty() {
        code.push_str("en-US");
    }
    (None, code, short)
}

// Hash the voice, language and chunks separately. A cache entry cannot retain the
// spoken text or cross languages when a primary voice falls back to local TTS.
#[pyfunction]
fn speech_clip_key<'p>(
    py: Python<'p>,
    voice: &str,
    language: &str,
    chunks: Vec<String>,
) -> Bound<'p, PyBytes> {
    let mut hash = Sha256::new();
    for s in [voice, language].into_iter().chain(chunks.iter().map(String::as_str)) {
        hash.update((s.len() as u64).to_le_bytes());
        hash.update(s.as_bytes());
    }
    PyBytes::new(py, &hash.finalize())
}

#[pyfunction]
fn speech_store(cache: &Dict<'_>, key: &Bound<'_, PyBytes>, clip: &Bound<'_, PyAny>) -> PyResult<()> {
    const AUDIO_BUDGET: usize = 6 * 1024 * 1024;
    let size = clip.get_item(0)?.len()?;
    if size > 512000 {
        return Ok(());
    }
    if cache.contains(key)? {
        cache.as_any().del_item(key)?;
    }
    cache.as_any().set_item(key, clip)?;
    let mut total = 0;
    for (_, v) in cache.iter() {
        total += v.get_item(0)?.len()?;
    }
    while cache.len() > 72 || total > AUDIO_BUDGET {
        let oldest = cache.call_method1("popitem", (false,))?;
        total -= oldest.get_item(1)?.get_item(0)?.len()?;
    }
    Ok(())
}

#[pyfunction]
fn realtime_updates<'p>(
    tools: &Bound<'p, PyAny>,
    instructions: &str,
    voice: &str,
    language: &str,
    media: bool,
    reduction: Option<&str>,
) -> PyResult<Dict<'p>> {
    let py = tools.py();
    macro_rules! dict{
        ($($key:literal=>$value:expr),*$(,)?)=>{{
            let d=PyDict::new(py);
            $(d.set_item($key,$value)?;)*
            d
        }};
    }
    let noise = match reduction {
        Some(kind @ ("near_field" | "far_field")) => Some(dict!("type"=>kind)),
        _ => None,
    };
    let transcription = dict!("model"=>"gpt-4o-mini-transcribe","language"=>language);
    let vad = dict!("type"=>"server_vad","threshold"=>0.46,"prefix_padding_ms"=>450,
        "silence_duration_ms"=>620,"create_response"=>!media,"interrupt_response"=>!media);
    let session = dict!("instructions"=>instructions,"tools"=>tools,"tool_choice"=>"auto");
    let beta = session.copy()?;
    beta.set_item("voice", voice)?;
    beta.set_item("input_audio_noise_reduction", &noise)?;
    beta.set_item("input_audio_transcription", &transcription)?;
    beta.set_item("turn_detection", &vad)?;
    session.set_item("type", "realtime")?;
    let ga = session.copy()?;
    let input = dict!("noise_reduction"=>noise,"transcription"=>transcription,"turn_detection"=>vad);
    ga.set_item("audio", dict!("input"=>input))?;
    let beta = dict!("type"=>"session.update","session"=>beta);
    let ga = dict!("type"=>"session.update","session"=>ga);
    let fallback = dict!("type"=>"session.update","session"=>session);
    Ok(
        dict!("session_update"=>&beta,"session_update_beta"=>&beta,"session_update_ga"=>ga,"session_update_fallback"=>fallback),
    )
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn voice_handoff<'p>(
    thread: &str,
    sdp: &str,
    model: &str,
    voice: &str,
    instructions: &str,
    items: &Bound<'p, PyAny>,
    media: bool,
    loopback: bool,
) -> PyResult<Dict<'p>> {
    let py = items.py();
    let params = PyDict::new(py);
    let transport = PyDict::new(py);
    transport.set_item("type", "webrtc")?;
    transport.set_item("sdp", sdp)?;
    for (key, value) in [
        ("threadId", thread),
        ("outputModality", "audio"),
        ("version", "v3"),
        ("codexResponseHandoffMode", "commentary"),
        ("model", model),
        ("voice", voice),
        ("prompt", instructions),
    ] {
        params.set_item(key, value)?;
    }
    params.set_item("transport", transport)?;
    params.set_item("clientManagedHandoffs", media || !loopback)?;
    params.set_item("delegationAckFiller", false)?;
    params.set_item("includeStartupContext", false)?;
    if items.is_truthy()? {
        params.set_item("initialItems", items)?;
    }
    Ok(params)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(codex_voice, m)?)?;
    m.add_function(wrap_pyfunction!(realtime_choice, m)?)?;
    m.add_function(wrap_pyfunction!(voice_locale, m)?)?;
    m.add_function(wrap_pyfunction!(speech_clip_key, m)?)?;
    m.add_function(wrap_pyfunction!(speech_store, m)?)?;
    m.add_function(wrap_pyfunction!(realtime_updates, m)?)?;
    m.add_function(wrap_pyfunction!(voice_handoff, m)?)?;
    Ok(())
}
