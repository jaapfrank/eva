//! Current owner, original ingress and retention checks. The host resolves
//! revisions and compacted sources in the same read-only database snapshot.
use super::*;
use pyo3::types::PySlice;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(retention_private_channels, m)?)?;
    m.add_function(wrap_pyfunction!(retention_reference_keys, m)?)?;
    m.add_function(wrap_pyfunction!(retention_source_row, m)?)?;
    m.add_function(wrap_pyfunction!(retention_compacted_sources, m)?)?;
    m.add_function(wrap_pyfunction!(retention_source_excerpt, m)?)
}

fn check(api: &Obj<'_>, ok: bool, message: &'static str) -> PyResult<()> {
    if !ok {
        return Err(PyErr::from_value(
            api.call_method1("PeopleMemoryOverviewError", (message,))?,
        ));
    }
    Ok(())
}

#[pyfunction]
fn retention_private_channels<'p>(
    owner: &Obj<'p>,
    turn: &Obj<'p>,
    alias: &Obj<'p>,
) -> PyResult<Bound<'p, PyTuple>> {
    let py = owner.py();
    let principal = turn.getattr("principal_id")?;
    let audience = turn.getattr("audience")?;
    let channel = turn.getattr("conversation_id")?;
    let dashboard = format!("dashboard:{}", owner.getattr("_binding")?);
    let same_alias = !alias.is_none() && channel.eq(alias)?;
    let admitted = (principal.eq(owner.getattr("_owner")?.str()?)?
        && (channel.eq(&dashboard)? || channel.extract::<&str>()?.starts_with("voice:") || same_alias))
        || (same_alias && principal.eq(alias)?);
    if !admitted
        || turn.getattr("tenant_id")?.ne(owner.getattr("_tenant")?)?
        || turn
            .getattr("installation_id")?
            .ne(owner.getattr("_installation")?)?
        || audience.getattr("kind")?.ne("private_person")?
        || audience.getattr("principal_id")?.ne(&principal)?
        || !turn.getattr("project_id")?.is_none()
    {
        return Ok(PyTuple::empty(py));
    }
    if alias.is_none() {
        (dashboard,).into_pyobject(py)
    } else {
        (dashboard, alias).into_pyobject(py)
    }
}

// This is an optional index hint, never a proof of absence. Unknown keys
// still use the full lookup including every duplicate and expiry constraint.
#[pyfunction]
fn retention_reference_keys(edges: &Bound<'_, PyDict>) -> PyResult<Vec<Ref>> {
    let mut keys = BTreeSet::new();
    for (key, children) in edges.iter() {
        let (person, source, evidence) = key.extract::<Ref>()?;
        keys.insert((person.clone(), source.clone(), evidence));
        keys.insert((
            person.clone(),
            source.clone(),
            format!("conversation-reply:{source}"),
        ));
        if !children.is_none() {
            for pair in children.try_iter()? {
                let (source, proof) = pair?.extract::<(String, String)>()?;
                keys.insert((person.clone(), source.clone(), proof));
                keys.insert((
                    person.clone(),
                    source.clone(),
                    format!("conversation-reply:{source}"),
                ));
            }
        }
        if keys.len() > 256 {
            return Ok(Vec::new());
        }
    }
    Ok(keys.into_iter().collect())
}

