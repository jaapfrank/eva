//! Eva owns the audience, request identity and proof policy. Hindsight owns
//! the extraction model, API and storage; HTTP stays on the transport adapter.
use super::*;
use pyo3::types::{PyInt, PyList};
use std::collections::HashSet;
const HS: &str = "eva.adapters.projection.hindsight";
const LIMIT: usize = 262144;
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(retention_variants, m)?)?;
    m.add_function(wrap_pyfunction!(retention_response, m)?)?;
    m.add_function(wrap_pyfunction!(retention_reflection, m)?)?;
    m.add_function(wrap_pyfunction!(retention_evidence, m)?)?;
    m.add_function(wrap_pyfunction!(retention_plan, m)?)?;
    m.add_function(wrap_pyfunction!(retention_item, m)?)?;
    m.add_function(wrap_pyfunction!(retention_prepare, m)?)?;
    m.add_function(wrap_pyfunction!(retention_send, m)?)?;
    m.add_function(wrap_pyfunction!(retention_selection, m)?)?;
    m.add_function(wrap_pyfunction!(retention_counts, m)?)?;
    m.add_function(wrap_pyfunction!(retention_style, m)?)?;
    m.add_function(wrap_pyfunction!(retention_wait, m)?)
}
fn fail<T>(py: Python<'_>, kind: &str, message: &str) -> PyResult<T> {
    Err(PyErr::from_value(py.import(HS)?.call_method1(kind, (message,))?))
}
fn scope<T>(py: Python<'_>, message: &str) -> PyResult<T> {
    fail(py, "HindsightMemoryScopeError", message)
}
fn protocol<T>(py: Python<'_>, message: &str) -> PyResult<T> {
    fail(py, "HindsightProjectionProtocolError", message)
}
fn yes(value: &Obj<'_>) -> PyResult<bool> {
    Ok(value.is_instance_of::<PyBool>() && value.is_truthy()?)
}

fn admitted(owner: &Obj<'_>, audience: &Obj<'_>, reference: &Obj<'_>) -> PyResult<bool> {
    Ok(!reference.is_none()
        && owner.call_method1("_active_reference", (audience, audience.getattr("principal_id")?))?
            .eq(reference)?)
}

