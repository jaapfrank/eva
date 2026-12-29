//! Streaming speech segmentation shared by wall, vision and appliance turns.
//! All length limits refer to Unicode scalar values, never UTF-8 bytes.
use pyo3::prelude::*;
use regex::Regex;
use std::borrow::Cow;
use std::sync::LazyLock;
use unicode_properties::{GeneralCategoryGroup, UnicodeGeneralCategory};

use super::space;

#[pyfunction]
pub(super) fn spoken_text(text: &str) -> String {
    clean_markup(text, Markup::Caption)
}

#[pyfunction]
pub(super) fn clean_text_for_tts(text: &str) -> String {
    let cleaned = clean_markup(text, Markup::Service);
    if cleaned.is_empty() {
        text.to_owned()
    } else {
        cleaned
    }
}

#[derive(Clone, Copy, PartialEq)]
enum Markup {
    Caption,
    Neural,
    Service,
}

fn clean_markup(text: &str, profile: Markup) -> String {
    let mut cleaned = Cow::Borrowed(text);
    // Compile each rule once, only when its output profile needs it. On a
    // non-match, keep borrowing the previous buffer without another copy.
    macro_rules! apply {
        ($pattern:literal, $replacement:literal) => {{
            static RULE: LazyLock<Regex> = LazyLock::new(|| Regex::new($pattern).unwrap());
            if let Cow::Owned(next) = RULE.replace_all(&cleaned, $replacement) {
                cleaned = Cow::Owned(next);
            }
        }};
    }
    if profile != Markup::Caption || text.contains(['\x60', '*', '#', '[']) {
        apply!(r"(?s)\x60\x60\x60.*?\x60\x60\x60", " ");
        if profile == Markup::Service {
            apply!(
                r"(?is)[\s\x1c-\x1f]*#+[\s\x1c-\x1f]*(?:Bronnen|Sources)(?:[^\p{L}\p{N}_].*)?$",
                ""
            );
        }
        apply!(r"\x60([^\x60]+)\x60", "$1");
        if profile != Markup::Caption {
            apply!(r"\[([^\]]+)\]\(https?://[^)]+\)", "$1");
            if profile == Markup::Service {
                apply!(
                    r"\([\s\x1c-\x1f]*https?://[^\s\x1c-\x1f)]+[\s\x1c-\x1f]*\)",
                    ""
                );
            }
            apply!(r"https?://[^\s\x1c-\x1f]+", "");
        }
        apply!(r"\*\*([^*]+)\*\*", "$1");
        if profile == Markup::Service {
            apply!(r"\*([^\s\x1c-\x1f](?:[^*]*?[^\s\x1c-\x1f])?)\*", "$1");
        } else {
            apply!(r"\*([^*]+)\*", "$1");
        }
        apply!(r"(?m)^#+[\s\x1c-\x1f]*", "");
        match profile {
            Markup::Caption => apply!(r"\[([^\]]+)\]\([^)]+\)", "$1"),
            Markup::Neural => apply!(
                r"[\u{1F1E6}-\u{1FAFF}\u{2600}-\u{27BF}\u{FE0F}\u{200D}]+",
                " "
            ),
            Markup::Service => (),
        }
    }
    collapse(&cleaned, profile == Markup::Service)
}

fn collapse(cleaned: &str, tighten: bool) -> String {
    let mut out = String::with_capacity(cleaned.len());
    for word in cleaned.split(space).filter(|s| !s.is_empty()) {
        if !out.is_empty() && !(tighten && word.starts_with(['.', ',', '!', '?', ';', ':'])) {
            out.push(' ');
        }
        out.push_str(word);
    }
    out
}

// Python's Unicode word class includes numerical symbols but excludes combining marks.
fn word_char(c: char) -> bool {
    c == '_'
        || matches!(
            c.general_category_group(),
            GeneralCategoryGroup::Letter | GeneralCategoryGroup::Number
        )
}

#[pyfunction]
pub(super) fn speaker_display_name(text: &str) -> String {
    let safe: String = text
        .chars()
        .filter(|&c| c == '-' || space(c) || word_char(c))
        .collect();
    collapse(&safe, false).chars().take(40).collect()
}

