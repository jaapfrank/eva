//! Closed Content-Length frames. Parse directly from the original stdout slice.
//! Pydantic remains responsible for model validation and the canonical reference
//! reader supplies exact diagnostics for unsupported or malformed JSON.
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict};

use crate::{canonical::encoded_bytes, reader::decode_slice};

const HEADER: &[u8] = b"Content-Length: ";
const SEPARATOR: &[u8] = b"\r\n\r\n";
const BAD_HEADER: &str = "connector frame must have one exact Content-Length header";

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(connector_rpc_encode, m)?)?;
    m.add_function(wrap_pyfunction!(connector_rpc_decode, m)?)
}

#[pyfunction]
fn connector_rpc_encode<'p>(
    value: &Bound<'p, PyAny>,
    limit: usize,
    depth: usize,
) -> PyResult<Option<Bound<'p, PyBytes>>> {
    let Some(body) = encoded_bytes(value, limit, depth) else {
        return Ok(None);
    };
    let header = format!("Content-Length: {}\r\n\r\n", body.len());
    PyBytes::new_with(value.py(), header.len() + body.len(), |frame| {
        let (prefix, content) = frame.split_at_mut(header.len());
        prefix.copy_from_slice(header.as_bytes());
        content.copy_from_slice(&body);
        Ok(())
    })
    .map(Some)
}

fn bounds(stream: &[u8], offset: usize, limit: usize) -> PyResult<(usize, usize)> {
    let incomplete = || PyValueError::new_err("incomplete connector Content-Length header");
    let remaining = stream.get(offset..).ok_or_else(incomplete)?;
    let marker = memchr::memmem::find(remaining, SEPARATOR).ok_or_else(incomplete)?;
    let digits = remaining[..marker]
        .strip_prefix(HEADER)
        .filter(|s| (1..=7).contains(&s.len()) && s[0] != b'0' && s.iter().all(u8::is_ascii_digit))
        .ok_or_else(|| PyValueError::new_err(BAD_HEADER))?;
    let size = digits
        .iter()
        .fold(0usize, |n, digit| n * 10 + usize::from(*digit - b'0'));
    if size > limit {
        return Err(PyValueError::new_err(
            "connector RPC body exceeds the 1 MiB frame budget",
        ));
    }
    let start = offset + marker + SEPARATOR.len();
    if size > stream.len() - start {
        return Err(PyValueError::new_err("incomplete connector RPC body"));
    }
    Ok((start, start + size))
}

#[pyfunction]
fn connector_rpc_decode<'p>(
    stream: &Bound<'p, PyBytes>,
    offset: usize,
    limit: usize,
    normalize: &Bound<'p, PyAny>,
    depth: u32,
    collection: usize,
    max_int: i64,
) -> PyResult<(Option<Bound<'p, PyDict>>, usize, usize)> {
    let bytes = stream.as_bytes();
    let (start, end) = bounds(bytes, offset, limit)?;
    let body = &bytes[start..end];
    let payload = decode_slice(body, normalize, depth, collection, max_int).filter(|value| {
        encoded_bytes(value.as_any(), body.len(), depth as usize).as_deref() == Some(body)
    });
    Ok((payload, start, end))
}