pub(in crate::retention) fn verify<'p>(
    api: &Obj<'p>,
    row: &Obj<'p>,
    payload: &str,
    digest: &str,
    error: &'static str,
) -> PyResult<Obj<'p>> {
    let payload = row.getattr(payload)?;
    let expected = row
        .py()
        .import("builtins")?
        .call_method1("bytes", (row.getattr(digest)?,))?
        .call_method0("hex")?;
    check(
        api,
        api.call_method1("canonical_sha256", (&payload,))?.eq(expected)?,
        error,
    )?;
    Ok(payload)
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn retention_source_row<'p>(
    owner: &Obj<'p>,
    row: &Obj<'p>,
    owners: &Obj<'p>,
    alias: &Obj<'p>,
    stamp: &Obj<'p>,
    recent: bool,
    by_topic: bool,
    query: &Obj<'p>,
    requested: &Obj<'p>,
    recent_learning: bool,
) -> PyResult<(Obj<'p>, &'static str, Option<Obj<'p>>)> {
    let api = row.py().import(PEOPLE)?;
    let payload = verify(
        &api,
        row,
        "payload",
        "payload_sha256",
        "memory source hash differs",
    )?;
    let doc = api.call_method1(
        "conversation_memory_document_from_outbox_data",
        (payload.get_item("data")?,),
    )?;
    let person = doc.getattr("principal_id")?;
    let audience = doc.getattr("audience")?;
    let expiry = doc.getattr("retention_until")?;
    check(
        &api,
        owners.contains(&person)?
            && audience.getattr("kind")?.eq("private_person")?
            && audience.getattr("principal_id")?.eq(&person)?
            && doc.getattr("tenant_id")?.eq(owner.getattr("_tenant")?)?
            && doc
                .getattr("installation_id")?
                .eq(owner.getattr("_installation")?)?
            && (expiry.is_none() || expiry.gt(stamp)?),
        "memory source scope differs",
    )?;
    let dream = doc.getattr("retention_mode")?.eq("dream")?;
    let state = match row.getattr("phase")?.extract::<&str>()? {
        "memory_retained" => "retained",
        "memory_not_selected" => "not_selected",
        "memory_needs_help" => "needs_help",
        "memory_queued" if dream => "day_context",
        _ if dream => "dream_processing",
        _ => "pending",
    };
    if recent {
        let ingress = verify(
            &api,
            row,
            "day_ingress_payload",
            "day_ingress_payload_sha256",
            "recent private ingress hash differs",
        )?;
        let text = get(&ingress.get_item("data")?, "text")?;
        check(
            &api,
            bounded(&text, usize::MAX),
            "recent private ingress text is unavailable",
        )?;
        if by_topic {
            check(
                &api,
                !doc.is_instance(&api.getattr("CompactedPrivateMemorySource")?)?
                    && doc
                        .getattr("content")?
                        .eq(format!("Gebruiker (directe bron): {text}"))?,
                "private topic source differs",
            )?;
        }
    } else if !requested.is_none() {
        check(
            &api,
            doc.getattr("project_id")?.eq(query.getattr("project_id")?)?
                && query
                    .getattr("allowed_privacy_classes")?
                    .contains(doc.getattr("privacy_class")?)?
                && doc.getattr("occurred_at")?.le(stamp)?
                && (person.ne(alias)? || doc.getattr("conversation_id")?.eq(alias)?)
                && (recent_learning
                    || requested.contains((
                        &person,
                        doc.getattr("source_ref")?,
                        doc.getattr("evidence_ref")?,
                    ))?),
            "selected private source scope differs",
        )?;
        let ingress = verify(
            &api,
            row,
            "ingress_payload",
            "ingress_payload_sha256",
            "selected private ingress hash differs",
        )?;
        return Ok((doc, state, Some(get(&ingress, "data")?)));
    }
    Ok((doc, state, None))
}

// A compacted learning ingress can only use its exact ordinary day proof.
// Validate each selected row through the same gate as a single reference read.
#[pyfunction]
fn retention_compacted_sources<'p>(
    owner: &Obj<'p>,
    rows: &Obj<'p>,
    owners: &Obj<'p>,
    alias: &Obj<'p>,
    stamp: &Obj<'p>,
) -> PyResult<Bound<'p, PyDict>> {
    let py = owner.py();
    let result = PyDict::new(py);
    let compact = py.import(PEOPLE)?.getattr("CompactedPrivateMemorySource")?;
    let absent = py.None().into_bound(py);
    for row in rows.try_iter()? {
        let (doc, _, _) = retention_source_row(
            owner, &row?, owners, alias, stamp, false, false, &absent, &absent, false,
        )?;
        if doc.is_instance(&compact)? {
            let key = (
                doc.getattr("principal_id")?,
                doc.getattr("source_ref")?,
                doc.getattr("evidence_ref")?,
            );
            result.set_item(key, doc)?;
        }
    }
    Ok(result)
}

