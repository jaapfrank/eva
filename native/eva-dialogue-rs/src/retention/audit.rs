//! Streaming classification: keep cohort membership and byte counts, never
//! source text, event payloads, complete documents or history snapshots.
use super::*;
use std::collections::{HashMap, HashSet};
type Totals = HashMap<&'static str, usize>;
const KEEP: &str = "unacknowledged_or_unresolved_preserved";
const ELIGIBLE: &str = "eligible_for_day_compaction";

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<RetentionAudit>()?;
    m.add_function(wrap_pyfunction!(retention_evaluate, m)?)?;
    m.add_function(wrap_pyfunction!(retention_operations, m)?)?;
    m.add_function(wrap_pyfunction!(retention_zero_proofs, m)?)
}

#[pyclass]
struct RetentionAudit {
    day: String,
    midnight: String,
    cohorts: HashMap<String, Vec<String>>,
    acknowledged: HashMap<String, String>,
    candidates: HashSet<String>,
    pending: Vec<(String, String, usize)>,
    counts: Totals,
    bytes: Totals,
}

fn queued<'p>(events: &Obj<'p>) -> PyResult<Bound<'p, PyDict>> {
    if events.len()? > 0 {
        let payload = events.get_item(0)?.getattr("payload")?;
        if payload.is_instance_of::<PyDict>() {
            if let Ok(data) = get(&payload, "data")?.cast_into::<PyDict>() {
                return Ok(data);
            }
        }
    }
    Ok(PyDict::new(events.py()))
}

fn valid_history(state: &Obj<'_>, events: &Obj<'_>) -> PyResult<bool> {
    let n = events.len()?;
    if n == 0 || state.getattr("revision")?.ne(n)? {
        return Ok(false);
    }
    let hasher = events.py().import("eva.contracts.canonical_json")?.getattr("canonical_sha256")?;
    for (i, event) in events.try_iter()?.enumerate() {
        let event = event?;
        if hasher.call1((event.getattr("payload")?,))?.ne(event.getattr("payload_sha256")?)?
            || event.getattr("sequence")?.ne(i + 1)?
        {
            return Ok(false);
        }
    }
    let payload = events.get_item(n - 1)?.getattr("payload")?;
    if !payload.is_instance_of::<PyDict>() {
        return Ok(false);
    }
    let cp = get(&payload, "checkpoint")?;
    if !cp.is_instance_of::<PyDict>() {
        return Ok(false);
    }
    for field in ["checkpoint_id", "phase", "status", "revision"] {
        if get(&cp, field)?.ne(state.getattr(field)?)? {
            return Ok(false);
        }
    }
    Ok(true)
}

impl RetentionAudit {
    fn record(&mut self, category: &'static str, size: Option<usize>) {
        *self.counts.entry(category).or_default() += 1;
        if let Some(size) = size {
            *self.bytes.entry(category).or_default() += size;
        }
    }
    fn eligible(&self, doc: &str) -> bool {
        self.acknowledged.get(doc).and_then(|id| self.cohorts.get(id).map(|docs| (id, docs))).is_some_and(
            |(id, docs)| {
                docs.iter().all(|member| {
                    self.acknowledged.get(member) == Some(id) && self.candidates.contains(member)
                })
            },
        )
    }
}

#[pymethods]
impl RetentionAudit {
    #[new]
    fn new(day: String, midnight: String) -> Self {
        Self {
            day,
            midnight,
            cohorts: HashMap::new(),
            acknowledged: HashMap::new(),
            candidates: HashSet::new(),
            pending: Vec::new(),
            counts: HashMap::new(),
            bytes: HashMap::new(),
        }
    }

    fn dream(&mut self, state: &Obj<'_>, events: &Obj<'_>, parse: &Obj<'_>) -> PyResult<bool> {
        if events.len()? == 0
            || events.get_item(0)?.getattr("event_type")?.ne("MEMORY_DREAM_BATCH_ASSIGNED")?
        {
            return Ok(true);
        }
        let id = state.getattr("thread_id")?.extract::<String>()?;
        let data = queued(events)?;
        let members = match parse.call1((data, &id)) {
            Ok(items) => items,
            Err(error) if error.is_instance_of::<pyo3::exceptions::PyException>(events.py()) => {
                return Ok(false)
            }
            Err(error) => return Err(error),
        };
        let mut ack = false;
        let mut dispatch = 0;
        for event in events.try_iter()? {
            let kind = event?.getattr("event_type")?;
            if kind.eq("MEMORY_DREAM_RECEIPTS_BOUND")? {
                ack = true;
            }
            if kind.eq("MEMORY_DREAM_DISPATCH_BOUND")? {
                dispatch += 1;
            }
        }
        let completed = ack
            && dispatch == 1
            && state.getattr("phase")?.eq("memory_dream_completed")?
            && state.getattr("status")?.eq("completed")?;
        let mut docs = Vec::new();
        for item in members.try_iter()? {
            let doc = item?.get_item("document_id")?.extract::<String>()?;
            if completed {
                self.acknowledged.insert(doc.clone(), id.clone());
            }
            docs.push(doc);
        }
        self.cohorts.insert(id, docs);
        Ok(true)
    }

