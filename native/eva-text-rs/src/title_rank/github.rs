//! Only normalized titles cross this boundary. Credentials, bodies, issue numbers,
//! redaction and the choice to publish stay with the caller.
use pyo3::prelude::*;
use std::collections::HashSet;

fn terms<'a>(s: &'a str, stop: &HashSet<String>) -> HashSet<&'a str> {
    s.split(|c: char| !c.is_ascii_alphanumeric())
        .filter(|s| s.len() >= 3 && !stop.contains(*s))
        .collect()
}

#[pyfunction]
fn github_issue_match(
    query: &str,
    titles: Vec<String>,
    threshold: f64,
    stop: HashSet<String>,
) -> Option<usize> {
    let query = terms(query, &stop);
    if query.is_empty() {
        return None;
    }
    let mut best = None;
    let mut score = 0.0;
    for (index, title) in titles.iter().enumerate() {
        let other = terms(title, &stop);
        let shared = query.intersection(&other).count();
        let similarity = shared as f64 / (query.len() + other.len() - shared) as f64;
        if similarity >= threshold && similarity > score {
            score = similarity;
            best = Some(index);
            if score == 1.0 {
                break;
            }
        }
    }
    best
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(github_issue_match, m)?)
}
