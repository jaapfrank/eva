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

use pyo3::types::PyList;
type Any<'a> = Bound<'a, PyAny>;
type Catalog<'a> = Bound<'a, PyDict>;
const MAX_DIRECT: usize = 3;
const BUILDER: &str = "build_and_run_capability";
const SEARCH: [&str; 5] = [
    "connect_service",
    "discover_connector_tools",
    "manage_connected_services",
    "use_connector_tool",
    "discover_tools",
];

/// Match declared operations only. Never feed untrusted tool output into
/// the ranking of a specialist and never resolve a tie by encounter order.
fn specialist(
    text: &str,
    catalog: &Catalog<'_>,
    deferred: &Any<'_>,
    module: &Any<'_>,
) -> PyResult<Vec<String>> {
    let words = module.getattr("_words")?;
    let query: Terms = words.call1((text,))?.extract()?;
    if query.is_empty() {
        return Ok(vec![]);
    }
    let purposes = module.getattr("_PURPOSE_WORDS")?;
    let mut best = (0, 0);
    let mut winners = HashSet::new();
    for key in deferred.try_iter()? {
        let name = key?.extract::<String>()?;
        if SEARCH.contains(&name.as_str()) {
            continue;
        }
        let Some(tool) = catalog.get_item(&name)? else {
            continue;
        };
        let props = tool
            .getattr("input_schema")?
            .call_method1("get", ("properties", PyDict::new(tool.py())))?;
        let Ok(props) = props.cast::<PyDict>() else {
            continue;
        };
        let purpose: Terms = purposes
            .call_method1("get", (&name,))?
            .extract::<Option<Terms>>()?
            .unwrap_or_default();
        let mut options = purpose.clone();
        for field in ["action", "actie", "operation"] {
            let Some(entry) = props
                .get_item(field)?
                .and_then(|v| v.cast_into::<PyDict>().ok())
            else {
                continue;
            };
            let Some(values) = entry
                .get_item("enum")?
                .and_then(|v| v.cast_into::<PyList>().ok())
            else {
                continue;
            };
            for value in values.iter() {
                if value.is_instance_of::<pyo3::types::PyString>() {
                    options.extend(words.call1((value,))?.extract::<Terms>()?);
                }
            }
        }
        options.retain(|term| {
            term.chars().count() >= 5
                && (query.contains(term) || query.contains(&format!("{term}s")))
        });
        let found = (options.len(), options.intersection(&purpose).count());
        if found > best {
            best = found;
            winners.clear();
        }
        if found == best && found.0 > 0 {
            winners.insert(name);
        }
    }
    Ok(if winners.len() == 1 {
        winners.into_iter().collect()
    } else {
        vec![]
    })
}

fn verified(module: &Any<'_>, receipt: &Any<'_>) -> PyResult<bool> {
    module.call_method1("_verified", (receipt,))?.is_truthy()
}

fn fresh_choices(
    text: &str,
    catalog: &Catalog<'_>,
    completed: &Any<'_>,
    module: &Any<'_>,
) -> PyResult<Vec<String>> {
    let rank = |query: &str| {
        module
            .call_method1("_rank", (query, catalog))?
            .extract::<Vec<String>>()
    };
    if completed.is_none() {
        return rank(text);
    }
    let call = completed.getattr("call")?;
    let name = call.getattr("name")?.extract::<String>()?;
    if name != "discover_tools" {
        return if name == "search_personal_memory" || verified(module, completed)? {
            rank(text)
        } else {
            Ok(vec![])
        };
    }
    let output = completed.getattr("output")?;
    let result = output.call_method1("get", ("result", &output))?;
    let Ok(result) = result.cast::<PyDict>() else {
        return Ok(vec![]);
    };
    if module
        .call_method1("negative_fields", (result,))?
        .is_truthy()?
        || (output.contains("status")? && !verified(module, completed)?)
    {
        return Ok(vec![]);
    }
    let query = call.getattr("arguments")?.call_method1("get", ("query",))?;
    if let Ok(query) = query.extract::<String>() {
        if !query.trim().is_empty() {
            let matched = rank(&query)?;
            if !matched.is_empty() {
                return Ok(matched);
            }
            let words = module.getattr("_words")?;
            let terms: Terms = words.call1((&query,))?.extract()?;
            if let Some(rows) = result
                .get_item("tools")?
                .and_then(|v| v.cast_into::<PyList>().ok())
                .filter(|v| v.len() <= MAX_DIRECT && !terms.is_empty())
            {
                let mut guided = Vec::new();
                for row in rows.iter() {
                    let Ok(row) = row.cast::<PyDict>() else {
                        continue;
                    };
                    let Some(name) = row
                        .get_item("name")?
                        .and_then(|v| v.extract::<String>().ok())
                    else {
                        continue;
                    };
                    if !catalog.contains(&name)? {
                        continue;
                    }
                    if let Some(guide) = row
                        .get_item("guide_nl")?
                        .filter(|v| v.is_instance_of::<pyo3::types::PyString>())
                    {
                        if !terms.is_disjoint(&words.call1((guide,))?.extract::<Terms>()?) {
                            guided.push(name)
                        }
                    }
                }
                if !guided.is_empty() {
                    return Ok(guided);
                }
            }
        }
    }
    rank(text)
}

