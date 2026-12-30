//! Preserve provider ranking on ties, enforce source authority before use,
//! and charge the same text budget across linked, project and global banks.
use super::*;
use pyo3::types::{PyBool, PyFloat};
use std::collections::HashMap;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(memory_observation_candidates, m)?)?;
    m.add_function(wrap_pyfunction!(memory_recall_presence, m)?)
}

fn strings(data: &Obj<'_>) -> PyResult<bool> {
    let Ok(data) = data.cast::<PyDict>() else { return Ok(false) };
    Ok(data.iter().all(|(k, v)| k.is_instance_of::<PyString>() && v.is_instance_of::<PyString>()))
}

fn provenance(data: &Obj<'_>, prefix: &str) -> PyResult<bool> {
    for key in ["source_ref", "evidence_ref"] {
        if !get(data, key)?.extract::<&str>().is_ok_and(|s| s.starts_with(prefix)) {
            return Ok(false);
        }
    }
    Ok(true)
}
fn household(data: &Obj<'_>, id: &Obj<'_>) -> PyResult<bool> {
    let conv = get(data, "conversation_id")?;
    let Ok(conv) = conv.extract::<&str>() else { return Ok(false) };
    let prefix = format!("household:{id}:conversation:");
    Ok(conv.strip_prefix(&prefix).is_some_and(|s| !s.is_empty()) && provenance(data, &format!("{conv}:"))?)
}

#[pyfunction]
fn memory_observation_candidates<'p>(
    py: Python<'p>,
    observation: &Obj<'p>,
    facts: &Obj<'p>,
) -> PyResult<Option<Bound<'p, PyList>>> {
    let ids = get(observation, "source_fact_ids")?;
    if !ids.is_instance_of::<PyList>() || ids.len()? == 0 {
        return Ok(None);
    }
    let mut sources = Vec::with_capacity(ids.len()?);
    for id in ids.try_iter()? {
        let id = id?;
        if !id.is_instance_of::<PyString>() || id.len()? == 0 {
            return Ok(None);
        }
        let source = facts.call_method1("get", (id,))?;
        if !source.is_instance_of::<PyDict>() {
            return Ok(None);
        }
        sources.push(source);
    }
    let canonical_time = py.import(HINDSIGHT)?.getattr("_canonical_timestamp")?;
    let mut candidates = Vec::with_capacity(sources.len());
    for source in sources {
        let metadata = get(&source, "metadata")?;
        let mut timestamp = get(&source, "mentioned_at")?;
        if !timestamp.is_truthy()? {
            timestamp = get(&source, "occurred_start")?;
        }
        if !timestamp.is_truthy()? {
            timestamp = get(observation, "mentioned_at")?;
        }
        if !strings(&metadata)? || !timestamp.is_instance_of::<PyString>() {
            return Ok(None);
        }
        for key in ["principal_id", "source_ref", "evidence_ref"] {
            let item = get(&metadata, key)?;
            if item.is_none() || !(1..=1024).contains(&item.len()?) {
                return Ok(None);
            }
        }
        if !matches!(
            get(&metadata, "trust")?.extract::<&str>().ok(),
            Some("direct_user" | "verified_external" | "host_policy" | "model_inference_unconfirmed")
        ) {
            return Ok(None);
        }
        let at = canonical_time.call1((timestamp,))?.extract::<String>()?;
        candidates.push((at, metadata));
    }
    let first = &candidates[0].1;
    for (_, data) in &candidates {
        for key in [
            "principal_id",
            "privacy_class",
            "trust",
            "audience_kind",
            "audience_id",
            "household_id",
            "group_chat_id",
            "consent_operation_id",
            "project_id",
            "observation_binding_sha256",
        ] {
            if get(data, key)?.ne(get(first, key)?)? {
                return Ok(None);
            }
        }
        if get(data, "audience_kind")?.eq("household")? && !household(data, &get(data, "household_id")?)? {
            return Ok(None);
        }
    }
    // Multiple extracted facts can refer to one event. Preserve insertion order
    // and its newest metadata, rejecting a fourth distinct source as a whole.
    candidates.sort_by(|a, b| a.0.cmp(&b.0));
    let unique = PyDict::new(py);
    for (time, data) in candidates {
        let key = (data.get_item("principal_id")?, data.get_item("source_ref")?, data.get_item("evidence_ref")?);
        unique.set_item(key, (time, data.cast::<PyDict>()?.copy()?))?;
        if unique.len() > 3 {
            return Ok(None);
        }
    }
    Ok(Some(unique.values()))
}

const INVALID: &str = "Hindsight returned an invalid semantic memory";
struct Candidate<'p> {
    id: String,
    score: f64,
    raw: Obj<'p>,
}

