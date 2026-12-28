//! Streaming speech segmentation shared by wall, vision and appliance turns.
//! All length limits refer to Unicode scalar values, never UTF-8 bytes.
use fancy_regex::Regex;
use pyo3::prelude::*;
use std::borrow::Cow;
use std::sync::LazyLock;

fn space(ch: char) -> bool {
    ch.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&ch)
}

#[pyfunction]
pub(super) fn spoken_text(text: &str) -> String {
    static RULES: LazyLock<[(Regex, &str); 6]> = LazyLock::new(|| {
        [
            (r"(?s)\x60\x60\x60.*?\x60\x60\x60", " "),
            (r"\x60([^\x60]+)\x60", "$1"),
            (r"\*\*([^*]+)\*\*", "$1"),
            (r"\*([^*]+)\*", "$1"),
            (r"(?m)^#+[\s\x1c-\x1f]*", ""),
            (r"\[([^\]]+)\]\([^)]+\)", "$1"),
        ]
        .map(|(pattern, replacement)| (Regex::new(pattern).unwrap(), replacement))
    });
    let mut cleaned = Cow::Borrowed(text);
    if text.contains(['\x60', '*', '#', '[']) {
        for (regex, replacement) in RULES.iter() {
            if let Cow::Owned(next) = regex.replace_all(&cleaned, *replacement) {
                cleaned = Cow::Owned(next);
            }
        }
    }
    let mut out = String::with_capacity(cleaned.len());
    for word in cleaned.split(space).filter(|s| !s.is_empty()) {
        if !out.is_empty() {
            out.push(' ');
        }
        out.push_str(word);
    }
    out
}

fn boundary(text: &str, marks: &[char]) -> Option<usize> {
    for (i, ch) in text.match_indices(marks) {
        let start = i + ch.len();
        let rest = text[start..].trim_start_matches(space);
        let end = text.len() - rest.len();
        if end > start {
            return Some(end);
        }
    }
    None
}

fn cut(text: &str) -> Option<usize> {
    let mut chars = text.char_indices();
    let mut last_space = None;
    for i in 0..180 {
        let (offset, ch) = chars.next()?;
        if ch == ' ' && i > 32 {
            last_space = Some(offset + 1);
        }
    }
    last_space.or_else(|| {
        let first = text.len() - chars.as_str().len();
        chars.nth(59).map(|_| first)
    })
}

#[pyclass(module = "eva_text_rs")]
pub(super) struct SpeechChunks {
    pending: String,
    first: usize,
    steady: usize,
    started: bool,
}

#[pymethods]
impl SpeechChunks {
    #[new]
    fn new(first: usize, steady: usize) -> Self {
        Self {
            pending: String::new(),
            first: first.max(3),
            steady: steady.max(5),
            started: false,
        }
    }

    fn feed(&mut self, delta: &str) -> Vec<String> {
        if delta.is_empty() {
            return vec![];
        }
        self.pending.push_str(delta);
        let mut out = Vec::new();
        let mut offset = 0;
        let mut strong = boundary(&self.pending, &['.', '!', '?', ';', ':']);
        let mut soft = if self.started {
            None
        } else {
            boundary(&self.pending, &[',', '—', '–'])
        };
        while offset < self.pending.len() {
            let text = &self.pending[offset..];
            let minimum = if self.started {
                self.steady
            } else {
                self.first
            };
            let mut selected = None;
            for (end, threshold) in [
                (strong, (minimum - 1).max(3)),
                (soft, minimum.saturating_add(1)),
            ] {
                if let Some(end) = end {
                    let spoken = spoken_text(&self.pending[offset..end]);
                    if spoken.split_ascii_whitespace().count() >= threshold {
                        selected = Some((end, spoken));
                        break;
                    }
                }
            }
            let (end, spoken) = if let Some(pair) = selected {
                pair
            } else if let Some(width) = cut(text) {
                (offset + width, spoken_text(&text[..width]))
            } else {
                break;
            };
            offset = end;
            if !spoken.is_empty() {
                self.started = true;
                out.push(spoken);
            }
            let rest = &self.pending[offset..];
            if strong.is_some_and(|i| i <= offset) {
                strong = boundary(rest, &['.', '!', '?', ';', ':']).map(|i| i + offset);
            }
            if self.started {
                soft = None;
            } else if soft.is_some_and(|i| i <= offset) {
                soft = boundary(rest, &[',', '—', '–']).map(|i| i + offset);
            }
        }
        self.pending.drain(..offset);
        if self.pending.capacity() > 4096 {
            self.pending.shrink_to_fit();
        }
        out
    }

    fn flush(&mut self) -> Vec<String> {
        let remaining = spoken_text(&self.pending);
        self.pending.clear();
        if remaining.is_empty() {
            vec![]
        } else {
            vec![remaining]
        }
    }
}
