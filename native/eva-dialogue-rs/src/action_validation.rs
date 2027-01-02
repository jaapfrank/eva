//! The host supplies the exact schema validator and canonical JSON contract.
//! Plan admission, replay and readback use the same proof fields and selectors.
use super::{chain, chain_checks::digest, Obj};
use pyo3::{
    exceptions::{PyException, PyTypeError, PyValueError},
    prelude::*,
    types::{PyBool, PyDict, PyList, PyString, PyTuple},
};
use std::collections::{BTreeMap, HashSet};

const EFFECT: &str = "eva.application.effect_verification";

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    macro_rules! expose {
        ($($f:ident),* $(,)?) => {$(m.add_function(wrap_pyfunction!($f, m)?)?;)*}
    }
    expose!(
        action_descriptor,
        action_catalog,
        action_require,
        chain_requests,
        effect_field,
        effect_projection,
        effect_authority,
        effect_project,
        effect_matches,
        chain_effect_proof,
        chain_stored_proof,
        effect_pointer,
        effect_resolve,
    );
    Ok(())
}

fn invalid(py: Python<'_>, msg: &str) -> PyErr {
    match py.import(EFFECT).and_then(|m| m.call_method1("EffectVerificationError", (msg,))) {
        Ok(error) => PyErr::from_value(error),
        Err(error) => error,
    }
}

fn rejected<T>(py: Python<'_>, msg: &str, cause: PyErr) -> PyResult<T> {
    chain::reject(py, msg).map_err(|error| {
        error.set_cause(py, Some(cause));
        error
    })
}