#[pyfunction]
fn retention_item<'p>(
    py: Python<'p>,
    owner: &Obj<'p>,
    doc: &Obj<'p>,
    ensure: bool,
    enrich: bool,
) -> PyResult<(Obj<'p>, Bound<'p, PyDict>)> {
    let a = doc.getattr("audience")?;
    let kind = a.getattr("kind")?;
    let principal = doc.getattr("principal_id")?;
    let metadata = PyDict::new(py);
    let tags = PyList::empty(py);
    tags.append("eva-memory")?;
    let api = py.import(HS)?;
    let tag = if kind.eq("private_person")? {
        owner.call_method1("_person_tag", (&principal,))?
    } else {
        metadata.set_item("audience_id", a.getattr("audience_id")?)?;
        metadata.set_item("audience_kind", &kind)?;
        if kind.eq("household")? {
            let reference = a.getattr("household_consent_ref")?;
            if !admitted(owner, &a, &reference)? {
                return scope(py, "household memory mandate is not active and exact");
            }
            let id = a.getattr("household_id")?;
            metadata.set_item("household_id", &id)?;
            metadata.set_item("consent_operation_id", reference.getattr("operation_id")?)?;
            owner.call_method1("_household_tag", (id,))?
        } else {
            let reference = a.getattr("consent_ref")?;
            if !admitted(owner, &a, &reference)? {
                return scope(py, "Telegram group memory consent is not active and exact");
            }
            let chat = a.getattr("group_chat_id")?;
            let prefix = format!("telegram:{chat}:");
            const ERROR: &str = "Telegram group memory document is not bound to its group";
            if doc.getattr("conversation_id")?.ne(format!("telegram:{chat}"))? {
                return scope(py, ERROR);
            }
            for name in ["document_id", "source_ref", "evidence_ref"] {
                if !doc.getattr(name)?.extract::<&str>()?.starts_with(&prefix) {
                    return scope(py, ERROR);
                }
            }
            metadata.set_item("group_chat_id", &chat)?;
            metadata.set_item("consent_operation_id", reference.getattr("operation_id")?)?;
            owner.call_method1("_group_tag", (chat,))?
        }
    };
    tags.append(&tag)?;
    if kind.eq("household")?
        && api.call_method1("is_verified_person_principal", (&principal,))?.is_truthy()?
    {
        tags.append(owner.call_method1("_style_scope_tag", (&principal,))?)?;
    }
    let installation = doc.getattr("installation_id")?;
    let project = doc.getattr("project_id")?;
    let evidence = doc.getattr("evidence_ref")?;
    let marker = api.getattr("_OBSERVATION_EVIDENCE_PREFIX")?;
    let partition = if let Some(value) = evidence.extract::<&str>()?.strip_prefix(marker.extract::<&str>()?) {
        if value.len() != 64 || !value.bytes().all(|c| matches!(c,b'0'..=b'9'|b'a'..=b'f')) {
            return scope(py, "observation memory evidence binding is invalid");
        }
        metadata.set_item("observation_binding_sha256", value)?;
        owner.call_method1("_observation_partition", (&installation, value))?
    } else if project.is_none() {
        installation
    } else {
        owner.call_method1("_project_partition", (&installation, &project))?
    };
    let bank = owner.call_method1(
        if ensure { "ensure_bank" } else { "_bank_id" },
        (doc.getattr("tenant_id")?, partition),
    )?;
    for key in [
        "conversation_id",
        "evidence_ref",
        "installation_id",
        "principal_id",
        "privacy_class",
        "source_ref",
        "trust",
    ] {
        metadata.set_item(key, doc.getattr(key)?)?;
    }
    for key in ["project_id", "retention_until"] {
        let value = doc.getattr(key)?;
        if !value.is_none() {
            metadata.set_item(key, value)?;
        }
    }
    metadata.set_item("selection_policy", "later-useful-knowledge-v2")?;
    let item = PyDict::new(py);
    item.set_item("content", doc.getattr("content")?)?;
    item.set_item("timestamp", doc.getattr("occurred_at")?)?;
    item.set_item("context", owner.call_method1("_exchange_context", (doc, enrich))?)?;
    item.set_item("document_id", doc.getattr("document_id")?)?;
    item.set_item("update_mode", "replace")?;
    item.set_item("metadata", metadata)?;
    item.set_item("tags", tags)?;
    item.set_item("observation_scopes", vec![vec![tag]])?;
    Ok((bank, item))
}

fn request<'p>(
    py: Python<'p>,
    bank: &Obj<'p>,
    items: &Bound<'p, PyList>,
    label: &str,
    single: bool,
) -> PyResult<Bound<'p, PyDict>> {
    let key = PyList::empty(py);
    key.append(bank)?;
    if single {
        key.append(items.get_item(0)?)?;
    } else {
        key.append(items)?;
    }
    let uuid = py.import("uuid")?;
    let operation = uuid.call_method1(
        "uuid5",
        (uuid.getattr("NAMESPACE_URL")?, format!("{label}:{}", canonical(key.as_any())?)),
    )?;
    let body = PyDict::new(py);
    body.set_item("items", items)?;
    body.set_item("async", true)?;
    body.set_item("operation_id", operation.str()?)?;
    Ok(body)
}

