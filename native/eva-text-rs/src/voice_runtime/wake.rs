//! The native keyword detector reports a timestamp, not a cut point.
//! Prefer a verified opening from the complete clip. A retry may confirm the
//! name but may never supply a command.
use super::super::audio::pcm_peak;
use super::*;
use base64::{engine::general_purpose::STANDARD, Engine};
use pyo3::types::PyBytes;

fn sleep(s: &str) -> bool {
    re!(r"(?i)\b(?:stop\s+eva|slaap\s+lekker(?:\s+eva)?|tot\s+zo(?:\s+eva)?|pauzeer\s+eva|welterusten\s+eva)\b")
        .is_match(s)
}
fn conflict(s: &str) -> bool {
    re!(r"(?i)\b(?:even|geven|leven|zeven|emma|evert|heet|zei|zeg|zei[dt]|zeggen|roep|noem)\b|.+\b(?:hey|hé|hee|hoi|hallo|hej|he|hei)\s+eva\b").is_match(s)
}
fn wake(s: &str) -> Option<(usize, &str)> {
    let c=re!(r"(?i)(?:^|\b)(?:h[eéè]y?|hee|hei|hij|hi|ey|ei|hoi|hallo|dag|lieve|luister|ok[eé])[\s,.:;-]+(?:eva|efa)\b[\s,!.:?-]*(.*)$").captures(s)?;
    Some((c.get(0)?.start(), c.get(1)?.as_str().trim()))
}
#[pyfunction]
fn wake_prompt_echo(text: &str) -> bool {
    let lower = text.to_lowercase();
    let folded = re!(r"[^a-z]+").replace_all(&lower, " ");
    ["luister naar mijn vraag of opdracht", "zet de opties op een rij", "ik wil ermee verder"]
        .iter()
        .any(|&s| folded.contains(s))
}

