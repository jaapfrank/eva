//! Rank only the descriptors already authorized for this turn. Never cache
//! connector data, previous selections or the query across requests.
use pyo3::prelude::*;
use pyo3::types::PyDict;
use std::cmp::Reverse;
use std::collections::{HashMap, HashSet};

type Terms = HashSet<String>;

struct Hit {
    name: String,
    title: Terms,
    purpose: Terms,
    terms: Terms,
}

fn overlap(text: &str, query: &Terms, words: &Bound<'_, PyAny>) -> PyResult<Terms> {
    // The query already excludes stopwords, short words and decimal numbers.
    // Python owns its exact casefold/NFKD rules for non-ASCII descriptors.
    if !text.is_ascii() {
        let values: Terms = words.call1((text,))?.extract()?;
        return Ok(values.intersection(query).cloned().collect());
    }
    let mut found = Terms::new();
    for token in text
        .split(|c: char| !c.is_ascii_alphanumeric())
        .filter(|t| t.len() >= 4)
    {
        if let Some(term) = query.get(token) {
            found.insert(term.clone());
        } else if token.bytes().any(|b| b.is_ascii_uppercase()) {
            if let Some(term) = query.get(&token.to_ascii_lowercase()) {
                found.insert(term.clone());
            }
        }
    }
    Ok(found)
}

#[pyfunction]
pub fn rank_tools(
    query: Terms,
    catalog: &Bound<'_, PyDict>,
    purposes: &Bound<'_, PyDict>,
    words: &Bound<'_, PyAny>,
    limit: usize,
) -> PyResult<Vec<String>> {
    let mut hits = Vec::new();
    let mut primary = Terms::new();
    for (name, tool) in catalog.iter() {
        let purpose: Terms = if let Some(values) = purposes.get_item(&name)? {
            let mut selected = Terms::new();
            for term in &query {
                if values.contains(term.as_str())? {
                    selected.insert(term.clone());
                }
            }
            selected
        } else {
            Terms::new()
        };
        let name: String = name.extract()?;
        let title = overlap(&name, &query, words)?;
        let description = tool.getattr("description")?;
        let mut terms = overlap(description.extract()?, &query, words)?;
        terms.extend(title.iter().chain(&purpose).cloned());
        if !terms.is_empty() {
            primary.extend(purpose.iter().cloned());
            hits.push(Hit {
                name,
                title,
                purpose,
                terms,
            });
        }
    }
    let mut frequency = HashMap::new();
    for hit in &mut hits {
        hit.terms
            .retain(|t| !primary.contains(t) || hit.title.contains(t) || hit.purpose.contains(t));
        for t in &hit.terms {
            *frequency.entry(t.clone()).or_insert(0usize) += 1;
        }
    }
    let mut scores = Vec::new();
    for hit in &hits {
        if hit.terms.is_empty() {
            continue;
        }
        if hit.terms.len() == 1
            && !hit.terms.iter().any(|t| {
                frequency[t] == 1
                    && (hit.title.contains(t) || hit.purpose.contains(t) || t.chars().count() >= 5)
            })
        {
            continue;
        }
        let shared: usize = hit.terms.iter().map(|t| frequency[t]).sum();
        scores.push((hit, (hit.terms.len(), hit.title.len(), Reverse(shared))));
    }
    let Some(best) = scores.iter().map(|(_, score)| *score).max() else {
        let pair: Vec<_> = hits.iter().filter(|h| !h.purpose.is_empty()).collect();
        if pair.len() == 2 && !pair[0].purpose.is_disjoint(&pair[1].purpose) {
            return Ok(pair.iter().map(|h| h.name.clone()).collect());
        }
        return Ok(Vec::new());
    };
    let mut covered = Terms::new();
    let mut winners = Vec::new();
    for (hit, score) in &scores {
        if *score == best {
            winners.push(hit.name.clone());
            covered.extend(hit.terms.iter().cloned());
        }
    }
    if winners.len() > limit {
        return Ok(Vec::new());
    }
    let mut independent = Vec::new();
    for (hit, score) in scores {
        if score != best
            && hit
                .terms
                .iter()
                .any(|t| !covered.contains(t) && frequency[t] == 1)
        {
            independent.push(hit.name.clone());
        }
    }
    if winners.len() + independent.len() <= limit {
        winners.extend(independent);
    }
    Ok(winners)
}