#[pyfunction]
fn retention_prepare<'p>(
    py: Python<'p>,
    owner: &Obj<'p>,
    docs: &Obj<'p>,
    mode: &str,
) -> PyResult<(Obj<'p>, Bound<'p, PyDict>)> {
    let dream = mode == "dream";
    let single = mode == "single";
    if mode == "import" {
        if !(1..=64).contains(&docs.len()?) {
            return scope(py, "memory batch must contain 1..64 documents");
        }
        let first = docs.get_item(0)?;
        let mut ids = HashSet::new();
        let mut bytes = 0;
        const ERROR: &str = "memory batch differs in private scope or exceeds its budget";
        for doc in docs.try_iter()? {
            let doc = doc?;
            for field in ["tenant_id", "installation_id", "principal_id"] {
                if doc.getattr(field)?.ne(first.getattr(field)?)? {
                    return scope(py, ERROR);
                }
            }
            bytes += doc.getattr("content")?.extract::<&str>()?.len();
            if bytes > 1048576
                || doc.getattr("audience")?.getattr("kind")?.ne("private_person")?
                || !ids.insert(doc.getattr("document_id")?.extract::<String>()?)
            {
                return scope(py, ERROR);
            }
        }
    }
    let args = PyDict::new(py);
    if dream {
        args.set_item("_ensure_bank", false)?;
        args.set_item("_enrich_context", false)?;
    }
    let items = PyList::empty(py);
    let mut bank = py.None().into_bound(py);
    for doc in docs.try_iter()? {
        let pair = owner.call_method("_conversation_item", (doc?,), Some(&args))?;
        let current = pair.get_item(0)?;
        if bank.is_none() {
            bank = current;
        } else if bank.ne(current)? {
            return scope(
                py,
                if dream {
                    "dream batch spans different banks"
                } else {
                    "memory batch spans different banks"
                },
            );
        }
        let item = pair.get_item(1)?;
        if dream {
            item.set_item("strategy", "eva-ordinary-dream-v1")?;
            item.get_item("metadata")?.set_item("retention_mode", "dream")?;
        }
        items.append(item)?;
    }
    let name = if dream {
        "EvaDreamMemoryBatchRetain/v1"
    } else if single {
        "EvaMemoryRetain/v2"
    } else {
        "EvaMemoryBatchRetain/v1"
    };
    let body = request(py, &bank, &items, name, single)?;
    if dream {
        // Enrichment must never alter the durable retry identity. Share source
        // text and metadata; copy only item headers that gain a new context.
        let encode = py.import(HS)?.getattr("canonical_json_bytes")?;
        if !owner.getattr("_exchange_context_resolver")?.is_none() {
            let enriched = PyList::empty(py);
            for (i, item) in items.iter().enumerate() {
                let context = owner.call_method1("_exchange_context", (docs.get_item(i)?, true))?;
                if item.get_item("context")?.ne(&context)? {
                    let copy = item.cast::<PyDict>()?.copy()?;
                    copy.set_item("context", context)?;
                    enriched.append(copy)?;
                } else {
                    enriched.append(item)?;
                }
            }
            body.set_item("items", enriched)?;
            if encode.call1((&body,))?.len()? <= LIMIT {
                return Ok((bank, body));
            }
            body.set_item("items", &items)?;
        }
        if encode.call1((&body,))?.len()? > LIMIT {
            if encode.call1((&items,))?.len()? > LIMIT {
                return scope(py, "dream batch serialized items exceed 256 KiB");
            }
            return scope(py, "dream batch serialized request exceeds 256 KiB");
        }
    }
    Ok((bank, body))
}

#[pyfunction]
fn retention_send<'p>(
    py: Python<'p>,
    owner: &Obj<'p>,
    bank: &Obj<'p>,
    body: &Obj<'p>,
    mode: &str,
) -> PyResult<(Obj<'p>, Obj<'p>)> {
    let response = owner
        .call_method1("_request", ("POST", format!("/v1/default/banks/{bank}/memories"), body))?
        .get_item(1)?;
    let op = get(&response, "operation_id")?;
    let count = get(&response, "items_count")?;
    let valid = yes(&get(&response, "success")?)?
        && yes(&get(&response, "async")?)?
        && count.eq(body.get_item("items")?.len()?)?
        && match mode {
            "dream" => {
                get(&response, "bank_id")?.eq(bank)?
                    && count.is_exact_instance_of::<PyInt>()
                    && op.eq(body.get_item("operation_id")?)?
            }
            "single" => op.eq(body.get_item("operation_id")?)?,
            _ => op.is_instance_of::<PyString>() && op.is_truthy()?,
        };
    if !valid {
        return protocol(
            py,
            match mode {
                "dream" => "Hindsight did not acknowledge the exact dream batch",
                "single" => "Hindsight did not acknowledge exactly one memory document",
                _ => "Hindsight did not acknowledge the exact memory batch",
            },
        );
    }
    let kw = PyDict::new(py);
    kw.set_item("retry_existing_failure", true)?;
    let completed = owner.call_method("_wait_for_operation", (bank, &op), Some(&kw))?;
    Ok((op, completed))
}