type Opening = (bool, String, &'static str);
#[pyfunction]
fn dutch_opening(text: &str, acoustic_pair: bool) -> Opening {
    if sleep(text) {
        return (false, String::new(), "sleep");
    }
    let s = text.trim_start_matches(|c| " ….,!?«“\"-".contains(c));
    let first = re!(r"(?i)^(?:h[eéè]+y?|hei|hoi|hallo|hai|hij|hi|ey)[\s,.:;!?-]+").find(s);
    let rest = first.map_or("", |hit| &s[hit.end()..]);
    if let Some(name) = re!(r"(?i)^(?:eva|ewa|e[ -]va)\b[\s,!.:?-]*(.*)$").captures(rest) {
        return (true, name[1].trim().to_owned(), "confirmed");
    }
    if acoustic_pair {
        let regional = re!(
            r"(?i)^(?:(?:hej|hèj|héj|ei)[\s,.:;!?-]+(?:eva|ewa)|heyeva|heva|heeva|heyva|héva|eva|ewa|éva)\b[\s,!.:?-]*(.*)$"
        );
        let phonetic = re!(r"(?i)^(?:efa|efer|eeva|ava|iva|éva)\b[\s,!.:?-]*(.*)$");
        if let Some(hit) = regional.captures(s).or_else(|| phonetic.captures(rest)) {
            return (true, hit[1].trim().to_owned(), "corroborated");
        }
    }
    (
        false,
        String::new(),
        if s.is_empty() {
            "empty"
        } else if first.is_some() {
            "name-miss"
        } else {
            "greeting-miss"
        },
    )
}

#[pyfunction]
fn wake_retry_audio(py: Python<'_>, pcm: &[u8], text: &str, reason: &str, pair: bool) -> String {
    if pcm.len() < 32000 || pcm.len() > if pair { 160000 } else { 96000 } || conflict(text) {
        return String::new();
    }
    let retry = match reason {
        "greeting-miss" => re!(r"(?i)^(?:(?:hier|wie)[ ,.-]+)?(?:eva|ewa|hee?va|heyeva|héva)\b").is_match(text),
        "name-miss" => re!(
            r"(?i)^(?:h[eéè]+y?|hei|hoi|hallo|hai|hij|hi|ey)[\s,.:;!?-]+(?:[eé]+|ef|ev|e-v|éva|efa|eeva)?[\s,.:;!?-]*$"
        )
        .is_match(text),
        _ => false,
    };
    if !retry {
        return String::new();
    }
    // UniFi provides 400 ms pre-roll. Only remove a quiet 390 ms prefix.
    let (lead, rest) = pcm.split_at(390 * 32);
    let peak = pcm_peak(py, rest);
    if peak < 900 || pcm_peak(py, lead) > peak / 4 {
        return String::new();
    }
    let mut audio = Vec::with_capacity(rest.len() + 9600);
    audio.extend_from_slice(rest);
    audio.resize(audio.len() + 9600, 0);
    STANDARD.encode(audio)
}

#[pyfunction]
fn legacy_wake<'p>(res: &Dict<'p>, fallback: &str) -> PyResult<Dict<'p>> {
    let out = PyDict::new(res.py());
    out.set_item("ok", true)?;
    let gram =
        text(res, "grammar_text").replace("[unk]", "").split_whitespace().collect::<Vec<_>>().join(" ");
    let transcript = text(res, "full_text");
    let full = transcript.trim();
    let confidence = field(res, "eva_conf").and_then(|v| v.extract::<f64>().ok()).unwrap_or_default();
    if confidence >= 0.58 && (sleep(&gram) || sleep(full)) {
        out.set_item("detected", false)?;
        out.set_item("sleep_requested", true)?;
        out.set_item("transcript", if full.is_empty() { &gram } else { full })?;
        return Ok(out);
    }
    let grammar = confidence >= 0.45 && wake(&gram).is_some();
    let spoken = wake(full).is_some() || re!(r"(?i)^eva\b").is_match(full);
    let (mut name, mut even) = (false, false);
    for word in full.to_lowercase().split(|c: char| !c.is_ascii_lowercase()) {
        name |= matches!(word, "eva" | "efa");
        even |= word == "even";
    }
    let detected = (grammar || spoken) && (!even || name);
    let remainder = re!(r"(?i)\b(?:eva|efa)\b[\s,!.:?-]*(.*)$")
        .captures(full)
        .and_then(|c| c.get(1))
        .map(|m| m.as_str().trim())
        .filter(|s| detected && s.chars().count() >= 3)
        .unwrap_or("");
    let engine = text(res, "engine");
    out.set_item("engine", if engine.is_empty() { fallback } else { &engine })?;
    out.set_item("detected", detected)?;
    out.set_item(
        "wake_phrase",
        if !detected {
            ""
        } else if grammar {
            &gram
        } else {
            "eva"
        },
    )?;
    out.set_item("remainder_nl", remainder)?;
    out.set_item("sleep_requested", false)?;
    Ok(out)
}

