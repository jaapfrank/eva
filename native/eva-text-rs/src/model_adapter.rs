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

// Keep a single contiguous buffer for ordinary text in both transports.
// Escaped lone surrogates require Python string joining to preserve them.
#[derive(Default)]
struct StreamText<'py> {
    text: String,
    escaped: Option<Bound<'py, PyList>>,
    received: bool,
}

impl<'py> StreamText<'py> {
    fn push(&mut self, value: &Bound<'py, PyString>) -> PyResult<()> {
        self.received = true;
        if let Ok(chunk) = value.to_str() {
            self.text.push_str(chunk);
        } else {
            let chunks = self
                .escaped
                .get_or_insert_with(|| PyList::empty(value.py()));
            chunks.append(&self.text)?;
            self.text.clear();
            chunks.append(value)?;
        }
        Ok(())
    }

    fn finish(self, py: Python<'py>) -> PyResult<Value<'py>> {
        if let Some(chunks) = self.escaped {
            chunks.append(self.text)?;
            PyString::new(py, "").call_method1("join", (chunks,))
        } else {
            Ok(PyString::new(py, &self.text).into_any())
        }
    }
}

fn delta<'py>(data: &Map<'py>, error: &Value<'py>, label: &str) -> PyResult<Bound<'py, PyString>> {
    match get(data, "delta")?.cast_into::<PyString>() {
        Ok(value) => Ok(value),
        Err(_) => Err(PyErr::from_value(
            error.call1((format!("{label} text delta is invalid"),))?,
        )),
    }
}

#[pyfunction]
fn collect_conversation_events<'py>(
    py: Python<'py>,
    events: Value<'py>,
    publish: Value<'py>,
    action: Value<'py>,
    error: Value<'py>,
) -> PyResult<(Value<'py>, Option<Value<'py>>)> {
    let mut text = StreamText::default();
    let mut receiving_deltas = false;
    let mut call = None;
    for event in events.try_iter()? {
        let (kind, data): (Value<'py>, Map<'py>) = event?.extract()?;
        match kind.extract::<&str>().unwrap_or("") {
            "response.output_text.delta" | "response.text.delta" => {
                let value = delta(&data, &error, "conversation")?;
                publish.call1((&value,))?;
                if !receiving_deltas {
                    // Even an empty delta supersedes all completed-item text.
                    text = StreamText::default();
                    receiving_deltas = true;
                }
                text.push(&value)?;
            }
            "response.output_item.done" => {
                let item = get(&data, "item")?;
                if get(&item, "type")?.eq("function_call")? {
                    if call.is_some() {
                        return Err(PyErr::from_value(
                            error.call1(("conversation model returned multiple actions",))?,
                        ));
                    }
                    let fields = [
                        get(&item, "call_id")?,
                        get(&item, "name")?,
                        get(&item, "arguments")?,
                    ];
                    if !fields.iter().all(|v| v.is_instance_of::<PyString>()) {
                        return Err(PyErr::from_value(
                            error.call1(("conversation action frame is invalid",))?,
                        ));
                    }
                    let [id, name, args] = fields;
                    call = Some(action.call1((id, name, args))?);
                } else if !receiving_deltas {
                    if let Ok(parts) = get(&item, "content")?.cast::<PyList>() {
                        for part in parts {
                            if let Ok(value) = get(&part, "text")?.cast::<PyString>() {
                                text.push(value)?;
                            }
                        }
                    }
                }
            }
            "response.failed" => {
                return Err(PyErr::from_value(
                    error.call1(("conversation provider reported failure",))?,
                ))
            }
            _ => {}
        }
    }
    Ok((text.finish(py)?, call))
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
    let mut deltas = StreamText::default();
    for event in events.try_iter()? {
        let (kind, data): (Value<'py>, Map<'py>) = event?.extract()?;
        match kind.extract::<&str>().unwrap_or("") {
            "response.output_text.delta" | "response.text.delta" => {
                deltas.push(&delta(&data, &error, "research")?)?;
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
    let text = if deltas.received {
        deltas.finish(py)?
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
    m.add_function(wrap_pyfunction!(collect_conversation_events, m)?)?;
    m.add_function(wrap_pyfunction!(collect_research_events, m)?)
}
