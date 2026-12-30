//! Decision telemetry never stores arguments or conversation text. Scope and
//! version are checked under the same lock as the durable counter update.
use super::*;
use pyo3::exceptions::PyTypeError;

const STAGES: [&str; 10] = [
    "opportunities",
    "advised",
    "bypassed",
    "changed",
    "unchanged",
    "pending",
    "verified",
    "failed",
    "unchanged_verified",
    "unchanged_failed",
];
pub(super) const COST: [&str; 6] =
    ["timed", "elapsed_ms", "measured", "input_tokens", "output_tokens", "tool_calls"];
const HOLDOUT: [&str; 3] = ["holdout_count", "holdout_before", "holdout_after"];
fn costs() -> impl Iterator<Item = String> {
    ["changed", "unchanged"].into_iter().flat_map(|s| COST.into_iter().map(move |k| format!("{s}_{k}")))
}
pub(super) fn count(row: &Obj<'_>, k: &str, amount: i64) -> PyResult<()> {
    row.set_item(k, row.get_item(k)?.add(amount)?)
}
pub(super) fn nonnegative(value: &Obj<'_>) -> PyResult<bool> {
    Ok(value.is_exact_instance_of::<PyInt>() && value.ge(0)?)
}
pub(super) fn measured<'p>(elapsed: &Obj<'p>, usage: &Obj<'p>) -> PyResult<Map<'p>> {
    let py = elapsed.py();
    let result = PyDict::new(py);
    if nonnegative(elapsed)? {
        result.set_item("timed", 1)?;
        result.set_item("elapsed_ms", elapsed)?;
    }
    if py.import("builtins")?.call_method1("getattr", (usage, "measurement", py.None()))?.eq("measured")? {
        result.set_item("measured", 1)?;
        for k in ["input_tokens", "output_tokens", "tool_calls"] {
            result.set_item(k, usage.getattr(k)?)?;
        }
    }
    Ok(result)
}

fn window(row: &Obj<'_>, date: &Obj<'_>) -> PyResult<bool> {
    if !row.is_instance_of::<PyDict>() {
        return Ok(false);
    }
    let mut legacy = true;
    for key in costs() {
        if row.contains(key)? {
            legacy = false;
            break;
        }
    }
    if legacy {
        for key in costs() {
            row.set_item(key, 0)?;
        }
    }
    if row.len()? != 3 + STAGES.len() + 2 * COST.len() || !is_hash(&get(row, "version")?) {
        return Ok(false);
    }
    for k in STAGES {
        if !nonnegative(&get(row, k)?)? {
            return Ok(false);
        }
    }
    for k in costs() {
        if !nonnegative(&get(row, &k)?)? {
            return Ok(false);
        }
    }
    let v = |name: &str| row.get_item(name);
    if !v("advised")?.add(v("bypassed")?)?.add(v("pending")?)?.eq(v("opportunities")?)?
        || !v("changed")?.add(v("unchanged")?)?.eq(v("advised")?)?
        || v("verified")?.add(v("failed")?)?.gt(v("changed")?)?
        || v("unchanged_verified")?.add(v("unchanged_failed")?)?.gt(v("unchanged")?)?
    {
        return Ok(false);
    }
    let start = date.call_method1("fromisoformat", (get(row, "started_at")?,))?;
    let end = date.call_method1("fromisoformat", (get(row, "ended_at")?,))?;
    Ok(!start.getattr("tzinfo")?.is_none() && !end.getattr("tzinfo")?.is_none() && end.ge(start)?)
}

#[pyfunction]
fn decision_windows<'p>(doc: &Obj<'p>) -> PyResult<Bound<'p, PyList>> {
    let py = doc.py();
    let rows = get(doc, "impact")?;
    let Ok(items) = rows.cast::<PyList>() else {
        return Ok(PyList::empty(py));
    };
    if items.len() > 4 {
        return Ok(PyList::empty(py));
    }
    let date = py.import("datetime")?.getattr("datetime")?;
    for row in items.iter() {
        match window(&row, &date) {
            Ok(true) => (),
            Err(e) if !e.is_instance_of::<PyValueError>(py) && !e.is_instance_of::<PyTypeError>(py) => {
                return Err(e)
            }
            _ => return Ok(PyList::empty(py)),
        }
    }
    Ok(items.clone())
}

