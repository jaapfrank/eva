//! Select earlier verified reads for a single model request. The adapter
//! authenticates the retained bodies and rechecks the final model envelope.
//! Neither this planner nor its indexes survive the request.
use crate::working_reads::excerpt;
use crate::Obj;
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedStr;
use pyo3::types::{PyBool, PyDict, PyFrozenSet, PyInt, PyList, PyTuple};
use std::collections::{HashMap, HashSet};

pub(crate) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add("CONTEXT_PLAN_VERSION", 1)?;
    module.add_function(wrap_pyfunction!(research_checkpoint_due, module)?)?;
    module.add_function(wrap_pyfunction!(saved_work_progress, module)?)?;
    module.add_function(wrap_pyfunction!(progress_snapshots, module)?)?;
    module.add_function(wrap_pyfunction!(context_selection_rows, module)?)?;
    module.add_function(wrap_pyfunction!(
        crate::artifact_pages::working_artifact_page_calls,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        crate::deferred_reads::deferred_read_index,
        module
    )?)?;
    Ok(())
}

// Intern only fixed protocol keys. Dynamic receipt data is never interned.
macro_rules! field {
    ($object:expr, $name:literal) => {{
        let object = $object;
        $crate::context_plan::get_field(object, pyo3::intern!(object.py(), $name))
    }};
}
pub(crate) use field;

pub(crate) fn get_field<'py>(
    object: &Obj<'py>,
    key: &Bound<'py, pyo3::types::PyString>,
) -> PyResult<Obj<'py>> {
    Ok(object
        .cast::<PyDict>()?
        .get_item(key)?
        .unwrap_or_else(|| object.py().None().into_bound(object.py())))
}

pub(crate) fn flag(value: &Obj<'_>, expected: bool) -> bool {
    value
        .cast_exact::<PyBool>()
        .is_ok_and(|v| v.is_true() == expected)
}

pub(crate) fn projection<'py>(receipt: &Obj<'py>) -> PyResult<Obj<'py>> {
    let model = receipt.getattr(pyo3::intern!(receipt.py(), "model_output"))?;
    if model.is_none() {
        return Ok(model);
    }
    field!(&model, "ancestor_model_projection")
}

pub(crate) fn pages<'py>(result: &Obj<'py>) -> PyResult<Vec<Obj<'py>>> {
    let batch = field!(result, "pages")?;
    if batch.is_truthy()? {
        batch.try_iter()?.collect()
    } else {
        Ok(vec![result.clone()])
    }
}

#[pyfunction(signature = (receipts, actions, *, archived_job=false))]
fn research_checkpoint_due(
    receipts: &Bound<'_, PyTuple>, actions: &Obj<'_>, archived_job: bool,
) -> PyResult<bool> {
    if !actions.contains("save_work_progress")? {
        return Ok(false);
    }
    let py = receipts.py();
    let mut reads = 0;
    for (index, receipt) in receipts.iter().rev().enumerate() {
        let name = receipt
            .getattr(pyo3::intern!(py, "call"))?
            .getattr(pyo3::intern!(py, "name"))?;
        let output = receipt.getattr(pyo3::intern!(py, "output"))?;
        let verified = field!(&output, "status")?.eq(pyo3::intern!(py, "verified"))?;
        if verified && name.eq(pyo3::intern!(py, "save_work_progress"))? {
            return Ok(reads >= 4);
        }
        if verified
            && name.eq(pyo3::intern!(py, "use_connector_tool"))?
            && field!(&output, "source")?.eq(pyo3::intern!(py, "stored_connector_result"))?
            && flag(&field!(&output, "external_state_verified")?, false)
        {
            reads += 1;
        } else if index == 0 {
            return Ok(false);
        }
    }
    // A long unplanned investigation otherwise never gets its first reminder.
    // Only the host-bound worker can archive and retrieve the earlier sources.
    Ok(archived_job && reads >= 4)
}

type Progress<'py> = (Obj<'py>, HashSet<String>);