// Decode once. In particular "~01" selects the literal "~1", not "/".
#[pyfunction]
pub(super) fn effect_pointer(pointer: &Obj<'_>) -> PyResult<Vec<String>> {
    let bad = || invalid(pointer.py(), "verification pointer is not JSON Pointer");
    let text = pointer.extract::<&str>().map_err(|_| bad())?;
    if text.is_empty() {
        return Ok(Vec::new());
    }
    text.strip_prefix('/')
        .ok_or_else(bad)?
        .split('/')
        .map(|part| {
            let mut token = String::with_capacity(part.len());
            let mut chars = part.chars();
            while let Some(c) = chars.next() {
                token.push(if c == '~' {
                    match chars.next() {
                        Some('0') => '~',
                        Some('1') => '/',
                        _ => return Err(invalid(pointer.py(), "verification pointer escape is invalid")),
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
#[pyo3(signature = (value, pointer, strict_indices=false))]
pub(super) fn effect_resolve<'p>(
    value: &Obj<'p>,
    pointer: &Obj<'p>,
    strict_indices: bool,
) -> PyResult<Obj<'p>> {
    let py = value.py();
    let mut current = value.clone();
    for token in effect_pointer(pointer)? {
        current = if let Ok(map) = current.cast::<PyDict>() {
            map.get_item(token)?
                .ok_or_else(|| invalid(py, "verification pointer selects an absent object field"))?
        } else if let Ok(list) = current.cast::<PyList>() {
            let bad = || invalid(py, "verification pointer contains a noncanonical array index");
            if token.is_empty() || (token.len() > 1 && token.starts_with('0')) {
                return Err(bad());
            }
            // Sealed effect projections historically use Python's decimal digits.
            // Scheduled watches have always required ASCII indices.
            let index = if token.bytes().all(|c| c.is_ascii_digit()) {
                token.parse::<usize>().ok()
            } else {
                let key = PyString::new(py, &token);
                if strict_indices || !key.call_method0("isdigit")?.is_truthy()? {
                    return Err(bad());
                }
                py.get_type::<pyo3::types::PyInt>().call1((key,))?.extract::<usize>().ok()
            };
            let index = index
                .filter(|&i| i < list.len())
                .ok_or_else(|| invalid(py, "verification pointer selects an absent array item"))?;
            list.get_item(index)?
        } else {
            return Err(invalid(py, "verification pointer descends through a scalar value"));
        };
    }
    Ok(current)
}

#[pyfunction]
fn effect_field(name: &Obj<'_>, source: &Obj<'_>, expected: &Obj<'_>, observed: &Obj<'_>) -> PyResult<()> {
    let py = name.py();
    if !name.extract::<&str>().is_ok_and(|s| {
        (1..=64).contains(&s.len())
            && s.as_bytes()[0].is_ascii_alphanumeric()
            && s.bytes().all(|c| c.is_ascii_alphanumeric() || b"._-".contains(&c))
    }) {
        return Err(invalid(py, "verification field name is invalid"));
    }
    if !source.eq("arguments")? && !source.eq("resource")? {
        return Err(invalid(py, "verification expected source is invalid"));
    }
    effect_pointer(observed)?;
    if source.eq("resource")? && !expected.eq("")? {
        return Err(invalid(py, "resource verification field cannot use a pointer"));
    }
    effect_pointer(expected)?;
    Ok(())
}

fn count(py: Python<'_>, n: usize) -> PyResult<()> {
    if !(1..=32).contains(&n) {
        return Err(invalid(py, "effect verification requires between 1 and 32 fields"));
    }
    Ok(())
}

fn ordered(py: Python<'_>, names: &[String]) -> PyResult<()> {
    if names.iter().collect::<HashSet<_>>().len() != names.len() {
        return Err(invalid(py, "verification field names must be unique"));
    }
    if !names.is_sorted() {
        return Err(invalid(py, "verification fields must be sorted by name"));
    }
    Ok(())
}

#[pyfunction]
fn effect_projection(fields: &Obj<'_>) -> PyResult<()> {
    count(fields.py(), fields.len()?)?;
    let mut names = Vec::new();
    for field in fields.try_iter()? {
        names.push(field?.getattr("name")?.extract::<String>()?);
    }
    ordered(fields.py(), &names)
}

type Field<'p> = (Obj<'p>, Obj<'p>, Obj<'p>, Obj<'p>);

#[pyfunction]
fn effect_authority<'p>(payload: &Obj<'p>) -> PyResult<Vec<Field<'p>>> {
    let py = payload.py();
    if !payload.is_instance_of::<PyDict>()
        || payload.len()? != 2
        || !payload.contains("contract")?
        || !payload.contains("fields")?
    {
        return Err(invalid(py, "verification projection fields differ"));
    }
    if !payload.get_item("contract")?.eq("EffectVerificationProjection/v1")? {
        return Err(invalid(py, "verification projection contract differs"));
    }
    let raw = payload.get_item("fields")?;
    let fields = raw.cast::<PyList>().map_err(|_| invalid(py, "verification projection fields are absent"))?;
    count(py, fields.len())?;
    let mut values = Vec::with_capacity(fields.len());
    let mut names = Vec::with_capacity(fields.len());
    for row in fields.iter() {
        let bad = || invalid(py, "verification field authority differs");
        if !row.is_instance_of::<PyDict>() || row.len()? != 4 {
            return Err(bad());
        }
        let text = |key: &str| {
            let item = row.get_item(key).map_err(|_| bad())?;
            if !item.is_instance_of::<PyString>() {
                return Err(invalid(py, "verification field authority values are invalid"));
            }
            Ok(item)
        };
        let name = text("name")?;
        let source = text("expectedSource")?;
        let expected = text("expectedPointer")?;
        let observed = text("observedPointer")?;
        effect_field(&name, &source, &expected, &observed)?;
        names.push(name.extract::<String>()?);
        values.push((name, source, expected, observed));
    }
    ordered(py, &names)?;
    Ok(values)
}

pub(super) fn validate_projection(value: &Obj<'_>) -> PyResult<()> {
    match effect_authority(value) {
        Ok(_) => Ok(()),
        Err(error) => rejected(value.py(), "authority effect verification is invalid", error),
    }
}

#[pyfunction]
fn effect_project<'p>(
    fields: &Obj<'p>,
    value: &Obj<'p>,
    expected: bool,
    resource: &Obj<'p>,
) -> PyResult<Bound<'p, PyDict>> {
    let py = fields.py();
    let validate = py.import("eva.contracts.base")?.getattr("validate_json_value")?;
    validate.call1((value,))?;
    let selected = PyDict::new(py);
    for field in fields.try_iter()? {
        let field = field?;
        let projected = if expected && field.getattr("expected_source")?.eq("resource")? {
            resource.clone()
        } else {
            let key = if expected { "expected_pointer" } else { "observed_pointer" };
            effect_resolve(value, &field.getattr(key)?, false)?
        };
        selected.set_item(field.getattr("name")?, projected)?;
    }
    validate.call1((&selected,))?;
    Ok(selected)
}

type Comparison<'p> = (Bound<'p, PyDict>, Bound<'p, PyDict>, Obj<'p>, Obj<'p>);

fn compare<'p>(
    fields: &Obj<'p>,
    resource: &Obj<'p>,
    args: &Obj<'p>,
    state: &Obj<'p>,
) -> PyResult<Comparison<'p>> {
    let expected = effect_project(fields, args, true, resource)?;
    let observed = effect_project(fields, state, false, resource)?;
    let left = digest(&expected)?;
    let right = digest(&observed)?;
    Ok((expected, observed, left, right))
}

