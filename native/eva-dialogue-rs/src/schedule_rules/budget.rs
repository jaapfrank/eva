//! One decision for all applicable scopes under the installation advisory lock.
use super::*;
const API: &str = "eva.adapters.postgres.runtime_resource_usage";
const LIMITS: [&str; 8] = [
    "person_record_limit",
    "person_byte_limit",
    "group_record_limit",
    "group_byte_limit",
    "project_record_limit",
    "project_byte_limit",
    "installation_record_limit",
    "installation_byte_limit",
];
const LEGACY: &str = "legacy_scope_accounting_unavailable";
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(m, resource_descriptor, resource_admission, reflection_counts, reflection_decision)
}
pub(super) fn corrupt(py: Python<'_>, message: &str) -> PyErr {
    match py.import(API).and_then(|api| api.getattr("OperationalTimelineError")) {
        Ok(class) => custom(&class, message),
        Err(e) => e,
    }
}
#[pyfunction]
fn resource_descriptor<'p>(budget: &Obj<'p>, document: &Obj<'p>) -> PyResult<Dict<'p>> {
    let py = budget.py();
    for field in ["tenant_id", "installation_id"] {
        if !document.getattr(field)?.eq(budget.getattr(format!("_{field}"))?)? {
            return Err(fail("memory admission crossed its runtime scope"));
        }
    }
    let kind = document.getattr("audience")?.getattr("kind")?;
    let scope = |id: Obj<'p>, name: &str| {
        budget.call_method("_scope_sha256", (id,), Some(&fields!(py,"label"=>name)))
    };
    let group = if kind.eq("telegram_group")? {
        Some(scope(document.getattr("audience")?.getattr("audience_id")?, "group")?)
    } else {
        None
    };
    let project = document.getattr("project_id")?;
    let project = if project.is_none() { None } else { Some(scope(project, "project")?) };
    let content = document.getattr("content")?.call_method0("encode")?;
    let data = fields!(py,"contract"=>"EvaMemoryStorageAdmission/v2","audience_kind"=>kind,
        "principal_sha256"=>budget.call_method1("_principal_sha256",(document.getattr("principal_id")?,))?,
        "group_sha256"=>group,"project_sha256"=>project,
        "document_sha256"=>budget.call_method1("_document_sha256",(document.getattr("document_id")?,))?,
        "content_bytes"=>content.len()?,"content_sha256"=>py.import("hashlib")?.call_method1("sha256",(content,))?.call_method0("hexdigest")?,
        "source_budget_sha256"=>budget.getattr("_source_budget_sha256")?);
    for key in LIMITS {
        data.set_item(key, budget.getattr(format!("_{key}"))?)?;
    }
    Ok(data)
}

