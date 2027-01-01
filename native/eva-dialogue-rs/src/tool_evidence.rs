//! One-pass classification of tool results. Only the original registry entry
//! before a connector read may identify that read as another catalogue.
use super::Obj;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyInt, PyList, PySlice, PyString, PyTuple};
use std::collections::{HashMap, HashSet};

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<DraftStream>()?;
    m.add_function(wrap_pyfunction!(tool_archive, m)?)?;
    m.add_function(wrap_pyfunction!(tool_catalog, m)?)?;
    m.add_function(wrap_pyfunction!(tool_discovery_only, m)?)?;
    m.add_function(wrap_pyfunction!(tool_inventory, m)?)?;
    m.add_function(wrap_pyfunction!(tool_missing, m)?)?;
    m.add_function(wrap_pyfunction!(tool_review, m)?)?;
    m.add_function(wrap_pyfunction!(tool_change, m)?)?;
    m.add_function(wrap_pyfunction!(tool_retry, m)?)?;
    Ok(())
}

fn get<'p>(d: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    if !d.is_instance_of::<PyDict>() {
        return Ok(d.py().None().into_bound(d.py()));
    }
    d.call_method1("get", (key,))
}
fn text(v: &Obj<'_>) -> String {
    v.extract::<String>().unwrap_or_default()
}
fn yes(v: &Obj<'_>) -> bool {
    v.is(PyBool::new(v.py(), true))
}
fn no(v: &Obj<'_>) -> bool {
    v.is(PyBool::new(v.py(), false))
}
fn failed(row: &Obj<'_>) -> PyResult<bool> {
    Ok(!super::work::receipt_failures(row)?.is_empty())
}

struct Entry<'p> {
    call: Obj<'p>,
    output: Obj<'p>,
    evidence: Obj<'p>,
    name: String,
}
impl<'p> Entry<'p> {
    fn new(row: &Obj<'p>) -> PyResult<Self> {
        let call = row.getattr("call")?;
        let name = call.getattr("name")?.extract()?;
        let output = row.getattr("output")?;
        let evidence = get(&get(&output, "proof")?, "evidence")?;
        Ok(Self { call, output, evidence, name })
    }
    fn result(&self) -> PyResult<Obj<'p>> {
        let d = &self.output;
        match self.name.as_str() {
            "list_programming_tools" => get(d, "programming_result"),
            "list_reusable_procedures" => d.call_method1("get", ("operation_result", d)),
            _ => {
                for field in ["result", "operation_result"] {
                    let data = get(d, field)?;
                    if data.is_truthy()? {
                        return Ok(data);
                    }
                }
                get(&self.evidence, "observation")
            }
        }
    }
    fn verified(&self) -> PyResult<bool> {
        let status = get(&self.output, "status")?;
        Ok(status.eq("verified")?
            || (self.name == "list_reusable_procedures"
                && status.eq("candidates")?
                && get(&self.output, "contract")?.eq("ProcedureReferenceAction/v1")?))
    }
    fn read(&self) -> PyResult<bool> {
        for data in [&self.output, &self.evidence] {
            if data.is_instance_of::<PyDict>()
                && data.contains("operation_kind")?
                && !data.get_item("operation_kind")?.eq("read")?
            {
                return Ok(false);
            }
        }
        Ok(true)
    }
    fn archive(&self) -> PyResult<bool> {
        if self.name != "use_connector_tool" || !get(&self.output, "source")?.eq("stored_connector_result")? {
            return Ok(false);
        }
        let id = self.call.getattr("arguments")?.call_method1("get", ("tool_id",))?;
        let prefix = id.py().import("eva.application.connector_receipts")?.getattr("READER_PREFIX")?;
        Ok(id.is_instance_of::<PyString>() && id.call_method1("startswith", (prefix,))?.is_truthy()?)
    }
    fn ignored(&self) -> PyResult<bool> {
        Ok(matches!(self.name.as_str(), "save_work_progress" | "get_delegated_work") || self.archive()?)
    }
}

