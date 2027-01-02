//! Synchronous media decisions. Python owns the lease, current-session
//! check, event loop, microphone, peer connection and physical playback.
use super::*;
use pyo3::exceptions::PyValueError;
use pyo3::types::{PyList, PyString};
use unicode_normalization::UnicodeNormalization;
use unicode_properties::{GeneralCategoryGroup, UnicodeGeneralCategory};

type Obj<'p> = Bound<'p, PyAny>;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<DisplayTranscript>()?;
    m.add_function(wrap_pyfunction!(media_transport_state, m)?)?;
    m.add_function(wrap_pyfunction!(media_fidelity, m)?)?;
    m.add_function(wrap_pyfunction!(media_farewell, m)?)?;
    m.add_function(wrap_pyfunction!(media_transport_turn, m)?)?;
    m.add_function(wrap_pyfunction!(media_input_event, m)?)?;
    m.add_function(wrap_pyfunction!(media_input_flush, m)?)?;
    m.add_function(wrap_pyfunction!(media_voice_surface, m)?)
}

// Unlike the diagnostic word comparison, this gates actual playback. Keep
// numbers, punctuation and word boundaries, even across transcript deltas.
fn literal(raw: &str) -> String {
    let text: String = raw.nfc().map(|ch| match ch {
        '‘' | '’' => '\'',
        '“' | '”' => '"',
        '\u{1c}'..='\u{1f}' => ' ',
        _ => ch,
    }).collect();
    let lower = text.split_whitespace().collect::<Vec<_>>().join(" ").to_lowercase();
    let value = lower.trim_end_matches(['.', '!', '?', '…']);
    re!(r"([0-9]) %([ .,!?;:]|$)").replace_all(value, "${1}%${2}").into_owned()
}

#[pyclass(module = "eva_text_rs")]
struct DisplayTranscript {
    expected: String,
    instruction: String,
    received: String,
}

#[pymethods]
impl DisplayTranscript {
    #[new]
    fn new(text: &str, instruction: &str) -> PyResult<Self> {
        let expected = literal(text);
        if expected.is_empty() {
            return Err(PyValueError::new_err("invalid input"));
        }
        Ok(Self { expected, instruction: literal(instruction), received: String::new() })
    }

    fn push(&mut self, fragment: &str) -> PyResult<Option<bool>> {
        if self.received.len() + fragment.len() > 131_072 {
            return Err(PyValueError::new_err("transcript limit"));
        }
        self.received.push_str(fragment);
        let prefix = literal(&self.received);
        Ok(self.expected.starts_with(&prefix).then(|| {
            !prefix.is_empty() && !self.instruction.starts_with(&prefix)
        }))
    }

    fn complete(&self, transcript: &str) -> bool {
        literal(&self.received) == self.expected && literal(transcript) == self.expected
    }
}

#[pyfunction]
fn media_transport_state<'p>(peer: &Obj<'p>) -> PyResult<Dict<'p>> {
    let result = PyDict::new(peer.py());
    for name in ["connectionState", "iceConnectionState", "signalingState"] {
        let value = peer.getattr_opt(name)?.and_then(|v| v.extract::<String>().ok()).unwrap_or_default();
        let state = match value.as_str() {
            "new"
            | "checking"
            | "connecting"
            | "connected"
            | "completed"
            | "disconnected"
            | "failed"
            | "closed"
            | "stable"
            | "have-local-offer"
            | "have-remote-offer"
            | "have-local-pranswer"
            | "have-remote-pranswer" => value.as_str(),
            _ => "unknown",
        };
        result.set_item(name, state)?;
    }
    Ok(result)
}

// Python RE \w is alphanumerics and underscore, including Unicode numbers
// but not combining marks. Keep the interpreter's own full case folding.
fn word(c: char) -> bool {
    c == '_'
        || matches!(c.general_category_group(), GeneralCategoryGroup::Letter | GeneralCategoryGroup::Number)
}

fn words(text: &str) -> impl Iterator<Item = &str> {
    text.split(|c| !word(c)).filter(|s| !s.is_empty())
}

#[pyfunction]
fn media_fidelity(
    expected: &Obj<'_>,
    transcript: &Obj<'_>,
) -> PyResult<(bool, &'static str, usize, Option<usize>)> {
    let original = expected.call_method0("casefold")?.extract::<String>()?;
    let count = words(&original).count();
    if !transcript.is_instance_of::<PyString>() {
        return Ok((false, "missing", count, None));
    }
    if transcript.len()? > 16_000 {
        return Ok((false, "over_limit", count, None));
    }
    if !transcript.call_method0("strip")?.is_truthy()? {
        return Ok((false, "missing", count, None));
    }
    let actual = transcript.call_method0("casefold")?.extract::<String>()?;
    let matched = count > 0 && words(&original).eq(words(&actual));
    Ok((matched, "present", count, Some(words(&actual).count())))
}

