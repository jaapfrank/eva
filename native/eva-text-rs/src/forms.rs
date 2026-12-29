//! Site-supplied controls are never authority. Bind the owner's requested labels
//! to one visible form before the browser reads any values or sends a request.
use pyo3::exceptions::{PyStopIteration, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList, PyString};
use std::collections::HashSet;

mod action;
mod browser;
mod dynamic;
mod visual;
mod wizard;
mod preview;
type Obj<'p> = Bound<'p, PyAny>;
type Map<'p> = Bound<'p, PyDict>;

fn invalid() -> PyErr { PyValueError::new_err("De formulierwijziging is niet bevestigd.") }
fn require(ok: bool) -> PyResult<()> { if ok { Ok(()) } else { Err(invalid()) } }
fn fold(s: &Obj<'_>) -> PyResult<String> { s.call_method0("casefold")?.extract() }
fn safe(rules: &Obj<'_>, s: &Obj<'_>) -> PyResult<()> {
    require(!rules.call_method1("risky_target", (s,))?.is_truthy()?)
}

#[pyfunction(signature=(value, *, optional=false, limit=400))]
fn form_plain(value: &Obj<'_>, optional: bool, limit: isize) -> PyResult<()> {
    require(value.is_instance_of::<PyString>() && value.len()? as isize <= limit
        && (optional || value.call_method0("strip")?.is_truthy()?))?;
    // Use this interpreter's Unicode tables, keeping only LF as an exception.
    require(value.call_method1("replace", ("\n", ""))?.call_method0("isprintable")?.is_truthy()?)
}

#[pyfunction]
fn form_info(doc: &Obj<'_>, rules: &Obj<'_>) -> PyResult<()> {
    for k in ["id", "name", "title", "label", "placeholder"] {
        let v = doc.call_method1("get", (k, ""))?;
        form_plain(&v, true, 160)?;
        if v.is_truthy()? { safe(rules, &v)?; }
    }
    Ok(())
}

#[pyfunction]
fn form_shape(shape: &Obj<'_>, url: &Obj<'_>, labels: &Obj<'_>, rules: &Obj<'_>,
              validate_url: &Obj<'_>, patterns: (Obj<'_>, Obj<'_>, Obj<'_>)) -> PyResult<()> {
    require(shape.is_instance_of::<PyDict>())?;
    let action = shape.get_item("action")?;
    validate_url.call1((&action,))?;
    let split = shape.py().import("urllib.parse")?.getattr("urlsplit")?;
    let dest = split.call1((action,))?;
    require(dest.getattr("hostname")?.eq(split.call1((url,))?.getattr("hostname")?)?)?;
    safe(rules, &dest.getattr("path")?)?;
    form_info(shape, rules)?;
    let headings = shape.get_item("headings")?;
    require(headings.len()? <= 64)?;
    for h in headings.try_iter()? { safe(rules, &h?)?; }
    require((1..=8).contains(&labels.len()?))?;
    let mut requested = HashSet::new();
    for label in labels.try_iter()? { require(requested.insert(fold(&label?)?))?; }
    let (name_re, hidden, save) = patterns;
    let mut names = HashSet::new();
    let mut targets = HashSet::new();
    let mut submits = 0;
    for control in shape.get_item("fields")?.try_iter()? {
        let c = control?;
        require(c.is_instance_of::<PyDict>())?;
        let kind = c.get_item("type")?;
        let name = c.get_item("name")?;
        if !kind.eq("submit")? || name.is_truthy()? {
            require(name_re.call_method1("fullmatch", (&name,))?.is_truthy()? && names.insert(fold(&name)?))?;
        }
        if kind.eq("hidden")? {
            require(hidden.call_method1("fullmatch", (name,))?.is_truthy()?)?;
            continue;
        }
        form_info(&c, rules)?;
        let label = c.get_item("label")?;
        if kind.eq("submit")? {
            require(save.call_method1("fullmatch", (label,))?.is_truthy()?)?;
            if name.is_truthy()? {
                require(matches!(fold(&name)?.as_str(), "save" | "action" | "commit" | "submit")
                    && save.call_method1("fullmatch", (c.get_item("value")?,))?.is_truthy()?)?;
            }
            submits += 1;
            continue;
        }
        require(matches!(kind.extract::<&str>().ok(), Some("text" | "textarea" | "checkbox" | "select-one"))
            && matches!(c.get_item("autocomplete")?.extract::<&str>().ok(), Some("" | "off")))?;
        let key = fold(&label)?;
        let target = requested.contains(&key);
        require(c.get_item("target")?.eq(target)? && (!target || targets.insert(key)))?;
    }
    require(targets == requested && submits == 1)
}