#[pyfunction]
fn retention_selection<'p>(py: Python<'p>, doc: &Obj<'p>, completed: &Obj<'p>) -> PyResult<(Obj<'p>, bool)> {
    let meta = get(completed, "result_metadata")?;
    if !meta.is_instance_of::<PyDict>() {
        return Ok((py.None().into_bound(py), false));
    }
    let units = get(&meta, "unit_ids_count")?;
    let errors = get(&meta, "extraction_errors_count")?;
    for n in [&units, &errors] {
        if !n.is_none() && (!n.is_exact_instance_of::<PyInt>() || n.lt(0)?) {
            return protocol(py, "Hindsight selection counts are invalid");
        }
    }
    let empty = units.eq(0)?
        && errors.eq(0)?
        && doc.getattr("audience")?.getattr("kind")?.eq("private_person")?
        && doc.getattr("trust")?.eq("direct_user")?
        && doc.getattr("document_id")?.eq(format!(
            "{}:exchange:{}",
            doc.getattr("conversation_id")?,
            doc.getattr("source_ref")?
        ))?;
    Ok((units, empty))
}

#[pyfunction]
fn retention_counts<'p>(
    py: Python<'p>,
    owner: &Obj<'p>,
    bank: &Obj<'p>,
    request: &Obj<'p>,
    completed: &Obj<'p>,
) -> PyResult<(Bound<'p, PyDict>, bool)> {
    let meta = get(completed, "result_metadata")?;
    const ERROR: &str = "Hindsight dream batch has no clean measured outcome";
    if !meta.is_instance_of::<PyDict>() {
        return protocol(py, ERROR);
    }
    let units = get(&meta, "unit_ids_count")?;
    let errors = get(&meta, "extraction_errors_count")?;
    if !units.is_exact_instance_of::<PyInt>()
        || units.lt(0)?
        || !errors.is_exact_instance_of::<PyInt>()
        || errors.ne(0)?
    {
        return protocol(py, ERROR);
    }
    let counts = PyDict::new(py);
    let kw = PyDict::new(py);
    kw.set_item("allow_absent", false)?;
    for item in request.get_item("items")?.try_iter()? {
        let item = item?;
        let count = owner.call_method("_dream_document_count", (bank, &item), Some(&kw))?;
        if !count.is_exact_instance_of::<PyInt>() {
            return protocol(py, "Hindsight dream document count missing");
        }
        counts.set_item(item.get_item("document_id")?, count)?;
    }
    if py.import("builtins")?.call_method1("sum", (counts.values(),))?.ne(&units)? {
        return protocol(py, "Hindsight dream document counts differ from batch outcome");
    }
    Ok((counts, units.gt(0)?))
}

#[pyfunction]
fn retention_style<'p>(py: Python<'p>, response: &Obj<'p>, id: &Obj<'p>) -> PyResult<Option<Obj<'p>>> {
    if get(response, "id")?.ne(id)? {
        return protocol(py, "Hindsight style mirror identity differs");
    }
    let reflected = get(response, "reflect_response")?;
    if !reflected.is_instance_of::<PyDict>() {
        return Ok(None);
    }
    let sources = get(&reflected, "based_on")?;
    let Ok(data) = sources.cast::<PyDict>() else { return Ok(None) };
    if !data.iter().any(|(_, v)| v.cast::<PyList>().is_ok_and(|items| !items.is_empty())) {
        return Ok(None);
    }
    let value = get(response, "content")?;
    if !bounded(&value, 4096) || value.extract::<&str>()?.len() > 4096 {
        return protocol(py, "Hindsight style mirror content is invalid");
    }
    let stripped = value.call_method0("strip")?;
    if stripped.call_method1("rstrip", (".",))?.eq("Geen onderbouwde communicatievoorkeuren bekend")? {
        return Ok(None);
    }
    Ok(Some(stripped))
}