#[pyfunction]
fn media_farewell(text: &Obj<'_>) -> PyResult<bool> {
    let folded = text.call_method0("strip")?.call_method0("casefold")?.extract::<String>()?;
    let trimmed = folded.trim_end_matches(['.', '!', '?', ',']).trim_end();
    Ok(re!(r"^(?:(?:dank\s*je(?:\s*wel)?|bedankt)(?:[,\s.!]+h[eèé])?[,\s.!]+)?(?:(?:tot\s+)?do\s*ei|tot ziens|tot later|tot morgen|bye|goodbye)(?:[, ]+eva)?$").is_match(trimmed))
}

#[pyfunction]
fn media_voice_surface(display: bool, wall: bool, room: &Obj<'_>) -> PyResult<String> {
    if !display {
        return Ok(if wall {
            "Je spreekt via het webdashboard van Eva. De ruimte is onbekend."
        } else {
            "Je spreekt via Eva's spraakinterface. Het apparaat en de ruimte zijn niet bevestigd."
        }
        .to_owned());
    }
    let mut location = String::new();
    if room.is_instance_of::<PyString>() {
        let clean = room.call_method0("strip")?;
        if (1..=40).contains(&clean.len()?)
            && clean.extract::<String>()?.chars().all(|c| word(c) || matches!(c, ' ' | '-'))
        {
            location = format!(" De ingestelde ruimte is {}.", clean.repr()?);
        }
    }
    Ok(format!(
        "Je spreekt via het gedeelde Android-wandscherm van Eva.{location} \
        Het heeft een microfoon, luidspreker en aanraakscherm met een agenda. \
        Je kunt op verzoek informatie schermvullend tonen. Met Sluiten keert de gebruiker terug. \
        Vertel op vragen over dit apparaat wat je hier kunt doen. \
        Delegeer een toonverzoek meteen en stil aan Eva Core. Spreek geen tussenbericht uit. \
        Bevestig geen weergave voordat het scherm de inhoud heeft ontvangen. \
        Dit zegt niets over de identiteit of rechten van de spreker."
    ))
}

fn pending<'p>(session: &Obj<'p>) -> PyResult<Obj<'p>> {
    let set = session.getattr("_input_open")?.call_method0("copy")?;
    for row in session.getattr("_input_fragments")?.try_iter()? {
        set.call_method1("add", (row?.get_item(0)?,))?;
    }
    Ok(set)
}

fn generation(session: &Obj<'_>, name: &str) -> PyResult<u64> {
    session.getattr(name)?.extract()
}

// Bind failure to exactly the input IDs still pending from this provider
// turn. Revoke stale responses before the host wakes any awaiting coroutine.
#[pyfunction]
fn media_transport_turn(
    session: &Obj<'_>,
    phase: &str,
    identity: &Obj<'_>,
) -> PyResult<Option<(usize, bool)>> {
    let turns = session.getattr("_transport_input_turns")?;
    let current = generation(session, "_generation")?;
    if phase == "started" {
        if !turns.contains(identity)? {
            turns.set_item(identity, (pending(session)?, current))?;
            while turns.len()? > 128 {
                let first = turns
                    .try_iter()?
                    .next()
                    .transpose()?
                    .ok_or_else(|| PyValueError::new_err("Missing transport turn"))?;
                turns.del_item(first)?;
            }
        }
        return Ok(None);
    }
    let bound = turns.call_method1("pop", (identity, session.py().None()))?;
    if phase != "failed" || bound.is_none() {
        return Ok(None);
    }
    let failed = bound.get_item(0)?.call_method1("intersection", (pending(session)?,))?;
    if !failed.is_truthy()? {
        return Ok(None);
    }
    let at = bound.get_item(1)?.extract::<u64>()?;
    let floor = generation(session, "_response_floor")?;
    let announce = at == current && at >= floor;
    let floor = floor.max(at + 1);
    session.setattr("_response_floor", floor)?;
    session.setattr("_generation", current.max(floor))?;
    session.getattr("_failed_input_turns")?.call_method1("update", (&failed,))?;
    session.getattr("_input_open")?.call_method1("difference_update", (&failed,))?;
    let kept = PyList::empty(session.py());
    for item in session.getattr("_input_fragments")?.try_iter()? {
        let item = item?;
        if !failed.contains(item.get_item(0)?)? {
            kept.append(item)?;
        }
    }
    session.setattr("_input_fragments", kept)?;
    session.setattr("_input_empty_generation", 0)?;
    Ok(Some((failed.len()?, announce)))
}

