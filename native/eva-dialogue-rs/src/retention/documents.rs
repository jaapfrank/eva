//! Source identity survives compaction; neither receipts nor references
//! are permission to manufacture a missing conversation.
use super::*;
use pyo3::exceptions::PyValueError;
use pyo3::types::PyInt;
const LIFECYCLE: &str = "eva.application.memory_source_lifecycle";
const IDENTITY: [&str; 7] = [
    "tenant_id",
    "installation_id",
    "principal_id",
    "conversation_id",
    "document_id",
    "source_ref",
    "evidence_ref",
];

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(retention_query, m)?)?;
    m.add_function(wrap_pyfunction!(retention_document, m)?)?;
    m.add_function(wrap_pyfunction!(retention_receipt, m)?)?;
    m.add_function(wrap_pyfunction!(retention_compaction, m)?)?;
    m.add_function(wrap_pyfunction!(retention_source, m)?)?;
    m.add_function(wrap_pyfunction!(retention_data, m)?)
}
fn household(conversation: &Obj<'_>, audience: &Obj<'_>) -> PyResult<bool> {
    let prefix = format!("household:{}:conversation:", audience.getattr("household_id")?);
    Ok(conversation
        .extract::<&str>()
        .is_ok_and(|s| s.strip_prefix(&prefix).is_some_and(|tail| !tail.is_empty())))
}

#[pyfunction]
fn retention_query(query: &Obj<'_>) -> PyResult<()> {
    let a = query.getattr("audience")?;
    valid(
        a.getattr("principal_id")?.eq(query.getattr("principal_id")?)?,
        "memory recall audience principal differs",
    )?;
    if a.getattr("kind")?.eq("household")? {
        let scope = PyDict::new(query.py());
        scope.set_item("kind", "household")?;
        scope.set_item("household_id", a.getattr("household_id")?)?;
        valid(
            query.getattr("scope")?.eq(scope)?
                && household(&query.getattr("conversation_id")?, &a)?
                && query.getattr("project_id")?.is_none(),
            "household recall is not bound to its audience",
        )?;
    }
    Ok(())
}

fn private_exchange(doc: &Obj<'_>, audience: &Obj<'_>) -> PyResult<bool> {
    Ok(audience.getattr("kind")?.eq("private_person")?
        && doc.getattr("trust")?.eq("direct_user")?
        && doc.getattr("project_id")?.is_none()
        && doc.getattr("document_id")?.eq(format!(
            "{}:exchange:{}",
            doc.getattr("conversation_id")?,
            doc.getattr("source_ref")?
        ))?)
}
fn privacy(doc: &Obj<'_>) -> PyResult<bool> {
    Ok(matches!(
        doc.getattr("privacy_class")?.extract::<&str>().ok(),
        Some("public" | "internal" | "confidential" | "restricted")
    ))
}
fn when<'p>(value: &Obj<'p>, message: &'static str) -> PyResult<Obj<'p>> {
    let py = value.py();
    py.import("datetime")?
        .getattr("datetime")?
        .call_method1("strptime", (value, "%Y-%m-%dT%H:%M:%SZ"))
        .map_err(|e| if e.is_instance_of::<PyValueError>(py) { PyValueError::new_err(message) } else { e })
}

