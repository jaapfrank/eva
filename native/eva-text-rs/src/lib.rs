//! Compact, immutable BPE for Eva's two pre-verified ordinary-text vocabularies.
//! Token ID equals line number. One byte pool, offsets and a probing index avoid
//! multiple owned copies of every token in the model and memory adapters.
mod canonical;
mod catalog;
mod memory;
mod dream;
mod recovery;
mod reflection;
mod selection;
mod plain;
mod projection;
mod presence;
mod frame;
mod events;
mod reader;
mod relevance;
mod pairing;
mod contact;
mod forms;
mod ha_receipts;
mod ha_state;
mod ha_completion;
mod ha_admin;
mod learned;
mod stage_rules;
mod speech_turn;
mod model_rules;
mod display;
mod api_rules;
mod provider_checks;
mod prompt_rules;
mod voice_runtime;
mod title_rank;
mod speaker_data;
mod vision;
mod home;
mod home_zone;
mod resident_facts;
mod channel_text;
mod gateway;
mod audio;
mod biometrics;
mod devices;
mod model_adapter;
mod voice;
mod speech;
use base64::{engine::general_purpose::STANDARD, Engine};
use fancy_regex::Regex;
use pyo3::exceptions::{PyKeyError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict};
use std::cmp::Reverse;
use std::collections::BinaryHeap;

fn space(ch: char) -> bool {
    ch.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&ch)
}

const EMPTY: u32 = u32::MAX;
// Both pinned tables fit in 18 bits. Keep a hash tag in the remaining
// bits to skip unrelated byte-pool reads while probing a denser index.
const RANK_MASK: u32 = (1 << 18) - 1;

struct Table {
    bytes: Vec<u8>,
    end: Vec<u32>,
    slots: Vec<u32>,
    longest: usize,
}

impl Table {
    fn parse(data: &[u8], count: usize) -> Result<Self, &'static str> {
        if !matches!(count, 100256 | 199998) || data.len() > 5_000_000 {
            return Err("unsupported vocabulary");
        }
        let mut table = Self {
            bytes: Vec::with_capacity(data.len() / 2),
            end: Vec::with_capacity(count + 1),
            slots: vec![EMPTY; count * 5 / 3],
            longest: 0,
        };
        table.end.push(0);
        let mut raw = [0; 256];
        for line in data.split(|c| *c == b'\n').filter(|l| !l.is_empty()) {
            let at = line.iter().position(|b| *b == b' ').ok_or("missing rank")?;
            let rank = std::str::from_utf8(&line[at + 1..])
                .ok()
                .and_then(|s| s.parse::<usize>().ok())
                .ok_or("invalid rank")?;
            if rank >= count || rank + 1 != table.end.len() {
                return Err("non-contiguous rank");
            }
            let n = STANDARD
                .decode_slice(&line[..at], &mut raw)
                .map_err(|_| "invalid token")?;
            if n == 0 {
                return Err("empty token");
            }
            let token = &raw[..n];
            let (slot, tag) = table.slot(token);
            if table.slots[slot] != EMPTY {
                return Err("duplicate token");
            }
            table.slots[slot] = tag | rank as u32;
            table.bytes.extend_from_slice(token);
            table.end.push(table.bytes.len() as u32);
            table.longest = table.longest.max(n);
        }
        if table.end.len() != count + 1 || !(0..=255u8).all(|b| table.rank(&[b]).is_some()) {
            return Err("incomplete vocabulary");
        }
        Ok(table)
    }
    fn token(&self, id: u32) -> Option<&[u8]> {
        let i = id as usize;
        let a = *self.end.get(i)? as usize;
        let b = *self.end.get(i + 1)? as usize;
        Some(&self.bytes[a..b])
    }
    fn slot(&self, piece: &[u8]) -> (usize, u32) {
        let mut hash = 2166136261u32;
        for &b in piece {
            hash = (hash ^ u32::from(b)).wrapping_mul(16777619);
        }
        // Scale the high bits to the exact capacity without division.
        let mut i = ((u64::from(hash) * self.slots.len() as u64) >> 32) as usize;
        let tag = hash << 18;
        loop {
            let entry = self.slots[i];
            if entry == EMPTY || (entry & !RANK_MASK == tag && self.token(entry & RANK_MASK) == Some(piece)) {
                return (i, tag);
            }
            i += 1;
            if i == self.slots.len() {
                i = 0;
            }
        }
    }
    fn rank(&self, piece: &[u8]) -> Option<u32> {
        if piece.len() > self.longest {
            return None;
        }
        let entry = self.slots[self.slot(piece).0];
        (entry != EMPTY).then_some(entry & RANK_MASK)
    }
    fn segment(&self, part: &[u8], emit: &mut impl FnMut(u32), work: &mut Scratch) {
        if let Some(id) = self.rank(part) {
            emit(id);
            return;
        }
        let n = part.len();
        if n == 0 {
            return;
        }
        work.pairs.clear();
        work.links.clear();
        work.links
            .extend((0..n).map(|i| (i.wrapping_sub(1), i + 1)));
        for i in 0..n - 1 {
            work.propose(self, part, i);
        }
        // Rank first, then leftmost boundary. A changed end invalidates an
        // earlier proposal, even when both pieces still start at the same byte.
        while let Some(Reverse((_, start, mid, end))) = work.pairs.pop() {
            if work.links[start].1 != mid || work.links[mid].1 != end {
                continue;
            }
            let left = work.links[start].0;
            work.links[start].1 = end;
            work.links[mid].1 = 0;
            if end < n {
                work.links[end].0 = start;
            }
            if left < n {
                work.propose(self, part, left);
            }
            work.propose(self, part, start);
        }
        let mut pos = 0;
        while pos < n {
            let end = work.links[pos].1;
            emit(self.rank(&part[pos..end]).expect("byte or admitted pair"));
            pos = end;
        }
    }
}