#[pyfunction]
fn effect_matches<'p>(fields: &Obj<'p>, resource: &Obj<'p>, args: &Obj<'p>, state: &Obj<'p>) -> PyResult<bool> {
    let (_, _, left, right) = compare(fields, resource, args, state)?;
    left.eq(right)
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn chain_effect_proof<'p>(
    projection: &Obj<'p>,
    resource: &Obj<'p>,
    args: &Obj<'p>,
    state: &Obj<'p>,
    readback: &Obj<'p>,
    accepted: &Obj<'p>,
    verified: &Obj<'p>,
    deadline: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = state.py();
    let time = py.import("eva.contracts.timestamps")?;
    for (value, label) in
        [(accepted, "provider_accepted_at"), (verified, "verified_at"), (deadline, "deadline")]
    {
        time.call_method1("require_utc_second", (value, label))?;
    }
    let at = time.call_method1("parse_utc_timestamp", (readback.getattr("observed_at")?,))?;
    let api = py.import("eva.application.action_chain_effect_advances")?;
    let error = |msg: &str| -> PyResult<PyErr> {
        Ok(PyErr::from_value(api.call_method1("ActionChainEffectProofError", (msg,))?))
    };
    if readback.getattr("match_status")?.ne("matches")?
        || accepted.gt(&at)?
        || at.gt(verified)?
        || verified.ge(deadline)?
        || digest(state)?.ne(readback.getattr("state_sha256")?)?
    {
        return Err(error("readback is not fresh matching proof of its stored state")?);
    }
    let (expected, observed, left, right) = match compare(&projection.getattr("fields")?, resource, args, state)
    {
        Err(cause) if cause.is_instance(py, &py.import(EFFECT)?.getattr("EffectVerificationError")?) => {
            let failure = error("readback cannot satisfy the sealed verification projection")?;
            failure.set_cause(py, Some(cause));
            return Err(failure);
        }
        result => result?,
    };
    if left.ne(&right)? {
        return Err(error("observed state differs from the independently expected state")?);
    }
    api.call_method1("VerifiedActionChainEffectProof", (expected, observed, left, right))
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub(crate) fn chain_stored_proof<'p>(
    intent_id: &Obj<'p>,
    projection: &Obj<'p>,
    resource: &Obj<'p>,
    args: &Obj<'p>,
    readback: &Obj<'p>,
    observation: &Obj<'p>,
    accepted: &Obj<'p>,
    verified: &Obj<'p>,
    deadline: &Obj<'p>,
    error: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = readback.py();
    let normalized = observation.getattr("normalized_value")?;
    let keys = ["idempotencyKey", "matchStatus", "payload", "requestSha256"];
    let result = if normalized.is_instance_of::<PyDict>()
        && normalized.len()? == keys.len()
        && crate::conversation_rules::has(&normalized, &keys)?
    {
        chain_effect_proof(
            projection,
            resource,
            args,
            &normalized.get_item("payload")?,
            readback,
            accepted,
            verified,
            deadline,
        )
    } else {
        Err(PyValueError::new_err("normalized effect state envelope differs"))
    };
    let proof = match result {
        Err(cause) if cause.is_instance_of::<PyTypeError>(py) || cause.is_instance_of::<PyValueError>(py) => {
            let failure = PyErr::from_value(error.call1(("effect completion proof is invalid",))?);
            failure.set_cause(py, Some(cause));
            return Err(failure);
        }
        result => result?,
    };
    if readback.getattr("effect_intent_id")?.ne(intent_id.str()?)?
        || !crate::chain_checks::same(readback, observation, &["read_attempt_id", "evidence_ref"])?
    {
        return Err(PyErr::from_value(error.call1(("effect completion proof binding differs",))?));
    }
    Ok(proof)
}

