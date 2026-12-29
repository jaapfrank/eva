//! Host side of the offline program protocol. Exact frame bindings protect
//! against lost or substituted receipt prefixes; dispatch remains with the host.
use super::{restricted, Obj};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyInt, PyList, PyString};

const API: &str = "eva.application.tool_program";
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(build_program_source, m)?)?;
    m.add_function(wrap_pyfunction!(build_program_input, m)?)?;
    m.add_function(wrap_pyfunction!(parse_program_report, m)?)
}

fn reject<T>(py: Python<'_>, reason: &str) -> PyResult<T> {
    Err(PyErr::from_value(py.import(API)?.call_method1("ToolProgramRejected", (reason,))?))
}

fn hash<'p>(value: &Obj<'p>) -> PyResult<Obj<'p>> {
    value.py().import("hashlib")?.call_method1("sha256", (value,))?.call_method0("hexdigest")
}

fn nonempty(program: &Obj<'_>) -> PyResult<bool> {
    Ok(program.is_instance_of::<PyString>() && program.call_method0("strip")?.is_truthy()?)
}

#[pyfunction]
fn build_program_source<'p>(py: Python<'p>, program: &Obj<'p>, limit: &Obj<'p>) -> PyResult<Obj<'p>> {
    let api = py.import(API)?;
    if !limit.is_exact_instance_of::<PyInt>() || limit.lt(1024)? || limit.gt(api.getattr("MAX_FRAME_BYTES")?)? {
        return reject(py, "program output bound is invalid");
    }
    if !nonempty(program)? { return reject(py, "program source must be nonempty UTF-8 Python"); }
    if program.len()? > 12000 { return reject(py, "program source is invalid"); }
    let digest = hash(&program.call_method0("encode")?)?;
    let tree = py.import("ast")?.call_method1("parse", (program, "<eva-tool-program>"))?;
    restricted::validate_steps(py, &tree, &py.None().into_bound(py))?;
    let source = api.call_method1("_assemble", (digest, limit))?;
    if source.extract::<&str>()?.len() > api.getattr("MAX_SOURCE_BYTES")?.extract::<usize>()? {
        return reject(py, "program plus wrapper exceeds 16384 bytes");
    }
    Ok(source)
}

fn call_fields(row: &Obj<'_>) -> PyResult<()> {
    let name = row.get_item("name")?;
    let valid = name.extract::<&str>().is_ok_and(|s| {
        let bytes = s.as_bytes();
        (1..=120).contains(&bytes.len()) && bytes[0].is_ascii_lowercase()
            && bytes.iter().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || *c == b'_')
    });
    if !valid || !row.get_item("arguments")?.is_exact_instance_of::<PyDict>() {
        return reject(row.py(), "program call requires a tool name and argument object");
    }
    Ok(())
}

#[pyfunction]
fn build_program_input<'p>(py: Python<'p>, data: &Obj<'p>, history: &Obj<'p>, program: &Obj<'p>) -> PyResult<Obj<'p>> {
    if !nonempty(program)? || program.len()? > 12000 { return reject(py, "invalid program text"); }
    if !history.is_exact_instance_of::<PyList>() { return reject(py, "program history must be an ordered list"); }
    for item in history.try_iter()? {
        let row = item?;
        if !row.is_exact_instance_of::<PyDict>() || row.len()? != 3 || !row.contains("name")?
            || !row.contains("arguments")? || !row.contains("output")? {
            return reject(py, "program history entry differs");
        }
        call_fields(&row)?;
    }
    let api = py.import(API)?;
    let payload = PyDict::new(py);
    payload.set_item("contract", api.getattr("INPUT_CONTRACT")?)?;
    payload.set_item("input_data", data)?;
    payload.set_item("history", history)?;
    payload.set_item("program", program)?;
    // The full envelope validates all arguments, including nested values, once.
    let raw = api.call_method1("_encoded", (payload,))?;
    if raw.len()? > api.getattr("MAX_INPUT_BYTES")?.extract::<usize>()? {
        return reject(py, "program input plus history exceeds 32768 bytes");
    }
    py.import("json")?.call_method1("loads", (raw,))
}

