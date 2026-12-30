//! Validate and encode the JSON subset without a second, full Python Unicode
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
    check_only: bool,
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
        if self.check_only {
            Some(())
        } else {
            self.write_all(value).ok()
        }
    }

    fn string(&mut self, text: &Bound<'_, PyString>) -> Option<()> {
        let s = text.to_str().ok()?;
        if s.is_ascii() {
            if s.as_bytes().contains(&0) {
                return None;
            }
        } else if !allowed(s) || !unicode_normalization::is_nfc(s) {
            return None;
        }
        if self.check_only {
            Some(())
        } else {
            serde_json::to_writer(self, s).ok()
        }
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
            let n = value.extract::<i64>().ok()?;
            if n.unsigned_abs() > 9_007_199_254_740_991 {
                return None;
            }
            return if self.check_only {
                Some(())
            } else {
                serde_json::to_writer(self, &n).ok()
            };
        }
        if let Ok(items) = obj.cast_exact::<PyList>() {
            if items.len() > 1024 {
                return None;
            }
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
        if items.len() > 1024 {
            return None;
        }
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

// The same traversal validates, measures or emits. Unsupported input returns
// no partial result. Python supplies the precise error or subclass semantics.
// The guard bounds recursion even for direct callers.
#[pyfunction]
pub fn encode_validated<'py>(
    py: Python<'py>,
    value: &Bound<'py, PyAny>,
    limit: usize,
    depth: usize,
) -> Option<Bound<'py, PyBytes>> {
    encoded_bytes(value, limit, depth).map(|data| PyBytes::new(py, &data))
}

pub(super) fn encoded_bytes(value: &Bound<'_, PyAny>, limit: usize, depth: usize) -> Option<Vec<u8>> {
    let mut output = Output {
        data: Some(Vec::new()),
        count: 0,
        limit,
        depth_limit: depth.min(64),
        check_only: false,
    };
    output.value(value, 0)?;
    output.data
}

#[pyfunction]
pub fn model_fits(value: &Bound<'_, PyAny>, limit: usize, depth: usize) -> bool {
    validated_size(value, limit, depth).is_some()
}

#[pyfunction]
pub fn valid_json_tree(value: &Bound<'_, PyAny>) -> bool {
    Output {
        data: None,
        count: 0,
        limit: 0,
        depth_limit: 64,
        check_only: true,
    }
    .value(value, 0)
    .is_some()
}

// This scalar helper checks only the fixed set of
// forbidden scalar values. Surrogates fail UTF-8 conversion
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
        check_only: false,
    };
    output.value(value, 0)?;
    Some(output.count)
}