#[derive(Default)]
struct Scratch {
    pairs: BinaryHeap<Reverse<(u32, usize, usize, usize)>>,
    links: Vec<(usize, usize)>,
}
impl Scratch {
    fn propose(&mut self, table: &Table, part: &[u8], start: usize) {
        let mid = self.links[start].1;
        if mid < part.len() {
            let end = self.links[mid].1;
            if let Some(rank) = table.rank(&part[start..end]) {
                self.pairs.push(Reverse((rank, start, mid, end)));
            }
        }
    }
}

#[pyclass(frozen, module = "eva_text_rs")]
struct Vocabulary {
    table: Table,
    pattern: Regex,
}

impl Vocabulary {
    fn visit(&self, text: &str, mut emit: impl FnMut(u32)) -> PyResult<()> {
        let mut scratch = Scratch::default();
        let mut at = 0;
        for m in self.pattern.find_iter(text) {
            let piece = m.map_err(|_| PyValueError::new_err("segmentation limit"))?;
            if piece.start() != at {
                return Err(PyValueError::new_err("unmatched input"));
            }
            self.table
                .segment(piece.as_str().as_bytes(), &mut emit, &mut scratch);
            at = piece.end();
        }
        if at != text.len() {
            return Err(PyValueError::new_err("incomplete input"));
        }
        Ok(())
    }

    fn count(&self, text: &str) -> PyResult<usize> {
        let mut count = 0;
        self.visit(text, |_| count += 1)?;
        Ok(count)
    }

    // Only the two edges of the original query can reach the retrieval adapter.
    // Keep byte positions, not a copy of every token ID or the full UTF-8 input.
    fn bounded(&self, text: &str, limit: usize) -> PyResult<String> {
        let width = limit.saturating_sub(8) / 2;
        if width == 0 || limit > 8192 {
            return Err(PyValueError::new_err("invalid query limit"));
        }
        let mut prefix = Vec::with_capacity(width);
        let mut suffix = std::collections::VecDeque::with_capacity(width);
        let (mut count, mut pos) = (0, 0);
        self.visit(text, |id| {
            if suffix.len() == width {
                suffix.pop_front();
            }
            suffix.push_back(pos);
            let i = id as usize;
            pos += (self.table.end[i + 1] - self.table.end[i]) as usize;
            if count < width {
                prefix.push(pos);
            }
            count += 1;
        })?;
        if count <= limit {
            return Ok(text.to_owned());
        }
        for (&end, &start) in prefix.iter().rev().zip(&suffix) {
            // A BPE boundary can fall in the middle of a Unicode scalar.
            let left = &text[..text.floor_char_boundary(end)];
            let right = &text[text.ceil_char_boundary(start)..];
            let candidate = format!("{left}\n…\n{right}");
            if self.count(&candidate)? <= limit {
                return Ok(candidate);
            }
        }
        Err(PyValueError::new_err("recall query could not be bounded"))
    }
}

#[pymethods]
impl Vocabulary {
    #[new]
    fn new(py: Python<'_>, data: &[u8], count: usize, pattern: &str) -> PyResult<Self> {
        py.detach(|| {
            let table = Table::parse(data, count).map_err(PyValueError::new_err)?;
            let pattern =
                Regex::new(pattern).map_err(|_| PyValueError::new_err("invalid segmentation"))?;
            Ok(Self { table, pattern })
        })
    }

    fn encode_ordinary(&self, py: Python<'_>, text: &str) -> PyResult<Vec<u32>> {
        py.detach(|| {
            let mut ids = Vec::new();
            self.visit(text, |id| ids.push(id))?;
            Ok(ids)
        })
    }

    fn count_ordinary(&self, py: Python<'_>, text: &str) -> PyResult<usize> {
        py.detach(|| self.count(text))
    }

    fn bound_recall(&self, py: Python<'_>, text: &str, limit: usize) -> PyResult<String> {
        py.detach(|| self.bounded(text, limit))
    }