fn integer(row: &Obj<'_>, key: &str, expected: usize) -> PyResult<bool> {
    let value = row.get_item(key)?;
    Ok(value.is_exact_instance_of::<PyInt>() && value.eq(expected)?)
}

#[pyfunction]
fn parse_program_report<'p>(py: Python<'p>, report: &Obj<'p>, source: &Obj<'p>, input: &Obj<'p>, image: &Obj<'p>) -> PyResult<Bound<'p, PyDict>> {
    let api = py.import(API)?;
    let source_bytes = source.call_method0("encode")?;
    if !(1..=api.getattr("MAX_SOURCE_BYTES")?.extract::<usize>()?).contains(&source_bytes.len()?) {
        return reject(py, "program source binding exceeds bound");
    }
    if !input.is_instance_of::<PyDict>() || input.len()? != 4 || !input.get_item("contract")?.eq(api.getattr("INPUT_CONTRACT")?)? {
        return reject(py, "program input binding differs");
    }
    let raw = api.call_method1("_encoded", (input,))?;
    let history = input.get_item("history")?;
    let copy = build_program_input(py, &input.get_item("input_data")?, &history, &input.get_item("program")?)?;
    if raw.ne(api.call_method1("_encoded", (copy,))?)? { return reject(py, "program input binding differs"); }
    let valid_image = image.extract::<&str>()?.strip_prefix("sha256:").is_some_and(|s|
        s.len() == 64 && s.bytes().all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase()));
    if !valid_image { return reject(py, "program image binding is invalid"); }
    let source_sha = hash(&source_bytes)?;
    let input_sha = hash(&raw)?;
    let bound = |row: &Obj<'p>| -> PyResult<bool> {
        Ok(row.is_exact_instance_of::<PyDict>() && row.get_item("source_sha256")?.eq(&source_sha)?
            && row.get_item("input_sha256")?.eq(&input_sha)?)
    };
    if !bound(report)? || report.get_item("contract")?.ne("EvaIsolatedProcedureExecution/v1")?
        || report.get_item("image_id")?.ne(image)? {
        return reject(py, "program execution report binding differs");
    }
    let result = report.get_item("result")?;
    if !result.is_exact_instance_of::<PyDict>() || !integer(&result, "exit_code", 0)? {
        return reject(py, "program execution did not produce a complete result");
    }
    for key in ["timed_out", "cancelled", "stdout_truncated", "stderr_truncated"] {
        let flag = result.get_item(key)?;
        if !flag.is_exact_instance_of::<PyBool>() || flag.is_truthy()? {
            return reject(py, "program execution did not produce a complete result");
        }
    }
    let max = api.getattr("MAX_FRAME_BYTES")?.extract::<usize>()?;
    for key in ["stdout", "stderr"] {
        if result.get_item(key)?.extract::<&str>()?.len() > max {
            return reject(py, "program execution did not produce a complete result");
        }
    }
    let frame = api.call_method1("_decode_frame", (result.get_item("stdout")?,))?;
    api.call_method1("_encoded", (&frame,))?;
    let count = history.len()?;
    if !bound(&frame)? || frame.get_item("contract")?.ne(api.getattr("FRAME_CONTRACT")?)?
        || !integer(&frame, "history_length", count)? {
        return reject(py, "program frame binding or replay prefix differs");
    }
    // Five common keys, plus exactly the fields required by this variant.
    let kind = frame.get_item("kind")?;
    let fields: &[&str] = match (kind.extract::<&str>()?, frame.len()?) {
        ("call", 8) => {
            if !integer(&frame, "index", count)? { return reject(py, "program call index differs"); }
            call_fields(&frame)?;
            &["index", "name", "arguments"]
        }
        ("result", 6) if frame.get_item("output")?.is_instance_of::<PyString>() => &["output"],
        ("error", 7) if matches!(frame.get_item("code")?.extract::<&str>()?, "user_exception" | "stdout_bound" | "frame_bound")
            && frame.get_item("hint")?.extract::<&str>()?.len() <= 4096 => &["code", "hint"],
        _ => return reject(py, "program frame shape differs"),
    };
    let output = PyDict::new(py);
    output.set_item("kind", kind)?;
    for &key in fields { output.set_item(key, frame.get_item(key)?)?; }
    Ok(output)
}