fn action(name: &str, args: &Obj<'_>) -> PyResult<bool> {
    if name == "manage_connected_services" {
        let expected = PyDict::new(args.py());
        expected.set_item("action", "status")?;
        return args.eq(expected);
    }
    Ok(matches!(
        name,
        "discover_tools" | "discover_connector_tools" | "list_reusable_procedures" | "list_programming_tools"
    ))
}
fn query(d: &Obj<'_>, tools: &Obj<'_>) -> PyResult<bool> {
    Ok(yes(&get(d, "ok")?)
        && get(d, "query")?.is_instance_of::<PyString>()
        && tools.is_instance_of::<PyList>()
        && get(d, "count")?.eq(tools.len()?)?)
}
#[derive(Default)]
struct Registry<'p> {
    entries: HashMap<String, Obj<'p>>,
}
impl<'p> Registry<'p> {
    fn remember(&mut self, row: &Obj<'p>, e: &Entry<'p>) -> PyResult<()> {
        if e.name != "discover_connector_tools" || !e.verified()? || !e.read()? || failed(row)? {
            return Ok(());
        }
        let tools = get(&e.result()?, "tools")?;
        if let Ok(items) = tools.cast::<PyList>() {
            // The first occurrence within the newest listing wins.
            for item in items.iter().rev() {
                if let Ok(id) = get(&item, "tool_id")?.extract::<String>() {
                    self.entries.insert(id, item);
                }
            }
        }
        Ok(())
    }
    fn catalog(&self, e: &Entry<'p>) -> PyResult<bool> {
        if !e.verified()? || !e.read()? {
            return Ok(false);
        }
        if e.name != "use_connector_tool" {
            return action(&e.name, &e.call.getattr("arguments")?);
        }
        if e.archive()? || !get(&e.evidence, "source")?.eq("mcp_gateway_read")? {
            return Ok(false);
        }
        let py = e.call.py();
        let parse = py.import("eva.application.connector_receipts")?.getattr("parse_connector_arguments")?;
        let (id, args): (String, Obj<'_>) = match parse.call1((&e.call,)) {
            Ok(data) => data.extract()?,
            Err(err) => {
                let conflict = py.import("eva.application.conversation")?.getattr("ConversationConflict")?;
                if err.matches(py, conflict)? {
                    return Ok(false);
                }
                return Err(err);
            }
        };
        if !get(&e.output, "tool_id")?.eq(&id)? {
            return Ok(false);
        }
        if let Some(item) = self.entries.get(&id) {
            let name = item.call_method1("get", ("provider_tool_name", get(item, "name")?))?;
            return Ok(get(item, "operation_kind")?.eq("read")? && action(&text(&name), &args)?);
        }
        let d = e.result()?;
        let tools = get(&d, "tools")?;
        if !query(&d, &tools)? {
            return Ok(false);
        }
        for item in tools.try_iter()? {
            let item = item?;
            if !item.is_instance_of::<PyDict>()
                || !item.contains("required_params")?
                || !item.contains("name")?
            {
                return Ok(false);
            }
        }
        Ok(true)
    }
}
#[pyfunction]
pub(super) fn tool_archive(row: &Obj<'_>) -> PyResult<bool> {
    Entry::new(row)?.archive()
}
#[pyfunction]
fn tool_missing(row: &Obj<'_>) -> PyResult<bool> {
    let e = Entry::new(row)?;
    if e.name != "discover_tools" || failed(row)? {
        return Ok(false);
    }
    let d = e.result()?;
    Ok(yes(&get(&d, "ok")?) && get(&d, "tools")?.eq(PyList::empty(row.py()))?)
}
#[pyfunction]
fn tool_catalog<'p>(row: &Obj<'p>, prior: &Obj<'p>) -> PyResult<bool> {
    catalog(&Entry::new(row)?, prior)
}

// Only connector tools need an earlier registry. Never take a later catalog
// as evidence for what an earlier connector call meant.
pub(super) fn catalog_at<'p>(row: &Obj<'p>, rows: &Obj<'p>, index: usize) -> PyResult<bool> {
    let entry = Entry::new(row)?;
    if entry.name == "use_connector_tool" {
        let prior = rows.get_item(PySlice::new(row.py(), 0, index as isize, 1))?;
        return catalog(&entry, &prior);
    }
    Registry::default().catalog(&entry)
}

fn catalog<'p>(entry: &Entry<'p>, prior: &Obj<'p>) -> PyResult<bool> {
    let mut registry = Registry::default();
    if entry.name == "use_connector_tool" {
        for old in prior.try_iter()? {
            let old = old?;
            if old.getattr("call")?.getattr("name")?.eq("discover_connector_tools")? {
                registry.remember(&old, &Entry::new(&old)?)?;
            }
        }
    }
    registry.catalog(entry)
}