fn advance<'p>(
    old: &Obj<'p>,
    program: &Obj<'p>,
    now: &Obj<'p>,
    stamp: &Obj<'p>,
    age: &Obj<'p>,
) -> PyResult<Bound<'p, PyList>> {
    let py = old.py();
    let items = decision_windows(old)?;
    let version = digest(program)?;
    if !items.is_empty() && items.get_item(0)?.get_item("version")?.eq(&version)? {
        let date = py.import("datetime")?;
        let last = old.get_item("report")?.get_item("checked_at")?;
        let gap = now.sub(date.getattr("datetime")?.call_method1("fromisoformat", (last,))?)?;
        if gap.ge(date.getattr("timedelta")?.call0()?)? && gap.lt(age)? {
            let head = items.get_item(0)?;
            if head.get_item("ended_at")?.lt(stamp)? {
                head.set_item("ended_at", stamp)?;
            }
            return Ok(items);
        }
    }
    let head = record!(py,"version"=>version,"started_at"=>stamp,"ended_at"=>stamp);
    for k in STAGES {
        head.set_item(k, 0)?;
    }
    for k in costs() {
        head.set_item(k, 0)?;
    }
    let result = PyList::empty(py);
    result.append(head)?;
    for item in items.iter().take(3) {
        result.append(item)?;
    }
    Ok(result)
}

#[pyfunction]
fn decision_update<'p>(
    old: &Obj<'p>,
    cases: &Obj<'p>,
    corrections: &Obj<'p>,
    comparison: &Obj<'p>,
    scopes: &Obj<'p>,
    now: &Obj<'p>,
    age: &Obj<'p>,
) -> PyResult<(Map<'p>, Map<'p>)> {
    let py = old.py();
    let program = comparison.get_item(0)?;
    let before = comparison.get_item(1)?;
    let after = comparison.get_item(2)?;
    let mut stats = [0usize; 4];
    let evidence = PyList::empty(py);
    for case in cases.try_iter()? {
        let case = case?;
        let kind = case.getattr("kind")?;
        let negative = case.getattr("negative")?;
        match kind.extract::<&str>()? {
            "service" => {
                stats[0] += 1;
                stats[1] += usize::from(negative.is_truthy()?);
            }
            "work" => stats[2] += usize::from(negative.is_truthy()?),
            "clarification" => stats[3] += 1,
            _ => (),
        }
        let fields = py.get_type::<PyList>().call1((case.getattr("fields")?,))?;
        evidence.append(PyList::new(
            py,
            [kind, negative, fields, case.getattr("calls")?, case.getattr("limit")?, case.getattr("group")?],
        )?)?;
    }
    let suite = digest(evidence.as_any())?;
    let counts = record!(py,"observations"=>stats[0],"rejected"=>stats[1],"incomplete"=>stats[2],"clarifications"=>stats[3],
        "corrections"=>corrections,"cases"=>cases.len()?,"before"=>&before,"after"=>&after,
        "rules"=>program.get_item("fields")?.len()?+program.get_item("pressure")?.len()?);
    for (i, key) in HOLDOUT.iter().enumerate() {
        counts.set_item(*key, comparison.get_item(i + 3)?)?;
    }
    let prior = old.call_method1("get", ("report", PyDict::new(py)))?;
    if before.eq(&after)? && get(old, "suite")?.eq(&suite)? && get(old, "program")?.eq(&program)? {
        for k in ["before"].into_iter().chain(HOLDOUT) {
            if prior.contains(k)? {
                counts.set_item(k, prior.get_item(k)?)?;
            }
        }
    }
    let report = counts.copy()?;
    let stamp = now.call_method0("isoformat")?;
    report.set_item("uses", prior.call_method1("get", ("uses", 0))?)?;
    report.set_item("checked_at", &stamp)?;
    let impact = advance(old, &program, now, &stamp, age)?;
    let doc =
        record!(py,"program"=>program,"suite"=>suite,"report"=>report,"scopes"=>scopes,"impact"=>impact);
    Ok((doc, counts))
}

