//! Request-local, lossless indexing of verified receipt values. The model
//! adapter owns scope, proof validation and the canonical JSON codec. Drop all
//! retained bytes with the request, independent of Python's cyclic GC.
use crate::Obj;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList, PyString};
use std::collections::{hash_map::Entry, HashMap};

type Dict<'py> = Bound<'py, PyDict>;
const REF: &str = "model_view_reference";
const CALL: &str = "model_view_call_id";
const ENCODING: &str = "model_view_encoding";

// Parent lists and objects can contain a whole document at every level.
// Keep the existing request object for those. Re-encode on an actual digest
// hit to prove byte equality. Only string leaves need a cached escaped form.
enum Content {
    Container(Py<PyAny>),
    String(Py<PyBytes>),
}

struct Literal {
    content: Content,
    reference: Py<PyDict>,
}

#[pyclass(module = "eva_dialogue_rs")]
pub(crate) struct ReceiptIndex {
    canonical: Py<PyAny>,
    sha256: Py<PyAny>,
    literals: HashMap<String, Literal>,
    smallest: usize,
    strings: Vec<String>,
    slices: Py<PyDict>,
}

fn indexable(value: &Obj<'_>) -> bool {
    value.is_instance_of::<PyDict>()
        || value.is_instance_of::<PyList>()
        || value.is_instance_of::<PyString>()
}

fn child(path: &str, key: &Obj<'_>) -> PyResult<String> {
    let name = key
        .extract::<String>()?
        .replace('~', "~0")
        .replace('/', "~1");
    Ok(format!("{path}/{name}"))
}

// Guard the extension boundary even when called directly with cyclic input.
// The canonical contract itself already limits nesting to 64.
fn bounded(depth: usize) -> PyResult<()> {
    if depth > 128 {
        return Err(PyValueError::new_err(
            "maximum receipt nesting depth exceeded",
        ));
    }
    Ok(())
}

fn anchors(value: &Obj<'_>, out: &mut Vec<String>, depth: usize) -> PyResult<()> {
    bounded(depth)?;
    if let Ok(fields) = value.cast::<PyDict>() {
        if fields.contains(REF)? && !fields.contains(CALL)? {
            let item = value.get_item(REF)?;
            if item.is_instance_of::<PyString>() {
                let pointer = item.extract::<String>()?;
                if pointer.starts_with('/') {
                    out.push(pointer);
                }
            }
        } else {
            for (_, item) in fields.iter() {
                anchors(&item, out, depth + 1)?;
            }
        }
    } else if let Ok(items) = value.cast::<PyList>() {
        for item in items.iter() {
            anchors(&item, out, depth + 1)?;
        }
    }
    Ok(())
}

fn encloses(parent: &str, path: &str) -> bool {
    path.strip_prefix(parent)
        .is_some_and(|tail| tail.is_empty() || tail.starts_with('/'))
}

struct Source<'a> {
    call: &'a str,
    sha: &'a str,
    slices: bool,
}

enum Render<'a> {
    Exact(&'a [String]),
    Slice,
    Escaped,
}

#[pymethods]
impl ReceiptIndex {
    #[new]
    pub(crate) fn new(py: Python<'_>, canonical: Py<PyAny>, sha256: Py<PyAny>) -> Self {
        Self {
            canonical,
            sha256,
            literals: HashMap::new(),
            smallest: usize::MAX,
            strings: Vec::new(),
            slices: PyDict::new(py).unbind(),
        }
    }

    pub(crate) fn retain(
        &mut self,
        value: &Obj<'_>,
        path: &str,
        call_id: &str,
        receipt_sha: &str,
        slice_source: bool,
    ) -> PyResult<bool> {
        self.record(
            value,
            path,
            &Source {
                call: call_id,
                sha: receipt_sha,
                slices: slice_source,
            },
            0,
        )
    }

    pub(crate) fn compress<'py>(&self, local: &Dict<'py>) -> PyResult<Dict<'py>> {
        let mut protected = Vec::new();
        anchors(local.as_any(), &mut protected, 0)?;
        let out = PyDict::new(local.py());
        // Always preserve the outer status, scope and authority fields.
        for (key, value) in local.iter() {
            let rendered = self.render(&value, &child("", &key)?, &Render::Exact(&protected), 1)?;
            out.set_item(key, rendered)?;
        }
        Ok(out)
    }

    pub(crate) fn literal_slice_view<'py>(&self, value: &Obj<'py>) -> PyResult<Obj<'py>> {
        self.render(value, "", &Render::Slice, 0)
    }

    pub(crate) fn encoded_string_view<'py>(&self, value: &Obj<'py>) -> PyResult<Obj<'py>> {
        self.render(value, "", &Render::Escaped, 0)
    }
}

