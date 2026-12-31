//! Exact JSON Pointer projection. Provider input cannot choose the fields.
use super::*;
use pyo3::types::PyString;
const APP: &str = "eva.application.effect_verification";
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(verification_tokens, m)?)?;
    m.add_function(wrap_pyfunction!(verification_value, m)?)?;
    m.add_function(wrap_pyfunction!(verification_field, m)?)?;
    m.add_function(wrap_pyfunction!(verification_fields, m)?)?;
    m.add_function(wrap_pyfunction!(verification_project, m)?)?;
    m.add_function(wrap_pyfunction!(verification_from_authority, m)?)
}
fn invalid<T>(py: Python<'_>, msg: &str) -> PyResult<T> {
    Err(PyErr::from_value(
        py.import(APP)?
            .call_method1("EffectVerificationError", (msg,))?,
    ))
}
#[pyfunction]
pub(crate) fn verification_tokens(pointer: &Obj<'_>) -> PyResult<Vec<String>> {
    let py = pointer.py();
    let Ok(s) = pointer.extract::<&str>() else {
        return invalid(py, "verification pointer is not JSON Pointer");
    };
    if s.is_empty() {
        return Ok(Vec::new());
    }
    let Some(tail) = s.strip_prefix('/') else {
        return invalid(py, "verification pointer is not JSON Pointer");
    };
    tail.split('/')
        .map(|raw| {
            let mut token = String::with_capacity(raw.len());
            let mut chars = raw.chars();
            while let Some(c) = chars.next() {
                token.push(if c == '~' {
                    match chars.next() {
                        Some('0') => '~',
                        Some('1') => '/',
                        _ => return invalid(py, "verification pointer escape is invalid"),
                    }
                } else {
                    c
                });
            }
            Ok(token)
        })
        .collect()
}
#[pyfunction]
fn verification_field(field: &Obj<'_>) -> PyResult<()> {
    let py = field.py();
    let name = field.getattr("name")?;
    let name = name.extract::<&str>()?;
    if !(1..=64).contains(&name.len())
        || !name.as_bytes()[0].is_ascii_alphanumeric()
        || !name
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'.' | b'_' | b'-'))
    {
        return invalid(py, "verification field name is invalid");
    }
    let source = field.getattr("expected_source")?;
    let resource = source.eq("resource")?;
    if !resource && !source.eq("arguments")? {
        return invalid(py, "verification expected source is invalid");
    }
    verification_tokens(&field.getattr("observed_pointer")?)?;
    let expected = field.getattr("expected_pointer")?;
    if resource {
        if !expected.eq("")? {
            return invalid(py, "resource verification field cannot use a pointer");
        }
    } else {
        verification_tokens(&expected)?;
    }
    Ok(())
}
#[pyfunction]
fn verification_fields(fields: &Obj<'_>) -> PyResult<()> {
    let py = fields.py();
    if !(1..=32).contains(&fields.len()?) {
        return invalid(py, "effect verification requires between 1 and 32 fields");
    }
    let mut names = std::collections::BTreeSet::new();
    let mut sorted = true;
    for field in fields.try_iter()? {
        let name = field?.getattr("name")?.extract::<String>()?;
        sorted &= names.last().is_none_or(|last| last < &name);
        if !names.insert(name) {
            return invalid(py, "verification field names must be unique");
        }
    }
    if !sorted {
        return invalid(py, "verification fields must be sorted by name");
    }
    Ok(())
}
#[pyfunction]
fn verification_value<'p>(value: &Obj<'p>, pointer: &Obj<'p>) -> PyResult<Obj<'p>> {
    let mut value = value.clone();
    let py = value.py();
    for token in verification_tokens(pointer)? {
        value = if value.is_instance_of::<PyDict>() {
            if !value.contains(&token)? {
                return invalid(py, "verification pointer selects an absent object field");
            }
            value.get_item(token)?
        } else if value.is_instance_of::<PyList>() {
            if token.is_empty()
                || (token.len() > 1 && token.starts_with('0'))
                || !token.bytes().all(|c| c.is_ascii_digit())
            {
                return invalid(
                    py,
                    "verification pointer contains a noncanonical array index",
                );
            }
            let index = token.parse::<usize>().unwrap_or(usize::MAX);
            if index >= value.len()? {
                return invalid(py, "verification pointer selects an absent array item");
            }
            value.get_item(index)?
        } else {
            return invalid(py, "verification pointer descends through a scalar value");
        };
    }
    Ok(value)
}
#[pyfunction]
fn verification_project<'p>(
    fields: &Obj<'p>,
    value: &Obj<'p>,
    resource: &Obj<'p>,
    expected: bool,
) -> PyResult<Dict<'p>> {
    let py = fields.py();
    let check = py
        .import("eva.contracts.base")?
        .getattr("validate_json_value")?;
    check.call1((value,))?;
    let selected = PyDict::new(py);
    for f in fields.try_iter()? {
        let f = f?;
        let source = if expected && f.getattr("expected_source")?.eq("resource")? {
            resource
        } else {
            value
        };
        let pointer = f.getattr(if expected {
            "expected_pointer"
        } else {
            "observed_pointer"
        })?;
        selected.set_item(f.getattr("name")?, verification_value(source, &pointer)?)?;
    }
    check.call1((&selected,))?;
    Ok(selected)
}
fn keys(data: &Obj<'_>, keys: &[&str]) -> PyResult<bool> {
    if !data.is_instance_of::<PyDict>() || data.len()? != keys.len() {
        return Ok(false);
    }
    for k in keys {
        if !data.contains(*k)? {
            return Ok(false);
        }
    }
    Ok(true)
}
#[pyfunction]
fn verification_from_authority<'p>(cls: &Obj<'p>, payload: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = cls.py();
    if !keys(payload, &["contract", "fields"])? {
        return invalid(py, "verification projection fields differ");
    }
    if !payload
        .get_item("contract")?
        .eq("EffectVerificationProjection/v1")?
    {
        return invalid(py, "verification projection contract differs");
    }
    let raw = payload.get_item("fields")?;
    if !raw.is_instance_of::<PyList>() {
        return invalid(py, "verification projection fields are absent");
    }
    if !(1..=32).contains(&raw.len()?) {
        return invalid(py, "effect verification requires between 1 and 32 fields");
    }
    let ctor = py.import(APP)?.getattr("EffectVerificationField")?;
    let order = [
        "name",
        "expectedSource",
        "expectedPointer",
        "observedPointer",
    ];
    let mut fields = Vec::with_capacity(raw.len()?);
    for field in raw.try_iter()? {
        let field = field?;
        if !keys(&field, &order)? {
            return invalid(py, "verification field authority differs");
        }
        let mut args = Vec::with_capacity(4);
        for k in order {
            let value = field.get_item(k)?;
            if !value.is_instance_of::<PyString>() {
                return invalid(py, "verification field authority values are invalid");
            }
            args.push(value);
        }
        fields.push(ctor.call1(PyTuple::new(py, args)?)?);
    }
    let projection = cls.call1((PyTuple::new(py, fields)?,))?;
    if !projection.call_method0("authority_payload")?.eq(payload)? {
        return invalid(py, "verification projection is not canonical");
    }
    Ok(projection)
}
