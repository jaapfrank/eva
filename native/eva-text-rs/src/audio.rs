//! Use the same Wyoming transport on the appliance, developer builds and the edge.
//! Each PyO3 decoder owns a single connection and returns owned Python bytes.
#[path = "../../eva-native-rs/src/wyoming.rs"]
pub(crate) mod wyoming;

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyInt};

#[pyclass(module = "eva_text_rs")]
#[derive(Default)]
struct WyomingDecoder {
    state: Option<wyoming::Decoder>,
}

#[pymethods]
impl WyomingDecoder {
    #[new]
    fn new() -> Self {
        Self {
            state: Some(wyoming::Decoder::default()),
        }
    }

    fn close(&mut self) {
        self.state = None;
    }

    fn feed<'py>(
        &mut self,
        py: Python<'py>,
        packet: &[u8],
    ) -> PyResult<(usize, i32, Bound<'py, PyBytes>, String)> {
        if !(1..=65536).contains(&packet.len()) {
            return Err(PyValueError::new_err("invalid Wyoming input"));
        }
        // Restore the state only after success. No packet may revive a malformed turn.
        let mut state = self
            .state
            .take()
            .ok_or_else(|| PyValueError::new_err("closed Wyoming stream"))?;
        let mut used = 0;
        let action = py
            .detach(|| state.feed(packet, &mut used))
            .ok_or_else(|| PyValueError::new_err("invalid Wyoming stream"))?;
        let mut language = String::new();
        let pcm = if action == 2 {
            language = std::mem::take(&mut state.language);
            if language.is_empty() {
                language.push_str("nl");
            }
            PyBytes::new(py, &std::mem::take(&mut state.ready))
        } else {
            PyBytes::new(py, &[])
        };
        self.state = Some(state);
        Ok((used, action, pcm, language))
    }
}

fn audio_format_error() -> PyErr {
    PyValueError::new_err("unsupported Wyoming audio format")
}

fn integer(arg: &Bound<'_, PyAny>) -> PyResult<u32> {
    if !arg.is_exact_instance_of::<PyInt>() {
        return Err(audio_format_error());
    }
    arg.extract().map_err(|_| audio_format_error())
}

#[pyfunction]
fn pcm_normalize<'py>(
    py: Python<'py>,
    pcm: &Bound<'py, PyBytes>,
    rate: &Bound<'_, PyAny>,
    width: &Bound<'_, PyAny>,
    channels: &Bound<'_, PyAny>,
) -> PyResult<Bound<'py, PyBytes>> {
    let (rate, width, channels) = (integer(rate)?, integer(width)?, integer(channels)?);
    let raw = pcm.as_bytes();
    if !(8000..=192000).contains(&rate)
        || !matches!(width, 1 | 2 | 4)
        || !(1..=8).contains(&channels)
    {
        return Err(audio_format_error());
    }
    if raw.len() > (45 * rate * width * channels) as usize {
        return Err(PyValueError::new_err("Wyoming turn exceeds 45 seconds"));
    }
    // A turn just decoded by Wyoming already has the requested format.
    if (rate, width, channels) == (16000, 2, 1) && raw.len() % 2 == 0 {
        return Ok(pcm.clone());
    }
    let bytes = py
        .detach(|| wyoming::normalize(raw, rate, width, channels))
        .ok_or_else(audio_format_error)?;
    Ok(PyBytes::new(py, &bytes))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("WYOMING_VERSION", 1)?;
    m.add("SPEECH_PCM_VERSION", 1)?;
    m.add_function(wrap_pyfunction!(pcm_peak, m)?)?;
    m.add_function(wrap_pyfunction!(pcm_task_chunk, m)?)?;
    m.add_function(wrap_pyfunction!(pcm_wake, m)?)?;
    m.add_function(wrap_pyfunction!(pcm_edges, m)?)?;
    m.add_function(wrap_pyfunction!(pcm_level, m)?)?;
    m.add_function(wrap_pyfunction!(pcm_floats, m)?)?;
    m.add_function(wrap_pyfunction!(pcm_cadence, m)?)?;
    m.add_class::<PcmPacketizer>()?;
    m.add_class::<DisplaySpeechWindow>()?;
    m.add_class::<WyomingDecoder>()?;
    m.add_function(wrap_pyfunction!(pcm_normalize, m)?)
}