// SQL returns record and byte sums for person, group, project and installation
// in that order. Keep byte arithmetic in i128 to handle PostgreSQL SUM(bigint).
#[pyfunction]
fn resource_admission<'p>(
    budget: &Obj<'p>,
    data: &Dict<'p>,
    usage: &Obj<'p>,
    existing: &Obj<'p>,
    until: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = budget.py();
    let size = get(data, "content_bytes")?.extract::<i128>()?;
    let mut totals = [None; 8];
    let mut reason = if usage.get_item(8)?.is_truthy()? {
        "legacy_scope_accounting_unavailable".to_owned()
    } else {
        "reserved".to_owned()
    };
    for (n, item) in totals.iter_mut().enumerate() {
        let v = usage.get_item(n)?;
        if v.is_none() {
            continue;
        }
        let used = v.extract::<i128>()?;
        let limit = get(data, LIMITS[n])?.extract::<i128>()?;
        if reason == "reserved" && used + if n % 2 == 0 { 1 } else { size } > limit {
            reason = format!("{}_reached", LIMITS[n]);
        }
        *item = Some(used);
    }
    let replay = !existing.is_none();
    let mut retention = until.clone();
    if replay {
        let stored = budget.call_method1("_first_data", (existing.getattr("payload")?,))?;
        for (k, v) in data.iter() {
            if !stored.call_method1("get", (k,))?.eq(v)? {
                return Err(corrupt(py, "memory storage replay differs from its reservation"));
            }
        }
        let admitted = get(&stored, "admitted")?;
        if !admitted.is_instance_of::<PyBool>() {
            return Err(corrupt(py, "memory storage replay decision is malformed"));
        }
        retention = get(&stored, "retention_until")?;
        let allowed = admitted.is_truthy()?;
        if allowed {
            budget.call_method(
                "_parse_timestamp",
                (&retention,),
                Some(&fields!(py,"label"=>"retention deadline")),
            )?;
        } else if !retention.is_none() {
            return Err(corrupt(py, "blocked memory storage replay has a retention deadline"));
        }
        reason = get(&stored, "reason")?
            .extract()
            .map_err(|_| corrupt(py, "memory storage replay reason is malformed"))?;
        if if allowed {
            reason != "reserved"
        } else {
            reason != LEGACY && !LIMITS.iter().any(|key| reason == format!("{key}_reached"))
        } {
            return Err(corrupt(py, "memory storage replay reason is malformed"));
        }
        let phase = existing.getattr("phase")?;
        if phase.eq("memory_storage_removing")?
            || phase.eq("memory_storage_removed")?
            || phase.eq("memory_storage_remove_needs_help")?
        {
            reason = "source_removal_requested".to_owned();
        }
    }
    let admitted = reason == "reserved";
    if !admitted {
        retention = py.None().into_bound(py);
    }
    if !replay {
        if admitted {
            for (index, total) in totals.iter_mut().enumerate() {
                if let Some(value) = total {
                    *value += if index % 2 == 0 { 1 } else { size };
                }
            }
        }
        data.set_item("admitted", admitted)?;
        data.set_item("reason", &reason)?;
        data.set_item("retention_until", &retention)?;
    }
    let args = fields!(py,"admitted"=>admitted,"replayed"=>replay,"content_bytes"=>size,
        "retention_until"=>retention,"reason"=>reason);
    for (i, key) in ["person", "group", "project", "installation"].iter().enumerate() {
        args.set_item(format!("{key}_records_used"), totals[2 * i])?;
        args.set_item(format!("{key}_bytes_used"), totals[2 * i + 1])?;
    }
    py.import(API)?.call_method("MemoryStorageAdmission", (), Some(&args))
}

#[pyfunction]
fn reflection_counts<'p>(budget: &Obj<'p>, record: &Obj<'p>, day: &Obj<'p>) -> PyResult<(Obj<'p>, Dict<'p>)> {
    let py = budget.py();
    let malformed = || corrupt(py, "reflection budget event is malformed");
    let row = record.cast::<PyDict>().map_err(|_| malformed())?;
    if !exact(
        row,
        &[
            "admitted",
            "contract",
            "day",
            "installation_limit",
            "installation_used",
            "people",
            "person_limit",
            "principal_sha256",
            "reason",
            "source_budget_sha256",
        ],
    )? || !get(row, "contract")?.eq("EvaDailyReflectionBudget/v1")?
        || !get(row, "day")?.eq(day)?
    {
        return Err(malformed());
    }
    for key in ["person_limit", "installation_limit", "source_budget_sha256"] {
        if !get(row, key)?.eq(budget.getattr(format!("_{key}"))?)? {
            return Err(malformed());
        }
    }
    let people = get(row, "people")?;
    let people = people.cast::<PyDict>().map_err(|_| malformed())?;
    let used = get(row, "installation_used")?;
    if !used.is_instance_of::<PyInt>() {
        return Err(malformed());
    }
    for (k, v) in people.iter() {
        if !k.is_instance_of::<PyString>()
            || k.len()? != 64
            || !v.is_instance_of::<PyInt>()
            || v.is_instance_of::<PyBool>()
            || v.lt(0)?
        {
            return Err(malformed());
        }
    }
    if used.is_instance_of::<PyBool>()
        || used.lt(0)?
        || !used.eq(py.import("builtins")?.call_method1("sum", (people.values(),))?)?
    {
        return Err(corrupt(py, "reflection budget totals differ"));
    }
    Ok((used, people.copy()?))
}

