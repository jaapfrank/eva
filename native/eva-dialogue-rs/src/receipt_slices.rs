//! Locate exact visible overlaps in one request. Offsets in the wire format
//! count Unicode code points, including supplementary-plane characters. We
//! never index external receipts or keep a source alive between requests.
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedStr;

const SEED: usize = 64;
type Span = (usize, usize, usize);
// source index, mode, source start/end, target start/end
type Candidate = (usize, u8, usize, usize, usize, usize);

/// Search borrowed UTF-8 directly. Iterating over characters only for seed
/// boundaries and actual matches avoids quadratic window copies on long pages.
fn overlap(left: &str, right: &str) -> Span {
    let source_len = left.chars().count();
    let maximum = source_len.min(right.chars().count());
    let mut best = (0, 0, 0);
    if maximum < SEED {
        return best;
    }
    let mut tail = right.chars();
    let mut position = 0;
    while !tail.as_str().is_empty() {
        let before = tail.as_str();
        if tail.nth(SEED - 1).is_none() {
            break;
        }
        let pos = position;
        position += SEED;
        if best.1 <= pos && position <= best.1 + best.2 {
            continue;
        }
        let seed = &before[..before.len() - tail.as_str().len()];
        let prefix = &right[..right.len() - before.len()];
        let mut search = left;
        let mut offset = 0;
        while let Some(index) = search.find(seed) {
            let found = offset + search[..index].chars().count();
            if source_len - found + pos <= best.2 {
                break;
            }
            let start = left.len() - search.len() + index;
            let back = left[..start]
                .chars()
                .rev()
                .zip(prefix.chars().rev())
                .take_while(|(a, b)| a == b)
                .count();
            let forward = left[start + seed.len()..]
                .chars()
                .zip(tail.clone())
                .take_while(|(a, b)| a == b)
                .count();
            let size = back + SEED + forward;
            if size > best.2 {
                best = (found - back, pos - back, size);
                if size == maximum {
                    return best;
                }
            }
            // Advance one character, not the whole seed: matches may overlap.
            let mut next = left[start..].chars();
            next.next();
            search = next.as_str();
            offset = found + 1;
        }
    }
    best
}

/// JSON string content for ensure_ascii=False. Keep the start of each
/// original character so a partial escape can never form a valid reference.
struct Escaped {
    text: String,
    boundaries: Vec<usize>,
}

impl Escaped {
    fn new(raw: &str) -> Option<Self> {
        if !raw.bytes().any(|c| matches!(c, b'"' | b'\\' | 0..=31)) {
            return None;
        }
        let mut text = String::with_capacity(raw.len());
        let mut boundaries = Vec::with_capacity(raw.chars().count() + 1);
        let mut position = 0;
        for c in raw.chars() {
            boundaries.push(position);
            let before = text.len();
            match c {
                '"' | '\\' => text.extend(['\\', c]),
                '\u{8}' => text.push_str("\\b"),
                '\u{c}' => text.push_str("\\f"),
                '\n' => text.push_str("\\n"),
                '\r' => text.push_str("\\r"),
                '\t' => text.push_str("\\t"),
                '\0'..='\u{1f}' => {
                    let hex = b"0123456789abcdef";
                    text.extend([
                        '\\',
                        'u',
                        '0',
                        '0',
                        hex[c as usize >> 4] as char,
                        hex[c as usize & 15] as char,
                    ]);
                }
                _ => {
                    text.push(c);
                    position += 1;
                    continue;
                }
            }
            // Escape sequences themselves are all ASCII.
            position += text.len() - before;
        }
        boundaries.push(position);
        Some(Self { text, boundaries })
    }

    fn aligned(
        &self,
        encoded_start: usize,
        plain_start: usize,
        size: usize,
    ) -> (usize, usize, usize, usize) {
        let start = self.boundaries.partition_point(|&b| b < encoded_start);
        let end = self
            .boundaries
            .partition_point(|&b| b <= encoded_start + size)
            - 1;
        (
            start,
            end,
            plain_start + (self.boundaries[start] - encoded_start),
            plain_start + (self.boundaries[end] - encoded_start),
        )
    }
}