impl ReceiptIndex {
    /// Fork just the exact index. The prefix owns immutable source objects,
    /// so the fork needs references and no additional JSON or string copies.
    pub(crate) fn exact_snapshot(&self, py: Python<'_>) -> Self {
        let mut other = Self::new(py, self.canonical.clone_ref(py), self.sha256.clone_ref(py));
        other.strings.clone_from(&self.strings);
        other.smallest = self.smallest;
        for (key, literal) in &self.literals {
            let content = match &literal.content {
                Content::Container(obj) => Content::Container(obj.clone_ref(py)),
                Content::String(text) => Content::String(text.clone_ref(py)),
            };
            other.literals.insert(
                key.clone(),
                Literal {
                    content,
                    reference: literal.reference.clone_ref(py),
                },
            );
        }
        other
    }

    pub(crate) fn encode<'py>(&self, value: &Obj<'py>) -> PyResult<Bound<'py, PyBytes>> {
        Ok(self
            .canonical
            .bind(value.py())
            .call1((value,))?
            .cast_into::<PyBytes>()?)
    }

    pub(crate) fn digest(&self, bytes: &Bound<'_, PyBytes>) -> PyResult<String> {
        self.sha256
            .bind(bytes.py())
            .call1((bytes,))?
            .call_method0("hexdigest")?
            .extract()
    }

    fn record(
        &mut self,
        value: &Obj<'_>,
        path: &str,
        source: &Source<'_>,
        depth: usize,
    ) -> PyResult<bool> {
        bounded(depth)?;
        let mut literal = true;
        if let Ok(fields) = value.cast::<PyDict>() {
            if fields.contains(REF)? {
                return Ok(false);
            }
            for (key, item) in fields.iter() {
                // Visit every sibling, even if an earlier child was a reference.
                literal &= self.record(&item, &child(path, &key)?, source, depth + 1)?;
            }
        } else if let Ok(items) = value.cast::<PyList>() {
            for (index, item) in items.iter().enumerate() {
                literal &= self.record(&item, &format!("{path}/{index}"), source, depth + 1)?;
            }
        }
        if !literal || path.is_empty() || !indexable(value) {
            return Ok(literal);
        }
        let encoded = self.encode(value)?;
        let digest = self.digest(&encoded)?;
        let py = value.py();
        let reference = PyDict::new(py);
        reference.set_item(CALL, source.call)?;
        reference.set_item(REF, path)?;
        reference.set_item("value_sha256", &digest)?;
        reference.set_item("source_receipt_sha256", source.sha)?;
        if self.encode(reference.as_any())?.as_bytes().len() < encoded.as_bytes().len() {
            let string = value.is_instance_of::<PyString>();
            if source.slices && string && !self.slices.bind(py).contains(&digest)? {
                self.slices
                    .bind(py)
                    .set_item(&digest, (value, &reference))?;
            }
            if let Entry::Vacant(slot) = self.literals.entry(digest) {
                self.smallest = self.smallest.min(encoded.as_bytes().len());
                let content = if string {
                    self.strings.push(slot.key().clone());
                    Content::String(encoded.unbind())
                } else {
                    Content::Container(value.clone().unbind())
                };
                slot.insert(Literal {
                    content,
                    reference: reference.unbind(),
                });
            }
        }
        Ok(true)
    }

    fn render<'py>(
        &self,
        value: &Obj<'py>,
        path: &str,
        mode: &Render<'_>,
        depth: usize,
    ) -> PyResult<Obj<'py>> {
        bounded(depth)?;
        let py = value.py();
        if let Render::Exact(protected) = mode {
            if protected
                .iter()
                .any(|a| encloses(a, path) || encloses(path, a))
            {
                return Ok(value.clone());
            }
        }
        if !matches!(mode, Render::Escaped) && indexable(value) {
            let bytes = self.encode(value)?;
            // The canonical codec validates every value. Shorter values cannot
            // match any retained bytes and need no hash or table lookup.
            let prior = if bytes.as_bytes().len() >= self.smallest {
                self.literals.get(&self.digest(&bytes)?)
            } else {
                None
            };
            if let Some(prior) = prior {
                // A digest only locates a candidate. Compare every byte, and
                // prefer an exact reference over partial string fragments.
                let equal = match &prior.content {
                    Content::String(text) => text.bind(py).as_bytes() == bytes.as_bytes(),
                    Content::Container(source) => {
                        self.encode(source.bind(py))?.as_bytes() == bytes.as_bytes()
                    }
                };
                if equal {
                    return Ok(if matches!(mode, Render::Slice) {
                        value.clone()
                    } else {
                        prior.reference.bind(py).clone().into_any()
                    });
                }
            }
        }
        if let Ok(fields) = value.cast::<PyDict>() {
            if fields.contains(REF)?
                || (!matches!(mode, Render::Exact(_)) && fields.contains(ENCODING)?)
            {
                return Ok(value.clone());
            }
            let out = PyDict::new(py);
            for (key, item) in fields.iter() {
                if matches!(mode, Render::Slice)
                    && !item.is_instance_of::<PyDict>()
                    && !item.is_instance_of::<PyList>()
                    && !key.eq("text")?
                {
                    out.set_item(key, item)?;
                } else {
                    let next = if matches!(mode, Render::Exact(_)) {
                        child(path, &key)?
                    } else {
                        String::new()
                    };
                    out.set_item(key, self.render(&item, &next, mode, depth + 1)?)?;
                }
            }
            return Ok(out.into_any());
        }
        if let Ok(items) = value.cast::<PyList>() {
            let out = PyList::empty(py);
            for (index, item) in items.iter().enumerate() {
                out.append(self.render(&item, &format!("{path}/{index}"), mode, depth + 1)?)?;
            }
            return Ok(out.into_any());
        }
        if value.is_instance_of::<PyString>() {
            match mode {
                Render::Slice => {
                    return crate::receipt_slices::literal_view(
                        value,
                        self.slices.bind(py),
                        self.canonical.bind(py),
                        self.sha256.bind(py),
                    )
                }
                Render::Escaped => return self.escaped(value),
                Render::Exact(_) => {}
            }
        }
        Ok(value.clone())
    }

    fn escaped<'py>(&self, value: &Obj<'py>) -> PyResult<Obj<'py>> {
        let py = value.py();
        // The canonical codec already escaped each string. Borrow just its
        // content instead of reparsing every retained JSON tree per field.
        let mut strings = Vec::new();
        for digest in &self.strings {
            let item = &self.literals[digest];
            let Content::String(encoded) = &item.content else {
                continue;
            };
            let encoded = encoded.bind(py).as_bytes();
            let text = std::str::from_utf8(encoded)
                .map_err(|_| PyValueError::new_err("invalid canonical string"))?;
            let escaped = text
                .strip_prefix('"')
                .and_then(|s| s.strip_suffix('"'))
                .ok_or_else(|| PyValueError::new_err("missing canonical string quotes"))?;
            if !escaped.is_empty() {
                strings.push((escaped.chars().count(), escaped, item.reference.bind(py)));
            }
        }
        // Stable ties retain the earliest observation, even for equal-length
        // strings with different UTF-8 byte lengths.
        strings.sort_by_key(|row| std::cmp::Reverse(row.0));
        enum Part<'a, 'py> {
            Text(&'a str),
            Reference(Dict<'py>),
        }
        let raw = value.extract::<pyo3::pybacked::PyBackedStr>()?;
        let mut parts = vec![Part::Text(&raw)];
        for (_, escaped, reference) in strings {
            if !raw.contains(escaped) {
                continue;
            }
            let replacement = reference.copy()?;
            replacement.set_item("model_view_fragment_encoding", "json_escape_content_v1")?;
            if self.encode(replacement.as_any())?.as_bytes().len() >= escaped.len() {
                continue;
            }
            let mut next = Vec::new();
            for part in parts {
                if let Part::Text(text) = part {
                    for (i, piece) in text.split(escaped).enumerate() {
                        if i > 0 {
                            next.push(Part::Reference(replacement.clone()));
                        }
                        if !piece.is_empty() {
                            next.push(Part::Text(piece));
                        }
                    }
                } else {
                    next.push(part);
                }
            }
            parts = next;
        }
        if !parts.iter().any(|p| matches!(p, Part::Reference(_))) {
            return Ok(value.clone());
        }
        let rendered = PyList::empty(py);
        for part in parts {
            match part {
                Part::Text(text) => rendered.append(text)?,
                Part::Reference(reference) => rendered.append(reference)?,
            }
        }
        let view = PyDict::new(py);
        view.set_item(ENCODING, "json_string_fragments_v1")?;
        view.set_item("parts", rendered)?;
        view.set_item(
            "string_sha256",
            self.digest(&PyBytes::new(py, raw.as_bytes()))?,
        )?;
        Ok(
            if self.encode(view.as_any())?.as_bytes().len() < self.encode(value)?.as_bytes().len() {
                view.into_any()
            } else {
                value.clone()
            },
        )
    }
}
