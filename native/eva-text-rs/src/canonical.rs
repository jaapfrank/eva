//! Encode the validated JSON subset without a second, full Python Unicode
//! string. Count-only mode is used after a contract model has been validated.
//! Return None for subclasses, nonstandard model output and unsupported values:
//! their Python serialization behavior belongs to the reference implementation.
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyBytes, PyDict, PyInt, PyList, PyString};
use std::io::{self, Write};

struct Output {
    data: Option<Vec<u8>>,
    count: usize,
    limit: usize,
    depth_limit: usize,
}

impl Write for Output {
    fn write(&mut self, data: &[u8]) -> io::Result<usize> {
        if data.len() > self.limit - self.count {
            return Err(io::Error::other("size limit"));
        }
        if let Some(buf) = &mut self.data {
            buf.extend_from_slice(data);
        }
        self.count += data.len();
        Ok(data.len())
    }
    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

impl Output {
    fn raw(&mut self, value: &[u8]) -> Option<()> {
        self.write_all(value).ok()
    }

    fn string(&mut self, text: &Bound<'_, PyString>) -> Option<()> {
        let s = text.to_str().ok()?;
        serde_json::to_writer(self, s).ok()
    }

    fn value(&mut self, obj: &Bound<'_, PyAny>, depth: usize) -> Option<()> {
        if depth > self.depth_limit {
            return None;
        }
        if obj.is_none() {
            return self.raw(b"null");
        }
        if let Ok(value) = obj.cast_exact::<PyBool>() {
            return self.raw(if value.is_true() { b"true" } else { b"false" });
        }
        if let Ok(value) = obj.cast_exact::<PyString>() {
            return self.string(value);
        }
        if let Ok(value) = obj.cast_exact::<PyInt>() {
            return serde_json::to_writer(self, &value.extract::<i64>().ok()?).ok();
        }
        if let Ok(items) = obj.cast_exact::<PyList>() {
            self.raw(b"[")?;
            for (i, item) in items.iter().enumerate() {
                if i > 0 {
                    self.raw(b",")?;
                }
                self.value(&item, depth + 1)?;
            }
            return self.raw(b"]");
        }
        let items = obj.cast_exact::<PyDict>().ok()?;
        self.raw(b"{")?;
        if self.data.is_none() {
            // Key order cannot change the UTF-8 length.
            for (i, (key, value)) in items.iter().enumerate() {
                if i > 0 {
                    self.raw(b",")?;
                }
                self.string(key.cast_exact::<PyString>().ok()?)?;
                self.raw(b":")?;
                self.value(&value, depth + 1)?;
            }
        } else {
            let mut rows = Vec::with_capacity(items.len());
            for (key, value) in items.iter() {
                let key = key.cast_into_exact::<PyString>().ok()?;
                key.to_str().ok()?;
                rows.push((key, value));
            }
            // UTF-8 lexicographic order equals Unicode code point order.
            rows.sort_unstable_by(|a, b| a.0.to_str().unwrap().cmp(b.0.to_str().unwrap()));
            for (i, (key, value)) in rows.iter().enumerate() {
                if i > 0 {
                    self.raw(b",")?;
                }
                self.string(key)?;
                self.raw(b":")?;
                self.value(value, depth + 1)?;
            }
        }
        self.raw(b"}")
    }
}

// Validation remains in eva.contracts. Limits are passed from the contract;
// an unsupported object falls back to the original encoder, never to a
// partially encoded value. The guard bounds recursion even for direct callers.
#[pyfunction]
pub fn encode_validated<'py>(
    py: Python<'py>,
    value: &Bound<'py, PyAny>,
    limit: usize,
    depth: usize,
) -> Option<Bound<'py, PyBytes>> {
    let mut output = Output {
        data: Some(Vec::new()),
        count: 0,
        limit,
        depth_limit: depth.min(64),
    };
    output.value(value, 0)?;
    Some(PyBytes::new(py, output.data.as_deref()?))
}

#[pyfunction]
pub fn model_fits(value: &Bound<'_, PyAny>, limit: usize, depth: usize) -> bool {
    let mut output = Output {
        data: None,
        count: 0,
        limit,
        depth_limit: depth.min(64),
    };
    output.value(value, 0).is_some()
}

// Keep Python's version of the Unicode NFC tables. Only the fixed set of
// forbidden scalar values is checked here. Surrogates fail UTF-8 conversion
// and are diagnosed by the original validator.
#[pyfunction]
pub fn permitted_scalars(value: &Bound<'_, PyString>) -> bool {
    value.to_str().is_ok_and(allowed)
}

pub(super) fn allowed(s: &str) -> bool {
    s.chars().all(|c| {
        let n = c as u32;
        n != 0 && !(0xfdd0..=0xfdef).contains(&n) && (n & 0xffff) < 0xfffe
    })
}

/// Exact wire length without allocating a second copy of the complete payload.
/// The caller keeps validation and the canonical encoder's error behavior.
#[pyfunction]
pub fn validated_size(value: &Bound<'_, PyAny>, limit: usize, depth: usize) -> Option<usize> {
    let mut output = Output {
        data: None,
        count: 0,
        limit,
        depth_limit: depth.min(64),
    };
    output.value(value, 0)?;
    Some(output.count)
}
