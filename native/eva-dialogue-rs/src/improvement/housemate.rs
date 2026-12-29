//! Only reference selected sources. Re-resolve them after erasures, corrections
//! or stopped projects and remove a cached projection even on read failure.
use super::*;
use pyo3::types::PyTuple;
use std::collections::{HashMap, HashSet};

const SELECTION: &str = "EvaDevelopmentSelection/v1";
const PROJECTS: usize = 2;
const DELTAS: usize = 3;
const BOUND: usize = 2048;
type Delta<'p> = (Obj<'p>, Obj<'p>, usize);
type Project<'p> = (Obj<'p>, Obj<'p>);

fn time<'p>(at: &Obj<'p>) -> PyResult<Obj<'p>> {
    at.py().import("eva.application.housemate_development")?.call_method1("_time", (at,))
}
fn encode<'p>(v: &Obj<'p>) -> PyResult<Obj<'p>> {
    v.py().import("eva.contracts.canonical_json")?.call_method1("canonical_json_bytes", (v,))
}
fn head<'p>(value: &Obj<'p>, source: &Obj<'p>, evidence: &Obj<'p>) -> PyResult<(Obj<'p>, usize)> {
    let py = value.py();
    let kw = PyDict::new(py);
    kw.set_item("source_ref", source)?;
    kw.set_item("evidence_ref", evidence)?;
    let records = py
        .import("eva.application.human_understanding")?
        .call_method("validate_human_understanding_context", (value,), Some(&kw))?
        .get_item("records")?;
    Ok((records.get_item(0)?, records.len()?))
}
fn recent<T>(current: HashMap<String, (String, T)>, limit: usize) -> Vec<T> {
    let mut rows: Vec<_> = current.into_iter().collect();
    rows.sort_unstable_by(|(a, (ta, _)), (b, (tb, _))| tb.cmp(ta).then_with(|| b.cmp(a)));
    rows.into_iter().take(limit).map(|(_, (_, v))| v).collect()
}
#[pyfunction]
fn development_deltas<'p>(
    sources: &Obj<'p>,
    principals: &Obj<'p>,
    now: &Obj<'p>,
) -> PyResult<Vec<Delta<'p>>> {
    let py = sources.py();
    let filtered = py
        .import("eva.application.preference_feedback")?
        .call_method1("without_local_adjustments", (sources,))?;
    let mut current = HashMap::new();
    for row in filtered.try_iter()? {
        let source = row?;
        let principal = get(&source, "principal_id")?;
        if !principals.contains(&principal)? {
            continue;
        }
        let result = (|| -> PyResult<()> {
            let (h, n) = head(
                &get(&source, "learning_context")?,
                &source.get_item("source_ref")?,
                &source.get_item("evidence_ref")?,
            )?;
            let record = h.get_item("record")?;
            let recorded = record.get_item("recorded_at")?;
            let review = record.get_item("review_at")?;
            if record.get_item("kind")?.ne("personality_delta")?
                || record.get_item("outcome")?.eq("refuted")?
                || recorded.gt(now)?
                || (!review.is_none() && review.le(now)?)
                || recorded.ne(source.get_item("occurred_at")?)?
            {
                return Ok(());
            }
            let r = object!(py,"principal_id"=>principal,"source_ref"=>h.get_item("source_ref")?,"evidence_ref"=>h.get_item("evidence_ref")?);
            current.insert(canonical(&r)?, (recorded.extract()?, (r, record, n)));
            Ok(())
        })();
        if let Err(e) = result {
            if !data_error(&e, py) && !e.is_instance_of::<PyIndexError>(py) {
                return Err(e);
            }
        }
    }
    Ok(recent(current, DELTAS))
}
fn active(status: &Obj<'_>) -> PyResult<bool> {
    Ok(status.eq("working")? || status.eq("attention")?)
}
fn projects<'p>(cards: &Obj<'p>, now: &Obj<'p>) -> PyResult<Vec<Project<'p>>> {
    let py = cards.py();
    let mut current = HashMap::new();
    for row in cards.try_iter()? {
        let card = row?;
        let status = get(&card, "status")?;
        let phase = get(&card, "phase")?;
        let id = get(&card, "intent_id")?;
        let question = get(&card, "question")?;
        if !active(&status)?
            || !phase.is_instance_of::<PyString>()
            || matches!(
                phase.extract::<String>()?.as_str(),
                "personal_stopped" | "release_ready" | "initiative_completed"
            )
            || !text(&id, usize::MAX)?
            || !question.is_instance_of::<PyString>()
            || !question.call_method0("strip")?.is_truthy()?
        {
            continue;
        }
        let at = match card.get_item("updated_at").and_then(|v| time(&v)) {
            Ok(at) => at,
            Err(e) if data_error(&e, py) => continue,
            Err(e) => return Err(e),
        };
        if at.gt(now)? {
            continue;
        }
        let basis = PyDict::new(py);
        for k in ["intent_id", "title", "motivation", "question", "status", "phase", "updated_at"] {
            basis.set_item(k, get(&card, k)?)?;
        }
        let r = object!(py,"intent_id"=>&id,"status"=>status,"phase"=>phase,"updated_at"=>&at,"source_sha256"=>canonical(basis.as_any())?);
        current.insert(id.extract()?, (at.extract()?, (r, card)));
    }
    Ok(recent(current, PROJECTS))
}
#[pyfunction]
fn development_select<'p>(
    owner: &Obj<'p>,
    principals: &Obj<'p>,
    sources: &Obj<'p>,
    cards: &Obj<'p>,
    now: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let now = time(now)?;
    if !text(owner, usize::MAX)? || !principals.contains(owner)? {
        return invalid("development selection lacks its current owner");
    }
    let deltas = development_deltas(sources, principals, &now)?;
    let threads = projects(cards, &now)?;
    Ok(object!(owner.py(),"contract"=>SELECTION,"owner_id"=>owner,
        "delta_refs"=>deltas.into_iter().map(|d|d.0).collect::<Vec<_>>(),
        "project_refs"=>threads.into_iter().map(|p|p.0).collect::<Vec<_>>()))
}
fn reference(row: &Obj<'_>, keys: &[&str], limit: usize) -> PyResult<bool> {
    if !fields(row, keys)? {
        return Ok(false);
    }
    for k in keys {
        if !text(&row.get_item(*k)?, limit)? {
            return Ok(false);
        }
    }
    Ok(true)
}
#[pyfunction]
fn development_validate<'p>(s: &Obj<'p>) -> PyResult<Obj<'p>> {
    if !fields(s, &["contract", "owner_id", "delta_refs", "project_refs"])?
        || s.get_item("contract")?.ne(SELECTION)?
        || !text(&s.get_item("owner_id")?, usize::MAX)?
        || !s.get_item("delta_refs")?.cast::<PyList>().is_ok_and(|v| v.len() <= DELTAS)
        || !s.get_item("project_refs")?.cast::<PyList>().is_ok_and(|v| v.len() <= PROJECTS)
    {
        return invalid("development selection contract differs");
    }
    let mut deltas = HashSet::new();
    let mut ids = HashSet::new();
    let mut duplicate = false;
    for row in s.get_item("delta_refs")?.try_iter()? {
        let r = row?;
        if !reference(&r, &["principal_id", "source_ref", "evidence_ref"], 1024)? {
            return invalid("development delta reference differs");
        }
        duplicate |= !deltas.insert(canonical(&r)?);
    }
    for row in s.get_item("project_refs")?.try_iter()? {
        let r = row?;
        if !reference(&r, &["intent_id", "status", "phase", "updated_at", "source_sha256"], 200)?
            || !active(&r.get_item("status")?)?
            || !hash(&r.get_item("source_sha256")?)
            || time(&r.get_item("updated_at")?)?.ne(r.get_item("updated_at")?)?
        {
            return invalid("development project reference differs");
        }
        duplicate |= !ids.insert(r.get_item("intent_id")?.extract::<String>()?);
    }
    if duplicate {
        return invalid("development selection duplicates references");
    }
    Ok(s.clone())
}
#[pyfunction]
fn development_resolve<'p>(
    s: &Obj<'p>,
    owner: &Obj<'p>,
    principals: &Obj<'p>,
    sources: &Obj<'p>,
    cards: &Obj<'p>,
    now: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    let py = s.py();
    let now = time(now)?;
    development_validate(s)?;
    if s.get_item("owner_id")?.ne(owner)? || !principals.contains(owner)? {
        return invalid("development selection scope or contract differs");
    }
    let mut updated = String::new();
    let mut evidence = Vec::new();
    let mut deltas = Vec::new();
    for (r, record, n) in development_deltas(sources, principals, &now)? {
        if !s.get_item("delta_refs")?.contains(&r)? {
            continue;
        }
        let at = record.get_item("recorded_at")?;
        updated = updated.max(at.extract()?);
        let prior = record.get_item("previous_source_ref")?;
        let previous = if prior.is_none() {
            None
        } else {
            Some(object!(py,"source_ref"=>prior,"evidence_ref"=>record.get_item("previous_evidence_ref")?))
        };
        deltas.push(object!(py,"contract"=>"EvaPersonalityDelta/v1","adjustment"=>record.get_item("interpretation")?,
            "uncertainty_reason"=>record.get_item("uncertainty_reason")?,"applies_to"=>r.get_item("principal_id")?,
            "version"=>n,"recorded_at"=>at,"source"=>&r,"previous"=>previous,
            "epistemic_status"=>"model_inference_unconfirmed","outcome"=>record.get_item("outcome")?));
        evidence.push(r);
    }
    let mut threads = Vec::new();
    let mut attention = false;
    let mut curiosity = None;
    for (r, card) in projects(cards, &now)? {
        if !s.get_item("project_refs")?.contains(&r)? {
            continue;
        }
        updated = updated.max(r.get_item("updated_at")?.extract()?);
        attention |= r.get_item("status")?.eq("attention")?;
        if threads.is_empty() {
            curiosity =
                Some(card.get_item("question")?.extract::<String>()?.chars().take(160).collect::<String>())
        }
        threads.push(r);
    }
    if threads.is_empty() && deltas.is_empty() {
        return Ok(None);
    }
    let tone = if attention {
        "own_project_needs_attention"
    } else if threads.is_empty() {
        "adjusting_from_personal_feedback"
    } else {
        "continuing_own_project"
    };
    let inner = object!(py,"current_curiosity"=>curiosity,"open_threads"=>threads,"recent_tone"=>tone,"last_updated"=>updated,"evidence_refs"=>evidence);
    let state = object!(py,"contract"=>"EvaHousemateDevelopment/v1","audience"=>"own_private_context","owner_id"=>owner,
        "is_execution_permission"=>false,"inner_state"=>inner,"personality_deltas"=>deltas,"shared_trace"=>py.None(),
        "coverage"=>"processed_selection_of_current_private_sources_not_a_complete_life_history");
    if encode(&state)?.len()? > 8192 {
        return invalid("development context exceeds its compact bound");
    }
    Ok(Some(state))
}