#[path = "../../eva-native-rs/src/speech_pcm.rs"]
mod speech_pcm;
use pyo3::types::PyByteArray;
type Bytes<'py> = Bound<'py, PyBytes>;

// The local recognizer only needs the length of the final quiet suffix.
// Earlier frames cannot affect it once the first voiced frame is reached.
#[pyfunction]
fn pcm_task_chunk<'p>(py: Python<'p>, encoded: &str, offset: usize) -> PyResult<(Bytes<'p>, usize)> {
    use base64::{engine::general_purpose::STANDARD, Engine};
    const FRAME: usize = 640;
    if encoded.is_empty() || encoded.len() > 170668 || offset > 64000 || offset % 320 != 0 {
        return Err(audio_format_error());
    }
    let raw = STANDARD.decode(encoded).map_err(|_| audio_format_error())?;
    if raw.is_empty() || raw.len() % FRAME != 0 || offset + raw.len() / 2 > 64000 {
        return Err(audio_format_error());
    }
    let quiet = raw.rchunks_exact(FRAME).take_while(|frame| {
        let energy: i64 = frame.chunks_exact(2)
            .map(|pair| i64::from(i16::from_le_bytes([pair[0], pair[1]])).pow(2)).sum();
        energy <= 33 * 33 * 320
    }).count() * 320;
    Ok((PyBytes::new(py, &raw), quiet))
}

#[pyfunction]
pub(super) fn pcm_peak(py: Python<'_>, raw: &[u8]) -> u16 {
    py.detach(|| speech_pcm::peak(raw))
}

#[pyfunction]
fn pcm_wake<'p>(py: Python<'p>, raw: &Bytes<'p>) -> PyResult<(Bytes<'p>, u16)> {
    let pcm = raw.as_bytes();
    if pcm.len() < 4 {
        return Ok((raw.clone(), 0));
    }
    let peak = py.detach(|| speech_pcm::peak(pcm));
    let Some(factor) = speech_pcm::wake_factor(peak) else {
        return Ok((raw.clone(), peak));
    };
    let adjusted = PyBytes::new_with(py, pcm.len() & !1, |out| {
        py.detach(|| speech_pcm::apply_wake(pcm, out, factor));
        Ok(())
    })?;
    Ok((adjusted, peak))
}

#[pyfunction]
fn pcm_level<'p>(
    py: Python<'p>,
    raw: &Bytes<'p>,
    target: f64,
    upper: f64,
    lower: f64,
    ceiling: f64,
) -> PyResult<Bytes<'p>> {
    if ![target, upper, lower, ceiling]
        .into_iter()
        .all(|v| v.is_finite() && v >= 0.)
    {
        return Err(PyValueError::new_err("invalid loudness bounds"));
    }
    let pcm = raw.as_bytes();
    let Some(factor) = py.detach(|| speech_pcm::gain(pcm, target, upper, lower, ceiling)) else {
        return Ok(raw.clone());
    };
    PyBytes::new_with(py, pcm.len() & !1, |out| {
        py.detach(|| speech_pcm::apply_gain(pcm, out, factor));
        Ok(())
    })
}

#[pyfunction]
fn pcm_edges<'p>(py: Python<'p>, raw: &Bytes<'p>) -> Bytes<'p> {
    let pcm = raw.as_bytes();
    if pcm.len() <= 8000 || pcm.len() % 2 != 0 {
        return raw.clone();
    }
    let (a, b) = py.detach(|| speech_pcm::edges(pcm));
    if (a, b) == (0, pcm.len()) {
        raw.clone()
    } else {
        PyBytes::new(py, &pcm[a..b])
    }
}

