//! Nightly filters. Retain the first spelling, order and per-person limits.
//! No filesystem access and no private data retained between calls.
use super::Obj;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString};
use std::collections::{BTreeMap, HashMap, HashSet};

type List<'p> = Bound<'p, PyList>;
type Dict<'p> = Bound<'p, PyDict>;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("CONSOLIDATION_VERSION", 1)?;
    m.add_function(wrap_pyfunction!(consolidation_metrics, m)?)?;
    m.add_function(wrap_pyfunction!(consolidation_strings, m)?)?;
    m.add_function(wrap_pyfunction!(consolidation_memory, m)?)?;
    m.add_function(wrap_pyfunction!(consolidation_tasks, m)?)?;
    m.add_function(wrap_pyfunction!(consolidation_knowledge, m)?)?;
    m.add_function(wrap_pyfunction!(consolidation_history, m)?)?;
    Ok(())
}

fn space(c: char) -> bool {
    c.is_whitespace() || matches!(c, '\u{1c}'..='\u{1f}')
}

// Match the host's Unicode tables for lowercasing and word boundaries.
fn lower(py: Python<'_>, s: &str) -> PyResult<String> {
    if s.is_ascii() {
        Ok(s.to_ascii_lowercase())
    } else {
        PyString::new(py, s).call_method0("lower")?.extract()
    }
}

struct Fact {
    label: String,
    words: HashSet<String>,
}

impl Fact {
    fn new(py: Python<'_>, label: String) -> PyResult<Self> {
        let words = if label.is_ascii() {
            label
                .split(|c: char| !c.is_ascii_alphanumeric() && c != '_')
                .filter(|s| s.len() >= 3)
                .map(str::to_owned)
                .collect()
        } else {
            py.import("re")?
                .call_method1("findall", (r"\w{3,}", &label))?
                .extract::<Vec<String>>()?
                .into_iter()
                .collect()
        };
        Ok(Self { label, words })
    }

    fn matches(&self, other: &Self) -> bool {
        if self.label == other.label {
            return true;
        }
        if self.words.len() < 4 || other.words.len() < 4 {
            return false;
        }
        let common = self.words.intersection(&other.words).count();
        let union = self.words.len() + other.words.len() - common;
        common * 100 >= 85 * union
    }
}

// Cache the token set only for retained candidates. No repeated tokenization,
// temporary union sets or repeated sums over the already accepted lines.
struct Card<'p> {
    limits: (usize, Option<usize>),
    kept: List<'p>,
    facts: Vec<Fact>,
    chars: usize,
}

impl<'p> Card<'p> {
    fn new(py: Python<'p>, limits: (usize, Option<usize>)) -> Self {
        Self {
            limits,
            kept: PyList::empty(py),
            facts: Vec::new(),
            chars: 0,
        }
    }

    fn add(&mut self, rows: &List<'p>, jobs: bool) -> PyResult<usize> {
        let before = self.kept.len();
        for row in rows.iter() {
            if self.kept.len() >= self.limits.0 {
                break;
            }
            if jobs && !row.is_truthy()? {
                continue;
            }
            let raw = row.str()?;
            let mut clean = String::new();
            for part in raw.to_str()?.split(space).filter(|s| !s.is_empty()) {
                if !clean.is_empty() {
                    clean.push(' ');
                }
                clean.push_str(part);
            }
            if clean.is_empty() {
                continue;
            }
            let total =
                self.chars + clean.chars().count() + if self.kept.is_empty() { 0 } else { 3 };
            if self.limits.1.is_some_and(|budget| total > budget) {
                continue;
            }
            let label = lower(row.py(), &clean)?;
            if jobs
                && [
                    "[x]",
                    "(afgerond)",
                    "(klaar)",
                    "afgerond:",
                    "klaar:",
                    "done:",
                ]
                .iter()
                .any(|tag| label.starts_with(tag))
            {
                continue;
            }
            let fact = Fact::new(row.py(), label)?;
            if self.facts.iter().any(|prior| prior.matches(&fact)) {
                continue;
            }
            self.kept.append(clean)?;
            self.facts.push(fact);
            self.chars = total;
        }
        Ok(rows.len() - (self.kept.len() - before))
    }
}