    fn retain<'p>(
        &mut self,
        state: &Obj<'p>,
        events: &Obj<'p>,
        protected: &Obj<'p>,
    ) -> PyResult<Option<(Obj<'p>, Obj<'p>)>> {
        let data = queued(events)?;
        let q = data.as_any();
        let doc = get(q, "document_id")?;
        let content = get(q, "content")?;
        let occurred = q.call_method1("get", ("occurred_at", ""))?.str()?.to_string();
        let erased = data.contains("content_erasure")?;
        let compacted = data.contains("content_compaction")?;
        let day = occurred.as_str() < self.day.as_str();
        let id = doc.extract::<&str>().ok();
        // The mapper follows database order if a damaged database repeats an id.
        if let Some(id) = id.filter(|s| self.acknowledged.contains_key(*s)) {
            if !erased
                && !occurred.is_empty()
                && day
                && occurred < self.midnight
                && state.getattr("status")?.eq("completed")?
                && matches!(
                    state.getattr("phase")?.extract::<&str>()?,
                    "memory_retained" | "memory_not_selected"
                )
            {
                self.candidates.insert(id.to_owned());
            } else {
                self.candidates.remove(id);
            }
        }
        if !valid_history(state, events)? {
            return Ok(None);
        }
        let py = q.py();
        let none = || py.None().into_bound(py);
        let document = if id.is_some() { doc.clone() } else { none() };
        let Ok(raw) = content.extract::<&str>() else {
            if erased {
                self.record("erased_tombstone", None);
            } else if compacted {
                self.record("already_compacted_day_source", None);
            }
            return Ok(Some((document, none())));
        };
        let field =
            |key: &str| -> PyResult<String> { Ok(q.call_method1("get", (key, ""))?.str()?.to_string()) };
        let conversation = field("conversation_id")?;
        let source = field("source_ref")?;
        let mode = q.call_method1("get", ("retention_mode", "immediate"))?;
        let trust = get(q, "trust")?;
        let category = if protected.contains((field("principal_id")?, &conversation, &source))? {
            "protected_by_active_work"
        } else if mode.eq("dream")? && trust.eq("direct_user")? {
            if ["initiative-task:", "telegram:-", "household:"]
                .iter()
                .any(|prefix| conversation.starts_with(prefix))
            {
                "outside_private_day_scope"
            } else if !day {
                "within_24h_day_window"
            } else if !erased
                && !compacted
                && get(q, "source_ref")?.is_instance_of::<PyString>()
                && self.acknowledged.contains_key(id.unwrap_or(""))
            {
                self.pending.push((id.unwrap_or("").to_owned(), source, raw.len()));
                return Ok(Some((document, content)));
            } else {
                KEEP
            }
        } else if trust.eq("model_inference_unconfirmed")? || mode.eq("immediate")? {
            "typed_learning_or_immediate_retained"
        } else {
            KEEP
        };
        self.record(category, Some(raw.len()));
        Ok(Some((document, content)))
    }

    fn exchanges(&self) -> HashSet<String> {
        self.pending
            .iter()
            .filter(|(doc, _, _)| self.eligible(doc))
            .map(|(_, source, _)| source.clone())
            .collect()
    }
    fn finish(&mut self, ready: &Obj<'_>) -> PyResult<(Totals, Totals)> {
        for (doc, source, size) in std::mem::take(&mut self.pending) {
            let category = if self.eligible(&doc) && ready.contains(source)? { ELIGIBLE } else { KEEP };
            self.record(category, Some(size));
        }
        Ok((std::mem::take(&mut self.counts), std::mem::take(&mut self.bytes)))
    }
}

