//! Rank only the scoped title metadata already admitted by the host.
//! Index query fragments once, instead of retaining every fragment of every title.
mod github;
use super::relevance::{folded, separator};
use pyo3::prelude::*;
use std::collections::{BTreeSet, HashMap, HashSet};
use unicode_normalization::{char::canonical_combining_class, UnicodeNormalization};

fn norm(py: Python<'_>, value: &str) -> PyResult<String> {
    Ok(folded(py, value)?.nfkd().filter(|c| canonical_combining_class(*c) == 0).collect())
}
fn words(text: &str) -> BTreeSet<&str> {
    text.split(separator).filter(|s| !s.is_empty()).collect()
}
fn explicit(query: &str, id: &str) -> bool {
    let boundary = |c: char| separator(c) && !"_:-.".contains(c);
    !id.is_empty() && query.match_indices(id).any(|(i, _)|
        query[..i].chars().next_back().is_none_or(boundary) &&
        query[i+id.len()..].chars().next().is_none_or(boundary))
}

#[pyfunction]
fn rank_titles(py: Python<'_>, text: &str, rows: Vec<(String, String)>, reply: Option<&str>) -> PyResult<Vec<usize>> {
    let query = norm(py, text)?;
    let titles = rows.iter().map(|(_, title)| norm(py, title)).collect::<PyResult<Vec<_>>>()?;
    let sets: Vec<_> = titles.iter().map(|s| words(s)).collect();
    let mut scores = vec![0.0; rows.len()];
    let mut frequency = HashMap::new();
    for term in words(&query) {
        let n = term.chars().count();
        let mut candidates = HashSet::from([term]);
        for (start, _) in term.char_indices() {
            for (end, c) in term[start..].char_indices().take(8).skip(3) {
                candidates.insert(&term[start..start + end + c.len_utf8()]);
            }
        }
        let mut best = vec![0.0_f64; rows.len()];
        for part in candidates {
            let len = part.chars().count();
            let matches = |s: &BTreeSet<&str>| s.contains(part) ||
                ((4..=8).contains(&len) && s.iter().any(|w| w.contains(part)));
            let count = *frequency.entry(part).or_insert_with(|| sets.iter().filter(|s| matches(s)).count());
            if count == 0 { continue; }
            let weight = (1.0 + rows.len() as f64 / count as f64).ln().powi(2)
                * (len as f64 / n as f64).sqrt() * (len as f64 / 4.0).min(1.0);
            for (i, title) in sets.iter().enumerate() {
                if matches(title) { best[i] = best[i].max(weight); }
            }
        }
        for (s, b) in scores.iter_mut().zip(best) { *s += b; }
    }
    let mut ranked = Vec::with_capacity(rows.len());
    for (i, (id, _)) in rows.iter().enumerate() {
        let score = scores[i] / (sets[i].len().max(1) as f64).sqrt();
        ranked.push((explicit(&query, &norm(py, id)?), Some(id.as_str()) == reply, score, i));
    }
    ranked.sort_by(|a,b| b.0.cmp(&a.0).then(b.1.cmp(&a.1)).then(b.2.total_cmp(&a.2)));
    Ok(ranked.into_iter().map(|r| r.3).collect())
}
pub(super) fn register(m: &Bound<'_,PyModule>) -> PyResult<()> {
    github::register(m)?;
    m.add_function(wrap_pyfunction!(rank_titles, m)?)
}
