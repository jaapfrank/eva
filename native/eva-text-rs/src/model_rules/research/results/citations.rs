//! Render only the sources of a bound observation. Never use page titles as link labels.
use super::{get, hash, valid_content, Obj, SCOPE};
use pyo3::{
    exceptions::{PyTypeError, PyValueError},
    prelude::*,
    types::{PyBool, PyDict, PyList},
};
use regex::{Captures, Regex};
use std::{collections::HashSet, sync::LazyLock};

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(model_research_urls, m)?)?;
    m.add_function(wrap_pyfunction!(model_lookup_reply, m)?)
}

type Link = (String, String);

fn checked_links(receipt: &Obj<'_>, title: &Obj<'_>) -> PyResult<Vec<Link>> {
    let py = receipt.py();
    let data = receipt.getattr("output")?;
    let result = get(&data, "result")?;
    let proof = get(&data, "proof")?;
    if !get(&data, "status")?.eq("verified")?
        || !get(&data, "verification_scope")?.eq(SCOPE)?
        || !result.is_instance_of::<PyDict>()
        || !proof.is_instance_of::<PyDict>()
    {
        return Ok(vec![]);
    }
    let evidence = get(&proof, "evidence")?;
    let Ok(text) = get(&result, "content")?.extract::<String>() else {
        return Ok(vec![]);
    };
    let sources = get(&result, "sources")?;
    if !evidence.is_instance_of::<PyDict>()
        || !sources.is_instance_of::<PyList>()
        || !get(&result, "verification_scope")?.eq(SCOPE)?
        || !get(&result, "question")?.eq(get(
            &receipt.getattr("call")?.getattr("arguments")?,
            "question",
        )?)?
        || !get(&result, "title")?.eq(title)?
        || !valid_content(&result, &text)?
    {
        return Ok(vec![]);
    }
    let digest = match hash(&result) {
        Ok(value) => value,
        Err(e) if e.is_instance_of::<PyTypeError>(py) || e.is_instance_of::<PyValueError>(py) => {
            return Ok(vec![])
        }
        Err(e) => return Err(e),
    };
    if !get(&evidence, "artifact_sha256")?.eq(digest)? {
        return Ok(vec![]);
    }
    let parse = py.import("urllib.parse")?.getattr("urlsplit")?;
    let mut links = vec![];
    for item in sources.try_iter()? {
        let row = item?;
        if !row.is_instance_of::<PyDict>() {
            continue;
        }
        let Ok(url) = get(&row, "url")?.extract::<String>() else {
            continue;
        };
        if !url.starts_with("https://")
            || url.chars().count() > 2048
            || url.chars().any(|c| {
                c.is_whitespace() || c.is_ascii_control() || matches!(c, '<' | '>' | '"' | '\\')
            })
        {
            continue;
        }
        let host = (|| -> PyResult<Option<String>> {
            let parts = parse.call1((&url,))?;
            if !parts.getattr("username")?.is_none() || parts.getattr("port")?.eq(0)? {
                return Ok(None);
            }
            parts.getattr("hostname")?.extract()
        })();
        match host {
            Ok(Some(host)) if !host.is_empty() => links.push((url, host)),
            Err(e) if !e.is_instance_of::<PyValueError>(py) => return Err(e),
            _ => (),
        }
    }
    Ok(links)
}

#[pyfunction]
fn model_research_urls(receipt: &Obj<'_>, title: &Obj<'_>) -> PyResult<Vec<String>> {
    Ok(checked_links(receipt, title)?
        .into_iter()
        .map(|(url, _)| url)
        .collect())
}

fn script(body: &str, links: &HashSet<String>) -> String {
    static INLINE: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"\(\s*\[[^\]]+\]\(https?://[^)]+\)\s*\)").unwrap());
    static LABEL: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"\[([^\]]+)\]\(https?://[^)]+\)").unwrap());
    static BRACKET: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"\(\s*https?://[^\s)]+\s*\)").unwrap());
    static LINK: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"https?://\S+").unwrap());
    static PUNCT: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\s+([.,!?;:])").unwrap());
    let text = INLINE.replace_all(body, "");
    let text = LABEL.replace_all(&text, "$1");
    let text = BRACKET.replace_all(&text, "");
    let text = LINK.replace_all(&text, |m: &Captures<'_>| {
        if links.contains(&m[0]) {
            m[0].to_owned()
        } else {
            String::new()
        }
    });
    PUNCT
        .replace_all(&text, "$1")
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
}

