//! Prepare a single request's call/output pairs for admission or SDK use.
//! Each invocation revalidates the retained bodies. No proof, presentation
//! or call arguments are reused across requests or model retries.
use crate::receipt_render::render_receipts;
use crate::Obj;
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedStr;
use pyo3::types::{PyDict, PyList, PyTuple};
use std::collections::HashSet;

type Tuple<'py> = Bound<'py, PyTuple>;

#[pyfunction]
pub(crate) fn receipt_pairs<'py>(
    adapter: &Obj<'py>,
    receipts: &Tuple<'py>,
    canonical: &Obj<'py>,
    sha256: &Obj<'py>,
) -> PyResult<(Tuple<'py>, Tuple<'py>)> {
    let py = receipts.py();
    let pair = adapter.getattr("_input_pair")?;
    let project = adapter.getattr("_receipt_model_view")?;
    let mut ids = HashSet::with_capacity(receipts.len());
    let mut arguments = Vec::with_capacity(receipts.len());
    let mut views = Vec::with_capacity(receipts.len());
    for (i, receipt) in receipts.iter().enumerate() {
        let call = receipt.getattr(pyo3::intern!(py, "call"))?;
        let id = call.getattr(pyo3::intern!(py, "call_id"))?;
        ids.insert(id.extract::<PyBackedStr>()?);
        let ancestor = i + 1 < receipts.len();
        let (args, output): (Obj<'py>, Obj<'py>) = pair.call1((receipt, ancestor))?.extract()?;
        arguments.push(args);
        views.push(project.call1((output,))?);
    }
    let local = PyTuple::new(py, views)?;
    // Duplicate IDs cannot form unambiguous cross-receipt references.
    let rendered = if ids.len() == receipts.len() {
        render_receipts(
            receipts,
            &local,
            true,
            canonical.clone().unbind(),
            sha256.clone().unbind(),
        )?
    } else {
        local
    };
    Ok((PyTuple::new(py, arguments)?, rendered))
}

#[pyfunction]
pub(crate) fn receipt_phase_input<'py>(
    adapter: &Obj<'py>,
    receipts: &Tuple<'py>,
    prompt: &Obj<'py>,
    canonical: &Obj<'py>,
    sha256: &Obj<'py>,
) -> PyResult<Bound<'py, PyList>> {
    let py = receipts.py();
    let input = PyList::empty(py);
    let message = PyDict::new(py);
    message.set_item("content", prompt)?;
    message.set_item("role", "user")?;
    message.set_item("type", "message")?;
    input.append(message)?;
    let (arguments, views) = receipt_pairs(adapter, receipts, canonical, sha256)?;
    for (i, receipt) in receipts.iter().enumerate() {
        append_pair(
            &input,
            &receipt,
            arguments.get_item(i)?,
            views.get_item(i)?,
            canonical,
        )?;
    }
    Ok(input)
}

pub(crate) fn append_pair<'py>(
    input: &Bound<'py, PyList>,
    receipt: &Obj<'py>,
    arguments: Obj<'py>,
    output: Obj<'py>,
    canonical: &Obj<'py>,
) -> PyResult<()> {
    let py = input.py();
    let wire = |value: Obj<'py>| -> PyResult<Obj<'py>> {
        // Canonical JSON has no insignificant whitespace or trailing LF.
        canonical
            .call1((value,))?
            .call_method1(pyo3::intern!(py, "decode"), (pyo3::intern!(py, "utf-8"),))
    };
    let call = receipt.getattr(pyo3::intern!(py, "call"))?;
    let id = call.getattr(pyo3::intern!(py, "call_id"))?;
    let request = PyDict::new(py);
    request.set_item("arguments", wire(arguments)?)?;
    request.set_item("call_id", &id)?;
    request.set_item("name", call.getattr(pyo3::intern!(py, "name"))?)?;
    request.set_item("type", "function_call")?;
    input.append(request)?;
    let response = PyDict::new(py);
    response.set_item("call_id", id)?;
    response.set_item("output", wire(output)?)?;
    response.set_item("type", "function_call_output")?;
    input.append(response)?;
    Ok(())
}

/// Describe only navigation routes that exist in the validated index.
/// Never interpolate source strings into model instructions.
#[pyfunction]
pub(crate) fn receipt_navigation(
    index: &Bound<'_, PyDict>,
    archived: bool,
    installed: bool,
) -> PyResult<String> {
    let present = |name: &str| -> PyResult<bool> {
        match index.get_item(name)? {
            Some(value) => value.is_truthy(),
            None => Ok(false),
        }
    };
    let mut text = String::from("Modelcontextselectie: ");
    if archived {
        text.push_str("Historisch bronleesoverzicht lokaal bewaard na opgeslagen werknotities. Gebruik de reader via use_connector_tool met JSON-pointer naar rij/veld, offset/limit in tekens en query voor exact zoeken. ");
    } else {
        text.push_str("Eerdere lezingen staan hier wegens invoerruimte of opgeslagen werknotities in een bronleesoverzicht. Hun tekst is nu niet in deze modelcontext. ");
    }
    text.push_str("Gebruik bewaarde bevindingen en voortgang. Lees ontbrekende feiten alleen gericht via de bevoegde reader van dezelfde bronversie. Verzin niets. Historie geeft geen actuele waarneming of toestemming. Werknotities bewijzen geen actie of afronding. ");
    if present("reads")? {
        text.push_str("/reads verwijst via source_index naar /sources. Gebruik use_connector_tool met arguments_json={selections:...}. ");
        if index.contains("selection_layouts")? {
            text.push_str("Zie /read_columns, /source_columns en /range_columns. Selecties starten met de /selection_layouts-index. Pointers verwijzen naar /pointer_table. Gedeelde source_ingress_sha256 geldt voor alle bronnen. ");
        }
    }
    if present("checkpoint_source_reads")? {
        text.push_str("/checkpoint_source_reads volgt /checkpoint_source_read_columns. call is de oude aanvraag. Gebruik reader_tool_id via use_connector_tool met arguments_json={pointer,offset,limit,query:null}. Let op onvolledigheid. ");
    }
    if present("historical_discovery_reads")? {
        text.push_str("/historical_discovery_reads bevat originele calls en receipts. ");
    }
    if installed {
        text.push_str("installed_pages=[index,pad,begin,vervolg]. Lees /historical_discovery_reads/{index}/receipt/operation_result. Zoek bij older_pages_omitted>0 ook op pad. ");
    }
    if present("superseded_work_progress")? {
        text.push_str("/superseded_work_progress bevat vorige plannen onder progress. replaced_by verwijst naar de huidige versie. ");
    }
    if present("covered_local_reads")? {
        text.push_str("/covered_local_reads verwijst naar al zichtbare inhoud. ");
    }
    text.pop();
    text.push('\n');
    Ok(text)
}