#[pyfunction]
pub(super) fn clean_voice_fact(text: &str, max_chars: isize) -> String {
    // Metadata may start after a wrapped pipe. Its value may not span a newline.
    static META: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(
            r"(?i)\|[\s\x1c-\x1f]*(?:[iİı]nvolv[iİı]ng|where|when|who|what|why|context|source)",
        )
        .unwrap()
    });
    let mut text = text.strip_suffix('\n').unwrap_or(text);
    if text.contains('|') {
        let last_line = text.rfind('\n').unwrap_or(0);
        if let Some(m) = META
            .find_iter(text)
            .find(|m| m.end() > last_line && !text[m.end()..].chars().next().is_some_and(word_char))
        {
            text = &text[..m.start()];
        }
    }
    let mut out = collapse(text, false);
    let Some(end) = clip_at(&out, max_chars) else {
        return out;
    };
    let head = &out[..end];
    let cut = match head.rfind(' ') {
        Some(i) if max_chars < 0 || head[..i].chars().count() >= max_chars as usize / 2 => i,
        None if max_chars < 0 => head.char_indices().next_back().map_or(0, |p| p.0),
        _ => end,
    };
    out.truncate(
        out[..cut]
            .trim_end_matches([' ', ',', ';', ':', '-', '|'])
            .len(),
    );
    out
}

// SDP can rule out a microphone. It never grants access or a session.
#[pyfunction]
pub(super) fn microphone_offer(offer: &str) -> bool {
    let Some(rest) = offer.strip_prefix("v=0") else {
        return false;
    };
    if !rest.starts_with([
        '\n', '\r', '\x0b', '\x0c', '\x1c', '\x1d', '\x1e', '\u{85}', '\u{2028}', '\u{2029}',
    ]) {
        return false;
    }
    let sends = |section: &str, default| {
        section
            .rsplit('\n')
            .find_map(|line| match line.strip_suffix('\r').unwrap_or(line) {
                "a=sendrecv" | "a=sendonly" => Some(true),
                "a=recvonly" | "a=inactive" => Some(false),
                _ => None,
            })
            .unwrap_or(default)
    };
    let mut sections = offer.split("\nm=");
    let default = sends(sections.next().unwrap_or_default(), true);
    sections.any(|section| {
        let Some((port, _)) = section
            .strip_prefix("audio ")
            .and_then(|s| s.split_once(' '))
        else {
            return false;
        };
        !port.is_empty()
            && !port.starts_with('0')
            && port.bytes().all(|c| c.is_ascii_digit())
            && sends(section, default)
    })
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

// Look only as far as the first character or word outside the offer. Scanning
// every word in the entire remaining answer on each offer used quadratic time.
fn offer_end(text: &str, limit: usize, word_limit: usize, literal: bool) -> PyResult<usize> {
    let (mut sentence, mut clause, mut word) = (0, 0, 0);
    let mut words = 0;
    let mut in_word = false;
    let mut mark = ' ';
    for (count, (i, ch)) in text.char_indices().enumerate() {
        let blank = space(ch);
        if count == limit || (!blank && !in_word && words == word_limit) {
            if sentence != 0 {
                return Ok(sentence);
            }
            if clause != 0 && !literal {
                return Ok(clause);
            }
            if word != 0 {
                return Ok(word);
            }
            if literal {
                return Err(no_boundary());
            }
            // Realtime keeps an exceptional token and its trailing whitespace
            // intact. The literal provider would silently truncate such a token.
            let rest = text
                .trim_start_matches(|c| !space(c))
                .trim_start_matches(space);
            return Ok(text.len() - rest.len());
        }
        if blank {
            word = i + ch.len_utf8();
            match mark {
                '.' | '!' | '?' => sentence = word,
                ',' | ';' | ':' => clause = word,
                _ => {}
            }
        } else {
            if !in_word {
                words += 1;
                mark = ' ';
            }
            if !matches!(ch, '"' | '\'' | '’' | '”' | ')') {
                mark = ch;
            }
        }
        in_word = !blank;
    }
    Ok(text.len())
}

fn no_boundary() -> PyErr {
    pyo3::exceptions::PyValueError::new_err("Literal speech has no safe word boundary")
}

#[pyfunction]
pub(super) fn render_parts(mut text: &str, limit: usize, word_limit: usize) -> PyResult<Vec<&str>> {
    let mut parts = Vec::new();
    while !text.is_empty() {
        let end = offer_end(text, limit, word_limit, false)?;
        parts.push(&text[..end]);
        text = &text[end..];
    }
    Ok(parts)
}

#[pyfunction]
pub(super) fn literal_parts(mut text: &str) -> PyResult<Vec<&str>> {
    if text.chars().nth(16384).is_some() || text.trim_matches(space).is_empty() {
        return Err(pyo3::exceptions::PyValueError::new_err(
            "Literal speech text exceeds its bound",
        ));
    }
    let mut parts = Vec::new();
    while !text.is_empty() {
        let end = offer_end(text, 2000, usize::MAX, true)?;
        let part = &text[..end];
        if part.trim_matches(space).is_empty() {
            return Err(no_boundary());
        }
        parts.push(part);
        text = &text[end..];
    }
    Ok(parts)
}

fn sentence_spaces(text: &str) -> impl DoubleEndedIterator<Item = usize> + '_ {
    text.match_indices(' ').filter_map(|(i, _)| {
        (i > 0 && matches!(text.as_bytes()[i - 1], b'.' | b'!' | b'?')).then_some(i)
    })
}