#[pyfunction]
fn retention_zero_proofs(proofs: &Obj<'_>, problems: &Obj<'_>, model: &Obj<'_>) -> PyResult<HashSet<String>> {
    let mut ids = HashSet::new();
    for pair in proofs.call_method0("items")?.try_iter()? {
        let pair = pair?;
        let id = pair.get_item(0)?;
        let proof = pair.get_item(1)?;
        if !proof.is_instance(model)? || !problems.contains(&id)? {
            continue;
        }
        let receipt = proof.getattr("receipt")?;
        let operation = receipt.getattr("operation_id")?;
        if receipt.getattr("document_id")?.eq(&id)?
            && receipt.getattr("content_sha256")?.eq(problems.get_item(&id)?)?
            && receipt.getattr("disposition")?.eq("not_selected")?
            && receipt.getattr("selected_fact_count")?.eq(0)?
            && bounded(&operation, usize::MAX)
            && hash(&proof.getattr("proof_sha256")?)
        {
            ids.insert(id.extract()?);
        }
    }
    Ok(ids)
}

// Rows arrive in arbitrary order. A parent marked completed is insufficient
// until every child has a clean extraction result. Aggregate pending counts
// by root; do not keep task_payload or result_metadata after the current row.
const UNKNOWN: &str = "insufficiently_bound_or_error_preserved";
const OTHER: &str = "non_direct_user_or_policy_preserved";
const SMALL: &str = "inline_small_direct_user_le96b";
const LARGE: &str = "eligible_closed_family_direct_user_gt96b";
const COMPACT: &str = "already_compacted_sha256";
#[derive(Default)]
struct Family {
    completed: bool,
    clean: bool,
    children: Option<bool>,
    counts: HashMap<&'static str, (usize, usize)>,
}
impl Family {
    fn settled(&self) -> bool {
        self.completed && self.children.unwrap_or(self.clean)
    }
}
type Match = (String, String, String);
type OperationSummary = (usize, Totals, Totals, HashMap<String, Vec<Match>>);

#[pyfunction]
fn retention_operations(
    rows: &Obj<'_>,
    problems: &Obj<'_>,
    unit_counts: &Obj<'_>,
    has_units: bool,
) -> PyResult<OperationSummary> {
    use pyo3::types::{PyInt, PyList};
    let mut families = HashMap::<String, Family>::new();
    let mut possible = HashMap::<String, HashSet<Match>>::new();
    let mut counts = Totals::new();
    let mut bytes = Totals::new();
    let mut total = 0usize;
    for row in rows.try_iter()? {
        let row = row?;
        total += 1;
        let id = row.get_item("operation_id")?.str()?.to_string();
        let kind = row.get_item("operation_type")?;
        let completed = row.get_item("status")?.eq("completed")?;
        let result = row.get_item("result_metadata")?;
        let metadata =
            if result.is_instance_of::<PyDict>() { result } else { PyDict::new(rows.py()).into_any() };
        let errors = get(&metadata, "extraction_errors_count")?;
        let units = get(&metadata, "unit_ids_count")?;
        let clean = completed && errors.is_exact_instance_of::<PyInt>() && errors.eq(0)?;
        let current = families.entry(id.clone()).or_default();
        current.completed = completed;
        current.clean = clean;
        let parent = get(&metadata, "parent_operation_id")?;
        let parent = parent.extract::<&str>().ok().filter(|s| !s.is_empty());
        let root = parent.unwrap_or(&id);
        let family = families.entry(root.to_owned()).or_default();
        if parent.is_some() {
            family.children = Some(family.children.unwrap_or(true) && clean);
        }
        let payload = row.get_item("task_payload")?;
        if !payload.is_instance_of::<PyDict>() {
            continue;
        }
        let contents = get(&payload, "contents")?;
        let Ok(items) = contents.cast::<PyList>() else {
            if kind.eq("retain")? || kind.eq("batch_retain")? {
                *counts.entry(UNKNOWN).or_default() += 1;
            }
            continue;
        };
        let bank = row.get_item("bank_id")?;
        let bank_ok =
            bank.is_instance_of::<PyString>() && bank.is_truthy()? && get(&payload, "bank_id")?.eq(&bank)?;
        let retain = matches!(get(&payload, "type")?.extract::<&str>().ok(), Some("batch_retain" | "retain"));
        let child = kind.eq("retain")?
            && parent.is_some()
            && get(&payload, "operation_id")?.eq(&id)?
            && units.is_exact_instance_of::<PyInt>();
        let measure = has_units && bank_ok && units.is_exact_instance_of::<PyInt>() && units.eq(0)?;
        for item in items.iter() {
            if !item.is_instance_of::<PyDict>() {
                *counts.entry(UNKNOWN).or_default() += 1;
                continue;
            }
            let key = get(&item, "document_id")?;
            let document = key.extract::<&str>().ok();
            let compacted = item.contains("content_sha256")? && !item.contains("content")?;
            let content = get(&item, "content")?;
            if compacted {
                *counts.entry(COMPACT).or_default() += 1;
            } else if let Ok(raw) = content.extract::<&str>() {
                let meta = get(&item, "metadata")?;
                let tags = get(&item, "tags")?;
                let category = if !retain
                    || !bank_ok
                    || !document.is_some_and(|s| !s.is_empty())
                    || !meta.is_instance_of::<PyDict>()
                    || !get(&meta, "principal_id")?.is_instance_of::<PyString>()
                {
                    UNKNOWN
                } else if get(&meta, "selection_policy")?.ne("later-useful-knowledge-v2")?
                    || get(&meta, "trust")?.ne("direct_user")?
                {
                    OTHER
                } else if raw.len() <= 96 {
                    SMALL
                } else if child
                    && get(&item, "context")?.eq("Eva conversation and experience memory")?
                    && tags.is_instance_of::<PyList>()
                    && tags.contains("eva-memory")?
                {
                    LARGE
                } else {
                    OTHER
                };
                let entry = family.counts.entry(category).or_default();
                entry.0 += 1;
                entry.1 += raw.len();
            } else {
                *counts.entry(UNKNOWN).or_default() += 1;
                continue;
            }
            if !measure {
                continue;
            }
            let Some(doc) = document else { continue };
            if !problems.contains(doc)? || unit_counts.call_method1("get", (doc, 0))?.ne(0)? {
                continue;
            }
            let digest = if compacted { item.get_item("content_sha256")? } else { sha(&content)? };
            if digest.eq(problems.get_item(doc)?)? {
                possible.entry(doc.to_owned()).or_default().insert((
                    bank.extract()?,
                    root.to_owned(),
                    digest.extract()?,
                ));
            }
        }
    }
    for family in families.values() {
        for (&kind, &(n, len)) in &family.counts {
            let category = if family.settled() { kind } else { UNKNOWN };
            *counts.entry(category).or_default() += n;
            *bytes.entry(category).or_default() += len;
        }
    }
    let mut confirmed = HashMap::new();
    for (doc, mut matches) in possible {
        matches.retain(|(_, root, _)| families.get(root).is_some_and(Family::settled));
        if matches.len() == 1 {
            confirmed.insert(doc, matches.into_iter().collect());
        }
    }
    Ok((total, counts, bytes, confirmed))
}