fn progress<'py>(receipt: &Obj<'py>) -> PyResult<Option<Progress<'py>>> {
    let py = receipt.py();
    let call = receipt.getattr(pyo3::intern!(py, "call"))?;
    if !call
        .getattr(pyo3::intern!(py, "name"))?
        .eq(pyo3::intern!(py, "save_work_progress"))?
    {
        return Ok(None);
    }
    let output = receipt.getattr(pyo3::intern!(py, "output"))?;
    let arguments = call.getattr(pyo3::intern!(py, "arguments"))?;
    let revision = field!(&output, "revision")?;
    let steps = field!(&arguments, "steps")?;
    if !field!(&output, "status")?.eq(pyo3::intern!(py, "verified"))?
        || !field!(&output, "contract")?.eq(pyo3::intern!(py, "EvaWorkProgressSaved/v1"))?
        || !flag(&field!(&output, "task_completion_verified")?, false)
        || !field!(&output, "progress")?.eq(&arguments)?
        || revision.cast_exact::<PyInt>().is_err()
        || revision.lt(1)?
    {
        return Ok(None);
    }
    let Ok(items) = steps.cast::<PyList>() else {
        return Ok(None);
    };
    if items.is_empty() {
        return Ok(None);
    }
    let mut ids = HashSet::with_capacity(items.len());
    for step in items.iter() {
        if !step.is_instance_of::<PyDict>() {
            return Ok(None);
        }
        let Ok(id) = field!(&step, "id")?.extract::<String>() else {
            return Ok(None);
        };
        if id.is_empty() || !ids.insert(id) {
            return Ok(None);
        }
    }
    Ok(Some((revision, ids)))
}

#[pyfunction]
fn saved_work_progress<'py>(
    receipt: &Obj<'py>,
) -> PyResult<Option<(Obj<'py>, Bound<'py, PyFrozenSet>)>> {
    let Some((revision, ids)) = progress(receipt)? else {
        return Ok(None);
    };
    Ok(Some((revision, PyFrozenSet::new(receipt.py(), ids)?)))
}

type Snapshots<'py> = (Bound<'py, PyDict>, Option<(usize, Obj<'py>)>);

#[pyfunction]
pub(crate) fn progress_snapshots<'py>(receipts: &Bound<'py, PyTuple>) -> PyResult<Snapshots<'py>> {
    let revisions = PyDict::new(receipts.py());
    let mut latest: Option<(usize, Obj<'py>, HashSet<String>)> = None;
    // The last full plan must supersede every previous saved revision.
    // Older plans need not be pairwise comparable.
    for (position, receipt) in receipts.iter().enumerate().rev() {
        let Some((revision, ids)) = progress(&receipt)? else {
            continue;
        };
        revisions.set_item(position, &revision)?;
        if let Some((_, newest, included)) = &latest {
            if revision.ge(newest)? || !ids.is_subset(included) {
                return Ok((PyDict::new(receipts.py()), None));
            }
        } else {
            latest = Some((position, revision, ids));
        }
    }
    Ok((
        revisions,
        latest.map(|(position, revision, _)| (position, revision)),
    ))
}

// Never merge different readers, ingresses, source versions or selectors.
type Source = (PyBackedStr, PyBackedStr, PyBackedStr);
type Group = (Source, usize, PyBackedStr, usize);

struct Page {
    group: Group,
    begin: usize,
    end: usize,
    text: PyBackedStr,
    found: bool,
}

struct Retained {
    begin: usize,
    end: usize,
    text: PyBackedStr,
    call: PyBackedStr,
}

type Coverage = HashMap<Group, Vec<Retained>>;

impl Page {
    fn parse(page: &Obj<'_>, reader: &Obj<'_>, ingress: &Obj<'_>) -> PyResult<Self> {
        Ok(Self {
            group: (
                (
                    reader.extract()?,
                    ingress.extract()?,
                    page.get_item("sha256")?.extract()?,
                ),
                page.get_item("byte_length")?.extract()?,
                page.get_item("pointer")?.extract()?,
                page.get_item("selection_length")?.extract()?,
            ),
            begin: page.get_item("offset")?.extract()?,
            end: page.get_item("next_offset")?.extract()?,
            text: page.get_item("text")?.extract()?,
            found: flag(&field!(page, "found")?, true),
        })
    }