fn written(body: &str, links: &[Link], limit: usize) -> Option<String> {
    static INLINE: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"\[([^\]\n]+)\]\(https://[^)\s]+\)").unwrap());
    static INVALID: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"(?i)://|www\.|[\[\]<>]|\x60{3}").unwrap());
    let mut text = body.to_owned();
    let mut seen = HashSet::new();
    let mut refs = vec![];
    for (url, host) in links {
        if seen.insert(url.as_str()) {
            for label in [host.as_str(), host.strip_prefix("www.").unwrap_or(host)] {
                text = text.replace(&format!("([{label}]({url}))"), "");
            }
            refs.push(format!("[{host}]({url})"));
        }
    }
    // A provider may append bare source lines. Move only complete, cited
    // lines to the bibliography; unrelated or embedded URLs need review.
    let text = INLINE.replace_all(&text, "$1");
    let mut text = text.trim();
    while let Some((before, last)) = text.rsplit_once('\n') {
        if !seen.contains(last.trim()) {
            break;
        }
        text = before.trim_end();
    }
    if text.is_empty() || INVALID.is_match(text) {
        return None;
    }
    let reply = format!("{text}\n\n{}", refs.join(" · "));
    (reply.split_whitespace().count() <= limit.min(90) && reply.chars().count() <= 3500)
        .then_some(reply)
}

#[pyfunction]
fn model_lookup_reply(
    receipt: &Obj<'_>,
    spoken: bool,
    show_links: bool,
    maximum_words: Option<usize>,
) -> PyResult<Option<String>> {
    let call = receipt.getattr("call")?;
    let data = receipt.getattr("output")?;
    let result = get(&data, "result")?;
    let py = receipt.py();
    if !call.getattr("name")?.eq("search_public_info")?
        || !get(&call.getattr("arguments")?, "answer_directly")?.is(PyBool::new(py, true))
        || !get(&data, "status")?.eq("verified")?
        || !result.is_instance_of::<PyDict>()
    {
        return Ok(None);
    }
    let Ok(content) = get(&result, "content")?.extract::<String>() else {
        return Ok(None);
    };
    let sources = get(&result, "sources")?;
    if !sources.is_truthy()?
        || content.trim().is_empty()
        || (spoken && content.split_whitespace().count() > 120)
    {
        return Ok(None);
    }
    let body = content
        .rsplit_once("\n\n## Bronnen\n\n")
        .map_or(content.as_str(), |(prior, _)| prior)
        .trim();
    let mut citations = HashSet::new();
    if let Some(limit) = maximum_words {
        if !get(&data, "durable")?.is(PyBool::new(py, true))
            || !get(&data, "contract")?.eq("EvaConversationActionReceipt/v1")?
            || !get(&result, "source_coverage")?.eq("cited_topic_sources")?
        {
            return Ok(None);
        }
        let title = "Public lookup".into_pyobject(py)?;
        let links = checked_links(receipt, &title)?;
        if links.is_empty()
            || links.len() != sources.len()?
            || links
                .iter()
                .any(|(url, _)| url.contains(['[', ']', '(', ')']))
        {
            return Ok(None);
        }
        if !spoken {
            return Ok(written(body, &links, limit));
        }
        if show_links {
            citations.extend(links.into_iter().map(|(url, _)| url))
        }
    } else {
        if !spoken
            || !get(&result, "verification_scope")?.eq(SCOPE)?
            || !valid_content(&result, &content)?
        {
            return Ok(None);
        }
        if show_links {
            for row in sources.try_iter()? {
                let item = row?;
                if item.is_instance_of::<PyDict>() {
                    if let Ok(url) = get(&item, "url")?.extract::<String>() {
                        citations.insert(url);
                    }
                }
            }
        }
    }
    let text = script(body, &citations);
    Ok((!text.is_empty()
        && maximum_words.is_none_or(|limit| text.split_whitespace().count() <= limit))
    .then_some(text))
}