fn clip_at(text: &str, max_chars: isize) -> Option<usize> {
    let n = if max_chars < 0 {
        text.chars()
            .count()
            .saturating_sub(max_chars.unsigned_abs())
    } else {
        max_chars as usize
    };
    text.char_indices().nth(n).map(|p| p.0)
}

#[pyfunction]
pub(super) fn clean_spoken_dutch(text: &str, max_chars: isize) -> String {
    let mut clean = clean_markup(text, Markup::Neural);
    if !clean
        .chars()
        .any(|c| c.is_ascii_alphanumeric() || ('À'..='ÿ').contains(&c))
    {
        return String::new();
    }
    let Some(end) = clip_at(&clean, max_chars) else {
        return clean;
    };
    let limit = max_chars.max(0) as usize;
    let head = &clean[..end];
    let last = sentence_spaces(head).next_back();
    let cut = match last {
        Some(i) if head[..i].chars().count() > limit / 2 || max_chars < 0 => i,
        None if max_chars < 0 => 0,
        _ => head.rfind(' ').unwrap_or(end),
    };
    clean.truncate(cut);
    clean
}

#[pyfunction]
pub(super) fn split_spoken_dutch_chunks(text: &str, max_chunk_chars: isize) -> Vec<String> {
    let clean = clean_spoken_dutch(text, 12000);
    let bound = max_chunk_chars.max(120) as usize;
    let mut out: Vec<String> = Vec::new();
    let mut start = 0;
    let mut previous = 0;
    for end in sentence_spaces(&clean).chain(std::iter::once(clean.len())) {
        let mut part = &clean[start..end];
        start = end + 1;
        let length = part.chars().count();
        if previous != 0 && previous + 1 + length <= bound {
            if let Some(last) = out.last_mut() {
                last.push(' ');
                last.push_str(part);
            }
            previous += 1 + length;
            continue;
        }
        // Split oversized sentences at a substantial clause, a space, or
        // finally a Unicode character. Only the last piece can be joined.
        while let Some((i, _)) = part.char_indices().nth(bound) {
            let head = &part[..i];
            let cut = head
                .rfind(", ")
                .filter(|&j| head[..j].chars().count() >= bound / 3)
                .map(|j| j + 1)
                .or_else(|| head.rfind(' '))
                .unwrap_or(i);
            out.push(part[..cut].trim().to_owned());
            part = part[cut..].trim_start();
        }
        previous = part.chars().count();
        if previous != 0 {
            out.push(part.to_owned());
        }
    }
    out
}