    fn cover(&self, coverage: &Coverage, references: &Bound<'_, PyList>) -> PyResult<bool> {
        if !self.found || self.text.is_empty() {
            return Ok(false);
        }
        let mut cursor = self.begin;
        while cursor < self.end {
            let Some(prior) = coverage.get(&self.group) else {
                return Ok(false);
            };
            // Equal ends prefer the earliest literal observation. A later
            // page must not conceal a disagreement in that observation.
            let mut farthest = cursor;
            let mut earlier = None;
            for entry in prior {
                if entry.begin <= cursor && entry.end > farthest {
                    farthest = entry.end;
                    earlier = Some(entry);
                }
            }
            let Some(entry) = earlier else {
                return Ok(false);
            };
            let stop = farthest.min(self.end);
            let Some(text) = excerpt(&self.text, cursor - self.begin, stop - self.begin) else {
                return Ok(false);
            };
            if Some(text) != excerpt(&entry.text, cursor - entry.begin, stop - entry.begin) {
                return Ok(false);
            }
            let row = PyDict::new(references.py());
            row.set_item("earlier_call_id", entry.call.as_ref() as &str)?;
            row.set_item("pointer", self.group.2.as_ref() as &str)?;
            row.set_item("offset", cursor)?;
            row.set_item("next_offset", stop)?;
            references.append(row)?;
            cursor = stop;
        }
        Ok(true)
    }
}

struct Archive<'py> {
    ids: HashMap<Source, usize>,
    sources: Bound<'py, PyList>,
    reads: Bound<'py, PyList>,
}