fn scan(rows: &Obj<'_>, mut inventory: Option<&mut Inventory>) -> PyResult<bool> {
    let mut registry = Registry::default();
    let mut found = false;
    for row in rows.try_iter()? {
        let row = row?;
        let e = Entry::new(&row)?;
        if inventory.is_some() && (!e.verified()? || failed(&row)?) {
            return Ok(false);
        }
        if e.ignored()? {
            continue;
        }
        if !registry.catalog(&e)? {
            return Ok(false);
        }
        if let Some(target) = inventory.as_deref_mut() {
            if !target.push(&e)? {
                return Ok(false);
            }
        }
        registry.remember(&row, &e)?;
        found = true;
    }
    Ok(found)
}
#[pyfunction]
fn tool_discovery_only(rows: &Obj<'_>) -> PyResult<bool> {
    scan(rows, None)
}

#[derive(Default)]
struct Names {
    unique: HashSet<String>,
    visible: Vec<String>,
}
impl Names {
    fn push(&mut self, s: &str, reference: bool) -> bool {
        if s.is_empty()
            || !s.as_bytes()[0].is_ascii_alphanumeric()
            || !s.bytes().all(|c| c.is_ascii_alphanumeric() || matches!(c, b'.' | b'-' | b'_'))
        {
            return false;
        }
        if reference {
            if !(2..=105).contains(&s.len()) || s.bytes().any(|c| c.is_ascii_uppercase()) {
                return false;
            }
        } else if s.len() > 64 {
            return false;
        }
        if self.unique.insert(s.into()) && self.visible.len() < if reference { 12 } else { 30 } {
            self.visible.push(s.into());
        }
        true
    }
    fn render(&self, lead: &str, lines: &mut Vec<String>) {
        if self.visible.is_empty() {
            return;
        }
        let more = self.unique.len() - self.visible.len();
        let suffix = if more == 0 { String::new() } else { format!(" en nog {more} andere") };
        lines.push(format!("{lead} {}{suffix}.", self.visible.join(", ")));
    }
}
#[derive(Default)]
struct Inventory {
    names: Names,
    references: Names,
    overview: String,
    seen: bool,
}
impl Inventory {
    fn skill(&mut self, row: &Obj<'_>) -> PyResult<bool> {
        Ok(matches!(text(&get(row, "review")?).as_str(), "reference_only" | "unreviewed_external")
            && self.references.push(&text(&get(row, "id")?), true))
    }
    fn references(&mut self, d: &Obj<'_>) -> PyResult<bool> {
        if d.contains("skill_error")? {
            return Ok(false);
        }
        if d.contains("skill_categories")? {
            let cat = get(d, "skill_catalog")?;
            let mut numbers = [0_u32; 3];
            for (dest, key) in numbers.iter_mut().zip(["total", "local_count", "category_count"]) {
                let item = get(&cat, key)?;
                if !item.is_exact_instance_of::<PyInt>() {
                    return Ok(false);
                }
                let Ok(n) = item.extract() else {
                    return Ok(false);
                };
                *dest = n;
            }
            let [total, local, categories] = numbers;
            if total > 10000 || local > total || categories > total {
                return Ok(false);
            }
            self.overview=format!("De naslagbibliotheek bevat {total} verwijzingen in {categories} categorieën. Daarvan zijn er {local} lokaal leesbaar.");
        }
        if d.contains("skill")? {
            return self.skill(&get(d, "skill")?);
        }
        if d.contains("skills")? {
            let rows = get(d, "skills")?;
            let Ok(entries) = rows.cast::<PyList>() else {
                return Ok(false);
            };
            if entries.len() > 4 {
                return Ok(false);
            }
            for item in entries.iter() {
                if !self.skill(&item)? {
                    return Ok(false);
                }
            }
        }
        Ok(true)
    }
    fn push(&mut self, e: &Entry<'_>) -> PyResult<bool> {
        let d = e.result()?;
        if get(&d, "connection_status")?.eq("not_connected")? {
            return Ok(false);
        }
        let tools = get(&d, "tools")?;
        if matches!(e.name.as_str(), "discover_tools" | "use_connector_tool")
            && query(&d, &tools)?
            && !self.references(&d)?
        {
            return Ok(false);
        }
        if e.name == "list_reusable_procedures" {
            if !get(&d, "contract")?.eq("ProcedureReferenceAction/v1")?
                || !get(&d, "status")?.eq("candidates")?
            {
                return Ok(false);
            }
            let rows = get(&d, "candidates")?;
            let Ok(items) = rows.cast::<PyList>() else {
                return Ok(false);
            };
            for row in items.iter() {
                let path = text(&get(&row, "path")?);
                if !self.names.push(path.rsplit(['/', '\\']).next().unwrap_or_default(), false) {
                    return Ok(false);
                }
            }
        } else if let Ok(items) = tools.cast::<PyList>() {
            if e.name == "list_programming_tools" && yes(&get(&d, "isError")?) {
                return Ok(false);
            }
            for row in items.iter() {
                let provider = get(&row, "provider_tool_name")?;
                let name = if provider.is_truthy()? { provider } else { get(&row, "name")? };
                if !self.names.push(&text(&name), false) {
                    return Ok(false);
                }
            }
        } else if let Ok(items) = get(&d, "connectors")?.cast::<PyList>() {
            let mut found = items.is_empty();
            for row in items.iter() {
                let names = get(&row, "tool_names")?;
                if let Ok(names) = names.cast::<PyList>() {
                    for v in names.iter() {
                        if !self.names.push(&text(&v), false) {
                            return Ok(false);
                        }
                        found = true;
                    }
                }
            }
            if !found {
                return Ok(false);
            }
        } else {
            return Ok(true);
        }
        self.seen = true;
        Ok(true)
    }
}
#[pyfunction]
fn tool_inventory(rows: &Obj<'_>) -> PyResult<Option<String>> {
    let mut inventory = Inventory::default();
    if !scan(rows, Some(&mut inventory))? || !inventory.seen {
        return Ok(None);
    }
    let mut lines = Vec::new();
    inventory.names.render("In het geraadpleegde overzicht vond ik", &mut lines);
    if !inventory.overview.is_empty() {
        lines.push(inventory.overview);
    }
    inventory.references.render("Alleen als naslag vond ik", &mut lines);
    if lines.is_empty() {
        return Ok(Some("In het geraadpleegde overzicht staan geen passende hulpmiddelen.".into()));
    }
    Ok(Some(lines.join(" ")))
}