fn candidates(target: &str, sources: &[PyBackedStr]) -> Vec<Candidate> {
    let mut result = Vec::new();

    let encoded_target = Escaped::new(target);
    for (index, source) in sources.iter().enumerate() {
        let plain: &str = source;
        let same = overlap(plain, target);
        if same.2 > 0 {
            result.push((index, 0, same.0, same.0 + same.2, same.1, same.1 + same.2));
        }
        // With no escapes the higher-cost forms are identical to the literal
        // form, but have longer mode names, so they can never win.
        if let Some(escaped) = Escaped::new(plain) {
            let (a, b, len) = overlap(&escaped.text, target);
            if len > 0 {
                let (s, e, t, u) = escaped.aligned(a, b, len);
                result.push((index, 1, s, e, t, u));
            }
        }
        if let Some(escaped) = &encoded_target {
            let (a, b, len) = overlap(plain, &escaped.text);
            if len > 0 {
                let (t, u, s, e) = escaped.aligned(b, a, len);
                result.push((index, 2, s, e, t, u));
            }
        }
    }
    result
}

#[pyfunction]
pub(crate) fn receipt_slice_candidates(
    py: Python<'_>,
    target: PyBackedStr,
    sources: Vec<PyBackedStr>,
) -> Vec<Candidate> {
    // One GIL-free search per target, with borrowed Python string contents.
    py.detach(|| candidates(&target, &sources))
}

use crate::Obj;
use pyo3::types::{PyBytes, PyDict, PyList};

fn partition(text: &str, start: usize, end: usize) -> (&str, &str, &str) {
    // All bounds come from candidates() on this exact string, in characters.
    let mut chars = text.chars();
    if start > 0 {
        chars.nth(start - 1);
    }
    let rest = chars.as_str();
    if end > start {
        chars.nth(end - start - 1);
    }
    let suffix = chars.as_str();
    (
        &text[..text.len() - rest.len()],
        &rest[..rest.len() - suffix.len()],
        suffix,
    )
}

fn escaped_matches(raw: &str, encoded: &str) -> bool {
    match Escaped::new(raw) {
        Some(escaped) => escaped.text == encoded,
        None => raw == encoded,
    }
}

/// A candidate is only an offset hint. Recheck the whole reconstructed
/// fragment before binding its hash and compare the final canonical wire size.
#[pyfunction]
pub(crate) fn literal_view<'py>(
    value: &Obj<'py>,
    literals: &Bound<'py, PyDict>,
    canonical: &Obj<'py>,
    sha256: &Obj<'py>,
) -> PyResult<Obj<'py>> {
    let py = value.py();
    let mut best = value.clone();
    if literals.is_empty() {
        return Ok(best);
    }
    let mut size = canonical.call1((value,))?.len()?;
    if size < 66 {
        return Ok(best);
    }
    let mut sources = Vec::new();
    let mut references = Vec::new();
    for (_, item) in literals.iter() {
        let (source, reference): (PyBackedStr, Bound<'py, PyDict>) = item.extract()?;
        sources.push(source);
        references.push(reference);
    }
    let target: PyBackedStr = value.extract()?;
    let spans = py.detach(|| candidates(&target, &sources));
    if spans.is_empty() {
        return Ok(best);
    }
    let digest = |text: &str| {
        sha256
            .call1((PyBytes::new(py, text.as_bytes()),))?
            .call_method0("hexdigest")
    };
    let whole = digest(&target)?;
    for (index, mode, start, end, begin, stop) in spans {
        if begin >= stop {
            continue;
        }
        let (left, text, right) = partition(&target, begin, stop);
        let (_, prior, _) = partition(&sources[index], start, end);
        let encoding = match mode {
            0 if prior == text => "literal_string_slice_v1",
            1 if escaped_matches(prior, text) => "json_escape_string_slice_v1",
            // Aligned matches use the exact canonical escape sequence for
            // every character, so check that sequence in the other direction.
            2 if escaped_matches(text, prior) => "json_unescape_string_slice_v1",
            _ => continue,
        };
        let fragment = PyDict::new(py);
        for key in ["model_view_call_id", "model_view_reference"] {
            fragment.set_item(key, references[index].as_any().get_item(key)?)?;
        }
        fragment.set_item("model_view_fragment_encoding", encoding)?;
        fragment.set_item("start", start)?;
        fragment.set_item("characters", end - start)?;
        fragment.set_item("fragment_sha256", digest(text)?)?;
        let parts = PyList::empty(py);
        if !left.is_empty() {
            parts.append(left)?;
        }
        parts.append(fragment)?;
        if !right.is_empty() {
            parts.append(right)?;
        }
        let view = PyDict::new(py);
        view.set_item("model_view_encoding", "json_string_fragments_v1")?;
        view.set_item("parts", parts)?;
        view.set_item("string_sha256", &whole)?;
        let bytes = canonical.call1((&view,))?.len()?;
        if bytes < size {
            size = bytes;
            best = view.into_any();
        }
    }
    Ok(best)
}