#[pyfunction]
fn retention_document(doc: &Obj<'_>, compacted: bool) -> PyResult<()> {
    for name in IDENTITY {
        let v = doc.getattr(name)?;
        if compacted {
            valid(
                v.is_instance_of::<PyString>() && (1..=1024).contains(&v.len()?),
                "compacted source identity is invalid",
            )?;
        } else {
            valid(v.is_truthy()?, "memory document identifiers are required")?;
        }
    }
    let a = doc.getattr("audience")?;
    let conv = doc.getattr("conversation_id")?;
    let mode = doc.getattr("retention_mode")?;
    let until = doc.getattr("retention_until")?;
    if compacted {
        let api = doc.py().import(LIFECYCLE)?;
        let proof = doc.getattr("content_compaction")?;
        valid(
            a.is_instance(&api.getattr("MemoryAudience")?)?
                && mode.eq("dream")?
                && a.getattr("principal_id")?.eq(doc.getattr("principal_id")?)?
                && private_exchange(doc, &a)?
                && !conv
                    .call_method1("startswith", (api.getattr("NON_PRIVATE_DAY_PREFIXES")?,))?
                    .is_truthy()?
                && privacy(doc)?
                && proof.is_instance(&api.getattr("MemorySourceCompactionProof")?)?,
            "compacted source is not an ordinary private dream exchange",
        )?;
        let utc = api.getattr("_utc")?;
        let at = utc.call1((doc.getattr("occurred_at")?,))?;
        valid(
            until.is_none() || utc.call1((until,))?.ge(&at)?,
            "compacted source retention precedes its source",
        )?;
        return valid(
            at.call_method0("date")?
                .lt(utc.call1((proof.getattr("compacted_at")?,))?.call_method0("date")?)?,
            "compacted source is not from a previous UTC day",
        );
    }
    valid(
        a.getattr("principal_id")?.eq(doc.getattr("principal_id")?)?,
        "memory document audience author differs",
    )?;
    valid(mode.eq("immediate")? || mode.eq("dream")?, "memory document retention mode is invalid")?;
    valid(
        mode.ne("dream")? || private_exchange(doc, &a)?,
        "dream memory requires an ordinary private source exchange",
    )?;
    let project = doc.getattr("project_id")?;
    if a.getattr("kind")?.eq("household")? {
        const ERROR: &str = "household memory document has cross-scope provenance";
        valid(household(&conv, &a)? && project.is_none(), ERROR)?;
        let prefix = format!("{conv}:");
        for key in ["document_id", "source_ref", "evidence_ref"] {
            valid(doc.getattr(key)?.extract::<&str>()?.starts_with(&prefix), ERROR)?;
        }
    }
    let content = doc.getattr("content")?;
    let body = content.extract::<&str>()?;
    valid(
        body.chars().any(|c| !(c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c))),
        "memory document content is required",
    )?;
    valid(project.is_none() || bounded(&project, 200), "memory document project ID is invalid")?;
    valid(body.len() <= 1_048_576, "memory document exceeds one MiB")?;
    valid(privacy(doc)?, "memory document privacy class is invalid")?;
    valid(
        matches!(
            doc.getattr("trust")?.extract::<&str>().ok(),
            Some(
                "direct_user"
                    | "verified_external"
                    | "host_policy"
                    | "model_inference_unconfirmed"
                    | "legacy_unverified"
            )
        ),
        "memory document trust is invalid",
    )?;
    let at = when(&doc.getattr("occurred_at")?, "memory document timestamp must be canonical UTC")?;
    valid(
        until.is_none()
            || when(&until, "memory document retention deadline must be canonical UTC")?.ge(at)?,
        "memory document retention deadline precedes its source",
    )
}

fn selection(n: &Obj<'_>) -> PyResult<bool> {
    Ok(n.is_exact_instance_of::<PyInt>() && n.ge(0)?)
}

#[pyfunction]
fn retention_receipt(r: &Obj<'_>) -> PyResult<()> {
    valid(
        bounded(&r.getattr("bank_id")?, 512) && bounded(&r.getattr("document_id")?, 512),
        "memory retention receipt identifiers are invalid",
    )?;
    let content = r.getattr("content_sha256")?;
    content.extract::<&str>()?;
    valid(hash(&content), "memory retention receipt content hash is invalid")?;
    let disposition = r.getattr("disposition")?;
    valid(
        disposition.eq("retained")? || disposition.eq("not_selected")?,
        "memory retention receipt disposition is invalid",
    )?;
    let count = r.getattr("selected_fact_count")?;
    let op = r.getattr("operation_id")?;
    valid(count.is_none() || selection(&count)?, "memory retention selected fact count is invalid")?;
    valid(op.is_none() || bounded(&op, 512), "memory retention operation identity is invalid")?;
    valid(
        disposition.ne("not_selected")? || (count.eq(0)? && !op.is_none()),
        "unselected memory requires an exact zero selection operation",
    )
}