fn admission(s: &str) -> bool {
    matches!(
        s,
        "start_delegated_work"
            | "start_background_research"
            | "start_digital_work"
            | "schedule_digital_work"
            | "schedule_work_resume"
            | "resume_delegated_work"
    )
}
fn admission_failed(e: &Entry<'_>) -> PyResult<bool> {
    if !admission(&e.name) {
        return Ok(false);
    }
    let d = &e.output;
    Ok(no(&get(d, "action_admitted")?)
        || get(d, "status")?.eq("invalid_input")?
        || matches!(
            text(&get(&get(d, "operation_result")?, "status")?).as_str(),
            "not_found" | "not_resumable"
        ))
}
#[pyfunction]
fn tool_change(row: &Obj<'_>) -> PyResult<bool> {
    let d = row.getattr("output")?;
    Ok(yes(&get(&d, "verification_conflict")?)
        || (matches!(text(&get(&d, "operation_kind")?).as_str(), "invoke" | "write")
            && (!get(&d, "status")?.eq("verified")?
                || no(&get(&d, "external_state_verified")?)
                || failed(row)?)))
}
// A single snapshot for streaming, final review and authorization of a
// reconsideration. Recalling a preference never tests access to a service.
#[pyfunction]
fn tool_review(completed: &Obj<'_>, rows: &Obj<'_>) -> PyResult<(bool, bool, bool, bool)> {
    let empty = !rows.is_truthy()?;
    if completed.is_none() {
        return Ok((empty, false, false, false));
    }
    let latest = Entry::new(completed)?;
    let recalled = latest.name == "search_personal_memory";
    let before_action = empty && recalled;
    let mut read_context = recalled || (!empty && completed.is(rows.get_item(-1)?));
    let latest_failed = failed(completed)?;
    let mut failed_change = latest_failed
        || matches!(text(&get(&latest.output, "status")?).as_str(), "conflict" | "timed_out" | "failed" | "rejected")
        || yes(&get(&latest.output, "verification_conflict")?);
    for row in rows.try_iter()? {
        let row = row?;
        if !failed_change && tool_change(&row)? {
            failed_change = true;
        }
        if !read_context {
            if failed_change {
                break;
            }
            continue;
        }
        read_context = if row.is(completed) {
            !latest_failed && verified_read(&row, &latest)?
        } else {
            !failed(&row)? && verified_read(&row, &Entry::new(&row)?)?
        };
    }
    Ok((before_action, read_context, failed_change && !read_context, admission_failed(&latest)?))
}