#[pyfunction]
fn retention_wait<'p>(
    py: Python<'p>,
    owner: &Obj<'p>,
    bank: &str,
    op: &str,
    retry: bool,
) -> PyResult<Obj<'p>> {
    let time = py.import(HS)?.getattr("time")?;
    let clock = time.getattr("monotonic")?;
    let deadline = clock.call0()?.extract::<f64>()?
        + owner.getattr("_config")?.getattr("timeout_seconds")?.extract::<f64>()?;
    let path = format!("/v1/default/banks/{bank}/operations/{op}");
    let mut first = retry;
    loop {
        let response = owner.call_method1("_request", ("GET", &path))?.get_item(1)?;
        if get(&response, "operation_id")?.ne(op)? {
            return protocol(py, "Hindsight operation identity differs");
        }
        let status = get(&response, "status")?;
        match status.extract::<&str>().ok() {
            Some("completed") => return Ok(response),
            Some("failed") if first => {
                first = false;
                let kw = PyDict::new(py);
                kw.set_item(
                    "allowed_statuses",
                    py.import("builtins")?.call_method1("frozenset", ((409,),))?,
                )?;
                let result = owner.call_method("_request", ("POST", format!("{path}/retry")), Some(&kw))?;
                let replay = result.get_item(1)?;
                if result.get_item(0)?.ne(409)?
                    && (!yes(&get(&replay, "success")?)? || get(&replay, "operation_id")?.ne(op)?)
                {
                    return protocol(py, "Hindsight did not acknowledge the exact operation retry");
                }
                continue;
            }
            Some("failed" | "cancelled") => {
                return fail(
                    py,
                    "HindsightProjectionError",
                    &format!("Hindsight retain operation ended as {status}"),
                )
            }
            Some("pending" | "processing") => {}
            _ => return protocol(py, "Hindsight operation status is invalid"),
        }
        first = false;
        if clock.call0()?.extract::<f64>()? >= deadline {
            return fail(
                py,
                "HindsightProjectionUnavailable",
                "Hindsight retain operation exceeded its deadline",
            );
        }
        time.call_method1("sleep", (0.25,))?;
    }
}

// Keep case-folding and the lexical definition shared with the adapter. Only
// three implicit anchors can win, even for long natural-language instructions.
#[pyfunction]
fn retention_variants<'p>(
    py: Python<'p>,
    text: &str,
    purpose: Option<&str>,
) -> PyResult<Bound<'p, pyo3::types::PyTuple>> {
    let api = py.import(HS)?;
    let fold = |s: &str| PyString::new(py, s).call_method0("casefold")?.extract::<String>();
    let original = fold(text)?;
    let mut variants = vec![text.to_owned()];
    for (marker, limit) in [("_BOUND_QUERY_MARKER", 5), ("_PLANNED_QUERY_MARKER", 7)] {
        let label = api.getattr(marker)?;
        let marker = label.extract::<&str>()?;
        let parts = if limit == 5 { text.rsplit_once(marker) } else { text.split_once(marker) };
        if let Some((_, tail)) = parts {
            let mut seen = HashSet::from([original]);
            for part in tail.split([',', ';', '\n']) {
                let anchor = part.trim_matches([' ', '.', ':', '-']);
                if !anchor.is_empty() && seen.insert(fold(anchor)?) {
                    variants.push(anchor.to_owned());
                    if variants.len() == limit {
                        break;
                    }
                }
            }
            return pyo3::types::PyTuple::new(py, variants);
        }
    }
    if purpose != Some("private_opportunity_review") {
        let ignored = api.getattr("_IMPLICIT_ANCHOR_NON_TOPICS")?;
        let mut seen = HashSet::new();
        let mut best: Vec<(usize, String, String)> = Vec::with_capacity(4);
        for found in api.getattr("_ANCHOR_TOKEN")?.call_method1("finditer", (text,))?.try_iter()? {
            let word = found?.call_method1("group", (0,))?;
            let key = word.call_method0("casefold")?.extract::<String>()?;
            if ignored.contains(&key)? || !seen.insert(key.clone()) {
                continue;
            }
            let n = word.len()?;
            let index = best.partition_point(|(len, _, _)| *len >= n);
            if index < 3 {
                best.insert(index, (n, key, word.extract::<String>()?));
                best.truncate(3);
            }
        }
        for (_, key, anchor) in best {
            if key != original {
                variants.push(anchor);
            }
        }
    }
    pyo3::types::PyTuple::new(py, variants)
}

