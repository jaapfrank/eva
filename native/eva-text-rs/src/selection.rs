//! Consume the scoped, post-lock evidence cursor in thread/sequence order.
//! Retain only one source fingerprint and the authorized outputs. A dispatch
//! claim always wins, even if it follows a valid retention receipt.
use crate::memory::Obj;
use pyo3::exceptions::{PyRuntimeError, PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyString};
use sha2::{Digest, Sha256};
use std::collections::BTreeSet;
use std::fmt::Write;

fn digest(text: &str) -> String {
    let mut hex = String::with_capacity(64);
    for byte in Sha256::digest(text.as_bytes()) {
        write!(hex, "{byte:02x}").expect("writing to String");
    }
    hex
}

struct Candidate<'py> {
    person: String,
    document: String,
    content_hash: String,
    matched: bool,
    latest: Option<Obj<'py>>,
}

struct Selection<'py> {
    people: BTreeSet<String>,
    claims: Vec<(String, String)>,
    recovery: bool,
    reservations: Bound<'py, PyDict>,
    verified: Obj<'py>,
    parse_time: Obj<'py>,
}

impl<'py> Selection<'py> {
    fn source(
        &self,
        store: &Obj<'py>,
        row: &Obj<'py>,
        now: &Obj<'py>,
    ) -> PyResult<Option<Candidate<'py>>> {
        let data = row.get_item(2)?;
        let Ok(data) = data.cast::<PyDict>() else {
            return Ok(None);
        };
        if let Some(erased) = data.get_item("content_erasure")? {
            if erased.is_truthy()? {
                return Ok(None);
            }
        }
        // Keep the authoritative wire decoder and the household identity
        // rule shared with ingestion. Never infer an audience from JSON keys.
        let doc = store.call_method1("_document_from_data", (data,))?;
        if !doc.getattr("tenant_id")?.eq(store.getattr("_tenant_id")?)?
            || !doc
                .getattr("installation_id")?
                .eq(store.getattr("_installation_id")?)?
        {
            return Ok(None);
        }
        let person = doc.getattr("principal_id")?;
        let kind = doc.getattr("audience")?.getattr("kind")?;
        if !(kind.eq("private_person")?
            || (kind.eq("household")? && self.verified.call1((&person,))?.is_truthy()?))
        {
            return Ok(None);
        }
        let until = doc.getattr("retention_until")?;
        if !until.is_none() {
            let stamp = until.call_method1("replace", ("Z", "+00:00"))?;
            if self.parse_time.call1((stamp,))?.le(now)? {
                return Ok(None);
            }
        }
        let content_hash = match doc.getattr_opt("content_compaction")? {
            Some(proof) => proof.getattr("content_sha256")?.extract::<String>()?,
            None => digest(doc.getattr("content")?.cast::<PyString>()?.to_str()?),
        };
        Ok(Some(Candidate {
            person: person.extract()?,
            document: doc.getattr("document_id")?.extract()?,
            content_hash,
            matched: false,
            latest: None,
        }))
    }

    fn finish(&mut self, thread: String, candidate: Option<Candidate<'py>>) -> PyResult<()> {
        let Some(c) = candidate else {
            return Ok(());
        };
        let Some(latest) = c.latest else {
            return Ok(());
        };
        if !c.matched {
            return Ok(());
        }
        if self.recovery {
            // A legacy reservation could already have reached the provider.
            if let Some(reserved) = self.reservations.get_item(digest(&c.person))? {
                if !reserved.is_none() && reserved.ge(latest)? {
                    return Ok(());
                }
            }
            self.people.insert(c.person);
        } else {
            self.claims.push((thread, digest(&c.document)));
        }
        Ok(())
    }
}

type Results = (Vec<String>, Vec<(String, String)>);

#[pyfunction]
pub(super) fn memory_reflection_candidates<'py>(
    store: &Obj<'py>,
    events: &Obj<'py>,
    reserved_until: &Bound<'py, PyDict>,
    now: &Obj<'py>,
    recovery: bool,
) -> PyResult<Results> {
    let py = store.py();
    let mut selection = Selection {
        people: BTreeSet::new(),
        claims: Vec::new(),
        recovery,
        reservations: reserved_until.clone(),
        verified: py
            .import("eva.adapters.projection.hindsight")?
            .getattr("is_verified_person_principal")?,
        parse_time: py
            .import("datetime")?
            .getattr("datetime")?
            .getattr("fromisoformat")?,
    };
    let mut current = String::new();
    let mut candidate = None;
    for row in events.try_iter()? {
        let row = row?;
        let thread = row.get_item(0)?.extract::<String>()?;
        let event = row.get_item(1)?;
        if current != thread {
            selection.finish(current, candidate.take())?;
            current = thread;
            if event.eq("MEMORY_RETAIN_QUEUED")? {
                candidate = match selection.source(store, &row, now) {
                    Err(e)
                        if e.is_instance_of::<PyRuntimeError>(py)
                            || e.is_instance_of::<PyTypeError>(py)
                            || e.is_instance_of::<PyValueError>(py) =>
                    {
                        None
                    }
                    result => result?,
                };
            }
            continue;
        }
        let Some(ref mut c) = candidate else {
            continue;
        };
        if event.eq("MEMORY_REFLECTION_CLAIMED")? {
            candidate = None;
        } else if event.eq("MEMORY_RETAIN_SUCCEEDED")? {
            let stamp = row.get_item(3)?;
            if match &c.latest {
                None => true,
                Some(last) => stamp.gt(last)?,
            } {
                c.latest = Some(stamp);
            }
            let data = row.get_item(2)?;
            let Ok(data) = data.cast::<PyDict>() else {
                continue;
            };
            if let (Some(document), Some(hash)) = (
                data.get_item("document_id")?,
                data.get_item("content_sha256")?,
            ) {
                c.matched |= document.eq(&c.document)? && hash.eq(&c.content_hash)?;
            }
        }
    }
    selection.finish(current, candidate)?;
    Ok((selection.people.into_iter().collect(), selection.claims))
}