fn verified_read(row: &Obj<'_>, e: &Entry<'_>) -> PyResult<bool> {
    let d = &e.output;
    if admission(&e.name) || !get(d, "status")?.eq("verified")? || yes(&get(d, "verification_conflict")?) {
        return Ok(false);
    }
    if e.name == "get_delegated_work" {
        let work = get(&get(d, "operation_result")?, "work")?;
        if matches!(text(&get(&work, "state")?).as_str(), "admitted" | "call_started") {
            return Ok(false);
        }
    }
    let mut any_kind = false;
    let mut invoke = true;
    let mut read = true;
    for data in [d, &e.evidence] {
        if !data.is_instance_of::<PyDict>() || !data.contains("operation_kind")? {
            continue;
        }
        let kind = data.get_item("operation_kind")?;
        any_kind = true;
        invoke &= kind.eq("invoke")?;
        read &= kind.eq("read")?;
    }
    if any_kind && !read {
        if !invoke {
            return Ok(false);
        }
        let policy = row
            .py()
            .import("eva.providers.receipt_policies")?
            .call_method1("receipt_policy", (&e.name,))?;
        if !policy.hasattr("checkpoint_source_read")? {
            return Ok(false);
        }
        let verify = policy.getattr("checkpoint_source_read")?;
        if !verify.is_callable() || verify.call1((row,))?.is_none() {
            return Ok(false);
        }
    } else if !any_kind
        && !matches!(
            e.name.as_str(),
            "search_public_info"
                | "read_recent_activity"
                | "list_delegated_work"
                | "list_scheduled_work"
                | "search_delegated_work"
                | "get_delegated_work"
                | "get_related_work"
        )
        && !Registry::default().catalog(e)?
    {
        return Ok(false);
    }
    Ok(true)
}
#[pyfunction]
fn tool_retry<'p>(review: &Obj<'p>, names: &Obj<'p>) -> PyResult<Bound<'p, PyTuple>> {
    let change = review.getattr("change_claim")?.is_truthy()?;
    let discover = names.contains("discover_tools")?;
    let mut options = Vec::new();
    if change {
        if !review.getattr("block_retry")?.is_truthy()? {
            for item in names.try_iter()? {
                let name = item?;
                if !admission(&text(&name)) {
                    options.push(name);
                }
            }
        }
    } else if review.getattr("promised")?.is_truthy()?
        && (!review.getattr("promise_source")?.is_none() || !discover)
    {
        for item in names.try_iter()? {
            let name = item?;
            if admission(&text(&name)) || name.eq("discover_tools")? {
                options.push(name);
            }
        }
    } else if discover {
        options.push(PyString::new(names.py(), "discover_tools").into_any());
    }
    PyTuple::new(names.py(), options)
}

/// Keep a potential promise private until the complete answer can be checked.
/// Once a prefix has matched a lead, subsequent deltas can never undo that
/// match. Avoid joining and normalising the entire answer for each token.
#[pyclass(module = "eva_dialogue_rs")]
struct DraftStream {
    leads: Vec<String>,
    pending: String,
    held: bool,
    released: bool,
    changes: bool,
}

#[pymethods]
impl DraftStream {
    #[new]
    fn new(leads: Vec<String>, after_read: bool, changes: bool) -> Self {
        Self { leads, pending: String::new(), held: after_read, released: false, changes }
    }

    fn feed(&mut self, py: Python<'_>, chunk: &str, denial: &Obj<'_>) -> PyResult<Vec<String>> {
        let mut output = Vec::new();
        if self.held {
            self.pending.push_str(chunk);
            return Ok(output);
        }
        let mut data = std::mem::take(&mut self.pending);
        data.push_str(chunk);
        let mut rest = data.as_str();
        while !rest.is_empty() {
            if !self.released {
                let normalized: String = PyString::new(py, rest)
                    .call_method0("casefold")?
                    .call_method0("split")?
                    .extract::<Vec<String>>()?
                    .join(" ");
                if self.leads.iter().any(|lead| normalized.starts_with(lead)) {
                    self.pending.push_str(rest);
                    self.held = true;
                    break;
                }
                if self.leads.iter().any(|lead| lead.starts_with(&normalized)) {
                    self.pending.push_str(rest);
                    break;
                }
                if !denial.is_none()
                    && !denial.call1((normalized.chars().take(200).collect::<String>(),))?.is_none()
                {
                    self.pending.push_str(rest);
                    break;
                }
                self.released = true;
            }
            let piece = rest;
            let boundary = self
                .changes
                .then(|| {
                    piece.match_indices(['.', '!', '?']).find_map(|(i, _)| {
                        let end = i + 1;
                        piece[end..]
                            .chars()
                            .next()
                            .is_none_or(|c| c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c))
                            .then_some(end)
                    })
                })
                .flatten();
            let Some(end) = boundary else {
                output.push(piece.to_owned());
                break;
            };
            output.push(piece[..end].to_owned());
            self.released = false;
            rest = &rest[end..];
        }
        Ok(output)
    }

    fn finish(&mut self) -> String {
        std::mem::take(&mut self.pending)
    }
}
