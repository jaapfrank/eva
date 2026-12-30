//! Canonical v1/v2 payloads retain the same public Python dataclasses.
//! Decode only exact round trips so extensions cannot change a v1 identity.
use super::*;
use pyo3::exceptions::{PyKeyError, PyTypeError, PyValueError};

struct Contract {
    name: &'static str,
    label: &'static str,
    date: &'static str,
    fields: &'static [&'static str],
}
fn schema(kind: &str) -> PyResult<Contract> {
    let (name, label, date, fields): (_, _, _, &'static [&'static str]) = match kind {
        "wake" => (
            "EvaGoalWakeCondition/v1",
            "goal wake condition",
            "deadline",
            &["expected_value", "field", "provider", "resource"],
        ),
        "spec" => (
            "EvaDurableGoalSpec/v1",
            "durable goal",
            "created_at",
            &[
                "delivery_recipient",
                "description",
                "goal_id",
                "owner_id",
                "pivot_instruction",
                "primary_instruction",
                "suitability_field",
                "unsuitable_value",
            ],
        ),
        "evidence" => {
            ("EvaGoalEvidence/v1", "goal evidence", "observed_at", &["provider", "provider_revision", "resource"])
        }
        "artifact" => {
            ("EvaGoalArtifact/v1", "goal artifact", "created_at", &["artifact_id", "content", "media_type"])
        }
        _ => return Err(PyValueError::new_err("unknown durable goal contract")),
    };
    Ok(Contract { name, label, date, fields })
}
const TWO: &str = "EvaDurableGoalSpec/v2";
fn valid(ok: bool, msg: &str) -> PyResult<()> {
    if ok {
        Ok(())
    } else {
        Err(PyValueError::new_err(msg.to_owned()))
    }
}
fn nonempty(v: &Obj<'_>) -> PyResult<bool> {
    v.call_method0("strip")?.is_truthy()
}

#[pyfunction]
pub(super) fn goal_validate(kind: &str, item: &Obj<'_>) -> PyResult<()> {
    let contract = schema(kind)?;
    let fields = |prefix: &str, spec: &[(&str, &str, usize)]| -> PyResult<()> {
        for &(name, label, limit) in spec {
            let value = item.getattr(name)?;
            if !nonempty(&value)? || value.len()? > limit {
                return Err(PyValueError::new_err(format!("{prefix} {label} is invalid")));
            }
        }
        Ok(())
    };
    let time_label = match kind {
        "wake" => {
            fields(
                "goal wake",
                &[
                    ("provider", "provider", 80),
                    ("resource", "resource", 240),
                    ("field", "field", 120),
                    ("expected_value", "expected value", 240),
                ],
            )?;
            "goal wake deadline"
        }
        "spec" => {
            fields(
                "goal",
                &[
                    ("goal_id", "identity", 240),
                    ("owner_id", "owner", 240),
                    ("description", "description", 1200),
                    ("primary_instruction", "primary instruction", 2000),
                    ("delivery_recipient", "delivery recipient", 160),
                ],
            )?;
            let follow = item.getattr("followup_instruction")?;
            valid(
                follow.is_none()
                    || follow.is_instance_of::<PyString>() && nonempty(&follow)? && follow.len()? <= 2000,
                "goal followup instruction is invalid",
            )?;
            let pivot = item.getattr("pivot_instruction")?;
            let parts = [pivot.clone(), item.getattr("suitability_field")?, item.getattr("unsuitable_value")?];
            if parts.iter().any(|v| !v.is_none()) {
                for v in parts {
                    valid(v.is_instance_of::<PyString>() && nonempty(&v)?, "goal pivot definition is incomplete")?;
                }
                valid(pivot.len()? <= 2000, "goal pivot instruction is invalid")?;
            }
            "goal creation time"
        }
        "evidence" => {
            valid(
                nonempty(&item.getattr("provider")?)? && nonempty(&item.getattr("resource")?)?,
                "goal evidence scope is invalid",
            )?;
            let values = item.getattr("values")?;
            let msg = "goal evidence values are invalid";
            valid(values.is_truthy()?, msg)?;
            for (key, value) in values.cast::<PyDict>()?.iter() {
                valid(
                    key.is_instance_of::<PyString>()
                        && nonempty(&key)?
                        && value.is_instance_of::<PyString>()
                        && value.len()? <= 1000,
                    msg,
                )?;
            }
            fields("goal evidence", &[("provider_revision", "revision", 240)])?;
            "goal evidence time"
        }
        _ => {
            fields("goal artifact", &[("artifact_id", "identity", 240)])?;
            let content = item.getattr("content")?;
            valid(
                nonempty(&content)? && content.call_method0("encode")?.len()? <= 65536,
                "goal artifact content is invalid",
            )?;
            valid(
                matches!(
                    item.getattr("media_type")?.extract::<&str>(),
                    Ok("text/plain" | "text/markdown" | "application/json")
                ),
                "goal artifact media type is unsupported",
            )?;
            "goal artifact time"
        }
    };
    let date = item.getattr(contract.date)?;
    let utc = item.py().import("datetime")?.getattr("UTC")?;
    valid(
        !date.getattr("tzinfo")?.is_none()
            && date.call_method0("utcoffset")?.eq(utc.call_method1("utcoffset", (&date,))?)?,
        &format!("{time_label} must be UTC"),
    )?;
    valid(!date.getattr("microsecond")?.is_truthy()?, &format!("{time_label} must use whole seconds"))?;
    if kind == "spec" {
        valid(item.getattr("wake")?.getattr("deadline")?.gt(date)?, "goal wake deadline must follow creation")?;
    } else if kind == "wake" {
        let resource = item.getattr("resource")?;
        let bytes = resource.extract::<&str>()?.as_bytes();
        valid(
            bytes.first().is_some_and(u8::is_ascii_alphanumeric)
                && bytes.iter().all(|c| c.is_ascii_alphanumeric() || b":._/@+-=".contains(c)),
            "goal wake resource must be one exact provider identifier",
        )?;
    }
    Ok(())
}

