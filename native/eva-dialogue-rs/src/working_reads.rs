//! Rank previously validated local reads under a request's remaining input
//! allowance. Only request-local positions cross back to the model adapter.
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::pybacked::{PyBackedBytes, PyBackedStr};
use std::collections::{HashMap, HashSet};

// group is a request-local interned tuple of reader, ingress, version,
// byte length, pointer, selection length, query and filter.
pub(crate) type Page = (usize, usize, usize, PyBackedStr);
pub(crate) type Read = (usize, PyBackedStr, bool, Vec<Page>);
pub(crate) type Origins = HashMap<PyBackedStr, (PyBackedBytes, usize)>;

pub(crate) fn excerpt(text: &str, start: usize, end: usize) -> Option<&str> {
    if text.is_ascii() {
        return text.get(start..end);
    }
    let mut chars = text.chars();
    if start != 0 {
        chars.nth(start - 1)?;
    }
    let tail = chars.as_str();
    if end > start {
        chars.nth(end - start - 1)?;
    }
    Some(&tail[..tail.len() - chars.as_str().len()])
}

fn covered(page: &Page, coverage: &HashMap<usize, Vec<&Page>>) -> bool {
    let (group, begin, end, text) = page;
    let Some(prior) = coverage.get(group) else {
        return false;
    };
    let mut cursor = *begin;
    while cursor < *end {
        // Equal end offsets retain the earliest observation, even if a later
        // page happens to contain more convenient text.
        let mut earlier = None;
        let mut farthest = cursor;
        for previous in prior {
            if previous.1 <= cursor && previous.2 > farthest {
                farthest = previous.2;
                earlier = Some(*previous);
            }
        }
        let Some(previous) = earlier else {
            return false;
        };
        let stop = (*end).min(farthest);
        let Some(slice) = excerpt(text, cursor - begin, stop - begin) else {
            return false;
        };
        if Some(slice) != excerpt(&previous.3, cursor - previous.1, stop - previous.1) {
            return false;
        }
        cursor = stop;
    }
    true
}

pub(crate) fn ranked(
    rows: &[Read],
    origins: &Origins,
    boundary: Option<usize>,
    authored: &HashSet<usize>,
) -> Vec<usize> {
    let mut coverage: HashMap<usize, Vec<&Page>> = HashMap::new();
    let mut newest: HashMap<&[u8], usize> = HashMap::new();
    let mut last_read: HashMap<&str, usize> = HashMap::new();
    let mut latest: Option<(usize, &str)> = None;
    let mut pending = Vec::new();
    for (position, reader, selected, pages) in rows {
        let reader: &str = reader;
        let last = last_read.entry(reader).or_default();
        *last = (*last).max(*position);
        if latest.is_none_or(|(at, _)| at < *position) {
            latest = Some((*position, reader));
        }
        // Only an observed newer page can supersede an earlier source.
        let root = origins.get(reader);
        if let Some((operation, at)) = root {
            let version = newest.entry(operation).or_default();
            *version = (*version).max(*at);
        }
        if pages.iter().all(|page| covered(page, &coverage)) {
            continue;
        }
        for page in pages {
            coverage.entry(page.0).or_default().push(page);
        }
        if !selected {
            if let Some((operation, at)) = root {
                pending.push((*position, reader, operation, *at));
            }
        }
    }
    let mut eligible = Vec::new();
    for (pos, reader, operation, at) in pending {
        let operation: &[u8] = operation;
        if newest.get(operation) != Some(&at) {
            continue;
        }
        if let (Some(limit), Some((last, source))) = (boundary, latest) {
            // After a complete plan revision prefer the current phase, or
            // the last observed source if no read follows the checkpoint.
            if !authored.contains(&pos)
                && (if last > limit {
                    pos <= limit
                } else {
                    reader != source
                })
            {
                continue;
            }
        }
        eligible.push((last_read[reader], pos));
    }
    eligible.sort_unstable_by(|a, b| b.cmp(a));
    eligible.into_iter().map(|(_, pos)| pos).collect()
}

#[pyfunction]
#[pyo3(signature=(rows,origins,boundary,authored,measure))]
pub(crate) fn rank_working_reads(
    py: Python<'_>,
    rows: Vec<Read>,
    origins: Origins,
    boundary: Option<usize>,
    authored: HashSet<usize>,
    measure: &Bound<'_, PyAny>,
) -> PyResult<Vec<usize>> {
    let ordered = py.detach(|| ranked(&rows, &origins, boundary, &authored));
    if ordered.is_empty() {
        return Ok(ordered);
    }
    // One batched callback to the pinned tokenizer. A large page cannot
    // displace a later fitting candidate. The whole envelope is checked again.
    let (space, costs): (i64, Vec<u64>) = measure.call1((&ordered,))?.extract()?;
    if costs.len() != ordered.len() {
        return Err(PyValueError::new_err("working read token count mismatch"));
    }
    let mut space = space.max(0) as u64;
    let mut accepted = Vec::new();
    for (position, cost) in ordered.into_iter().zip(costs) {
        if cost <= space {
            accepted.push(position);
            space -= cost;
        }
    }
    Ok(accepted)
}