impl<'py> Archive<'py> {
    fn append(
        &mut self,
        call: &Obj<'py>,
        reader: &Obj<'py>,
        ingress: &Obj<'py>,
        pages: &[Obj<'py>],
    ) -> PyResult<()> {
        let py = call.py();
        let version = pages[0].get_item("sha256")?;
        let key = (reader.extract()?, ingress.extract()?, version.extract()?);
        let source_index = if let Some(&id) = self.ids.get(&key) {
            id
        } else {
            let id = self.ids.len();
            self.ids.insert(key, id);
            let source = PyDict::new(py);
            source.set_item("reader_tool_id", reader)?;
            source.set_item("source_ingress_sha256", ingress)?;
            source.set_item("source_version", version)?;
            self.sources.append(source)?;
            id
        };
        let json = call
            .getattr(pyo3::intern!(py, "arguments"))?
            .get_item("arguments_json")?;
        let args = py
            .import("json")?
            .call_method1("loads", (json,))?
            .cast_into::<PyDict>()?;
        let selections = match args.get_item("selections")? {
            Some(batch) => batch,
            None => PyList::new(py, [args])?.into_any(),
        };
        let ranges = PyList::empty(py);
        for page in pages {
            let row = PyDict::new(py);
            for name in ["pointer", "offset", "next_offset", "selection_length"] {
                row.set_item(name, page.get_item(name)?)?;
            }
            ranges.append(row)?;
        }
        let read = PyDict::new(py);
        read.set_item("call_id", call.getattr(pyo3::intern!(py, "call_id"))?)?;
        read.set_item("source_index", source_index)?;
        read.set_item("selections", selections)?;
        read.set_item("ranges", ranges)?;
        self.reads.append(read)
    }
}

#[pyfunction]
pub(crate) fn context_selection_rows<'py>(
    adapter: &Obj<'py>,
    receipts: &Bound<'py, PyTuple>,
    protected: &Obj<'py>,
    defer_local_reads: bool,
    archive_discovery_reads: bool,
) -> PyResult<Bound<'py, PyTuple>> {
    let py = receipts.py();
    let (snapshots, checkpoint) = progress_snapshots(receipts)?;
    let mut coverage = Coverage::new();
    let selected = PyList::empty(py);
    let overviews = PyList::empty(py);
    let superseded = PyList::empty(py);
    let checkpoint_sources = PyList::empty(py);
    let discoveries = PyList::empty(py);
    let mut archive = Archive {
        ids: HashMap::new(),
        sources: PyList::empty(py),
        reads: PyList::empty(py),
    };
    let kwargs = PyDict::new(py);
    kwargs.set_item("ancestor", true)?;
    for (position, receipt) in receipts.iter().enumerate() {
        let call = receipt.getattr(pyo3::intern!(py, "call"))?;
        let id = call.getattr(pyo3::intern!(py, "call_id"))?;
        if position + 1 == receipts.len() || protected.contains(&id)? {
            selected.append(receipt)?;
            continue;
        }
        let before = checkpoint.as_ref().filter(|(at, _)| position < *at);
        if let Some((at, _)) = before {
            if let Some(revision) = snapshots.get_item(position)? {
                let older = PyDict::new(py);
                older.set_item("call_id", id)?;
                older.set_item("revision", revision)?;
                older.set_item(
                    "replaced_by",
                    receipts
                        .get_item(*at)?
                        .getattr(pyo3::intern!(py, "call"))?
                        .getattr(pyo3::intern!(py, "call_id"))?,
                )?;
                older.set_item("progress", call.getattr(pyo3::intern!(py, "arguments"))?)?;
                superseded.append(older)?;
                continue;
            }
            if archive_discovery_reads {
                let row = adapter.call_method1("_historical_discovery_read", (&receipt,))?;
                if !row.is_none() {
                    discoveries.append(row)?;
                    continue;
                }
            }
            let row = adapter.call_method1("_checkpoint_source_read", (&receipt,))?;
            if !row.is_none() {
                checkpoint_sources.append(row)?;
                continue;
            }
        }
        let output = receipt.getattr(pyo3::intern!(py, "output"))?;
        let projection = projection(&receipt)?;
        if !call
            .getattr(pyo3::intern!(py, "name"))?
            .eq(pyo3::intern!(py, "use_connector_tool"))?
            || !field!(&output, "status")?.eq(pyo3::intern!(py, "verified"))?
            || !field!(&output, "source")?.eq(pyo3::intern!(py, "stored_connector_result"))?
            || projection.is_none()
        {
            selected.append(receipt)?;
            continue;
        }
        // Never derive coverage or an archive entry from an unverified projection.
        adapter.call_method("_receipt_presentation", (&receipt,), Some(&kwargs))?;
        let items = pages(&output.get_item("result")?)?;
        let reader = call
            .getattr(pyo3::intern!(py, "arguments"))?
            .get_item("tool_id")?;
        let ingress = projection
            .get_item("source")?
            .get_item("source_ingress_sha256")?;
        if defer_local_reads || before.is_some() {
            let mut valid = !items.is_empty();
            for page in &items {
                if !flag(&field!(page, "found")?, true) || !page.get_item("text")?.is_truthy()? {
                    valid = false;
                    break;
                }
            }
            if valid {
                archive.append(&call, &reader, &ingress, &items)?;
            } else {
                selected.append(receipt)?;
            }
            continue;
        }
        let pages = items
            .iter()
            .map(|p| Page::parse(p, &reader, &ingress))
            .collect::<PyResult<Vec<_>>>()?;
        let references = PyList::empty(py);
        let mut complete = !pages.is_empty();
        for page in &pages {
            if !page.cover(&coverage, &references)? {
                complete = false;
                break;
            }
        }
        if complete {
            let original = PyDict::new(py);
            for key in ["call_id", "name", "arguments"] {
                original.set_item(key, call.getattr(key)?)?;
            }
            let row = PyDict::new(py);
            row.set_item("call", original)?;
            row.set_item("status", "verified")?;
            row.set_item("model_context", "fully_covered_by_earlier_scoped_read")?;
            row.set_item("coverage", references)?;
            overviews.append(row)?;
        } else {
            selected.append(receipt)?;
            // Publish all pages together. No page can refer to its own call.
            for page in pages {
                coverage.entry(page.group).or_default().push(Retained {
                    begin: page.begin,
                    end: page.end,
                    text: page.text,
                    call: id.extract()?,
                });
            }
        }
    }
    PyTuple::new(
        py,
        [
            selected.into_any(),
            overviews.into_any(),
            archive.reads.into_any(),
            superseded.into_any(),
            checkpoint_sources.into_any(),
            discoveries.into_any(),
            archive.sources.into_any(),
            checkpoint.into_pyobject(py)?.into_any(),
        ],
    )
}