#[pyfunction]
pub(super) fn goal_encode<'p>(kind: &str, item: &Obj<'p>) -> PyResult<Dict<'p>> {
    let py = item.py();
    let spec = schema(kind)?;
    let d = PyDict::new(py);
    let mut name = spec.name;
    if kind == "spec" && !item.getattr("followup_instruction")?.is_none() {
        name = TWO;
        attrs(&d, item, &["followup_instruction"])?;
    }
    d.set_item("contract", name)?;
    d.set_item(
        spec.date,
        item.getattr(spec.date)?.call_method0("isoformat")?.call_method1("replace", ("+00:00", "Z"))?,
    )?;
    attrs(&d, item, spec.fields)?;
    match kind {
        "spec" => d.set_item("wake", item.getattr("wake")?.call_method0("to_payload")?)?,
        "artifact" => attrs(&d, item, &["content_sha256"])?,
        "evidence" => {
            let builtins = py.import("builtins")?;
            let sorted = builtins.call_method1("sorted", (item.getattr("values")?.call_method0("items")?,))?;
            d.set_item("values", builtins.call_method1("dict", (sorted,))?)?;
        }
        _ => (),
    }
    Ok(d)
}

#[pyfunction]
pub(super) fn goal_decode<'p>(kind: &str, cls: &Obj<'p>, raw: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = raw.py();
    let spec = schema(kind)?;
    let malformed = format!("{} is malformed", spec.label);
    need(py, raw.is_instance_of::<PyDict>(), &malformed)?;
    let contract = get(raw, "contract")?;
    let v2 = kind == "spec" && contract.eq(TWO)?;
    need(py, v2 || contract.eq(spec.name)?, &malformed)?;
    let decode = || -> PyResult<Obj<'p>> {
        let kw = PyDict::new(py);
        for &name in spec.fields {
            let value = raw.get_item(name)?;
            if value.is_none() && matches!(name, "pivot_instruction" | "suitability_field" | "unsuitable_value") {
                kw.set_item(name, value)?;
            } else {
                kw.set_item(name, value.str()?)?;
            }
        }
        if kind == "spec" {
            if v2 {
                kw.set_item("followup_instruction", get(raw, "followup_instruction")?)?;
            }
            kw.set_item("wake", parse("GoalWakeCondition", &raw.get_item("wake")?)?)?;
        } else if kind == "evidence" {
            let values = PyDict::new(py);
            for (key, value) in raw.get_item("values")?.cast::<PyDict>()?.iter() {
                values.set_item(key.str()?, value.str()?)?;
            }
            kw.set_item("values", values)?;
        }
        let stamp = raw.get_item(spec.date)?.str()?.call_method1("replace", ("Z", "+00:00"))?;
        kw.set_item(
            spec.date,
            py.import("datetime")?.getattr("datetime")?.call_method1("fromisoformat", (stamp,))?,
        )?;
        cls.call((), Some(&kw))
    };
    let result = match decode() {
        Err(e)
            if e.is_instance_of::<PyKeyError>(py)
                || e.is_instance_of::<PyTypeError>(py)
                || e.is_instance_of::<PyValueError>(py) =>
        {
            let err = failure(py, &malformed)?;
            err.set_cause(py, Some(e));
            return Err(err);
        }
        other => other?,
    };
    if result.call_method0("to_payload")?.ne(raw)? {
        return fail(
            py,
            &format!("{} shape{} differs", spec.label, if kind == "artifact" { " or hash" } else { "" }),
        );
    }
    Ok(result)
}