// A verified chain can suppress an already represented adjustment. Unchecked
// payloads have no authority to suppress a current adjustment.
fn known_facts<'p>(py: Python<'p>, facts: &[Obj<'p>]) -> PyResult<Bound<'p, PySet>> {
    let known = PySet::empty(py)?;
    for item in facts {
        let subject = item.getattr("subject")?;
        let source = item.getattr("source_ref")?;
        let evidence = item.getattr("evidence_ref")?;
        known.add((&subject, &source, &evidence))?;
        let value = item.getattr("value")?;
        if !value.is_instance_of::<PyDict>() {
            continue;
        }
        let learning = get(&value, "learning_context")?;
        if learning.is_none() {
            continue;
        }
        let provenance = group(&value, "reference_provenance")?;
        if !provenance.is_instance_of::<PyDict>() {
            continue;
        }
        let src = provenance.call_method1("get", ("source_ref", source))?;
        let ev = provenance.call_method1("get", ("evidence_ref", evidence))?;
        match head(&learning, &src, &ev) {
            Ok((h, _)) => known.add((subject, h.get_item("source_ref")?, h.get_item("evidence_ref")?))?,
            Err(e) if data_error(&e, py) || e.is_instance_of::<PyIndexError>(py) => continue,
            Err(e) => return Err(e),
        }
    }
    Ok(known)
}
fn compact<'p>(state: &Obj<'p>, facts: &[Obj<'p>]) -> PyResult<Option<Obj<'p>>> {
    let py = state.py();
    let known = known_facts(py, facts)?;
    let items = PyList::empty(py);
    for delta in state.get_item("personality_deltas")?.try_iter()? {
        let delta = delta?;
        let r = delta.get_item("source")?;
        if !known.contains((
            r.get_item("principal_id")?,
            r.get_item("source_ref")?,
            r.get_item("evidence_ref")?,
        ))? {
            items.append(delta)?
        }
    }
    let value = state.call_method0("copy")?;
    value.set_item("personality_deltas", &items)?;
    let total = items.len();
    loop {
        value.set_item("context_omitted_deltas", total - items.len())?;
        let blob = encode(&value)?;
        if blob.len()? <= BOUND {
            return Ok(Some(blob));
        }
        if items.is_empty() {
            break;
        }
        items.del_item(items.len() - 1)?;
    }
    let inner = value.get_item("inner_state")?.call_method0("copy")?;
    inner.set_item("evidence_refs", PyList::empty(py))?;
    value.set_item("inner_state", inner)?;
    let blob = encode(&value)?;
    Ok((blob.len()? <= BOUND).then_some(blob))
}
#[pyfunction]
fn development_context<'p>(memory: &Obj<'p>, query: &Obj<'p>, reader: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = memory.py();
    let ids = PySet::empty(py)?;
    let mut facts = Vec::new();
    for fact in memory.getattr("confirmed_facts")?.try_iter()? {
        let fact = fact?;
        let id = fact.getattr("fact_id")?;
        if fact.getattr("predicate")?.eq("eva.development_state")?
            && id.call_method1("startswith", ("eva-development:",))?.is_truthy()?
            && fact.getattr("source_ref")?.call_method1("startswith", ("eva-development:",))?.is_truthy()?
            && fact
                .getattr("evidence_ref")?
                .call_method1("startswith", ("development-context:",))?
                .is_truthy()?
        {
            continue;
        }
        ids.add(id)?;
        facts.push(fact);
    }
    let selected = PyList::empty(py);
    for item in memory.getattr("recall")?.getattr("selected")?.try_iter()? {
        let item = item?;
        if ids.contains(item.getattr("fact_id")?)? {
            selected.append(item)?
        }
    }
    let mut current = None;
    if query.getattr("maximum_facts")?.gt(facts.len())? {
        let state = reader.call0()?;
        if !state.is_none() && query.getattr("maximum_facts")?.gt(facts.len())? {
            if let Some(blob) = compact(&state, &facts)? {
                current = Some((state, blob))
            }
        }
    }
    Ok((PyTuple::new(py, facts)?, ids, selected, current).into_pyobject(py)?.into_any())
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(development_deltas, m)?)?;
    m.add_function(wrap_pyfunction!(development_select, m)?)?;
    m.add_function(wrap_pyfunction!(development_validate, m)?)?;
    m.add_function(wrap_pyfunction!(development_resolve, m)?)?;
    m.add_function(wrap_pyfunction!(development_context, m)?)
}