// Never trust provider-supplied Eva fields. A derived learning observation
// needs one and the same complete, verified identity across all contributors.
#[pyfunction]
fn retention_response<'p>(
    py: Python<'p>,
    owner: &Obj<'p>,
    response: &Obj<'p>,
    project: &Obj<'p>,
    binding: &Obj<'p>,
) -> PyResult<Bound<'p, PyList>> {
    let results = get(response, "results")?;
    let Ok(items) = results.cast::<PyList>() else {
        return protocol(py, "Hindsight recall response has no result list");
    };
    if items.iter().any(|item| !item.is_instance_of::<PyDict>()) {
        return protocol(py, "Hindsight recall result is not an object");
    }
    let raw = get(response, "source_facts")?;
    let facts = if raw.is_none() {
        PyDict::new(py)
    } else if let Ok(data) = raw.cast::<PyDict>() {
        data.clone()
    } else {
        return protocol(py, "Hindsight recall source facts are invalid");
    };
    let out = PyList::empty(py);
    'item: for raw in items.iter() {
        let item = raw.cast::<PyDict>()?.copy()?;
        for key in ["_eva_source_metadata", "_eva_observation_source_refs"] {
            if item.contains(key)? {
                item.del_item(key)?;
            }
        }
        item.set_item("_eva_memory_project_id", project)?;
        item.set_item("_eva_memory_observation_binding_sha256", binding)?;
        if get(&item, "type")?.eq("observation")? {
            let ids = item.get_item("source_fact_ids")?.unwrap_or_else(|| PyList::empty(py).into_any());
            let Ok(ids) = ids.cast::<PyList>() else { continue };
            let human = py
                .import("eva.application.human_understanding")?
                .getattr("is_human_understanding_reference")?;
            let mut learning = 0;
            let mut identity: Option<(Obj<'p>, Obj<'p>)> = None;
            for id in ids.iter() {
                if !id.is_instance_of::<PyString>() {
                    continue 'item;
                }
                let Some(source) = facts.get_item(id)? else { continue };
                if !source.is_instance_of::<PyDict>() {
                    continue;
                }
                let info = get(&source, "metadata")?;
                if !info.is_instance_of::<PyDict>() {
                    continue;
                }
                let evidence = get(&info, "evidence_ref")?;
                if human.call1((&evidence,))?.is_truthy()? {
                    let reference = get(&info, "source_ref")?;
                    if let Some((prev, proof)) = &identity {
                        if prev.ne(&reference)? || proof.ne(&evidence)? {
                            continue 'item;
                        }
                    }
                    identity = Some((reference, evidence));
                    learning += 1;
                }
            }
            if learning != 0 && learning != ids.len() {
                continue;
            }
            let candidates = owner.call_method1("_observation_source_candidates", (&item, &facts))?;
            if candidates.is_none() {
                if learning != 0 {
                    continue;
                }
            } else {
                let refs = PyList::empty(py);
                let mut latest: Option<Obj<'p>> = None;
                for pair in candidates.try_iter()? {
                    let pair = pair?;
                    let when = pair.get_item(0)?;
                    let info = pair.get_item(1)?;
                    let update = match &latest {
                        None => true,
                        Some(t) => when.gt(t)?,
                    };
                    if update {
                        latest = Some(when);
                        item.set_item("_eva_source_metadata", &info)?;
                    }
                    let data = PyDict::new(py);
                    for key in ["principal_id", "source_ref", "evidence_ref"] {
                        data.set_item(key, info.get_item(key)?)?;
                    }
                    refs.append(data)?;
                }
                item.set_item("_eva_observation_source_refs", refs)?;
            }
        }
        out.append(item)?;
    }
    Ok(out)
}

