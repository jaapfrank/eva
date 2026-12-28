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