fn ranked<'p>(batches: &Obj<'p>) -> PyResult<Vec<Candidate<'p>>> {
    let mut index = HashMap::<String, usize>::new();
    let mut rows: Vec<Candidate<'p>> = Vec::new();
    for batch in batches.try_iter()? {
        for raw in batch?.try_iter()? {
            let raw = raw?;
            let id = get(&raw, "id")?;
            let scores = get(&raw, "scores")?;
            if !id.is_instance_of::<PyString>() || id.len()? == 0 || !scores.is_instance_of::<PyDict>() {
                return protocol(raw.py(), INVALID);
            }
            let value = get(&scores, "final")?;
            if value.is_instance_of::<PyBool>()
                || !(value.is_instance_of::<PyInt>() || value.is_instance_of::<PyFloat>())
            {
                return protocol(raw.py(), INVALID);
            }
            let score = value.extract::<f64>()?;
            if !score.is_finite() || score < 0.0 {
                return protocol(raw.py(), INVALID);
            }
            let id = id.extract::<String>()?;
            if let Some(&pos) = index.get(&id) {
                if score > rows[pos].score {
                    rows[pos] = Candidate { id, score, raw };
                }
            } else {
                index.insert(id.clone(), rows.len());
                rows.push(Candidate { id, score, raw });
            }
        }
    }
    rows.sort_by(|a, b| b.score.partial_cmp(&a.score).unwrap_or(std::cmp::Ordering::Equal));
    Ok(rows)
}

fn allowed_subject(
    owner: &Obj<'_>,
    query: &Obj<'_>,
    audience: &Obj<'_>,
    private: &Obj<'_>,
    subject: &Obj<'_>,
    data: &Obj<'_>,
    kind: &str,
) -> PyResult<bool> {
    let py = owner.py();
    let returned_kind = get(data, "audience_kind")?;
    match kind {
        "telegram_group" => {
            let chat = audience.getattr("group_chat_id")?;
            if get(data, "audience_id")?.ne(audience.getattr("audience_id")?)?
                || returned_kind.ne(kind)?
                || get(data, "conversation_id")?.ne(query.getattr("conversation_id")?)?
                || get(data, "group_chat_id")?.ne(&chat)?
            {
                return scope_error(py, "Hindsight returned memory for another audience");
            }
            if !provenance(data, &format!("telegram:{chat}:"))? {
                return scope_error(py, "Hindsight group memory has cross-scope provenance");
            }
            if !subject.is_instance_of::<PyString>()
                || !get(data, "consent_operation_id")?.is_instance_of::<PyString>()
            {
                return scope_error(py, "Hindsight group memory lacks consent metadata");
            }
        }
        "household" => {
            let id = audience.getattr("household_id")?;
            if get(data, "audience_id")?.ne(audience.getattr("audience_id")?)?
                || returned_kind.ne(kind)?
                || get(data, "household_id")?.ne(&id)?
            {
                return scope_error(py, "Hindsight returned memory for another household audience");
            }
            if !household(data, &id)? {
                return scope_error(py, "Hindsight household memory has cross-scope provenance");
            }
        }
        _ => {
            if !returned_kind.is_none() && returned_kind.ne("private_person")? {
                return scope_error(py, "Hindsight returned shared memory for a private audience");
            }
            if !query.getattr("subject_ids")?.contains(subject)? && !private.contains(subject)? {
                return scope_error(py, "Hindsight returned memory for another subject");
            }
            if private.len()? > 1 {
                let id = get(data, "audience_id")?;
                if !private.contains(get(data, "principal_id")?)?
                    || (!id.is_none() && id.ne(format!("person:{subject}"))?)
                    || (subject.extract::<&str>()?.starts_with("telegram:")
                        && get(data, "conversation_id")?.ne(subject)?)
                {
                    return scope_error(py, "private alias source authority differs");
                }
            }
            return Ok(true);
        }
    }
    owner
        .call_method1("_active_source_consent", (audience, subject, get(data, "consent_operation_id")?))?
        .is_truthy()
}

