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

/// Validate each row's provenance even if another row shares its consent.
fn source_reference<'p>(
    query: &Obj<'p>,
    audience: &Obj<'p>,
    private: &Obj<'p>,
    subject: &Obj<'p>,
    data: &Obj<'p>,
    kind: &str,
) -> PyResult<Option<Obj<'p>>> {
    let py = query.py();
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
            return Ok(None);
        }
    }
    let (class, field, error) = if kind == "telegram_group" {
        ("TelegramGroupConsentReference", "group_chat_id", "Hindsight group memory has invalid consent metadata")
    } else {
        ("HouseholdConsentReference", "household_id", "Hindsight household memory lacks exact mandate")
    };
    let args = (subject, audience.getattr(field)?, get(data, "consent_operation_id")?);
    match py.import(HINDSIGHT)?.call_method1(class, args) {
        Ok(reference) => Ok(Some(reference)),
        Err(err) if err.is_instance_of::<pyo3::exceptions::PyValueError>(py) => scope_error(py, error),
        Err(err) => Err(err),
    }
}

fn active(owner: &Obj<'_>, audience: &Obj<'_>, reference: &Obj<'_>) -> PyResult<bool> {
    owner.call_method1("_active_reference", (audience, reference.getattr("principal_id")?))?.eq(reference)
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
    // Confine a decision to consecutive rows in this one post-HTTP result.
    // Never use the caller's pre-read permission as source permission.
    let mut last: Option<(Obj<'p>, bool)> = None;
    let grants = shared.then(|| PyDict::new(py));
    let mut chars = 0;
    for row in &rows {
        let previous = last.take();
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
        let reference = source_reference(query, &audience, private, &subject, &data, &kind)?;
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
        if let (Some(grants), Some(reference)) = (&grants, reference) {
            let allowed = match previous {
                Some((grant, allowed)) if grant.eq(&reference)? => allowed,
                _ => active(owner, &audience, &reference)?,
            };
            last = Some((reference.clone(), allowed));
            if !allowed {
                continue;
            }
            grants.set_item(reference, ())?;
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
    if !shared && private.ne(owner.call_method1("_private_recall_principals", (query,))?)? {
        return owner.call_method1("_empty_presence", (query,));
    }
    let logging = api.getattr("_LOGGER")?.call_method1("isEnabledFor", (py.import("logging")?.getattr("INFO")?,))?.is_truthy()?;
    if logging {
        let results = PyList::new(py, rows.iter().map(|row| &row.raw))?;
        owner.call_method1("_log_selection", (query, results, recall))?;
    }
    // Fresh shared rows contain no private journal fields. Avoid copying and
    // rewriting every fact as a private source when there is no other projection.
    let development = !owner.getattr("_development_projection")?.is_none();
    let current = if shared && !development {
        memory
    } else {
        crate::retention::retention_presence(py, owner, query, &memory)?
    };
    if let Some(grants) = grants {
        // Revalidate after optional callbacks, other principals' I/O and before
        // publishing. Include the requesting grant even for another author's facts.
        let household = kind == "household";
        let caller = audience.getattr(if household { "household_consent_ref" } else { "consent_ref" })?;
        let callbacks = logging || development;
        if household || !grants.is_empty() {
            grants.set_item(&caller, ())?;
        }
        for (reference, _) in grants.iter() {
            let just_checked = matches!(&last, Some((previous, true)) if previous.eq(&reference)?);
            if !just_checked || callbacks || (household && caller.eq(&reference)?) {
                last = None;
                if !active(owner, &audience, &reference)? {
                    return owner.call_method1("_empty_presence", (query,));
                }
            }
        }
    }
    Ok(current)
}