/// Classification and the guarded cleanup path must agree on which histories
/// require isolation. Never promote an invalid prefix to a repair candidate.
#[pyfunction]
fn retention_evaluate<'p>(
    py: Python<'p>,
    overview: &Obj<'p>,
    timeline: &Obj<'p>,
    state: &Obj<'p>,
    events: &Obj<'p>,
) -> PyResult<(&'static str, Option<String>, Option<Obj<'p>>)> {
    let isolated = overview.call_method1("_isolated_historical_chronology", (state, events))?;
    if !isolated.is_none() {
        return Ok(("isolated_historical", Some(isolated.extract()?), None));
    }
    let mut previous: Option<Obj<'p>> = None;
    let mut backwards = false;
    for event in events.try_iter()? {
        let at = event?.getattr("occurred_at")?;
        if let Some(earlier) = previous {
            if at.lt(&earlier)? {
                backwards = true;
                break;
            }
        }
        previous = Some(at);
    }
    let api = py.import("eva.adapters.postgres.memory_outbox")?;
    if !backwards {
        match overview.call_method1("_validate_memory_timeline", (state, events)) {
            Ok(flow) => return Ok(("valid", Some(flow.extract()?), None)),
            Err(err) => {
                if !err.is_instance(
                    py,
                    &py.import("eva.application.people_memory_overview")?
                        .getattr("PeopleMemoryOverviewError")?,
                ) && !err.is_instance(
                    py,
                    &py.import("eva.adapters.postgres.operational_timeline")?
                        .getattr("OperationalTimelineError")?,
                ) {
                    return Err(err);
                }
            }
        }
    }
    let args = PyDict::new(py);
    args.set_item("tenant_id", overview.getattr("_tenant_id")?)?;
    args.set_item("installation_id", overview.getattr("_installation_id")?)?;
    args.set_item("thread_id", state.getattr("thread_id")?)?;
    args.set_item("prefix", events)?;
    let bad = ("corrupt_or_unisolatable", None, None);
    match api.call_method("validate_historical_retain_prefix", (timeline,), Some(&args)) {
        Err(err) if err.is_instance_of::<pyo3::exceptions::PyException>(py) => Ok(bad),
        Err(err) => Err(err),
        Ok(proof) => {
            let disposition = proof.getattr("terminal_disposition")?;
            if proof.getattr("defect_code")?.is_none() || disposition.is_none() {
                return Ok(("unresolved", None, None));
            }
            Ok(("defect", Some(disposition.extract()?), Some(proof)))
        }
    }
}