#[pyfunction]
fn consolidation_strings<'p>(
    items: &List<'p>,
    limit: usize,
    chars: Option<usize>,
) -> PyResult<(List<'p>, usize)> {
    let mut card = Card::new(items.py(), (limit, chars));
    let removed = card.add(items, false)?;
    Ok((card.kept, removed))
}

#[pyfunction]
fn consolidation_memory<'p>(
    doc: &Dict<'p>,
    job_limits: (usize, Option<usize>),
    person_limits: (usize, Option<usize>),
    person_key: &Obj<'p>,
) -> PyResult<usize> {
    let py = doc.py();
    let mut jobs = Card::new(py, job_limits);
    let mut removed = 0;
    if let Some(raw) = doc.get_item("environment_and_active_jobs")? {
        if let Ok(rows) = raw.cast::<PyList>() {
            removed += jobs.add(rows, true)?;
        }
    }
    let preferences = PyDict::new(py);
    let mut people = HashMap::new();
    if let Some(raw) = doc.get_item("person_preferences")? {
        if let Ok(map) = raw.cast::<PyDict>() {
            for (key, value) in map.iter() {
                let Ok(rows) = value.cast::<PyList>() else {
                    continue;
                };
                if !key.is_instance_of::<PyString>() {
                    continue;
                }
                let id = person_key.call1((key,))?.extract::<String>()?;
                let card = people
                    .entry(id.clone())
                    .or_insert_with(|| Card::new(py, person_limits));
                removed += card.add(rows, false)?;
                if !card.kept.is_empty() {
                    preferences.set_item(id, &card.kept)?;
                }
            }
        }
    }
    if removed > 0 {
        doc.set_item("environment_and_active_jobs", jobs.kept)?;
        doc.set_item("person_preferences", preferences)?;
    }
    Ok(removed)
}

#[pyfunction]
fn consolidation_tasks<'p>(
    items: &List<'p>,
    now_ms: i64,
    status_record: &Obj<'p>,
) -> PyResult<List<'p>> {
    let cutoff = now_ms - 48 * 3600 * 1000;
    let kept = PyList::empty(items.py());
    for item in items.iter() {
        let Ok(map) = item.cast::<PyDict>() else {
            continue;
        };
        let Some(id) = map.get_item("task_id")? else {
            continue;
        };
        if !id.is_instance_of::<PyString>() || !id.is_truthy()? {
            continue;
        }
        // Use the canonical status-only projection to scrub legacy contents.
        let row = status_record.call1((item, now_ms))?;
        if row.get_item("status")?.eq("running")? || row.get_item("updated_epoch_ms")?.ge(cutoff)? {
            kept.append(row)?;
            if kept.len() == 36 {
                break;
            }
        }
    }
    Ok(kept)
}

#[pyfunction]
fn consolidation_knowledge<'p>(items: &Dict<'p>) -> PyResult<Dict<'p>> {
    let py = items.py();
    let kept = PyDict::new(py);
    let mut seen = HashSet::new();
    for (id, item) in items.iter() {
        let Ok(row) = item.cast::<PyDict>() else {
            continue;
        };
        let mut signature = String::new();
        for key in ["category", "title", "content"] {
            if key != "category" {
                signature.push('|');
            }
            let Some(v) = row.get_item(key)? else {
                continue;
            };
            if !v.is_truthy()? {
                continue;
            }
            let text = lower(py, v.str()?.to_str()?.trim_matches(space))?;
            if key == "category" || !text.contains("\\s") {
                signature.push_str(&text);
            } else {
                // Preserve the v1 signature: literal backslash and one or
                // more 's' characters, not runs of ordinary whitespace.
                let mut tail = text.as_str();
                while let Some((prefix, rest)) = tail.split_once("\\s") {
                    signature.push_str(prefix);
                    signature.push(' ');
                    tail = rest.trim_start_matches('s');
                }
                signature.push_str(tail);
            }
        }
        if seen.insert(signature) {
            kept.set_item(id, item)?;
        }
    }
    Ok(kept)
}