#[pyfunction]
fn action_descriptor(tool: &Obj<'_>) -> PyResult<()> {
    for name in ["operation", "permission_class"] {
        if !chain::identifier(&tool.getattr(name)?) {
            return Err(PyValueError::new_err(format!("action tool {name} is invalid")));
        }
    }
    let kind = tool.getattr("effect_class")?;
    if !kind.eq("read")? && !kind.eq("effect")? {
        return Err(PyValueError::new_err("action tool effect class is invalid"));
    }
    for name in ["input_schema_sha256", "output_schema_sha256", "validator_sha256", "policy_scope_sha256"] {
        if !tool.getattr(name)?.extract::<&str>().is_ok_and(crate::valid_sha256) {
            return Err(PyValueError::new_err(format!("action tool {name} is invalid")));
        }
    }
    let proof = tool.getattr("proof_floor")?;
    if !proof.is_instance_of::<PyString>() || !proof.call_method0("strip")?.is_truthy()? || proof.len()? > 512 {
        return Err(PyValueError::new_err("action tool proof floor is invalid"));
    }
    if !tool.getattr("enabled")?.is_instance_of::<PyBool>() {
        return Err(PyValueError::new_err("action tool enabled flag is invalid"));
    }
    if !tool.getattr("validate_request")?.is_callable() {
        return Err(PyValueError::new_err("action tool request validator is missing"));
    }
    if kind.eq("read")? && !tool.getattr("effect_verification")?.is_none() {
        return Err(PyValueError::new_err("a read tool cannot define effect verification"));
    }
    Ok(())
}

#[pyfunction]
fn action_catalog<'p>(descriptors: &Obj<'p>) -> PyResult<(Bound<'p, PyTuple>, Bound<'p, PyDict>)> {
    let py = descriptors.py();
    if !(1..=64).contains(&descriptors.len()?) {
        return Err(PyValueError::new_err("action tool catalog must contain 1..64 tools"));
    }
    let mut tools = BTreeMap::new();
    for tool in descriptors.try_iter()? {
        let tool = tool?;
        if tools.insert(tool.getattr("operation")?.extract::<String>()?, tool).is_some() {
            return Err(PyValueError::new_err("action tool catalog operations must be unique"));
        }
    }
    let lookup = PyDict::new(py);
    for (name, tool) in &tools {
        lookup.set_item(name, tool)?;
    }
    Ok((PyTuple::new(py, tools.into_values())?, lookup))
}

#[pyfunction]
pub(super) fn action_require<'p>(catalog: &Obj<'p>, operation: &Obj<'p>) -> PyResult<Obj<'p>> {
    let tool = match catalog.getattr("_by_operation")?.get_item(operation) {
        Err(err) if err.is_instance_of::<pyo3::exceptions::PyKeyError>(catalog.py()) => {
            return rejected(catalog.py(), "model plan requested a tool outside the active catalog", err)
        }
        result => result?,
    };
    if !tool.getattr("enabled")?.is(PyBool::new(catalog.py(), true)) {
        return chain::reject(catalog.py(), "model plan requested a disabled tool");
    }
    Ok(tool)
}