/// Allocate the consumer's writable, native-endian float buffer once. No
/// Python lists or caller-supplied pointer crosses the audio boundary.
#[pyfunction]
fn pcm_floats<'p>(
    py: Python<'p>,
    pcm: &[u8],
    whisper: bool,
    detector: bool,
    margin: usize,
) -> PyResult<(Bound<'p, PyByteArray>, i32)> {
    if pcm.len() % 2 != 0 || !matches!(margin, 0 | 2560) || (margin > 0 && (!detector || whisper)) {
        return Err(PyValueError::new_err("invalid sample buffer"));
    }
    let size = (pcm.len() / 2 + margin * 2)
        .checked_mul(4)
        .ok_or_else(audio_format_error)?;
    let mut status = 0;
    let out = PyByteArray::new_with(py, size, |data| {
        // SAFETY: this unique initialized slice has not escaped to Python.
        // Every bit pattern is a valid f32. Require alignment and full extent.
        let (head, buf, tail) = unsafe { data.align_to_mut::<f32>() };
        if !head.is_empty() || !tail.is_empty() {
            return Err(audio_format_error());
        }
        status = py.detach(|| {
            if whisper {
                i32::from(speech_pcm::whisper(pcm, buf))
            } else {
                i32::from(speech_pcm::prepare(pcm, detector, margin, buf))
            }
        });
        Ok(())
    })?;
    Ok((out, status))
}

#[pyfunction]
fn pcm_cadence<'p>(
    py: Python<'p>,
    raw: &Bytes<'p>,
    limit: u64,
    state: (u64, u64, u64, u64),
) -> Option<(Bytes<'p>, (u64, u64, u64, u64))> {
    let pcm = raw.as_bytes();
    if pcm.len() % 2 != 0 {
        return None;
    }
    let mut counters = [state.0, state.1, state.2, state.3];
    let (mut output, used) = py.detach(|| {
        let mut output = vec![0; pcm.len()];
        let used = speech_pcm::cadence(pcm, limit, &mut counters, &mut output);
        (output, used)
    });
    let count = usize::try_from(used).ok()?;
    output.truncate(count);
    let result = if count == pcm.len() {
        raw.clone()
    } else {
        PyBytes::new(py, &output)
    };
    Some((result, counters.into()))
}

/// Packetize mono s16le without retaining the full resampled frame. A native
/// microphone accepts complete frames only; display playback also sends EOF.
#[pyclass(module = "eva_text_rs")]
struct PcmPacketizer {
    width: usize,
    pending: Vec<u8>,
}

#[pymethods]
impl PcmPacketizer {
    #[new]
    fn new(samples: usize) -> PyResult<Self> {
        let width = samples
            .checked_mul(2)
            .filter(|n| *n > 0)
            .ok_or_else(|| PyValueError::new_err("Invalid PCM packet size"))?;
        Ok(Self {
            width,
            pending: Vec::new(),
        })
    }

    fn push<'py>(&mut self, py: Python<'py>, mut raw: &[u8]) -> Vec<Bytes<'py>> {
        let mut packets = Vec::new();
        if !self.pending.is_empty() {
            let count = (self.width - self.pending.len()).min(raw.len());
            self.pending.extend_from_slice(&raw[..count]);
            raw = &raw[count..];
            if self.pending.len() == self.width {
                packets.push(PyBytes::new(py, &self.pending));
                self.pending.clear();
            }
        }
        let chunks = raw.chunks_exact(self.width);
        self.pending.extend_from_slice(chunks.remainder());
        packets.extend(chunks.map(|chunk| PyBytes::new(py, chunk)));
        packets
    }

    fn finish<'py>(&mut self, py: Python<'py>) -> Vec<Bytes<'py>> {
        if self.pending.is_empty() {
            return Vec::new();
        }
        let tail = PyBytes::new(py, &self.pending);
        self.pending.clear();
        vec![tail]
    }
}

/// Both buffered WAV and streamed display output finish after 320 ms of
/// verified silence. The control event may precede the very first RTP word.
#[pyclass(module = "eva_text_rs")]
#[derive(Default)]
struct DisplaySpeechWindow {
    frames: usize,
    first: Option<usize>,
    last: Option<usize>,
    tail: usize,
}

#[pymethods]
impl DisplaySpeechWindow {
    #[new]
    fn new() -> Self {
        Self::default()
    }

    fn observe(&mut self, pcm: &[u8], ended: bool) -> (Option<usize>, Option<usize>, bool, bool) {
        let peak = speech_pcm::peak(pcm);
        if peak > 14 {
            self.first.get_or_insert(self.frames);
            self.last = Some(self.frames);
            self.tail = 0;
        } else if self.first.is_some() && ended {
            self.tail += pcm.len() / 2;
        }
        self.frames += 1;
        (self.first, self.last, self.tail >= 7680, peak != 0)
    }
}