#[pyfunction]
fn consolidation_history<'p>(
    history: &Obj<'p>,
    entry: &Dict<'p>,
    persist: bool,
) -> PyResult<List<'p>> {
    let py = entry.py();
    let mut days = BTreeMap::new();
    for item in history.try_iter()? {
        let item = item?;
        let Ok(row) = item.cast::<PyDict>() else {
            continue;
        };
        let Some(key) = row
            .get_item("date")?
            .and_then(|v| v.extract::<String>().ok())
        else {
            continue;
        };
        use std::collections::btree_map::Entry;
        match days.entry(key) {
            Entry::Occupied(mut old) => {
                let duplicate = PyDict::new(py);
                duplicate.set_item("date", old.key())?;
                duplicate.set_item("day_healthy", false)?;
                duplicate.set_item("duplicate", true)?;
                old.insert(duplicate);
            }
            Entry::Vacant(slot) => {
                slot.insert(row.clone());
            }
        }
    }
    let today = entry.as_any().get_item("date")?.extract::<String>()?;
    if persist || !days.contains_key(&today) {
        if let Some(previous) = days.get(&today) {
            if let Some(total) = previous.get_item("consolidation_pruned")? {
                if total.is_truthy()? {
                    let old = py.import("builtins")?.call_method1("int", (total,))?;
                    entry.set_item(
                        "consolidation_pruned",
                        old.add(entry.as_any().get_item("consolidation_pruned")?)?,
                    )?;
                }
            }
        }
        days.insert(today, entry.clone());
    }
    let skip = days.len().saturating_sub(14);
    PyList::new(py, days.into_values().skip(skip))
}

// Count directly in the loaded documents. A missing log on a new installation
// is distinct from a log whose results cannot be verified.
#[pyfunction]
fn consolidation_metrics<'p>(
    card: &Dict<'p>,
    work: &Dict<'p>,
    skills: &Dict<'p>,
    voices: &Dict<'p>,
    ledger: &Dict<'p>,
    readable: bool,
    cutoff: i64,
) -> PyResult<Dict<'p>> {
    let py = card.py();
    let result = PyDict::new(py);
    let version = card.get_item("contract")?;
    let field = if version.is_some_and(|s| s.eq("EvaOwnerPersonCard/v2").unwrap_or(false)) {
        "entries"
    } else {
        "facts"
    };
    for (name, doc, key, list) in [
        ("person_card_facts", card, field, true),
        (
            "working_memory_jobs",
            work,
            "environment_and_active_jobs",
            true,
        ),
        ("learned_skills", skills, "skills", false),
        ("enrolled_voiceprint_members", voices, "profiles", false),
    ] {
        let n = match doc.get_item(key)? {
            Some(v)
                if (list && v.is_instance_of::<PyList>())
                    || (!list && v.is_instance_of::<PyDict>()) =>
            {
                v.len()?
            }
            _ => 0,
        };
        result.set_item(name, n)?;
    }
    let mut verified = readable;
    let mut failed = 0;
    if let Some(rows) = ledger.get_item("tasks")? {
        if let Ok(rows) = rows.cast::<PyList>() {
            for task in rows.iter() {
                let Ok(task) = task.cast::<PyDict>() else {
                    verified = false;
                    continue;
                };
                if !task
                    .get_item("status")?
                    .is_some_and(|v| v.eq("failed").unwrap_or(false))
                {
                    continue;
                }
                let timestamp = task.get_item("updated_epoch_ms")?;
                let Some(at) = timestamp.filter(|v| v.is_truthy().unwrap_or(false)) else {
                    verified = false;
                    continue;
                };
                match py.import("builtins")?.call_method1("int", (at,)) {
                    Ok(t) if t.ge(cutoff)? => failed += 1,
                    Ok(_) => (),
                    Err(e)
                        if e.is_instance_of::<pyo3::exceptions::PyValueError>(py)
                            || e.is_instance_of::<pyo3::exceptions::PyTypeError>(py)
                            || e.is_instance_of::<pyo3::exceptions::PyOverflowError>(py) =>
                    {
                        verified = false
                    }
                    Err(e) => return Err(e),
                }
            }
        } else {
            verified = false;
        }
    }
    result.set_item("failed_tasks_24h", failed)?;
    result.set_item("day_healthy", verified && failed == 0)?;
    Ok(result)
}
