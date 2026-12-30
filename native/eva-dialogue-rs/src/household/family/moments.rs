//! Build bounded private review evidence after the host has checked the owner,
//! project selection, feedback and date. No files or services are opened here.
use super::*;
use pyo3::types::PySlice;

const FAMILY: &str = "eva.bootstrap.family_life";

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(
        m,
        household_related_terms,
        household_related_sources,
        household_exchange_pair,
        household_family_moment
    );
    Ok(())
}

#[pyfunction]
fn household_related_terms<'p>(configured: &Obj<'p>) -> PyResult<Bound<'p, PyTuple>> {
    let py = configured.py();
    let Ok(items) = configured.cast::<PyList>() else { return Ok(PyTuple::empty(py)) };
    let terms = items
        .iter()
        .filter_map(|v| v.extract::<String>().ok())
        .filter(|s| {
            (3..=28).contains(&s.chars().count())
                && s.chars().all(|c| c.is_ascii_lowercase() || ('à'..='ÿ').contains(&c))
        })
        .take(24)
        .collect::<Vec<_>>();
    PyTuple::new(py, terms)
}

// Preserve object identity when no extra evidence is inserted. Trimming
// protects two sources only when an older relevant one was deliberately added.
#[pyfunction]
fn household_related_sources<'p>(
    runtime: &Obj<'p>,
    now: &Obj<'p>,
    matched: &Obj<'p>,
    sources: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    if !matched.is_truthy()? || !sources.is_truthy()? {
        return Ok(sources.clone());
    }
    let py = sources.py();
    let api = py.import(FAMILY)?;
    let key = api.call_method1("_source_ids", (vec![matched],))?.get_item(0)?;
    let ids = api.call_method1("_source_ids", (sources,))?;
    if ids.get_item(0)?.eq(&key)? {
        return Ok(sources.clone());
    }
    if sources.len()? != ids.len()? {
        return Err(error("family source identity mismatch"));
    }
    let extra = if ids.contains(&key)? {
        sources.get_item(ids.call_method1("index", (&key,))?)?
    } else {
        let added = api.call_method1("_pair", (runtime, matched, now))?;
        if added.is_none() {
            return Ok(added);
        }
        added
    };
    let selected = PyList::new(py, [sources.get_item(0)?, extra])?;
    for i in 1..ids.len()? {
        if !ids.get_item(i)?.eq(&key)? {
            selected.append(sources.get_item(i)?)?;
            break;
        }
    }
    Ok(selected.into_any())
}

#[pyfunction]
fn household_exchange_pair<'p>(
    item: &Obj<'p>,
    reply: &Obj<'p>,
    quiet_before: &Obj<'p>,
) -> PyResult<Option<Obj<'p>>> {
    if reply.is_none() {
        return Ok(Some(item.clone()));
    }
    let api = item.py().import(FAMILY)?;
    let done = api.call_method1("parse_utc_timestamp", (reply.getattr("generated_at")?,))?;
    if done.gt(quiet_before)? {
        return Ok(None);
    }
    if get(item, "truncated")?.is_truthy()?
        || done.lt(api.call_method1("parse_utc_timestamp", (item.get_item("occurred_at")?,))?)?
    {
        return Ok(Some(item.clone()));
    }
    let text = reply.getattr("text")?;
    let paired = item.cast::<PyDict>()?.copy()?;
    paired.set_item("reply_text", text.get_item(PySlice::new(item.py(), 0, 280, 1))?)?;
    paired.set_item("reply_partial", text.len()? > 280)?;
    paired.set_item("exchange_hash", api.call_method1("exchange_hash", (item, reply))?)?;
    Ok(Some(paired.into_any()))
}

fn shorten(map: &Obj<'_>, field: &str) -> PyResult<bool> {
    let values = get(map, field)?;
    if values.is_none() || values.len()? <= 1 {
        return Ok(false);
    }
    map.set_item(field, values.get_item(PySlice::new(map.py(), 0, -1, 1))?)?;
    Ok(true)
}

// Never modify the authorized source list or the full view used for the proof.
fn trim(context: &Obj<'_>, facts: &Obj<'_>, planning: bool, keep: usize) -> PyResult<bool> {
    let encode = context.py().import("eva.contracts.canonical_json")?.getattr("canonical_json_bytes")?;
    let sources = context.get_item("sources")?;
    let board = get(facts, "board")?;
    while encode.call1((context,))?.len()? > 4096 {
        context.set_item("truncated", true)?;
        if sources.len()? > keep {
            sources.call_method0("pop")?;
        } else if shorten(facts, "board_dates")? || (planning && shorten(&board, "focus_items")?) {
            continue;
        } else if !planning && board.is_truthy()? {
            board.call_method0("popitem")?;
        } else if sources.len()? > 1 {
            sources.call_method0("pop")?;
        } else {
            return Ok(false);
        }
    }
    Ok(true)
}

