//! Contact, current evidence and optional style projections share one scope.
//! HTTP, database reads and atomic person-card updates stay on the adapter.
use super::*;

const ADAPTER: &str = "eva.adapters.projection.hindsight";

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(retention_contact, m)?)?;
    m.add_function(wrap_pyfunction!(retention_style_context, m)?)?;
    m.add_function(wrap_pyfunction!(retention_presence, m)?)
}

fn private_context(query: &Obj<'_>) -> PyResult<bool> {
    let subjects = query.getattr("subject_ids")?;
    if !subjects.is_truthy()? || !subjects.contains(query.getattr("principal_id")?)? {
        return Err(PyErr::from_value(query.py().import(ADAPTER)?.call_method1(
            "HindsightMemoryScopeError",
            ("memory recall must include the admitted principal",),
        )?));
    }
    query.getattr("audience")?.getattr("kind")?.eq("private_person")
}

fn shielded(shield: &Obj<'_>) -> PyResult<bool> {
    Ok(shield.is_truthy()? && shield.call0()?.is_truthy()?)
}

#[pyfunction]
fn retention_style_context<'p>(py: Python<'p>, owner: &Obj<'p>, query: &Obj<'p>) -> PyResult<Obj<'p>> {
    if !private_context(query)? || !owner.getattr("_private_source_resolver")?.is_none() {
        return Ok(py.None().into_bound(py));
    }
    let shield = owner.getattr("_private_shield")?;
    if shielded(&shield)? {
        return Ok(py.None().into_bound(py));
    }
    let principals = owner.call_method1("_private_recall_principals", (query,))?;
    let bank = owner.call_method1(
        "ensure_bank",
        (query.getattr("tenant_id")?, query.getattr("installation_id")?),
    )?;
    let style = owner.call_method1("_recall_style_mirror", (bank, query.getattr("principal_id")?))?;
    if principals.ne(owner.call_method1("_private_recall_principals", (query,))?)? || shielded(&shield)? {
        return Ok(py.None().into_bound(py));
    }
    Ok(style)
}

#[pyfunction]
fn retention_contact<'p>(py: Python<'p>, owner: &Obj<'p>, query: &Obj<'p>) -> PyResult<Obj<'p>> {
    let private = private_context(query)?;
    let principals = owner.call_method1("_private_recall_principals", (query,))?;
    if private
        && !owner.getattr("_person_card_file")?.is_none()
        && principals.contains(owner.getattr("_person_card_owner_principal_id")?)?
    {
        owner.call_method1(
            "_maybe_schedule_person_card_refresh",
            (query.getattr("tenant_id")?, query.getattr("installation_id")?),
        )?;
    }
    // A native style summary cannot establish current journal revisions.
    let empty = owner.call_method1("_empty_presence", (query,))?;
    let mut checked = None;
    let current = presence(py, owner, query, &empty, &mut checked)?;
    let after = match checked {
        Some(verified) => verified,
        None => owner.call_method1("_private_recall_principals", (query,))?,
    };
    if principals.ne(after)? {
        return owner.call_method1("_empty_presence", (query,));
    }
    Ok(current)
}

#[pyfunction]
pub(crate) fn retention_presence<'p>(
    py: Python<'p>,
    owner: &Obj<'p>,
    query: &Obj<'p>,
    memory: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    presence(py, owner, query, memory, &mut None)
}

fn presence<'p>(
    py: Python<'p>,
    owner: &Obj<'p>,
    query: &Obj<'p>,
    memory: &Obj<'p>,
    checked: &mut Option<Obj<'p>>,
) -> PyResult<Obj<'p>> {
    let private = query.getattr("audience")?.getattr("kind")?.eq("private_person")?;
    let shield = if private {
        owner.getattr("_private_shield")?
    } else {
        py.None().into_bound(py)
    };
    if shielded(&shield)? {
        return owner.call_method1("_empty_presence", (query,));
    }
    let journal = private && !owner.getattr("_private_source_resolver")?.is_none();
    // Even an empty semantic selection can receive a new journal correction.
    let mut current = if journal
        || memory.getattr("confirmed_facts")?.is_truthy()?
        || !memory.getattr("preference_hint")?.is_none()
    {
        let (recall, facts, hint) = super::private::current_sources(py, owner, query, memory, checked)?;
        let style = if journal {
            py.None().into_bound(py)
        } else {
            memory.getattr("style_mirror")?
        };
        py.import(ADAPTER)?
            .call_method1("PresenceMemory", (recall, facts, style, hint))?
    } else {
        memory.clone()
    };
    let development = owner.getattr("_development_projection")?;
    // Only the source-only path can use the post-read check as its final
    // check. A later projection or privacy callback can cross another I/O
    // boundary. Always re-read the binding after either one.
    if !development.is_none() || !shield.is_none() {
        *checked = None;
    }
    if !development.is_none() {
        current = py
            .import("eva.application.housemate_development")?
            .call_method1("with_current_development", (current, query, development))?;
    }
    if shielded(&shield)? {
        return owner.call_method1("_empty_presence", (query,));
    }
    Ok(current)
}