type Excerpt<'p> = (Option<Bound<'p, PyDict>>, Option<Bound<'p, PyTuple>>);

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn retention_source_excerpt<'p>(
    doc: &Obj<'p>,
    ingress: &Obj<'p>,
    ordinary: &Obj<'p>,
    binding: &Obj<'p>,
    at: &Obj<'p>,
    now: &Obj<'p>,
    learning: bool,
    recent_learning: bool,
    typed: bool,
) -> PyResult<Excerpt<'p>> {
    let py = doc.py();
    let api = py.import(PEOPLE)?;
    let compact = doc.is_instance(&api.getattr("CompactedPrivateMemorySource")?)?;
    const SCOPE: &str = "selected private ingress scope differs";
    check(
        &api,
        ingress.is_instance_of::<PyDict>()
            && get(ingress, "kind")?.eq("conversation_ingress")?
            && get(ingress, "principal_id")?.eq(doc.getattr("principal_id")?)?
            && get(ingress, "conversation_id")?.eq(doc.getattr("conversation_id")?)?
            && get(ingress, "message_id")?.eq(doc.getattr("source_ref")?)?
            && get(ingress, "project_id")?.eq(doc.getattr("project_id")?)?
            && !ingress.contains("content_erasure")?
            && at.le(now)?,
        SCOPE,
    )?;
    let text = get(ingress, "text")?;
    let proof = if !ordinary.is_none() || compact {
        let source = if compact { doc } else { ordinary };
        let proof = source.getattr("content_compaction")?;
        check(
            &api,
            source
                .getattr("conversation_id")?
                .eq(doc.getattr("conversation_id")?)?
                && source.getattr("project_id")?.eq(doc.getattr("project_id")?)?
                && source.getattr("occurred_at")?.eq(doc.getattr("occurred_at")?)?
                && get(ingress, "content_compaction")?.eq(proof.call_method0("to_wire")?)?
                && !ingress.contains("text")?
                && !ingress.contains("text_sha256")?,
            if compact {
                SCOPE
            } else {
                "learning compacted source differs"
            },
        )?;
        Some(proof)
    } else {
        check(&api, bounded(&text, usize::MAX), SCOPE)?;
        None
    };
    if !binding.is_none() {
        let original = get(ingress, "observation_binding")?;
        check(
            &api,
            doc.getattr("evidence_ref")?
                .eq(format!("observation-binding:{binding}"))?
                && original.is_instance_of::<PyDict>()
                && get(&original, "binding_sha256")?.eq(binding)?,
            "selected private source observation binding differs",
        )?;
    }
    check(
        &api,
        !compact || !(learning || recent_learning),
        "typed learning cannot use expired day text",
    )?;
    let time = at
        .call_method1("astimezone", (api.getattr("UTC")?,))?
        .call_method1("strftime", ("%Y-%m-%dT%H:%M:%SZ",))?;
    let initial = if !compact && (learning || typed) {
        let digest = match &proof {
            Some(proof) => proof.getattr("ingress_text_sha256")?,
            None => sha(&text)?,
        };
        Some((doc, digest, &time, &text).into_pyobject(py)?)
    } else {
        None
    };
    if learning {
        return Ok((None, initial));
    }
    let source = PyDict::new(py);
    for field in ["source_ref", "evidence_ref", "principal_id", "project_id"] {
        source.set_item(field, doc.getattr(field)?)?;
    }
    source.set_item("occurred_at", time)?;
    let truncated = !text.is_none() && text.len()? > 4096;
    if truncated {
        const SUFFIX: &str = "\n[Fragment; overige oorspronkelijke tekst niet opgenomen.]";
        let prefix = text.get_item(PySlice::new(py, 0, 4096 - SUFFIX.len() as isize, 1))?;
        source.set_item("text", format!("{prefix}{SUFFIX}"))?;
    } else {
        source.set_item("text", text)?;
    }
    source.set_item("truncated", truncated)?;
    if let Some(proof) = proof {
        source.set_item("raw_state", "compacted")?;
        source.set_item("compacted_at", proof.getattr("compacted_at")?)?;
        source.set_item(
            "content_sha256",
            proof.getattr(if compact {
                "content_sha256"
            } else {
                "ingress_text_sha256"
            })?,
        )?;
    }
    Ok((Some(source), initial))
}
