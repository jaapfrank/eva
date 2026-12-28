//! Fold framed research events without materializing a second event stream.
//! Keep Python keys for exact provider ID equality and first-seen ordering.
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString};

type Value<'py> = Bound<'py, PyAny>;
type Map<'py> = Bound<'py, PyDict>;

fn field<'py>(v: &Value<'py>, key: &str) -> PyResult<Option<Value<'py>>> {
    match v.cast::<PyDict>() {
        Ok(d) => d.get_item(key),
        Err(_) => Ok(None),
    }
}
fn get<'py>(v: &Value<'py>, key: &str) -> PyResult<Value<'py>> {
    Ok(field(v, key)?.unwrap_or_else(|| v.py().None().into_bound(v.py())))
}

struct Sources<'py> {
    cited: Map<'py>,
    consulted: Map<'py>,
    label: Value<'py>,
}

impl<'py> Sources<'py> {
    fn source(&self, source: &Value<'py>, cited: bool, opened: bool) -> PyResult<()> {
        let url = get(source, "url")?;
        if !url.is_instance_of::<PyString>() {
            return Ok(());
        }
        let title = if opened {
            url.py().None().into_bound(url.py())
        } else {
            get(source, "title")?
        };
        let label = self.label.call1((&url, title, cited))?;
        let target = if cited { &self.cited } else { &self.consulted };
        if !target.contains(&url)? {
            target.set_item(url, label)?;
        }
        Ok(())
    }

    fn citation(&self, annotation: Value<'py>) -> PyResult<()> {
        self.source(
            &field(&annotation, "url_citation")?.unwrap_or(annotation),
            true,
            false,
        )
    }

    fn part(&self, part: &Value<'py>) -> PyResult<Value<'py>> {
        if let Ok(annotations) = get(part, "annotations")?.cast::<PyList>() {
            for a in annotations {
                self.citation(a)?;
            }
        }
        let text = get(part, "text")?;
        Ok(if text.is_instance_of::<PyString>() {
            text
        } else {
            PyString::new(part.py(), "").into_any()
        })
    }

    fn item(&self, item: &Value<'py>) -> PyResult<Option<Value<'py>>> {
        let kind = get(item, "type")?;
        if kind.eq("web_search_call")? {
            let action = get(item, "action")?;
            if get(item, "status")?.eq("completed")? && get(&action, "type")?.eq("open_page")? {
                self.source(&action, false, true)?;
            }
            if let Ok(sources) = get(&action, "sources")?.cast::<PyList>() {
                for s in sources {
                    self.source(&s, false, false)?;
                }
            }
        } else if kind.eq("message")? {
            if let Ok(parts) = get(item, "content")?.cast::<PyList>() {
                let texts = PyList::empty(item.py());
                for p in parts {
                    texts.append(self.part(&p)?)?;
                }
                let text = PyString::new(item.py(), "").call_method1("join", (texts,))?;
                if text.is_truthy()? {
                    return Ok(Some(text));
                }
            }
        }
        Ok(None)
    }
}

#[pyfunction]
fn collect_research_events<'py>(
    py: Python<'py>,
    events: Value<'py>,
    label: Value<'py>,
    error: Value<'py>,
) -> PyResult<(Value<'py>, Map<'py>, Map<'py>)> {
    let sources = Sources {
        cited: PyDict::new(py),
        consulted: PyDict::new(py),
        label,
    };
    let items = PyDict::new(py);
    let parts = PyDict::new(py);
    let mut snapshot = PyList::empty(py);
    let mut deltas = String::new();
    let mut has_delta = false;
    // Escaped lone surrogates are valid Python JSON string contents. Only
    // allocate a chunk list if a provider actually sends such text.
    let mut escaped: Option<Bound<'py, PyList>> = None;
    for event in events.try_iter()? {
        let (kind, data): (Value<'py>, Map<'py>) = event?.extract()?;
        match kind.extract::<&str>().unwrap_or("") {
            "response.output_text.delta" | "response.text.delta" => {
                let delta = get(&data, "delta")?;
                let Ok(s) = delta.cast::<PyString>() else {
                    return Err(PyErr::from_value(
                        error.call1(("research text delta is invalid",))?,
                    ));
                };
                has_delta = true;
                if let Ok(chunk) = s.to_str() {
                    deltas.push_str(chunk);
                } else {
                    let chunks = escaped.get_or_insert_with(|| PyList::empty(py));
                    chunks.append(&deltas)?;
                    deltas.clear();
                    chunks.append(s)?;
                }
            }
            "response.failed" => {
                return Err(PyErr::from_value(
                    error.call1(("research provider reported failure",))?,
                ))
            }
            "response.output_text.annotation.added" => {
                sources.citation(get(&data, "annotation")?)?
            }
            "response.content_part.done" => {
                let text = sources.part(&get(&data, "part")?)?;
                let id = data
                    .get_item("item_id")?
                    .unwrap_or(get(&data, "output_index")?);
                parts.set_item((id, get(&data, "content_index")?), text)?;
            }
            "response.output_item.done" => {
                let item = get(&data, "item")?;
                if let Some(text) = sources.item(&item)? {
                    if let Some(id) = field(&item, "id")?.or(data.get_item("output_index")?) {
                        items.set_item(id, text)?;
                    } else {
                        items.set_item(("unidentified", items.len()), text)?;
                    }
                }
            }
            "response.completed" => {
                if let Ok(output) = get(&get(&data, "response")?, "output")?.cast::<PyList>() {
                    // A completed response replaces all prior snapshot text.
                    snapshot = PyList::empty(py);
                    for item in output {
                        if let Some(text) = sources.item(&item)? {
                            snapshot.append(text)?;
                        }
                    }
                }
            }
            _ => {}
        }
    }
    let empty = PyString::new(py, "");
    let text = if let Some(chunks) = escaped {
        chunks.append(deltas)?;
        empty.call_method1("join", (chunks,))?
    } else if has_delta {
        PyString::new(py, &deltas).into_any()
    } else {
        let best = if !snapshot.is_empty() {
            snapshot
        } else if !items.is_empty() {
            items.values()
        } else {
            parts.values()
        };
        empty.call_method1("join", (best,))?
    };
    for (url, _) in sources.cited.iter() {
        if sources.consulted.contains(&url)? {
            sources.consulted.del_item(url)?;
        }
    }
    Ok((text, sources.cited, sources.consulted))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("MODEL_ADAPTER_VERSION", 1)?;
    m.add_function(wrap_pyfunction!(collect_research_events, m)?)
}
