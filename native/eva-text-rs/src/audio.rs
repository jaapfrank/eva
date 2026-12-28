//! Use the same Wyoming transport on the appliance, developer builds and the edge.
//! Each PyO3 decoder owns a single connection and returns owned Python bytes.
#[path = "../../eva-native-rs/src/wyoming.rs"]
mod wyoming;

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
    m.add_class::<WyomingDecoder>()?;
    m.add_function(wrap_pyfunction!(pcm_normalize, m)?)
}