fn configured(
    row: &Obj<'_>,
    trigger: &Bound<'_, PyDict>,
    question: &Obj<'_>,
    tags: &Obj<'_>,
    shared: bool,
) -> PyResult<bool> {
    let applied = get(row, "trigger")?;
    if !applied.is_instance_of::<PyDict>() || get(row, "source_query")?.ne(question)? {
        return Ok(false);
    }
    for (key, value) in trigger.iter() {
        if applied.call_method1("get", (key,))?.ne(&value)? {
            return Ok(false);
        }
    }
    if shared {
        let existing = get(row, "tags")?;
        let mut actual = vec![];
        if let Ok(items) = existing.cast::<PyList>() {
            for tag in items.iter() {
                if tag.is_instance_of::<PyString>() {
                    actual.push(tag.extract::<String>()?);
                }
            }
        }
        actual.sort_unstable();
        if actual != tags.extract::<Vec<String>>()? {
            return Ok(false);
        }
    }
    Ok(true)
}

// Avoid scheduling a second reflection after a successful operation. Refresh
// only after checking the exact audience, prompt and admitted trigger.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn retention_reflection<'p>(
    py: Python<'p>,
    owner: &Obj<'p>,
    bank: &str,
    id: &str,
    status: i32,
    existing: &Obj<'p>,
    trigger: &Bound<'p, PyDict>,
    question: &Obj<'p>,
    tags: &Obj<'p>,
    shared: bool,
) -> PyResult<(&'static str, Option<String>)> {
    let path = format!("/v1/default/banks/{bank}/mental-models");
    let body = PyDict::new(py);
    body.set_item("source_query", question)?;
    body.set_item("trigger", trigger)?;
    if shared || status == 404 {
        body.set_item("tags", tags)?;
    }
    let (disposition, job, message) = if status == 404 {
        body.set_item("id", id)?;
        body.set_item("name", "Eva communication style mirror")?;
        body.set_item("max_tokens", 320)?;
        (
            "created",
            owner.call_method1("_request", ("POST", path, body))?,
            "Hindsight did not queue background reflection",
        )
    } else {
        if get(existing, "id")?.ne(id)? || !get(existing, "trigger")?.is_instance_of::<PyDict>() {
            return protocol(py, "Hindsight mental model metadata is invalid");
        }
        if !configured(existing, trigger, question, tags, shared)? {
            let updated =
                owner.call_method1("_request", ("PATCH", format!("{path}/{id}"), body))?.get_item(1)?;
            if get(&updated, "id")?.ne(id)? || !configured(&updated, trigger, question, tags, shared)? {
                return protocol(py, "Hindsight did not apply the admitted reflection configuration");
            }
        } else if owner.getattr("_skip_unchanged_reflections")?.is_truthy()?
            && owner.call_method1("_is_mental_model_up_to_date", (existing, bank, id))?.is_truthy()?
        {
            return Ok(("refreshed", None));
        }
        (
            "refreshed",
            owner.call_method1("_request", ("POST", format!("{path}/{id}/refresh")))?,
            "Hindsight did not queue the admitted background reflection",
        )
    };
    let operation = get(&job.get_item(1)?, "operation_id")?;
    if !operation.is_instance_of::<PyString>() || !operation.is_truthy()? {
        return protocol(py, message);
    }
    Ok((disposition, Some(operation.extract()?)))
}

#[pyfunction]
fn retention_evidence<'p>(
    py: Python<'p>,
    row: &Obj<'p>,
    content: &Obj<'p>,
) -> PyResult<(Option<Obj<'p>>, Option<Obj<'p>>, usize)> {
    if content.is_none() {
        return Ok((None, None, 0));
    }
    let sources = row.get_item("reflect_response")?.get_item("based_on")?;
    let mut count = 0;
    for (_, v) in sources.cast::<PyDict>()?.iter() {
        if let Ok(items) = v.cast::<PyList>() {
            count += items.len();
        }
    }
    let opts = PyDict::new(py);
    opts.set_item("sort_keys", true)?;
    opts.set_item("separators", (",", ":"))?;
    opts.set_item("ensure_ascii", false)?;
    opts.set_item("allow_nan", false)?;
    let serialized = py.import("json")?.call_method("dumps", (sources,), Some(&opts))?;
    let after = if count == 0 { None } else { Some(sha(content)?) };
    Ok((after, Some(sha(&serialized)?), count))
}