#[pyfunction]
fn reflection_decision<'p>(
    budget: &Obj<'p>,
    day: &Obj<'p>,
    utc: &Obj<'p>,
    principal: &Obj<'p>,
    people: &Dict<'p>,
    total: i128,
    spread: bool,
) -> PyResult<(Dict<'p>, Obj<'p>)> {
    let py = budget.py();
    let per = budget.getattr("_person_limit")?.extract::<i128>()?;
    let cap = budget.getattr("_installation_limit")?.extract::<i128>()?;
    let time = |name: &str| utc.getattr(name)?.extract::<i128>();
    let elapsed = time("hour")? * 3600 + time("minute")? * 60 + time("second")?;
    let used = people.call_method1("get", (principal, 0))?.extract::<i128>()?;
    let reason = if used >= per {
        "person_daily_limit_reached"
    } else if total >= cap {
        "installation_daily_limit_reached"
    } else if spread && used >= 1 + elapsed * per / 86400 {
        "person_daily_window_not_ready"
    } else {
        "reserved"
    };
    let admitted = reason == "reserved";
    let person = used + i128::from(admitted);
    let total = total + i128::from(admitted);
    if admitted {
        people.set_item(principal, person)?;
    }
    let data = fields!(py,"admitted"=>admitted,"contract"=>"EvaDailyReflectionBudget/v1","day"=>day,"installation_limit"=>cap,
        "installation_used"=>total,"people"=>people,"person_limit"=>per,"principal_sha256"=>principal,
        "reason"=>reason,"source_budget_sha256"=>budget.getattr("_source_budget_sha256")?);
    Ok((
        data,
        py.import(API)?
            .call_method1("BackgroundReflectionAdmission", (admitted, day, person, total, reason))?,
    ))
}

pub(super) fn storage_retention<'p>(budget: &Obj<'p>, data: &Dict<'p>, pending: bool) -> PyResult<Dict<'p>> {
    let py = budget.py();
    let mut keys =
        vec!["bank_id", "content_sha256", "contract", "document_id", "document_sha256", "retention_until"];
    if !pending {
        if !exact(data, &keys)? || !get(data, "contract")?.eq("EvaMemoryStorageRetention/v1")? {
            return Err(corrupt(py, "memory storage retention event is malformed"));
        }
        return Ok(data.clone());
    }
    keys.extend(["principal_sha256", "source_message_id", "reason", "requested_at"]);
    let bad = || corrupt(py, "memory pending erasure event is malformed");
    let bank = get(data, "bank_id")?.extract::<String>().map_err(|_| bad())?;
    if !exact(data, &keys)?
        || !get(data, "contract")?.eq("EvaMemoryStoragePendingErasure/v1")?
        || !get(data, "reason")?.eq("explicit_request")?
        || bank.is_empty()
        || bank.len() > 128
        || !bank.as_bytes()[0].is_ascii_alphanumeric()
        || !bank.bytes().all(|c| c.is_ascii_alphanumeric() || matches!(c, b'-' | b'_'))
    {
        return Err(bad());
    }
    for key in ["content_sha256", "document_sha256", "principal_sha256"] {
        if !digest(&get(data, key)?.extract::<String>().map_err(|_| bad())?) {
            return Err(bad());
        }
    }
    let doc = get(data, "document_id")?;
    if !valid_text(&doc, 1024)?
        || !budget.call_method1("_document_sha256", (doc,))?.eq(get(data, "document_sha256")?)?
        || !valid_text(&get(data, "source_message_id")?, 240)?
    {
        return Err(bad());
    }
    for (field, label) in
        [("retention_until", "pending erasure retention"), ("requested_at", "pending erasure request")]
    {
        budget.call_method("_parse_timestamp", (get(data, field)?,), Some(&fields!(py,"label"=>label)))?;
    }
    Ok(data.clone())
}