#[pyfunction]
fn retention_compaction(proof: &Obj<'_>) -> PyResult<()> {
    let api = proof.py().import(LIFECYCLE)?;
    valid(proof.getattr("contract")?.eq(api.getattr("CONTRACT")?)?, "compaction proof contract differs")?;
    api.call_method1("_utc", (proof.getattr("compacted_at")?,))?;
    for field in proof.getattr("__dataclass_fields__")?.try_iter()? {
        let field = field?;
        let name = field.extract::<&str>()?;
        if name.ends_with("sha256") {
            valid(hash(&proof.getattr(name)?), "compaction proof hash is invalid")?;
        }
    }
    valid(
        bounded(&proof.getattr("bank_id")?, 512) && bounded(&proof.getattr("operation_id")?, 512),
        "compaction proof identifier is invalid",
    )?;
    let count = proof.getattr("selected_fact_count")?;
    valid(selection(&count)?, "compaction proof requires a known selection count")?;
    valid(
        proof.getattr("disposition")?.eq(if count.eq(0)? { "not_selected" } else { "retained" })?,
        "compaction proof disposition differs from selection",
    )
}

#[pyfunction]
fn retention_source<'p>(data: &Obj<'p>) -> PyResult<Obj<'p>> {
    let err = "compacted source fields differ";
    valid(data.is_instance_of::<PyDict>(), err)?;
    let api = data.py().import(LIFECYCLE)?;
    let required =
        ["occurred_at", "privacy_class", "audience", "trust", "kind", "retention_mode", "content_compaction"];
    for field in IDENTITY.into_iter().chain(required) {
        valid(data.contains(field)?, err)?;
    }
    let optional = usize::from(data.contains("retention_until")?) + usize::from(data.contains("project_id")?);
    valid(
        data.len()? == IDENTITY.len() + required.len() + optional
            && data.get_item("kind")?.eq("hindsight_memory_document")?,
        err,
    )?;
    let proof = api.call_method1("compaction_proof_from_data", (data.get_item("content_compaction")?,))?;
    valid(
        proof.getattr("source_identity_sha256")?.eq(api.call_method1("source_identity_sha256", (data,))?)?,
        "compacted source identity hash differs",
    )?;
    let args = data.cast::<PyDict>()?.copy()?;
    args.del_item("kind")?;
    args.set_item("audience", super::audience::retention_audience_parse(&data.get_item("audience")?)?)?;
    args.set_item("content_compaction", &proof)?;
    let source = api.getattr("CompactedPrivateMemorySource")?.call((), Some(&args))?;
    let receipt = PyDict::new(data.py());
    receipt.set_item("document_id", source.getattr("document_id")?)?;
    for name in ["bank_id", "content_sha256", "operation_id", "selected_fact_count", "disposition"] {
        receipt.set_item(name, proof.getattr(name)?)?;
    }
    valid(
        api.call_method1("canonical_sha256", (receipt,))?.eq(proof.getattr("receipt_sha256")?)?,
        "compacted source receipt hash differs",
    )?;
    Ok(source)
}

#[pyfunction]
pub(super) fn retention_data<'p>(doc: &Obj<'p>) -> PyResult<Bound<'p, PyDict>> {
    let data = PyDict::new(doc.py());
    data.set_item("kind", "hindsight_memory_document")?;
    for key in IDENTITY.into_iter().chain(["occurred_at", "privacy_class", "content", "trust"]) {
        data.set_item(key, doc.getattr(key)?)?;
    }
    data.set_item("audience", super::audience::retention_audience_wire(&doc.getattr("audience")?)?)?;
    for key in ["project_id", "retention_until", "retention_mode"] {
        let v = doc.getattr(key)?;
        if if key == "retention_mode" { v.ne("immediate")? } else { !v.is_none() } {
            data.set_item(key, v)?;
        }
    }
    Ok(data)
}