/// Resolve the audience before touching any bank. Prepare the bounded text
/// once per unique variant and share it across the authorized partitions.
#[pyfunction]
fn retention_plan<'p>(py: Python<'p>, owner: &Obj<'p>, query: &Obj<'p>) -> PyResult<Option<Obj<'p>>> {
    let principal = query.getattr("principal_id")?;
    let subjects = query.getattr("subject_ids")?;
    if !subjects.is_truthy()? || !subjects.contains(&principal)? {
        return scope(py, "memory recall must include the admitted principal");
    }
    let private = owner.call_method1("_private_recall_principals", (query,))?;
    let audience = query.getattr("audience")?;
    let kind = audience.getattr("kind")?;
    let project = query.getattr("project_id")?;
    let permissions = query.getattr("scope")?;
    let tags = if kind.eq("household")? {
        if !admitted(owner, &audience, &audience.getattr("household_consent_ref")?)? {
            return Ok(None);
        }
        owner.call_method1("_household_tag", (audience.getattr("household_id")?,))?
    } else if kind.eq("telegram_group")? {
        let group = audience.getattr("group_chat_id")?;
        let reference = audience.getattr("consent_ref")?;
        if group.is_none()
            || reference.is_none()
            || query.getattr("conversation_id")?.ne(format!("telegram:{group}"))?
            || !project.is_none()
            || permissions.contains("observation_binding_sha256")?
        {
            return scope(py, "Telegram group recall is not bound to its group");
        }
        if !admitted(owner, &audience, &reference)? {
            return Ok(None);
        }
        owner.call_method1("_group_tag", (group,))?
    } else {
        owner.call_method1("_require_private_recall_audience", (query,))?;
        let shield = owner.getattr("_private_shield")?;
        if shield.is_truthy()? && shield.call0()?.is_truthy()? {
            return Ok(None);
        }
        if private.len()? > 1 {
            let mut tags = vec![];
            for person in private.try_iter()? {
                tags.push(owner.call_method1("_person_tag", (person?,))?);
            }
            pyo3::types::PyTuple::new(py, tags)?.into_any()
        } else {
            owner.call_method1("_person_tag", (&principal,))?
        }
    };
    let binding = get(&permissions, "observation_binding_sha256")?;
    if !binding.is_none() && !hash(&binding) {
        return scope(py, "observation recall binding is invalid");
    }
    let tenant = query.getattr("tenant_id")?;
    let installation = query.getattr("installation_id")?;
    let global = owner.call_method1("ensure_bank", (&tenant, &installation))?;
    let none = py.None().into_bound(py);
    let mut banks = vec![(global.clone(), &none, &none)];
    for (field, partition, proof) in
        [(&project, "_project_partition", &none), (&binding, "_observation_partition", &binding)]
    {
        if !field.is_none() {
            let namespace = owner.call_method1(partition, (&installation, field))?;
            let bank = owner.call_method1("ensure_bank", (&tenant, namespace))?;
            banks.push((bank, &project, proof));
        }
    }
    let kwargs = PyDict::new(py);
    kwargs.set_item("query_purpose", query.getattr("query_purpose")?)?;
    let variants =
        owner.call_method("_recall_query_variants", (query.getattr("query_text")?,), Some(&kwargs))?;
    let requests = PyList::empty(py);
    let bound = py.import(HS)?.getattr("_bounded_recall_query")?;
    let mut seen = HashSet::new();
    for variant in variants.try_iter()? {
        let text = bound.call1((variant?,))?;
        if !seen.insert(text.extract::<String>()?) {
            continue;
        }
        for (bank, project, proof) in &banks {
            requests.append((&text, bank, *project, *proof))?;
        }
    }
    Ok(Some((private, tags, binding, global, requests).into_pyobject(py)?.into_any()))
}