fn capacity() -> PyErr {
    PyValueError::new_err("Voice capacity reached")
}

#[pyfunction]
fn media_input_event(session: &Obj<'_>, turn: &Obj<'_>, created: bool) -> PyResult<&'static str> {
    let id = turn.call_method1("get", ("id",))?;
    if !id.is_instance_of::<PyString>() || !(1..=256).contains(&id.len()?) {
        return Err(PyValueError::new_err("Missing input turn identity"));
    }
    if session.getattr("_failed_input_turns")?.contains(&id)? {
        return Ok("ignore");
    }
    let generations = session.getattr("_input_generations")?;
    let current = generation(session, "_generation")?;
    let open = session.getattr("_input_open")?;
    if created {
        if generations.contains(&id)? {
            return Ok("ignore");
        }
        if generations.len()? >= 128 {
            return Err(capacity());
        }
        session.setattr("_generation", current + 1)?;
        generations.set_item(&id, current + 1)?;
        open.call_method1("add", (&id,))?;
        return Ok("created");
    }
    let text = turn.call_method1("get", ("transcript",))?;
    if !text.is_instance_of::<PyString>() {
        return Err(PyValueError::new_err("Invalid input transcript"));
    }
    if text.len()? > 4096 {
        return Err(PyValueError::new_err("Input turn too long"));
    }
    let turns = session.getattr("_turns")?;
    if turns.contains(&id)? {
        if !turns.get_item(&id)?.eq(&text)? {
            return Err(PyValueError::new_err("Conflicting input turn"));
        }
        return Ok("ignore");
    }
    if turns.len()? >= 128 || generation(session, "_core_pending")? >= 8 {
        return Err(capacity());
    }
    turns.set_item(&id, &text)?;
    open.call_method1("discard", (&id,))?;
    let fragments = session.getattr("_input_fragments")?;
    let source = generations.call_method1("get", (&id,))?.extract::<Option<u64>>()?;
    if !text.call_method0("strip")?.is_truthy()? {
        if fragments.is_truthy()? && source == Some(current) {
            session.setattr(
                "_input_empty_generation",
                current.max(generation(session, "_input_empty_generation")?),
            )?;
        }
        return Ok("empty");
    }
    let at = source.unwrap_or(current);
    session.setattr("_response_floor", generation(session, "_response_floor")?.max(at))?;
    fragments.call_method1("append", ((id, text, at),))?;
    let mut size = 0;
    for row in fragments.try_iter()? {
        size += row?.get_item(1)?.len()?;
        if size > 4096 {
            return Ok("over_limit");
        }
    }
    Ok("words")
}

#[pyfunction]
fn media_input_flush(session: &Obj<'_>) -> PyResult<Option<(String, String, u64)>> {
    let py = session.py();
    if session.getattr("_input_open")?.is_truthy()? {
        return Ok(None);
    }
    let mut parts = Vec::new();
    for row in session.getattr("_input_fragments")?.try_iter()? {
        let row = row?;
        parts.push((row.get_item(2)?.extract::<u64>()?, row.get_item(0)?, row.get_item(1)?));
    }
    parts.sort_by_key(|row| row.0);
    session.setattr("_input_fragments", PyList::empty(py))?;
    let Some(last) = parts.last() else { return Ok(None) };
    let count = generation(session, "_core_pending")?;
    if count >= 8 {
        return Err(capacity());
    }
    let at = last.0.max(generation(session, "_input_empty_generation")?);
    let mut text = String::new();
    let ids = PyList::empty(py);
    for (_, id, part) in parts {
        if !ids.is_empty() {
            text.push(' ');
        }
        text.push_str(part.call_method0("strip")?.extract::<&str>()?);
        ids.append(id)?;
    }
    // Preserve the exact ASCII-escaped JSON identity used by the durable core.
    let kw = PyDict::new(py);
    kw.set_item("separators", (",", ":"))?;
    let json = py.import("json")?.call_method("dumps", (ids,), Some(&kw))?.extract::<String>()?;
    session.setattr("_core_pending", count + 1)?;
    session.setattr("_input_empty_generation", 0)?;
    Ok(Some((text, format!("voice-turn:{json}"), at)))
}