// Preserve the original Unicode case and word-boundary rules for command names.
const UNSAFE_TEXT: &str = concat!(
    r"^[A-Za-z][A-Za-z0-9+.-]{0,31}:|://|(?i:(?<![A-Za-z0-9_.-])",
    r"(?:bash|cat|chmod|chown|cmd|cp|curl|docker|eval|exec|",
    r"kubectl|mv|node(?:\d+(?:\.\d+)*)?|powershell|pwsh|",
    r"python(?:\d+(?:\.\d+)*)?|rm|scp|sftp|sh|ssh|sudo|wget|zsh)",
    r"(?:\.exe)?(?![A-Za-z0-9_.-]))|\$\(|\x60",
);
const UNSAFE_KEYS: &[&str] = &[
    "api_key",
    "authorization",
    "command",
    "cookie",
    "credential",
    "executable",
    "password",
    "script",
    "secret",
    "shell",
    "token",
];

fn scan(value: &Obj<'_>, search: &Obj<'_>) -> PyResult<()> {
    if value.is_instance_of::<PyString>() {
        if !search.call1((value.call_method0("strip")?,))?.is_none() {
            return chain::reject(
                value.py(),
                "model plan may not carry an external URI or executable instruction",
            );
        }
    } else if let Ok(items) = value.cast::<PyList>() {
        for item in items.iter() {
            scan(&item, search)?;
        }
    } else if let Ok(map) = value.cast::<PyDict>() {
        for (key, item) in map.iter() {
            let normalized = key.call_method0("casefold")?.extract::<&str>()?.replace('-', "_");
            if UNSAFE_KEYS.iter().any(|key| normalized.contains(*key)) {
                return chain::reject(
                    value.py(),
                    "model plan may not carry secrets or executable instructions",
                );
            }
            scan(&item, search)?;
        }
    }
    Ok(())
}

pub(super) fn validate_request(action: &Obj<'_>, tool: &Obj<'_>, admitted: bool) -> PyResult<()> {
    use pyo3::sync::PyOnceLock;
    static SEARCH: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
    let py = action.py();
    let search = SEARCH
        .get_or_try_init(py, || -> PyResult<_> {
            Ok(py.import("re")?.call_method1("compile", (UNSAFE_TEXT,))?.getattr("search")?.unbind())
        })?
        .bind(py);
    let resource = action.getattr("resource")?;
    let args = action.getattr("arguments")?;
    let validate = py.import("eva.contracts.base")?.getattr("validate_json_value")?;
    // The JSON validator checks depth and every descendant once per root.
    for value in [&resource, &args] {
        validate.call1((value,))?;
        scan(value, search)?;
    }
    if let Err(error) = tool.call_method1("validate_request", (&resource, &args)) {
        if !error.is_instance_of::<PyException>(py) {
            return Err(error);
        }
        let msg = if admitted {
            "admitted request differs from the tool schema or resource scope"
        } else {
            "model request differs from the admitted schema or resource scope"
        };
        return rejected(py, msg, error);
    }
    if tool.getattr("effect_class")?.eq("effect")? {
        let projection = tool.getattr("effect_verification")?;
        if projection.is_none() {
            return chain::reject(py, "effect tool lacks independent verification projection");
        }
        if let Err(error) = effect_project(&projection.getattr("fields")?, &args, true, &resource) {
            if !error.is_instance(py, &py.import(EFFECT)?.getattr("EffectVerificationError")?) {
                return Err(error);
            }
            return rejected(py, "effect request cannot produce its expected proof", error);
        }
    }
    Ok(())
}

#[pyfunction]
fn chain_requests(decision: &Obj<'_>, catalog: &Obj<'_>) -> PyResult<()> {
    for action in decision.getattr("actions")?.try_iter()? {
        let action = action?;
        let descriptor = action_require(catalog, &action.getattr("operation")?)?;
        if descriptor.getattr("effect_class")?.ne(chain::kind(&action)?)? {
            return chain::reject(action.py(), "admitted request kind differs from the host tool descriptor");
        }
        validate_request(&action, &descriptor, true)?;
    }
    Ok(())
}
