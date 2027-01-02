//! Source decisions only. The host resolves identity, verifies durable URLs
//! and supplies fresh observations. No private query or answer is cached here.
use super::Obj;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyTuple};

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(public_fact_claim, m)?)?;
    m.add_function(wrap_pyfunction!(public_fact_witnesses, m)?)?;
    m.add_function(wrap_pyfunction!(public_fact_hint, m)?)?;
    m.add_function(wrap_pyfunction!(public_lookup_proof, m)?)
}

fn get<'p>(value: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    Ok(value.cast::<PyDict>()?.get_item(key)?.unwrap_or_else(|| value.py().None().into_bound(value.py())))
}

fn invalid() -> PyErr {
    PyValueError::new_err("no unique current public statement")
}

fn starts_by(date: &str, today: &str) -> bool {
    if !date.is_ascii() || date.len() != 21 || !date.starts_with('+') || !date.ends_with("T00:00:00Z") {
        return false;
    }
    let day = &date[1..11];
    // An unspecified month or day does not establish that the claim has started.
    day.bytes().enumerate().all(|(i, b)| if i == 4 || i == 7 { b == b'-' } else { b.is_ascii_digit() })
        && day.replace("-00", "-99").as_str() <= today
}

#[pyfunction]
fn public_fact_claim<'p>(claims: &Obj<'p>, prop: &str, today: &str) -> PyResult<Obj<'p>> {
    let rows = claims.get_item(prop)?;
    let mut preferred = false;
    let mut current = None;
    let mut ambiguous = false;
    for row in rows.try_iter()? {
        let row = row?;
        let rank = row.get_item("rank")?;
        if rank.eq("preferred")? && !preferred {
            preferred = true;
            current = None;
            ambiguous = false;
        }
        let target = if preferred { "preferred" } else { "normal" };
        if rank.ne(target)? {
            continue;
        }
        let qualifiers = row.cast::<PyDict>()?.get_item("qualifiers")?;
        if let Some(q) = &qualifiers {
            if q.contains("P582")? {
                continue;
            }
        }
        ambiguous |= current.replace((row, qualifiers)).is_some();
    }
    let (row, qualifiers) = current.filter(|_| !ambiguous).ok_or_else(invalid)?;
    if row.get_item("mainsnak")?.get_item("property")?.ne(prop)? {
        return Err(invalid());
    }
    let Some(qualifiers) = qualifiers else { return Ok(row) };
    if qualifiers.contains("P585")? {
        return Err(invalid());
    }
    if qualifiers.contains("P580")? {
        for start in qualifiers.get_item("P580")?.try_iter()? {
            let time = start?.get_item("datavalue")?.get_item("value")?.get_item("time")?;
            if !starts_by(time.extract()?, today) {
                return Err(invalid());
            }
        }
    }
    Ok(row)
}

fn matches_proof(text: &Obj<'_>, proof: &Obj<'_>) -> PyResult<bool> {
    let digest = text.py().import("hashlib")?.call_method1("sha256", (text.call_method0("encode")?,))?
        .call_method0("hexdigest")?;
    digest.eq(proof)
}

type Reading<'p> = (Obj<'p>, Obj<'p>);

#[pyfunction(signature = (prop, hint, data=None, article=None))]
fn public_fact_witnesses<'p>(
    prop: &str,
    hint: &Obj<'p>,
    data: Option<&Bound<'p, PyTuple>>,
    article: Option<&Bound<'p, PyTuple>>,
) -> PyResult<Option<Reading<'p>>> {
    if let (Some(data), Some(article)) = (data, article) {
        let left = data.get_item(0)?.call_method0("casefold")?;
        let right = article.get_item(0)?.call_method0("casefold")?;
        if left.ne(right)? {
            return Ok(None);
        }
        let (first, second) = if article.get_item(2)?.lt(data.get_item(2)?)? {
            (article, data)
        } else {
            (data, article)
        };
        return Ok(Some((first.get_item(0)?, first.get_item(1)?.add(second.get_item(1)?)?)));
    }
    let Some(single) = data.or(article) else { return Ok(None) };
    let text = single.get_item(0)?;
    let accepted = if hint.is_truthy()? {
        matches_proof(&text, &get(hint, "proof")?)?
    } else {
        data.is_some() && matches!(prop, "P36" | "P17")
    };
    if accepted {
        Ok(Some((text, single.get_item(1)?)))
    } else {
        Ok(None)
    }
}

#[pyfunction]
fn public_fact_hint(result: &Obj<'_>, question: &str, hosts: Vec<String>) -> PyResult<Option<(String, String)>> {
    if !result.is_instance_of::<PyDict>() || get(result, "provider")?.ne("wikidata+nlwiki")?
        || get(result, "question")?.ne(question)?
    {
        return Ok(None);
    }
    let valid = matches!(hosts.as_slice(), [a, b] if
        (a == "www.wikidata.org" && b == "nl.wikipedia.org")
        || (a == "nl.wikipedia.org" && b == "www.wikidata.org"));
    if !valid {
        return Ok(None);
    }
    let proof = get(result, "content_sha256")?;
    let Ok(proof) = proof.extract::<&str>() else { return Ok(None) };
    Ok(super::valid_sha256(proof).then(|| (hosts[0].clone(), proof.to_owned())))
}

// Full replies receive the already verified URLs from the durable artifact
// reader. The direct audio path also accepts an in-flight verified result.
#[pyfunction]
fn public_lookup_proof<'p>(
    receipt: &Obj<'p>,
    spoken: bool,
    urls: Option<Vec<String>>,
) -> PyResult<Option<(String, Vec<String>)>> {
    let call = receipt.getattr("call")?;
    let output = receipt.getattr("output")?;
    let args = call.getattr("arguments")?;
    if call.getattr("name")?.ne("search_public_info")?
        || !get(&args, "answer_directly")?.is(pyo3::types::PyBool::new(receipt.py(), true))
        || get(&output, "status")?.ne("verified")?
    {
        return Ok(None);
    }
    let result = get(&output, "result")?;
    if !result.is_instance_of::<PyDict>() || get(&result, "verification_scope")?.ne("research_artifact_only")? {
        return Ok(None);
    }
    let sources = get(&result, "sources")?;
    let text = get(&result, "content")?;
    let (Ok(sources), Ok(body)) = (sources.cast::<PyList>(), text.extract::<&str>()) else { return Ok(None) };
    let space = |c: char| c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c);
    if sources.is_empty() || body.trim_matches(space).is_empty()
        || (spoken && body.split(space).filter(|word| !word.is_empty()).count() > 120)
    {
        return Ok(None);
    }
    let links = if let Some(urls) = urls {
        if get(&result, "source_coverage")?.ne("cited_topic_sources")?
            || urls.len() != sources.len() || urls.iter().any(|url| url.contains(['[', ']', '(', ')']))
        {
            return Ok(None);
        }
        urls
    } else {
        if !spoken || get(&output, "durable")?.is(pyo3::types::PyBool::new(receipt.py(), true))
            || !matches_proof(&text, &get(&result, "content_sha256")?)?
        {
            return Ok(None);
        }
        let mut urls = Vec::new();
        for row in sources.iter() {
            if let Ok(source) = row.cast::<PyDict>() {
                if let Some(url) = source.get_item("url")? {
                    if let Ok(url) = url.extract::<String>() {
                        urls.push(url);
                    }
                }
            }
        }
        urls
    };
    let answer = body.rsplit_once("\n\n## Bronnen\n\n").map_or(body, |(text, _)| text);
    Ok(Some((answer.trim_matches(space).to_owned(), links)))
}