fn selection<'p>(field: &Obj<'p>, current: &Obj<'p>, requested: &Obj<'p>, rules: &Obj<'_>) -> PyResult<Obj<'p>> {
    let choices = current.get_item("choices")?;
    field.set_item("options", &choices)?;
    let mut selected = None;
    for choice in choices.try_iter()? {
        let row = choice?;
        if row.get_item("label")?.eq(requested)? {
            require(selected.is_none() && !row.get_item("blocked")?.is_truthy()?)?;
            selected = Some(row.get_item("value")?);
        }
    }
    let selected = selected.ok_or_else(invalid)?;
    safe(rules, &current.get_item("display")?)?;
    safe(rules, &current.get_item("value")?)?;
    let mut count = 0;
    for choice in choices.try_iter()? {
        if choice?.get_item("value")?.eq(&selected)? { count += 1; }
    }
    require(count == 1)?;
    form_plain(&selected, true, 400)?;
    safe(rules, &selected)?;
    safe(rules, requested)?;
    Ok(selected)
}

#[pyfunction]
fn form_plan<'p>(shape: &Obj<'p>, steps: &Obj<'p>, group: bool, values: &Obj<'p>, rules: &Obj<'p>) -> PyResult<Map<'p>> {
    let py = shape.py();
    let order = shape.call_method1("pop", ("targetNames",))?;
    require(order.len()? == steps.len()?)?;
    let edits = PyDict::new(py);
    for (i, step) in steps.try_iter()?.enumerate() { edits.set_item(order.get_item(i)?, step?)?; }
    let before = PyDict::new(py);
    let hidden = PyList::empty(py);
    let expected = PyDict::new(py);
    let mut rows = values.try_iter()?;
    for field in shape.get_item("fields")?.try_iter()? {
        let field = field?;
        let name = field.get_item("name")?;
        let kind = field.get_item("type")?;
        if kind.eq("hidden")? { hidden.append(name)?; continue; }
        if kind.eq("submit")? {
            if name.is_truthy()? { expected.set_item(name, field.get_item("value")?)?; }
            continue;
        }
        let current = rows.next().ok_or_else(|| PyStopIteration::new_err(()))??;
        require(!current.is_none())?;
        let mut requested = current.get_item("display")?;
        form_plain(&requested, true, 400)?;
        if field.get_item("target")?.is_truthy()? {
            let edit = edits.get_item(&name)?.ok_or_else(invalid)?;
            require(fold(&field.get_item("label")?)? == fold(&edit.get_item("field")?)?)?;
            before.set_item(&name, requested)?;
            requested = edit.get_item("value")?;
        }
        if kind.eq("select-one")? {
            requested = selection(&field, &current, &requested, rules)?;
        } else if kind.eq("checkbox")? {
            let checked = current.get_item("checkedValue")?;
            field.set_item("checkedValue", &checked)?;
            if requested.eq("false")? { continue; }
            require(requested.eq("true")?)?;
            form_plain(&checked, false, 400)?;
            safe(rules, &checked)?;
            requested = checked;
        } else {
            require(kind.eq("textarea")? || !requested.contains("\n")?)?;
        }
        expected.set_item(name, requested)?;
    }
    require(before.len() == steps.len()?)?;
    let old = PyList::empty(py);
    for name in order.try_iter()? { old.append(before.as_any().get_item(name?)?)?; }
    let plan = PyDict::new(py);
    plan.set_item("shape", shape)?;
    plan.set_item("old", if group { old.into_any() } else { old.get_item(0)? })?;
    plan.set_item("hidden", hidden)?;
    plan.set_item("expected", expected)?;
    Ok(plan)
}

#[pyfunction]
fn form_targets<'p>(plan: &Obj<'p>) -> PyResult<Map<'p>> {
    let targets = PyDict::new(plan.py());
    for field in plan.get_item("shape")?.get_item("fields")?.try_iter()? {
        let field = field?;
        if field.call_method1("get", ("target",))?.is_truthy()? {
            targets.set_item(fold(&field.get_item("label")?)?, field)?;
        }
    }
    Ok(targets)
}

// Only the approved shape grants access. Preserve the wizard's actual screen
// sequence while canonicalizing its display fields for existing saved grants.
#[pyfunction]
fn form_fingerprint(url: &Obj<'_>, plan: &Obj<'_>) -> PyResult<String> {
    let py = plan.py();
    let mut shape = plan.get_item("shape")?;
    let kwargs = PyDict::new(py);
    if shape.contains("wizard")? {
        shape = shape.call_method0("copy")?;
        kwargs.set_item("key", py.import("operator")?.call_method1("itemgetter", ("label",))?)?;
        let fields = py.import("builtins")?.getattr("sorted")?.call((shape.get_item("fields")?,), Some(&kwargs))?;
        shape.set_item("fields", fields)?;
    }
    digest(&((url,shape).into_pyobject(py)?.into_any()),true)
}