/// Presentation only. Authorization is bounded by the current descriptor set.
/// Pop each name on its newest receipt even when that receipt failed.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn direct_tools(
    py: Python<'_>,
    text: &str,
    descriptors: &Any<'_>,
    available: &Any<'_>,
    completed: &Any<'_>,
    prior: &Any<'_>,
    conversation: &str,
    history: &Any<'_>,
    deferred: &Any<'_>,
    private_voice: bool,
) -> PyResult<Vec<String>> {
    let catalog = PyDict::new(py);
    for item in available.try_iter()? {
        let name = item?;
        if !name.eq("discover_tools")? && descriptors.contains(&name)? {
            catalog.set_item(&name, descriptors.get_item(&name)?)?;
        }
    }
    if catalog.is_empty() {
        return Ok(vec![]);
    }
    let module = py.import("eva.adapters.model.tool_relevance")?;
    let private = conversation.starts_with("dashboard:")
        || (conversation.starts_with("telegram:") && !conversation.starts_with("telegram:-"));
    let pop = |name: &str| {
        catalog
            .call_method1("pop", (name, py.None()))
            .map(|v| !v.is_none())
    };
    let pinned = (private || private_voice) && pop(BUILDER)?;
    let older: Vec<_> = prior.try_iter()?.collect::<PyResult<_>>()?;
    let mut recent = Vec::new();
    for receipt in std::iter::once(completed).chain(older.iter().rev()) {
        if receipt.is_none() {
            continue;
        }
        let name = receipt
            .getattr("call")?
            .getattr("name")?
            .extract::<String>()?;
        if pop(&name)? && verified(&module, receipt)? {
            recent.push(name);
        }
    }
    let mut fresh = if catalog.is_empty() {
        vec![]
    } else {
        fresh_choices(text, &catalog, completed, &module)?
    };
    if completed.is_none() && !prior.is_truthy()? {
        if private && fresh.len() < MAX_DIRECT {
            let hint_type = py
                .import("eva.application.tool_vocabulary")?
                .getattr("RecentToolHint")?;
            let mut hints = Vec::new();
            for entry in history.try_iter()? {
                let item = entry?;
                if item.get_type().is(&hint_type) {
                    hints.push(item.getattr("name")?.extract::<String>()?);
                }
            }
            if let [name] = hints.as_slice() {
                if catalog.contains(name)? && !SEARCH.contains(&name.as_str()) {
                    fresh.push(name.clone());
                    let mut seen = HashSet::new();
                    fresh.retain(|s| seen.insert(s.clone()));
                }
            }
        }
        if fresh.is_empty() {
            fresh = specialist(text, &catalog, deferred, &module)?;
        }
    }
    if fresh.is_empty() && !completed.is_none() {
        let call = completed.getattr("call")?;
        let name = call.getattr("name")?.extract::<String>()?;
        if recent.contains(&name)
            && call
                .getattr("arguments")?
                .call_method1("get", ("operation",))?
                .eq("read_status")?
        {
            if let Some(next) = py
                .import("eva.application.tool_vocabulary")?
                .getattr("GENERAL_COMPANIONS")?
                .call_method1("get", (name,))?
                .extract::<Option<String>>()?
            {
                if catalog.contains(&next)? && deferred.contains(&next)? {
                    fresh.push(next);
                }
            }
        }
    }
    recent.truncate(MAX_DIRECT - usize::from(!fresh.is_empty()));
    recent.extend(fresh);
    recent.truncate(MAX_DIRECT);
    if pinned {
        recent.push(BUILDER.to_owned());
    }
    Ok(recent)
}