type Moment<'p> = (Obj<'p>, Obj<'p>);

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn household_family_moment<'p>(
    day: &Obj<'p>,
    selected: &Obj<'p>,
    related: bool,
    matched: &Obj<'p>,
    view: &Obj<'p>,
    option: &Obj<'p>,
    owner: &Obj<'p>,
    scope: &Obj<'p>,
    topic_binding: &Obj<'p>,
    proof: &Obj<'p>,
    feedback: &Obj<'p>,
    deferred: bool,
    unanswered: bool,
    until: &Obj<'p>,
) -> PyResult<Option<Moment<'p>>> {
    let py = day.py();
    let api = py.import(FAMILY)?;
    let digest = api.getattr("canonical_sha256")?;
    let project = get(option, "project")?.is(pyo3::types::PyBool::new(py, true));
    let planning = get(option, "needs_plan")?.is(pyo3::types::PyBool::new(py, true));
    let facts = view.cast::<PyDict>()?.copy()?.into_any();
    facts.set_item("board", view.get_item("board")?.cast::<PyDict>()?.copy()?)?;
    let moment = map!(py, "review_until"=>until, "facts"=>&facts, "interest"=>option.get_item("topic")?,
        "previous_opening_unanswered"=>unanswered);
    if planning {
        moment.set_item("prepare", true)?;
    }
    if deferred {
        moment.set_item("asked_later", true)?;
    }
    if project {
        facts.call_method1("pop", ("board", py.None()))?;
        facts.call_method1("pop", ("board_dates", py.None()))?;
    }
    let context = day.cast::<PyDict>()?.copy()?.into_any();
    let sources = py.import("builtins")?.call_method1("list", (selected,))?;
    context.set_item("sources", &sources)?;
    context.set_item("family_moment", moment)?;
    if !trim(&context, &facts, planning, if related { 2 } else { 1 })? {
        return Ok(None);
    }
    let kw = PyDict::new(py);
    kw.set_item("key", py.import("operator")?.call_method1("itemgetter", ("occurred_at",))?)?;
    kw.set_item("reverse", true)?;
    sources.call_method("sort", (), Some(&kw))?;
    let refs = api.call_method1("_source_ids", (&sources,))?;
    let responded = feedback.is_truthy()?;
    if get(option, "needs_exchange")?.is_truthy()? && deferred && responded {
        // Both independently authorized views must still contain the original topic.
        let prior = feedback.get_item(2)?.get_item("sources")?;
        if get(option, "terms")?.is_truthy()? {
            if !matched.is_truthy()? {
                return Ok(None);
            }
            let id = api.call_method1("_source_ids", (vec![matched],))?.get_item(0)?;
            if !prior.contains(&id)? || !refs.contains(&id)? {
                return Ok(None);
            }
        } else {
            for id in prior.try_iter()? {
                if !refs.contains(id?)? {
                    return Ok(None);
                }
            }
        }
    }
    // A planning revision is bound to the full board, not the trimmed view
    // or a clock tick. Project work is bound to the exact checkout revision.
    let revision = if project {
        view.get_item("project")?.get_item("recent_local_commits")?.get_item(0)?.get_item("revision")?
    } else if planning {
        let dates = view.call_method1("get", ("board_dates", PyList::empty(py)))?;
        let focus = view.get_item("board")?.call_method1("get", ("focus_items", PyList::empty(py)))?;
        digest.call1((vec![dates, focus],))?
    } else {
        api.call_method1("facts_proof", (&facts, false))?
    };
    if responded
        && feedback.get_item(1)?.eq("dismiss")?
        && get(&feedback.get_item(2)?, "revision")?.eq(&revision)?
    {
        return Ok(None);
    }
    let trigger =
        if responded && (deferred || ((project || planning) && feedback.get_item(1)?.eq("resume")?)) {
            feedback.get_item(3)?
        } else if refs.is_truthy()? && !project && !planning {
            refs.get_item(0)?
        } else {
            PyString::new(py, "").into_any()
        };
    let episode = digest.call1((vec![owner, scope, &revision, &trigger],))?;
    let topic = digest.call1((api.call_method1("topic_for", (option,))?,))?;
    let key = map!(py, "episode"=>episode, "sources"=>refs, "project"=>project,
        "facts"=>proof, "scope"=>scope, "topic"=>topic);
    if responded {
        key.set_item("response", feedback.get_item(3)?)?;
    }
    key.set_item("revision", revision)?;
    key.set_item("topic_binding", topic_binding)?;
    if deferred {
        key.set_item("deferred", true)?;
    }
    key.set_item("until", until)?;
    let answers = sources.try_iter()?.map(|s| get(&s?, "exchange_hash")).collect::<PyResult<Vec<_>>>()?;
    key.set_item("answers", answers)?;
    Ok(Some((key, context)))
}