#[pyfunction]
fn site_digest(obj:&Obj<'_>)->PyResult<String> { digest(obj,false) }

fn digest(obj:&Obj<'_>,allow_nan:bool)->PyResult<String>{
    let py=obj.py();
    let kwargs=PyDict::new(py);
    kwargs.set_item("allow_nan",allow_nan)?;
    kwargs.set_item("sort_keys", true)?;
    kwargs.set_item("ensure_ascii", false)?;
    kwargs.set_item("separators", (",", ":"))?;
    let payload = py.import("json")?.getattr("dumps")?.call((obj,), Some(&kwargs))?;
    py.import("hashlib")?.call_method1("sha256", (payload.call_method0("encode")?,))?.call_method0("hexdigest")?.extract()
}

#[pyfunction]
fn form_consent(plan: &Obj<'_>, steps: &Obj<'_>, signature: &str, known: &Obj<'_>) -> PyResult<&'static str> {
    let fields = form_targets(plan)?;
    // Spoken yes/no converted to a boolean must be previewed verbatim on text controls.
    let mut ambiguous = false;
    for step in steps.try_iter()? {
        let step = step?;
        let value = step.get_item("value")?;
        if (value.eq("true")? || value.eq("false")?)
            && !fields.as_any().get_item(fold(&step.get_item("field")?)?)?.get_item("type")?.eq("checkbox")? {
            ambiguous = true;
            break;
        }
    }
    Ok(if known.contains(signature)? && !ambiguous { "reuse" }
       else if known.is_truthy()? { "preview" } else { "ask" })
}

#[pyfunction]
fn form_matches(body: &Obj<'_>, plan: &Obj<'_>) -> PyResult<()> {
    let expected = plan.get_item("expected")?;
    let hidden = plan.get_item("hidden")?;
    if body.is_none() || body.eq(PyBytes::new(body.py(), b""))? {
        return require(!expected.is_truthy()? && !hidden.is_truthy()?);
    }
    require(body.is_instance_of::<PyBytes>() && body.len()? <= 32768)?;
    let ascii = body.call_method1("decode", ("ascii",))?;
    let unquote = body.py().import("urllib.parse")?.getattr("unquote_plus")?;
    let decode = |s: &str| unquote.call1((s, "utf-8", "strict"))?.extract::<String>();
    let mut seen = HashSet::new();
    for pair in ascii.extract::<&str>()?.split('&') {
        let mut parts = pair.splitn(2, '=');
        let name = decode(parts.next().unwrap_or_default())?;
        let value = parts.next().ok_or_else(invalid)?;
        // Compare successful controls exactly once, never unquote CSRF values.
        require(!seen.contains(&name))?;
        if !hidden.contains(&name)? {
            require(expected.contains(&name)? && expected.get_item(&name)?.eq(decode(value)?.replace("\r\n", "\n"))?)?;
        }
        seen.insert(name);
    }
    for keys in [expected, hidden] {
        for key in keys.try_iter()? { require(seen.contains(&key?.extract::<String>()?))?; }
    }
    Ok(())
}

#[pyfunction]
fn form_submission(request: &Obj<'_>, frame: &Obj<'_>, plan: &Obj<'_>) -> PyResult<()> {
    require(request.call_method0("is_navigation_request")?.is_truthy()? && request.getattr("method")?.eq("POST")?
        && request.getattr("frame")?.eq(frame)? && !request.getattr("redirected_from")?.is_truthy()?)?;
    let mime = request.getattr("headers")?.call_method1("get", ("content-type", ""))?;
    require(mime.call_method1("partition", (";",))?.get_item(0)?.eq("application/x-www-form-urlencoded")?)?;
    form_matches(&request.getattr("post_data_buffer")?, plan)
}

pub(super) fn register(m: &Bound<'_,PyModule>) -> PyResult<()> {
    action::register(m)?;
    browser::register(m)?;
    dynamic::register(m)?;
    visual::register(m)?;
    wizard::register(m)?;
    preview::register(m)?;
    m.add_function(wrap_pyfunction!(site_digest,m)?)?;
    m.add_function(wrap_pyfunction!(form_plain,m)?)?;
    m.add_function(wrap_pyfunction!(form_info,m)?)?;
    m.add_function(wrap_pyfunction!(form_shape,m)?)?;
    m.add_function(wrap_pyfunction!(form_plan,m)?)?;
    m.add_function(wrap_pyfunction!(form_targets,m)?)?;
    m.add_function(wrap_pyfunction!(form_fingerprint,m)?)?;
    m.add_function(wrap_pyfunction!(form_consent,m)?)?;
    m.add_function(wrap_pyfunction!(form_matches,m)?)?;
    m.add_function(wrap_pyfunction!(form_submission,m)?)
}
