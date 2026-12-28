//! Lossless wire layouts for deferred reads. Intern pointers and selector
//! schemas in first-seen order, never the selected values themselves.
use crate::Obj;
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedStr;
use pyo3::types::{PyDict, PyList};
use std::collections::HashMap;
use std::hash::Hash;

struct Table<T> {
    ids: HashMap<T, usize>,
    entries: Vec<T>,
}

impl<T: Eq + Hash + Clone> Table<T> {
    fn new() -> Self {
        Self {
            ids: HashMap::new(),
            entries: Vec::new(),
        }
    }

    fn intern(&mut self, value: T) -> usize {
        if let Some(id) = self.ids.get(&value) {
            return *id;
        }
        let id = self.entries.len();
        self.entries.push(value.clone());
        self.ids.insert(value, id);
        id
    }
}

fn pointer<'py>(
    value: Obj<'py>,
    ids: &mut HashMap<PyBackedStr, usize>,
    entries: &Bound<'py, PyList>,
) -> PyResult<usize> {
    let name = value.extract::<PyBackedStr>()?;
    if let Some(&id) = ids.get(&name) {
        return Ok(id);
    }
    let id = entries.len();
    entries.append(value)?;
    ids.insert(name, id);
    Ok(id)
}

const INGRESS: &str = "source_ingress_sha256";

#[pyfunction]
pub(crate) fn deferred_read_index<'py>(
    sources: &Bound<'py, PyList>,
    reads: &Bound<'py, PyList>,
    canonical: &Obj<'py>,
) -> PyResult<Bound<'py, PyDict>> {
    let py = reads.py();
    let original = PyDict::new(py);
    original.set_item("contract", "EvaDeferredLocalReadsModelIndex/v1")?;
    original.set_item("action", "use_connector_tool")?;
    original.set_item("sources", sources)?;
    original.set_item("reads", reads)?;

    let pointers = PyList::empty(py);
    let mut pointer_ids = HashMap::new();
    let mut layouts = Table::<Vec<String>>::new();
    let rows = PyList::empty(py);
    for read in reads.iter() {
        let selections = PyList::empty(py);
        for entry in read.get_item("selections")?.try_iter()? {
            let entry = entry?;
            let mut keys = entry.cast::<PyDict>()?.keys().extract::<Vec<String>>()?;
            keys.sort_unstable();
            let layout = layouts.intern(keys);
            let row = PyList::new(py, [layout])?;
            for key in &layouts.entries[layout] {
                let value = entry.get_item(key)?;
                if key == "pointer" {
                    row.append(pointer(value, &mut pointer_ids, &pointers)?)?;
                } else {
                    row.append(value)?;
                }
            }
            selections.append(row)?;
        }
        let ranges = PyList::empty(py);
        for page in read.get_item("ranges")?.try_iter()? {
            let page = page?;
            let index = pointer(page.get_item("pointer")?, &mut pointer_ids, &pointers)?;
            let row = PyList::new(
                py,
                [
                    index.into_pyobject(py)?.into_any(),
                    page.get_item("offset")?,
                    page.get_item("next_offset")?,
                    page.get_item("selection_length")?,
                ],
            )?;
            ranges.append(row)?;
        }
        rows.append(PyList::new(
            py,
            [
                read.get_item("call_id")?,
                read.get_item("source_index")?,
                selections.into_any(),
                ranges.into_any(),
            ],
        )?)?;
    }
    let compact = PyDict::new(py);
    compact.set_item("contract", "EvaDeferredLocalReadsModelIndex/v2")?;
    compact.set_item("action", "use_connector_tool")?;
    compact.set_item("layout", "columns_v1")?;
    let mut columns = vec!["reader_tool_id", INGRESS, "source_version"];
    if !sources.is_empty() {
        let ingress = sources.get_item(0)?.get_item(INGRESS)?;
        let mut shared = true;
        for source in sources.iter().skip(1) {
            if !source.get_item(INGRESS)?.eq(&ingress)? {
                shared = false;
                break;
            }
        }
        if shared {
            compact.set_item(INGRESS, ingress)?;
            columns.remove(1);
        }
    }
    let source_rows = PyList::empty(py);
    for source in sources.iter() {
        let row = PyList::empty(py);
        for &key in &columns {
            row.append(source.get_item(key)?)?;
        }
        source_rows.append(row)?;
    }
    compact.set_item("source_columns", columns)?;
    compact.set_item("sources", source_rows)?;
    compact.set_item("pointer_table", pointers)?;
    compact.set_item("selection_layouts", layouts.entries)?;
    compact.set_item(
        "range_columns",
        PyList::new(
            py,
            ["pointer_index", "offset", "next_offset", "selection_length"],
        )?,
    )?;
    compact.set_item(
        "read_columns",
        PyList::new(py, ["call_id", "source_index", "selections", "ranges"])?,
    )?;
    compact.set_item("reads", rows)?;
    // Both representations go through the same bounded canonical codec.
    let bytes = canonical.call1((&compact,))?.len()?;
    Ok(if bytes < canonical.call1((&original,))?.len()? {
        compact
    } else {
        original
    })
}