#[pyfunction]
fn memory_recall_presence<'p>(
    py: Python<'p>,
    owner: &Obj<'p>,
    query: &Obj<'p>,
    batches: &Obj<'p>,
    plan: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let private = &plan.get_item(0)?;
    let binding = &plan.get_item(2)?;
    let config = owner.getattr("_config")?;
    let audience = query.getattr("audience")?;
    let kind = audience.getattr("kind")?.extract::<String>()?;
    let shared = matches!(kind.as_str(), "telegram_group" | "household");
    let limit = config.getattr("recall_max_tokens")?.extract::<usize>()?.saturating_mul(4);
    let maximum = query.getattr("maximum_facts")?.extract::<usize>()?;
    let rows = ranked(batches)?;
    let selected = PyList::empty(py);
    let confirmed = PyList::empty(py);
    let excluded = PyDict::new(py);
    // An observation missing its source must not consume the one low-score exception.
    let mut best = None;
    for row in &rows {
        if best.is_none() {
            let authorized = if get(&row.raw, "type")?.eq("observation")? {
                get(&row.raw, "_eva_source_metadata")?.is_instance_of::<PyDict>()
            } else {
                !shared || get(&row.raw, "metadata")?.is_truthy()?
            };
            if authorized {
                best = Some(&row.id);
            }
        }
    }
    let mut chars = 0;
    for row in &rows {
        let raw = &row.raw;
        let raw_kind = get(raw, "type")?;
        let memory_type = if raw_kind.is_truthy()? { raw_kind.extract::<&str>().unwrap_or("") } else { "world" };
        let origin = get(raw, "_eva_source_metadata")?;
        let data = if origin.is_instance_of::<PyDict>() {
            origin
        } else {
            if memory_type == "observation" {
                continue;
            }
            let value = get(raw, "metadata")?;
            if value.is_truthy()? {
                value
            } else {
                PyDict::new(py).into_any()
            }
        };
        let content = get(raw, "text")?;
        if !text(&content) || !matches!(memory_type, "world" | "experience" | "observation") || !strings(&data)? {
            return protocol(py, INVALID);
        }
        let fact = format!("hindsight:{}", row.id);
        if shared && data.len()? == 0 {
            excluded.set_item(fact, "missing_shared_source_authority")?;
            continue;
        }
        let media = get(raw, "_eva_memory_observation_binding_sha256")?;
        let floor = if !binding.is_none() && media.eq(binding)? {
            "exact_binding_minimum_final_score"
        } else {
            "minimum_final_score"
        };
        if row.score < config.getattr(floor)?.extract::<f64>()? && (Some(&row.id) != best || row.score == 0.0) {
            continue;
        }
        if !shared && private.len()? > 1 && !get(&data, "principal_id")?.is_truthy()? {
            let audience_id = get(&data, "audience_id")?;
            let audience_kind = get(&data, "audience_kind")?;
            if (audience_kind.is_none() || audience_kind.eq("private_person")?)
                && (audience_id.is_none() || audience_id.eq(audience.getattr("audience_id")?)?)
            {
                excluded.set_item(fact, "missing_private_source_authority")?;
                continue;
            }
        }
        // As before, charge before dynamic consent checks. Deduplication by
        // provider id is already complete and prefixing the id is one-to-one.
        let size = content.len()?;
        if size > limit - chars {
            continue;
        }
        chars += size;
        let subject = data.call_method1("get", ("principal_id", query.getattr("principal_id")?))?;
        if !allowed_subject(owner, query, &audience, private, &subject, &data, &kind)? {
            continue;
        }
        let project = data.call_method1("get", ("project_id", get(raw, "_eva_memory_project_id")?))?;
        if !project.is_none() && project.ne(query.getattr("project_id")?)? {
            continue;
        }
        let returned = data.call_method1("get", ("observation_binding_sha256", media))?;
        if !returned.is_none() && returned.ne(binding)? {
            continue;
        }
        let privacy = data.call_method1("get", ("privacy_class", "internal"))?;
        if !query.getattr("allowed_privacy_classes")?.contains(privacy)? {
            continue;
        }
        let trust = if memory_type == "observation" {
            "model_inference_unconfirmed".to_owned()
        } else {
            data.call_method1("get", ("trust", "host_policy"))?.extract::<String>()?
        };
        if !matches!(
            trust.as_str(),
            "direct_user"
                | "verified_external"
                | "host_policy"
                | "model_inference_unconfirmed"
                | "legacy_unverified"
        ) {
            return protocol(py, "Hindsight returned memory with invalid trust");
        }
        crate::retention::append_recalled(
            query, raw, &data, &fact, &subject, memory_type, &trust, &selected, &confirmed,
        )?;
        if confirmed.len() >= maximum {
            break;
        }
    }
    if kind == "household" && !owner.call_method1("_household_admitted", (&audience,))?.is_truthy()? {
        return owner.call_method1("_empty_presence", (query,));
    }
    let api = py.import(HINDSIGHT)?;
    let kwargs = PyDict::new(py);
    kwargs.set_item("projection_version", api.getattr("_PROJECTION_VERSION")?)?;
    kwargs.set_item("selected", selected)?;
    kwargs.set_item("excluded_reasons", excluded)?;
    let recall = query.call_method("build_recall", (), Some(&kwargs))?;
    // Journal-backed turns accept only current revisions with source proof.
    let style = if shared || !owner.getattr("_private_source_resolver")?.is_none() {
        py.None().into_bound(py)
    } else {
        owner.call_method1("_recall_style_mirror", (plan.get_item(3)?, query.getattr("principal_id")?))?
    };
    let memory = api.call_method1("PresenceMemory", (&recall, confirmed.to_tuple(), style))?;
    if private.ne(owner.call_method1("_private_recall_principals", (query,))?)? {
        return owner.call_method1("_empty_presence", (query,));
    }
    if api.getattr("_LOGGER")?.call_method1("isEnabledFor", (py.import("logging")?.getattr("INFO")?,))?.is_truthy()? {
        let results = PyList::new(py, rows.iter().map(|row| &row.raw))?;
        owner.call_method1("_log_selection", (query, results, recall))?;
    }
    crate::retention::retention_presence(py, owner, query, &memory)
}
