//! One state machine per authenticated HA pipeline run. The caller retains
//! ownership of socket I/O, cancellation and recording leases.
use super::*;

fn media(py: Python<'_>, message: &str) -> PyErr {
    let name = if message == "speech input contained no recognized words" {
        "NoSpeechRecognized"
    } else {
        "VoiceMediaError"
    };
    match py
        .import("eva.adapters.connectors.home_assistant_voice")
        .and_then(|m| m.call_method1(name, (message,)))
    {
        Ok(exc) => PyErr::from_value(exc),
        Err(e) => e,
    }
}
#[pyfunction]
fn ha_speech_path(path: &Obj<'_>) -> bool {
    path.extract::<String>().is_ok_and(|s| {
        s.starts_with("/api/tts_proxy/")
            && !s.bytes().any(|b| matches!(b, 0..=32 | 127 | b'%' | b'?' | b'#' | b'\\'))
            && !s.split('/').any(|part| matches!(part, "." | ".."))
    })
}
#[pyclass]
#[derive(Default)]
struct HaSpeechRun {
    ack: bool,
    running: bool,
    started: bool,
    handler: u8,
    heard: bool,
    ended: bool,
    transcript: Option<String>,
    audio: Option<(String, String)>,
}
#[pymethods]
impl HaSpeechRun {
    #[new]
    fn new() -> Self {
        Self::default()
    }
    fn stt<'p>(
        &mut self,
        provider: &Obj<'p>,
        message: &Obj<'p>,
        boundary: bool,
    ) -> PyResult<(&'static str, Obj<'p>)> {
        let py = message.py();
        let bad = |s: &str| media(py, s);
        let (kind, data) = self.event(message)?;
        match kind.as_str() {
            "ack" => {}
            "run-start" => {
                let language = provider.getattr("_expected_pipeline_language")?;
                if !language.is_none()
                    && (!field(&data, "pipeline")?.eq(provider.getattr("_pipeline")?)?
                        || !field(&data, "language")?.eq(language)?)
                {
                    return Err(bad("speech pipeline binding differs"));
                }
                if self.handler != 0 {
                    return Err(bad("speech provider repeated run start"));
                }
                let id = field(&field(&data, "runner_data")?, "stt_binary_handler_id")?;
                if !id.is_exact_instance_of::<PyInt>() || !integer(&id, 1, 255)? {
                    return Err(bad("speech provider audio binding is invalid"));
                }
                self.handler = id.extract()?;
            }
            "stt-start" => {
                let engine = provider.getattr("_expected_stt_engine")?;
                if !engine.is_none() && !field(&data, "engine")?.eq(engine)? {
                    return Err(bad("speech input engine differs"));
                }
                if self.handler == 0 || self.started {
                    return Err(bad("speech provider start order differs"));
                }
                self.started = true;
                return Ok(("send", self.handler.into_pyobject(py)?.into_any()));
            }
            "stt-vad-start" | "stt-vad-end" => {
                if !self.started || self.transcript.is_some() || self.ended {
                    return Err(bad("speech provider activity order differs"));
                }
                if kind == "stt-vad-start" && !self.heard {
                    self.heard = true;
                    return Ok(("start", none(py)));
                }
                if kind == "stt-vad-end" && boundary {
                    let at = field(&data, "timestamp")?;
                    if !self.heard
                        || !at.is_exact_instance_of::<PyInt>()
                        || at.lt(0)?
                        || at.call_method1("__mod__", (10,))?.is_truthy()?
                    {
                        return Err(bad("speech provider audio boundary is invalid"));
                    }
                    self.ended = true;
                    return Ok(("end", at));
                }
            }
            "stt-end" => {
                let text = field(&field(&data, "stt_output")?, "text")?;
                if !self.started || self.transcript.is_some() || !bounded(&text, 16384)? {
                    return Err(bad("speech provider final transcript is invalid"));
                }
                self.transcript = Some(text.extract()?);
            }
            "run-end" => {
                if self.ack && (!boundary || self.ended) {
                    if let Some(text) = self.transcript.take() {
                        return Ok(("done", PyString::new(py, &text).into_any()));
                    }
                }
                return Err(bad("speech provider ended without final text"));
            }
            "error" => {
                if self.ack
                    && self.started
                    && self.transcript.is_none()
                    && val(&data, "code")? == "stt-no-text-recognized"
                {
                    return Err(bad("speech input contained no recognized words"));
                }
                return Err(bad("speech provider failed during STT"));
            }
            _ => return Err(bad("speech provider left the STT-only route")),
        }
        Ok(("wait", none(py)))
    }
    fn tts(&mut self, message: &Obj<'_>) -> PyResult<Option<(String, String)>> {
        let bad = |s: &str| media(message.py(), s);
        let (kind, data) = self.event(message)?;
        match kind.as_str() {
            "ack" => {}
            "run-start" if !self.running => self.running = true,
            "tts-start" if self.running && !self.started => self.started = true,
            "tts-end" if self.started && self.audio.is_none() => {
                let output = field(&data, "tts_output")?;
                let path = field(&output, "url")?;
                let mime = val(&output, "mime_type")?;
                if !ha_speech_path(&path)
                    || !matches!(mime.as_str(), "audio/mpeg" | "audio/wav" | "audio/ogg" | "audio/flac")
                {
                    return Err(bad("speech output reference is invalid"));
                }
                self.audio = Some((path.extract()?, mime))
            }
            "run-end" if self.ack && self.audio.is_some() => return Ok(self.audio.take()),
            _ => return Err(bad("speech provider left the TTS-only route")),
        }
        Ok(None)
    }
}
impl HaSpeechRun {
    fn event<'p>(&mut self, msg: &Obj<'p>) -> PyResult<(String, Obj<'p>)> {
        let py = msg.py();
        let bad = |s: &str| media(py, s);
        let id = field(msg, "id")?;
        if !id.is_exact_instance_of::<PyInt>() || !id.eq(1)? {
            return Err(bad("speech provider response binding differs"));
        }
        if val(msg, "type")? == "result" {
            if self.ack || !flag(msg, "success")? {
                return Err(bad("speech provider rejected the run"));
            }
            self.ack = true;
            return Ok(("ack".into(), none(py)));
        }
        let event = field(msg, "event")?;
        if val(msg, "type")? != "event" || !event.is_instance_of::<PyDict>() {
            return Err(bad("speech provider sent an invalid event"));
        }
        let kind = val(&event, "type")?;
        if kind == "ack" {
            return Err(bad("speech provider sent an invalid event"));
        }
        let mut data = field(&event, "data")?;
        if !event.contains("data")? || (kind == "run-end" && data.is_none()) {
            data = PyDict::new(py).into_any()
        }
        if !data.is_instance_of::<PyDict>() {
            return Err(bad("speech provider sent invalid event data"));
        }
        Ok((kind, data))
    }
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<HaSpeechRun>()?;
    exports!(m, ha_speech_path)
}