    fn decode_bytes<'py>(
        &self,
        py: Python<'py>,
        tokens: Vec<u32>,
    ) -> PyResult<Bound<'py, PyBytes>> {
        let mut data = Vec::new();
        for id in tokens {
            data.extend_from_slice(
                self.table
                    .token(id)
                    .ok_or_else(|| PyKeyError::new_err(id))?,
            );
        }
        Ok(PyBytes::new(py, &data))
    }

    fn export_ranks<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let ranks = PyDict::new(py);
        for id in 0..(self.table.end.len() - 1) as u32 {
            ranks.set_item(PyBytes::new(py, self.table.token(id).unwrap()), id)?;
        }
        Ok(ranks)
    }
}

#[pymodule]
fn eva_text_rs(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("INTERFACE_VERSION", 1)?;
    m.add_function(wrap_pyfunction!(frame::camera_frame, m)?)?;
    pairing::register(m)?;
    contact::register(m)?;
    forms::register(m)?;
    ha_receipts::register(m)?;
    ha_state::register(m)?;
    ha_completion::register(m)?;
    ha_admin::register(m)?;
    learned::register(m)?;
    stage_rules::register(m)?;
    speech_turn::register(m)?;
    model_rules::register(m)?;
    display::register(m)?;
    api_rules::register(m)?;
    provider_checks::register(m)?;
    prompt_rules::register(m)?;
    voice_runtime::register(m)?;
    title_rank::register(m)?;
    speaker_data::register(m)?;
    vision::register(m)?;
    home::register(m)?;
    m.add_function(wrap_pyfunction!(home_zone::home_zone_town, m)?)?;
    m.add_function(wrap_pyfunction!(resident_facts::resident_fact, m)?)?;
    channel_text::register(m)?;
    gateway::register(m)?;
    audio::register(m)?;
    biometrics::register(m)?;
    devices::register(m)?;
    model_adapter::register(m)?;
    voice::register(m)?;
    m.add_class::<speech::SpeechChunks>()?;
    m.add("RENDER_PARTS_VERSION", 1)?;
    m.add_function(wrap_pyfunction!(speech::render_parts, m)?)?;
    m.add_function(wrap_pyfunction!(speech::literal_parts, m)?)?;
    m.add_function(wrap_pyfunction!(speech::spoken_text, m)?)?;
    m.add_function(wrap_pyfunction!(speech::clean_spoken_dutch, m)?)?;
    m.add_function(wrap_pyfunction!(speech::clean_text_for_tts, m)?)?;
    m.add_function(wrap_pyfunction!(speech::split_spoken_dutch_chunks, m)?)?;
    m.add("MEMORY_SELECTION_VERSION", 1)?;
    m.add_function(wrap_pyfunction!(selection::memory_reflection_candidates, m)?)?;
    m.add("MEMORY_BACKGROUND_VERSION", 1)?;
    m.add_function(wrap_pyfunction!(presence::presence_lookup, m)?)?;
    m.add_function(wrap_pyfunction!(presence::presence_store, m)?)?;
    m.add_function(wrap_pyfunction!(presence::presence_forget, m)?)?;
    m.add("MEMORY_RECOVERY_VERSION", 1)?;
    m.add_function(wrap_pyfunction!(recovery::memory_read_late, m)?)?;
    m.add_function(wrap_pyfunction!(recovery::memory_recover, m)?)?;
    m.add_function(wrap_pyfunction!(recovery::memory_accept_completed, m)?)?;
    m.add_function(wrap_pyfunction!(recovery::memory_settle_erasure, m)?)?;
    m.add_function(wrap_pyfunction!(memory::memory_run, m)?)?;
    m.add_function(wrap_pyfunction!(memory::memory_services, m)?)?;
    m.add_function(wrap_pyfunction!(memory::memory_immediate, m)?)?;
    m.add_function(wrap_pyfunction!(reflection::memory_reflect, m)?)?;
    m.add_function(wrap_pyfunction!(dream::memory_dream, m)?)?;
    m.add_function(wrap_pyfunction!(projection::project_request, m)?)?;
    m.add("SELECTION_VERSION", 3)?;
    m.add_function(wrap_pyfunction!(relevance::compact_catalog, m)?)?;
    m.add_function(wrap_pyfunction!(relevance::direct_tools, m)?)?;
    m.add_function(wrap_pyfunction!(canonical::valid_json_tree, m)?)?;
    m.add_function(wrap_pyfunction!(speech::speaker_display_name, m)?)?;
    m.add_function(wrap_pyfunction!(speech::clean_voice_fact, m)?)?;
    m.add_function(wrap_pyfunction!(speech::microphone_offer, m)?)?;
    m.add_function(wrap_pyfunction!(canonical::encode_validated, m)?)?;
    m.add_function(wrap_pyfunction!(canonical::validated_size, m)?)?;
    m.add_function(wrap_pyfunction!(canonical::model_fits, m)?)?;
    m.add_function(wrap_pyfunction!(canonical::permitted_scalars, m)?)?;
    m.add_function(wrap_pyfunction!(reader::decode_contract, m)?)?;
    m.add_class::<events::ProviderStream>()?;
    m.add_class::<Vocabulary>()?;
    Ok(())
}
