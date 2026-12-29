//! Turn-local public source evidence. Keep hashes, never raw field values.
//! Query keys, gateway proofs and canonical encodings use the host codecs.
use super::Obj;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict};
use std::collections::{HashMap, HashSet};

const SOURCES: &str = "eva.application.skill_sources";
type Key = (String, String, Option<String>); // connector, service, query digest
type Fields = HashMap<String, Option<String>>;

enum Missing {
    Retry(String),
    Changed(String),
    Unknown,
}

#[derive(Default)]
#[pyclass(module = "eva_dialogue_rs")]
struct PublicReads {
    missing: HashMap<Key, Missing>,
    current: HashMap<Key, Fields>,
    attempted: HashSet<Key>,
    invalid: bool,
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<PublicReads>()
}

fn get<'p>(args: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    args.call_method1("get", (key,))
}

fn recovery(missing: &Missing, op: &str, params: &Obj<'_>) -> PyResult<bool> {
    Ok(match missing {
        Missing::Retry(url) if op == "connect_public" => {
            params.cast::<PyDict>()?.keys().iter().all(|k| {
                matches!(k.extract::<&str>(), Ok("url" | "query" | "expect_keys"))
            }) && get(params, "url")?.eq(url.as_str())?
        }
        Missing::Changed(version) if op == "repair_public" =>
            get(params, "source_version")?.eq(version.as_str())?,
        _ => false,
    })
}

#[pymethods]
impl PublicReads {
    #[new]
    fn new() -> Self {
        Self::default()
    }

    fn observe(&mut self, py: Python<'_>, request: &Obj<'_>, receipt: &Obj<'_>) -> PyResult<()> {
        let api = py.import(SOURCES)?;
        let name = request.get_item(0)?;
        if !name.eq(api.getattr("_VAULT")?)? {
            if name.eq(api.getattr("_BUILD")?)? && !self.permits(py, request)? {
                self.invalid = true;
            }
            return Ok(());
        }
        let connector = request.get_item(2)?;
        let parsed = api.call_method1("_public_request", (request.get_item(1)?, &connector))?;
        let Some((key, op, params)) = parsed.extract::<Option<(Key, String, Obj<'_>)>>()? else {
            return Ok(());
        };
        let result = api.call_method1("_trusted_result", (receipt, connector, request.get_item(3)?))?;
        let data = api.call_method1("_verified_data", (&result, &key.1))?.extract::<Option<Fields>>()?;
        let prior = self.missing.get(&key);
        let allowed = match prior {
            Some(missing) => !self.invalid && recovery(missing, &op, &params)?,
            None => true,
        };
        if !allowed && matches!(prior, Some(Missing::Retry(_))) {
            self.invalid = true;
            return Ok(());
        }
        if let Some(fields) = data.filter(|_| allowed) {
            self.missing.remove(&key);
            self.current.insert(key, fields);
            return Ok(());
        }

        // A catalog, calculation or unrelated read cannot clear a failed source.
        let mut failure = Missing::Unknown;
        if result.is_truthy()? {
            let status = get(&result, "status")?;
            if status.eq("invalid_public_connection")? && op == "connect_public"
                && !self.attempted.contains(&key) && !self.current.contains_key(&key)
                && self.missing.is_empty() && get(&result, "ok")?.is(PyBool::new(py, false))
                && !get(&result, "retry_safe")?.is(PyBool::new(py, false))
                && !get(&result, "interrupted")?.is_truthy()?
            {
                if let Ok(url) = get(&params, "url")?.extract::<String>() {
                    if url.starts_with("https://") {
                        self.attempted.insert(key.clone());
                        failure = Missing::Retry(url);
                    }
                }
            } else if status.eq("public_schema_changed")? && get(&result, "service_id")?.eq(&key.1)? {
                if let Ok(v) = get(&result, "source_version")?.extract::<String>() {
                    if v.len() == 20 && v.bytes().all(|c| matches!(c, b'0'..=b'9' | b'a'..=b'f')) {
                        failure = Missing::Changed(v);
                    }
                }
            }
        }
        self.current.remove(&key);
        self.missing.insert(key, failure);
        Ok(())
    }

    fn gap<'p>(&self, py: Python<'p>) -> PyResult<Option<Obj<'p>>> {
        let reason = if self.invalid {
            ("public_source_unverified", false)
        } else if self.missing.is_empty() {
            return Ok(None);
        } else if self.missing.values().all(|m| matches!(m, Missing::Retry(_))) {
            ("public_connection_retry", true)
        } else if self.missing.values().all(|m| matches!(m, Missing::Changed(_))) {
            ("public_schema_changed", true)
        } else {
            ("public_source_unverified", false)
        };
        Ok(Some(py.import(SOURCES)?.call_method1("SkillGap", reason)?))
    }

    fn permits(&self, py: Python<'_>, request: &Obj<'_>) -> PyResult<bool> {
        if self.invalid {
            return Ok(false);
        }
        let api = py.import(SOURCES)?;
        let name = request.get_item(0)?;
        let build = name.eq(api.getattr("_BUILD")?)?;
        let args = request.get_item(1)?;
        let action = get(&args, "action")?;
        let connector = request.get_item(2)?;
        if !self.missing.is_empty() {
            if !name.eq(api.getattr("_VAULT")?)? {
                return Ok(build && (action.eq("list")? || action.eq("inspect")?));
            }
            if api.call_method1("_operation", (&args,))?.eq("list_public")? {
                return Ok(true);
            }
            let parsed = api.call_method1("_public_request", (&args, connector))?;
            if let Some((key, op, params)) = parsed.extract::<Option<(Key, String, Obj<'_>)>>()? {
                if let Some(missing) = self.missing.get(&key) {
                    return recovery(missing, &op, &params);
                }
            }
            return Ok(false);
        }
        if !build || self.current.is_empty() || !(action.eq("run")? || action.eq("create_or_update")?) {
            return Ok(true);
        }
        let raw = api.call_method1("_json", (get(&args, "params_json")?,))?;
        let Ok(params) = raw.cast::<PyDict>() else { return Ok(false) };
        let safe = py.import("eva.operations.mcp_plugins.common")?.getattr("canonical_safe_value")?;
        let source = connector.extract::<String>()?;
        for (field, value) in params.iter() {
            let field = field.extract::<String>()?;
            let mut supplied = self.current.iter().filter(|(k, _)| k.0 == source)
                .filter_map(|(_, fields)| fields.get(&field)).peekable();
            if supplied.peek().is_some() {
                let hash = api.call_method1("_fingerprint", (safe.call1((value,))?,))?.extract::<Option<String>>()?;
                if !supplied.any(|expected| expected == &hash) {
                    return Ok(false);
                }
            }
        }
        Ok(true)
    }
}