#[pyfunction]
fn decision_record(
    doc: &Obj<'_>,
    scopes: &Obj<'_>,
    window: &Obj<'_>,
    state: &str,
    elapsed: &Obj<'_>,
    usage: &Obj<'_>,
    stamp: &str,
) -> PyResult<bool> {
    if !get(doc, "scopes")?.eq(scopes)? {
        return Ok(false);
    }
    for (index, row) in decision_windows(doc)?.iter().enumerate() {
        if !window.eq((row.get_item("version")?, row.get_item("started_at")?))? {
            continue;
        }
        if state == "pending" {
            count(&row, "opportunities", 1)?;
        } else if matches!(state, "changed" | "unchanged" | "bypassed") {
            count(&row, "pending", -1)?;
            if state != "bypassed" {
                count(&row, "advised", 1)?;
                count(&doc.get_item("report")?, "uses", 1)?;
                for (key, value) in measured(elapsed, usage)?.iter() {
                    let name = format!("{state}_{}", key.extract::<&str>()?);
                    row.set_item(&name, row.get_item(&name)?.add(value)?)?;
                }
            }
        }
        count(&row, state, 1)?;
        if index == 0 && row.get_item("ended_at")?.lt(stamp)? {
            row.set_item("ended_at", stamp)?;
        }
        return Ok(!decision_windows(doc)?.is_empty());
    }
    Ok(false)
}

#[pyfunction]
fn decision_result(
    receipt: &Obj<'_>,
    discovery: &Obj<'_>,
    failed: &Obj<'_>,
    service: &Obj<'_>,
    read: &Obj<'_>,
) -> PyResult<Option<&'static str>> {
    let data = receipt.getattr("output")?;
    if discovery.call1((receipt,))?.is_truthy()?
        || literal(&get(&data, "action_admitted")?, false)
        || get(&data, "source")?.eq("stored_connector_result")?
        || matches!(
            receipt.getattr("call")?.getattr("name")?.extract::<&str>()?,
            "start_delegated_work"
                | "start_background_research"
                | "start_digital_work"
                | "schedule_digital_work"
        )
        || !get(&data, "status")?.eq("verified")?
    {
        return Ok(None);
    }
    if failed.call1((receipt,))?.is_truthy()? {
        return Ok(Some("failed"));
    }
    if literal(&get(&data, "external_state_verified")?, false) {
        return Ok(None);
    }
    let evidence = get(&data, "proof")?;
    let child = |d: &Obj<'_>, key: &str| -> PyResult<Py<PyAny>> {
        Ok(if d.is_instance_of::<PyDict>() { get(d, key)?.unbind() } else { d.py().None() })
    };
    let evidence = child(&evidence, "evidence")?.into_bound(data.py());
    if literal(&get(&data, "durable")?, true) && read.call1((&evidence,))?.is_truthy()? {
        return Ok(Some("verified"));
    }
    for value in [
        get(&data, "result")?,
        get(&data, "operation_result")?,
        child(&evidence, "observation")?.into_bound(data.py()),
    ] {
        if !service.call1((value,))?.is_none() {
            return Ok(Some("verified"));
        }
    }
    Ok(None)
}

#[pyfunction]
fn decision_advice<'p>(
    program: &Obj<'p>,
    fields: &Obj<'p>,
    recheck: &Obj<'p>,
    calls: &Obj<'p>,
    limit: &Obj<'p>,
    advice: &Bound<'p, PyList>,
) -> PyResult<Bound<'p, PyTuple>> {
    let allowed = program.get_item("fields")?;
    if advice.is_empty() && allowed.contains(recheck)? {
        advice.append("Herlees de vorige vraag en jouw antwoord. Bepaal precies wat nu wordt verduidelijkt, behoud de rest van het doel en controleer de betwiste aanname bij de bron. Een herformulering is geen nieuwe toestemming. Herhaal geen uitgevoerde handeling.")?;
    }
    for field in fields.try_iter()? {
        if allowed.contains(field?)? {
            advice.append("Dienstfout vastgesteld na technisch geslaagde overdracht. Het gevraagde resultaat ontbreekt. Gebruik een andere toegestane bron of herstel de invoer. Controleer een mogelijke wijziging eerst alleen-lezen. Herhaal geen onzekere actie. Bij ontbrekende toegang gebruik je de bestaande koppelroute. Geef geen succesmelding zonder bewijs.")?;
            break;
        }
    }
    if calls.is_exact_instance_of::<PyInt>() {
        for pressure in program.get_item("pressure")?.try_iter()? {
            let pressure = pressure?;
            if limit.eq(pressure.get_item(0)?)? && calls.ge(pressure.get_item(1)?)? {
                advice.append("Verhoogd risico op onvoltooid werk. Rond de vereiste controle en oplevering eerst af. Sla concreet resultaat en open stappen nu op. Stop optioneel verkennen. Laat verplichte stappen staan en benut een andere toegestane bron bij een blokkade.")?;
                break;
            }
        }
    }
    Ok(advice.to_tuple())
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(m, decision_windows, decision_update, decision_record, decision_result, decision_advice);
    Ok(())
}
