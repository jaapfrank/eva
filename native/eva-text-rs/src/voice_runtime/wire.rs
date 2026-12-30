//! Wyoming event framing for the optional upstream ASR and server replies.
//! The connection reader owns its deadline and byte budget. The native
//! streaming decoder still handles all incoming microphone data.
use super::*;
use pyo3::{
    exceptions::PyValueError,
    types::{PyBytes, PyInt},
};
use serde::Serialize;

const HEADER_LIMIT: usize = 65536;
const DATA_LIMIT: usize = 262144;
const PAYLOAD_LIMIT: usize = 4 * 1024 * 1024;

#[derive(Serialize)]
struct Header<'a> {
    #[serde(rename = "type")]
    kind: &'a str,
    version: &'a str,
    #[serde(skip_serializing_if = "Option::is_none")]
    data_length: Option<usize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    payload_length: Option<usize>,
}

#[pyfunction]
fn wyoming_frame<'p>(
    py: Python<'p>,
    kind: &str,
    version: &str,
    data: &[u8],
    payload: &[u8],
) -> PyResult<Bound<'p, PyBytes>> {
    let header = Header {
        kind,
        version,
        data_length: (!data.is_empty()).then_some(data.len()),
        payload_length: (!payload.is_empty()).then_some(payload.len()),
    };
    let wire = serde_json::to_vec(&header).map_err(|_| PyValueError::new_err("invalid Wyoming header"))?;
    PyBytes::new_with(py, wire.len() + 1 + data.len() + payload.len(), |frame| {
        let (prefix, body) = frame.split_at_mut(wire.len());
        prefix.copy_from_slice(&wire);
        body[0] = b'\n';
        body[1..1 + data.len()].copy_from_slice(data);
        body[1 + data.len()..].copy_from_slice(payload);
        Ok(())
    })
}

#[pyfunction]
fn wyoming_upload(send: &Bound<'_, PyAny>, version: &str, audio: &[u8], language: &str) -> PyResult<()> {
    let frame = |kind: &str, data: &[u8], payload: &[u8]| -> PyResult<()> {
        send.call1((wyoming_frame(send.py(), kind, version, data, payload)?,))?;
        Ok(())
    };
    let request = serde_json::to_vec(&serde_json::json!({"language":language}))
        .map_err(|_| PyValueError::new_err("invalid Wyoming language"))?;
    let format = br#"{"rate":16000,"width":2,"channels":1}"#;
    frame("transcribe", &request, &[])?;
    frame("audio-start", format, &[])?;
    for chunk in audio.chunks(16000) {
        frame("audio-chunk", format, chunk)?;
    }
    frame("audio-stop", &[], &[])
}

// Keep the host JSON decoder for arbitrary extension fields, including integers
// wider than u64. The pairs hook rejects duplicates at every level.
#[pyfunction]
fn wyoming_object<'p>(pairs: &Bound<'p, PyAny>) -> PyResult<Dict<'p>> {
    let out = PyDict::new(pairs.py());
    for pair in pairs.try_iter()? {
        let pair = pair?;
        out.set_item(pair.get_item(0)?, pair.get_item(1)?)?;
    }
    if out.len() != pairs.len()? {
        return Err(PyValueError::new_err("duplicate Wyoming field"));
    }
    Ok(out)
}

#[pyfunction]
fn wyoming_header<'p>(
    line: &Bound<'p, PyBytes>,
    max_payload: i64,
    decode: &Bound<'p, PyAny>,
) -> PyResult<(String, Dict<'p>, usize, usize)> {
    let raw = line.as_bytes();
    if raw.len() > HEADER_LIMIT || raw.last() != Some(&b'\n') {
        return Err(PyValueError::new_err("invalid Wyoming header length"));
    }
    let invalid = || PyValueError::new_err("invalid Wyoming event header");
    let header = decode.call1((line,))?.cast_into::<PyDict>().map_err(|_| invalid())?;
    let kind = text(&header, "type");
    if kind.len() > 128 || kind.trim().is_empty() || kind.chars().any(char::is_control) {
        return Err(invalid());
    }
    let length = |name: &str, limit: i64| -> PyResult<usize> {
        let value = match header.get_item(name)? {
            None => Some(0),
            Some(v) if v.is_exact_instance_of::<PyInt>() => v.extract::<i64>().ok(),
            _ => None,
        };
        value
            .filter(|v| (0..=limit).contains(v))
            .map(|v| v as usize)
            .ok_or_else(|| PyValueError::new_err(format!("Wyoming {name} out of bounds")))
    };
    let data_size = length("data_length", DATA_LIMIT as i64)?;
    let size = length("payload_length", max_payload.min(PAYLOAD_LIMIT as i64))?;
    let data = match field(&header, "data") {
        Some(v) => {
            v.cast_into::<PyDict>().map_err(|_| PyValueError::new_err("invalid Wyoming inline data"))?
        }
        None => PyDict::new(line.py()),
    };
    Ok((kind, data, data_size, size))
}

#[pyfunction]
fn wyoming_response(stream: &Bound<'_, PyAny>, decode: &Bound<'_, PyAny>) -> PyResult<Option<String>> {
    let mut budget = PAYLOAD_LIMIT;
    for _ in 0..256 {
        let line = stream.call_method1("readline", (HEADER_LIMIT + 1,))?.cast_into::<PyBytes>()?;
        let n = line.as_bytes().len();
        if n == 0 {
            return Ok(None);
        }
        let (kind, data, size, audio) = wyoming_header(&line, PAYLOAD_LIMIT as i64, decode)?;
        let Some(left) = budget.checked_sub(n + size + audio) else {
            return Ok(None);
        };
        budget = left;
        if size != 0 {
            let raw = stream.call_method1("read", (size,))?;
            if raw.len()? != size {
                return Ok(None);
            }
            let extra = decode.call1((raw,))?;
            if !extra.is_instance_of::<PyDict>() {
                return Ok(None);
            }
            data.call_method1("update", (extra,))?;
        }
        if audio != 0 && stream.call_method1("read", (audio,))?.len()? != audio {
            return Ok(None);
        }
        if kind == "transcript" {
            return Ok(field(&data, "text")
                .and_then(|v| v.extract::<String>().ok())
                .map(|s| s.trim().to_owned()));
        }
        if kind == "error" {
            return Ok(None);
        }
    }
    Ok(None)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(wyoming_frame, m)?)?;
    m.add_function(wrap_pyfunction!(wyoming_upload, m)?)?;
    m.add_function(wrap_pyfunction!(wyoming_header, m)?)?;
    m.add_function(wrap_pyfunction!(wyoming_object, m)?)?;
    m.add_function(wrap_pyfunction!(wyoming_response, m)?)?;
    Ok(())
}
