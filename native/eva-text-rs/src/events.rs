//! Validate raw provider events before their bytes reach the SDK. No model
//! text, tool arguments, item IDs or upstream error strings enter the counters.
use memchr::memchr2;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use serde::Deserialize;
use serde_json::{value::RawValue, Value};
use sha2::{Digest, Sha256};
use std::collections::HashMap;

// Skip the potentially very large response.output and delta values. Only
// terminal usage and, on failure, the single error frame cross back to Python.
#[derive(Deserialize)]
struct Event<'a> {
    #[serde(default, rename = "type")]
    kind: Value,
    #[serde(borrow)]
    item: Option<&'a RawValue>,
    #[serde(borrow)]
    response: Option<&'a RawValue>,
}

#[derive(Deserialize)]
struct Completion<'a> {
    status: String,
    #[serde(borrow)]
    error: Option<&'a RawValue>,
    #[serde(borrow)]
    usage: &'a RawValue,
}

#[derive(Deserialize)]
struct Item {
    #[serde(default, rename = "type")]
    kind: Value,
    #[serde(default)]
    id: Value,
    #[serde(default)]
    phase: Value,
}

#[derive(Default)]
struct State {
    counts: [u64; 5],
    phases: HashMap<[u8; 32], u8>,
    completed: bool,
    failed: bool,
}

enum Receipt {
    Usage(Vec<u8>),
    Failure(Vec<u8>),
}

impl State {
    fn message(&mut self, item: &str) -> Result<(), ()> {
        if !item.starts_with('{') {
            return Ok(());
        }
        let item: Item = serde_json::from_str(item).map_err(|_| ())?;
        if item.kind != "message" {
            return Ok(());
        }
        let id = item
            .id
            .as_str()
            .filter(|s| (1..=256).contains(&s.len()))
            .ok_or(())?;
        let phase = match item.phase {
            Value::Null => 0,
            Value::String(ref s) if s == "commentary" => 1,
            Value::String(ref s) if s == "final_answer" => 2,
            _ => return Err(()),
        };
        let key: [u8; 32] = Sha256::digest(id.as_bytes()).into();
        if let Some(old) = self.phases.get(&key) {
            if *old != phase {
                return Err(());
            }
        } else {
            if self.phases.len() >= 1024 {
                return Err(());
            }
            self.phases.insert(key, phase);
        }
        Ok(())
    }

    fn line(&mut self, raw: &[u8]) -> Result<Option<Receipt>, ()> {
        let Some(payload) = raw.strip_prefix(b"data:") else {
            return Ok(None);
        };
        let payload = payload.strip_prefix(b" ").unwrap_or(payload);
        let payload = std::str::from_utf8(payload)
            .map_err(|_| ())?
            .trim_end_matches('\r');
        if payload == "[DONE]" {
            return Ok(None);
        }
        if self.completed || !payload.trim_start().starts_with('{') {
            return Err(());
        }
        let event: Event<'_> = serde_json::from_str(payload).map_err(|_| ())?;
        self.counts[0] += 1;
        match event.kind.as_str().unwrap_or("") {
            "response.output_text.delta" => self.counts[1] += 1,
            "response.function_call_arguments.delta" => self.counts[2] += 1,
            "response.reasoning_text.delta" | "response.reasoning_summary_text.delta" => {
                self.counts[3] += 1
            }
            "response.output_item.added" => {
                if let Some(item) = event.item {
                    self.message(item.get())?;
                }
            }
            "error" | "response.failed" | "response.incomplete" | "response.cancelled" => {
                self.failed = true;
                return Ok(Some(Receipt::Failure(payload.as_bytes().to_vec())));
            }
            "response.completed" => {
                self.counts[4] += 1;
                let response = event.response.ok_or(())?.get();
                if !response.starts_with('{') {
                    return Err(());
                }
                let done: Completion<'_> = serde_json::from_str(response).map_err(|_| ())?;
                if done.status != "completed"
                    || done.error.is_some()
                    || !done.usage.get().starts_with('{')
                {
                    return Err(());
                }
                self.completed = true;
                return Ok(Some(Receipt::Usage(done.usage.get().as_bytes().to_vec())));
            }
            _ => {}
        }
        Ok(None)
    }
}

#[pyclass(module = "eva_text_rs")]
#[derive(Default)]
pub struct ProviderStream {
    state: State,
    pending: Vec<u8>,
}

impl ProviderStream {
    fn consume(&mut self, mut chunk: &[u8], final_chunk: bool) -> Result<Option<Receipt>, ()> {
        if self.state.failed {
            return Err(());
        }
        let mut result = None;
        while !chunk.is_empty() || (final_chunk && !self.pending.is_empty()) {
            let at = match memchr2(b'\r', b'\n', chunk) {
                Some(at) => at,
                None if final_chunk => chunk.len(),
                None => {
                    self.pending.extend_from_slice(chunk);
                    break;
                }
            };
            // Only fragmented lines are copied. Move the allocation out before
            // parsing so even a malformed terminal line releases its buffer.
            let line = if self.pending.is_empty() {
                self.state.line(&chunk[..at])?
            } else {
                let mut joined = std::mem::take(&mut self.pending);
                joined.extend_from_slice(&chunk[..at]);
                self.state.line(&joined)?
            };
            if let Some(receipt) = line {
                result = Some(receipt);
                if self.state.failed {
                    break;
                }
            }
            if at == chunk.len() {
                break;
            }
            chunk = &chunk[at + 1..];
        }
        Ok(result)
    }
}

#[pymethods]
impl ProviderStream {
    #[new]
    fn new() -> Self {
        Self::default()
    }

    fn counts(&self) -> [u64; 5] {
        self.state.counts
    }

    fn feed<'py>(
        &mut self,
        py: Python<'py>,
        chunk: &[u8],
        final_chunk: bool,
    ) -> PyResult<Option<(bool, Bound<'py, PyBytes>)>> {
        let parsed = py.detach(|| self.consume(chunk, final_chunk));
        match parsed {
            Ok(None) => Ok(None),
            Ok(Some(Receipt::Usage(data))) => Ok(Some((true, PyBytes::new(py, &data)))),
            Ok(Some(Receipt::Failure(data))) => Ok(Some((false, PyBytes::new(py, &data)))),
            Err(()) => {
                self.state.failed = true;
                Err(PyValueError::new_err("invalid provider stream"))
            }
        }
    }
}