fn decode<'p>(stt: &Bound<'p, PyAny>, clip: &str, mode: &str) -> PyResult<Dict<'p>> {
    let kw = PyDict::new(stt.py());
    if !mode.is_empty() {
        kw.set_item(mode, true)?;
    }
    Ok(stt.call((clip,), Some(&kw))?.cast_into::<PyDict>()?)
}
fn complete_tail(
    py: Python<'_>,
    stt: &Bound<'_, PyAny>,
    raw: &[u8],
    clip: &str,
    end_ms: usize,
    dutch: bool,
) -> PyResult<String> {
    let tail = &raw[end_ms.saturating_sub(120) * 32..];
    if tail.len() < 6400 || pcm_peak(py, tail) < 320 {
        return Ok(String::new());
    }
    if dutch && (1..=2000).contains(&end_ms) {
        let opening = decode(stt, clip, "wake_context")?;
        if flag(&opening, "ok") {
            if let Some((0, words)) = wake(&text(&opening, "transcript")) {
                if words.chars().count() >= 3 && !wake_prompt_echo(words) {
                    return Ok(words.to_owned());
                }
                if pcm_peak(py, &raw[end_ms * 32..]) < 320 {
                    return Ok(String::new());
                }
            }
        }
    }
    let result = decode(stt, &STANDARD.encode(tail), "")?;
    if !flag(&result, "ok") {
        return Ok(String::new());
    }
    let transcript = text(&result, "transcript");
    let words =
        re!(r"(?i)^(?:h[eé]y?|hoi|hallo|ok[eé])?\s*(?:eva|efa)\b[\s,!.:?-]*").replace(transcript.trim(), "");
    let words = words.trim();
    Ok(if words.chars().count() >= 3 && !wake_prompt_echo(words) { words.to_owned() } else { String::new() })
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn wake_result<'p>(
    res: &Dict<'p>,
    audio: &Bound<'p, PyBytes>,
    clip: &str,
    stt: &Bound<'p, PyAny>,
    dutch: bool,
    gpu: bool,
    prefix: bool,
    fallback: &str,
) -> PyResult<Dict<'p>> {
    if !res.contains("detected")? {
        return legacy_wake(res, fallback);
    }
    let py = res.py();
    let raw = audio.as_bytes();
    let out = PyDict::new(py);
    let mut detected = flag(res, "detected");
    let mut remainder = text(res, "remainder_nl").trim().to_owned();
    let mut phrase = text(res, "wake_phrase");
    let mut engine = text(res, "engine");
    let mut buffer = false;
    let literal = matches!(text(res, "keyword_id").as_str(), "hey_eva" | "he_eva" | "hoi_eva" | "hallo_eva");
    let sleeping = flag(res, "sleep_requested");
    let eligible = flag(res, "ok") && !sleeping;
    if prefix && eligible && detected && literal && flag(res, "vad") {
        engine = "rust-prefix".to_owned();
        phrase = "hé eva".to_owned();
        remainder.clear();
    } else if dutch
        && eligible
        && (!detected || gpu)
        && field(res, "vad").is_some_and(|v| v.extract::<bool>().unwrap_or(false))
    {
        let probe = decode(stt, clip, "neutral")?;
        let text1 = text(&probe, "transcript");
        let text1 = text1.trim();
        let pair = flag(&probe, "acoustic_pair");
        let (mut found, mut words, mut reason) = dutch_opening(text1, pair || detected);
        let ok = flag(&probe, "ok");
        if gpu && !prefix && !found {
            if ok {
                let retry = wake_retry_audio(py, raw, text1, reason, pair);
                if !retry.is_empty() {
                    let second = decode(stt, &retry, "neutral")?;
                    buffer = flag(&second, "ok")
                        && (pair || flag(&second, "acoustic_pair"))
                        && dutch_opening(&text(&second, "transcript"), false).0;
                }
            }
            if buffer
                || (detected
                    && (pair || literal)
                    && matches!(reason, "empty" | "greeting-miss")
                    && !conflict(text1))
            {
                found = true;
                words.clear();
                reason = "corroborated";
                buffer = true;
            }
        }
        if flag(&probe, "quiet_wake") && !(pair || detected && literal) {
            found = false;
            reason = "quiet-unconfirmed";
        }
        if gpu {
            detected = false;
            remainder.clear();
        }
        engine = format!("nl-{}-{reason}", if gpu { "gpu" } else { "local" });
        if ok && found {
            detected = true;
            remainder = words;
            phrase = "hé eva".to_owned();
        } else if pair {
            engine.push_str("-pair");
        }
    } else if detected && remainder.is_empty() {
        let end = field(res, "keyword_end_ms").and_then(|v| v.extract::<usize>().ok()).unwrap_or(0);
        let duration = field(res, "audio_duration_ms")
            .and_then(|v| v.extract::<usize>().ok())
            .filter(|v| *v != 0)
            .unwrap_or(raw.len() / 32);
        if end <= raw.len() / 32 && duration.saturating_sub(end) >= 420 {
            remainder = complete_tail(py, stt, raw, clip, end, dutch)?;
        }
    }
    out.set_item("ok", !res.contains("ok")? || flag(res, "ok"))?;
    out.set_item("detected", detected)?;
    if detected && buffer {
        out.set_item("buffer_opening", true)?;
    }
    out.set_item("engine", if engine.is_empty() { fallback } else { &engine })?;
    out.set_item("wake_phrase", if detected { &phrase } else { "" })?;
    out.set_item("remainder_nl", remainder)?;
    out.set_item("sleep_requested", sleeping)?;
    Ok(out)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(wake_prompt_echo, m)?)?;
    m.add_function(wrap_pyfunction!(wake_retry_audio, m)?)?;
    m.add_function(wrap_pyfunction!(dutch_opening, m)?)?;
    m.add_function(wrap_pyfunction!(legacy_wake, m)?)?;
    m.add_function(wrap_pyfunction!(wake_result, m)?)?;
    Ok(())
}
