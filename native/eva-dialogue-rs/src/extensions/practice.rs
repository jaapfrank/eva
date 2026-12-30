//! Practice records are rebuilt only from the latest retained private snapshot.
//! A lost pair revokes the associated proof. An expired draft cannot approve work.
use super::{
    decisions::{count, measured, nonnegative, COST},
    *,
};
use pyo3::types::{PySet, PySlice};

fn tree(scope: &str) -> String {
    format!("practice_{}", scope.chars().take(48).collect::<String>())
}
fn identity(row: &Obj<'_>, routes: &Obj<'_>) -> PyResult<String> {
    const BAD: &str = "invalid practice observation";
    let keys = ["scope_sha256", "event_sha256", "signal", "outcome", "task_outcome", "steps", "elapsed_ms"];
    valid(row.len()? == keys.len(), BAD)?;
    for key in keys {
        valid(row.contains(key)?, BAD)?;
    }
    let scope = row.get_item("scope_sha256")?;
    let event = row.get_item("event_sha256")?;
    let signal = row.get_item("signal")?;
    valid(
        is_hash(&scope)
            && is_hash(&event)
            && routes.contains(&signal)?
            && matches!(
                row.get_item("outcome")?.extract::<&str>().ok(),
                Some("step_failed" | "step_verified" | "corrected")
            )
            && matches!(
                row.get_item("task_outcome")?.extract::<&str>().ok(),
                Some("reply_committed" | "unknown")
            )
            && nonnegative(&row.get_item("steps")?)?
            && nonnegative(&row.get_item("elapsed_ms")?)?,
        BAD,
    )?;
    let hash = digest(PyList::new(row.py(), [scope, event, signal])?.as_any())?;
    Ok(format!("inc_{}", &hash.extract::<&str>()?[..32]))
}

type Snapshot<'p> = (Map<'p>, Map<'p>, Bound<'p, PySet>);
#[pyfunction]
fn practice_input<'p>(rows: &Obj<'p>, routes: &Obj<'p>) -> PyResult<Snapshot<'p>> {
    const LIMIT: &str = "unbounded or duplicate practice records";
    let py = rows.py();
    valid(rows.len()? <= 64, LIMIT)?;
    let snapshot = PyDict::new(py);
    let confirmations = PyDict::new(py);
    let recovered = PySet::empty(py)?;
    for raw in rows.try_iter()? {
        let row = py.get_type::<PyDict>().call1((raw?,))?;
        let proof = row.call_method1("pop", ("recheck", py.None()))?;
        let key = identity(&row, routes)?;
        if !proof.is_none() {
            valid(
                proof.len()? == 2
                    && is_hash(&proof.get_item(0)?)
                    && matches!(
                        proof.get_item(1)?.extract::<&str>().ok(),
                        Some("failed" | "verified" | "unresolved")
                    ),
                "invalid practice proof",
            )?;
            let signal = row.get_item("signal")?;
            let pair = (row.get_item("scope_sha256")?, &signal, proof.get_item(0)?);
            let result = proof.get_item(1)?;
            if signal.eq("conflict")?
                && row.get_item("outcome")?.eq("step_verified")?
                && result.eq("verified")?
            {
                recovered.add(pair.clone())?;
            }
            confirmations.set_item(pair, result)?;
        }
        snapshot.set_item(key, row)?;
    }
    valid(snapshot.len() == rows.len()?, LIMIT)?;
    Ok((snapshot, confirmations, recovered))
}

fn clear(item: &Obj<'_>) -> PyResult<()> {
    for key in ["draft", "failed_node"] {
        item.call_method1("pop", (key, item.py().None()))?;
    }
    Ok(())
}

#[pyfunction]
fn practice_sync<'p>(
    doc: &Obj<'p>,
    snapshot: &Map<'p>,
    proofs: &Map<'p>,
    recovered: &Obj<'p>,
    selected: &Obj<'p>,
    stamp: &str,
) -> PyResult<(Map<'p>, bool)> {
    let py = doc.py();
    let groups = PyDict::new(py);
    let old = PyDict::new(py);
    let incidents = PyList::empty(py);
    for item in doc.get_item("incidents")?.try_iter()? {
        let item = item?;
        if item.contains("practice")? {
            old.set_item(item.get_item("incident_id")?, item)?;
        } else {
            incidents.append(item)?;
        }
    }
    let trees = doc.get_item("trees")?;
    let selected_nodes = PyDict::new(py);
    for (key, row) in snapshot.iter() {
        let scope = row.get_item("scope_sha256")?;
        let signal = row.get_item("signal")?;
        let tid = tree(scope.extract()?);
        groups.call_method1("setdefault", (&tid, PySet::empty(py)?))?.call_method1("add", (&signal,))?;
        let item = match old.get_item(&key)? {
            Some(saved) => saved,
            None => record!(py,"incident_id"=>key,"source"=>"outcome_replay","status"=>"open",
                "first_seen_at"=>stamp,"occurrences"=>1)
            .into_any(),
        };
        item.set_item("practice", row)?;
        item.set_item("last_seen_at", stamp)?;
        let attempts = get(&item, "attempts")?;
        if attempts.is_truthy()? {
            let node = if let Some(n) = selected_nodes.get_item(&tid)? {
                n
            } else {
                let n = selected.call1((trees.call_method1("get", (&tid, PyDict::new(py)))?,))?;
                selected_nodes.set_item(&tid, &n)?;
                n
            };
            let id = get(&node, "node_id")?;
            let kept = PyList::empty(py);
            let mut last = None;
            for usage in attempts.try_iter()? {
                let usage = usage?;
                let pair = (&scope, &signal, usage.get_item("digest")?);
                let Some(result) = proofs.get_item(pair.clone())? else {
                    continue;
                };
                if recovered.contains(pair)? {
                    usage.set_item("outcome", "verified")?;
                } else if signal.eq("correction")? {
                    usage.set_item("outcome", result)?;
                } else if !result.eq(usage.get_item("outcome")?)? {
                    usage.set_item("outcome", "unresolved")?;
                }
                let outcome = usage.get_item("outcome")?;
                if !outcome.eq("unresolved")? && usage.get_item("node")?.eq(&id)? {
                    last = Some(outcome);
                }
                kept.append(usage)?;
            }
            item.set_item("attempts", kept)?;
            if let Some("failed") = last.as_ref().and_then(|v| v.extract::<&str>().ok()) {
                item.set_item("failed_node", id)?;
            } else {
                clear(&item)?;
            }
        }
        incidents.append(item)?;
    }
    doc.set_item("incidents", incidents)?;
    for tid in py.get_type::<PyList>().call1((&trees,))?.try_iter()? {
        let tid = tid?;
        if tid.extract::<&str>()?.starts_with("practice_") && !groups.contains(&tid)? {
            trees.del_item(tid)?;
        }
    }
    Ok((groups, !old.is_empty() || !snapshot.is_empty()))
}

#[pyfunction]
fn practice_match<'p>(
    doc: &Obj<'p>,
    node: &Obj<'p>,
    scope: &str,
    signal: &str,
    routes: &Obj<'p>,
    now: &Obj<'p>,
    age: &Obj<'p>,
) -> PyResult<Option<(Obj<'p>, Obj<'p>)>> {
    if !node.is_truthy()? || !node.get_item("metrics")?.get_item("signals")?.contains(signal)? {
        return Ok(None);
    }
    let py = doc.py();
    let date = py.import("datetime")?;
    let zero = date.getattr("timedelta")?.call0()?;
    let mut latest = None;
    for incident in
        py.import("builtins")?.call_method1("reversed", (doc.get_item("incidents")?,))?.try_iter()?
    {
        let item = incident?;
        let row = get(&item, "practice")?;
        if !row.is_truthy()?
            || !row.get_item("scope_sha256")?.eq(scope)?
            || !row.get_item("signal")?.eq(signal)?
        {
            continue;
        }
        let gap = now.sub(
            date.getattr("datetime")?.call_method1("fromisoformat", (item.get_item("last_seen_at")?,))?,
        )?;
        if gap.lt(&zero)?
            || gap.ge(age)?
            || !item.get_item("incident_id")?.eq(identity(&row, routes)?)?
            || !get(&item, "status")?.eq("open")?
        {
            continue;
        }
        if get(&item, "failed_node")?.eq(node.get_item("node_id")?)? {
            return Ok(Some((item, node.clone())));
        }
        if latest.is_none() {
            latest = Some(item);
        }
    }
    Ok(latest.map(|item| (item, node.clone())))
}

#[pyfunction]
fn practice_totals<'p>(doc: &Obj<'p>, scopes: &Obj<'p>) -> PyResult<Map<'p>> {
    let result = PyDict::new(doc.py());
    for name in ["incidents", "trials", "advised", "verified", "failed", "unresolved"].into_iter().chain(COST)
    {
        result.set_item(name, 0)?;
    }
    let trees = doc.get_item("trees")?;
    for scope in scopes.try_iter()? {
        let t = get(&trees, &tree(scope?.extract()?))?;
        if !t.is_none() && t.contains("nodes")? {
            count(result.as_any(), "trials", t.get_item("nodes")?.len()? as i64)?;
        }
    }
    for item in doc.get_item("incidents")?.try_iter()? {
        let item = item?;
        let row = get(&item, "practice")?;
        if row.is_none() || !scopes.contains(get(&row, "scope_sha256")?)? {
            continue;
        }
        count(result.as_any(), "incidents", 1)?;
        for usage in item.call_method1("get", ("attempts", PyList::empty(doc.py())))?.try_iter()? {
            let usage = usage?;
            count(result.as_any(), "advised", 1)?;
            count(result.as_any(), usage.get_item("outcome")?.extract()?, 1)?;
            for k in COST {
                if usage.contains(k)? {
                    result.set_item(k, result.as_any().get_item(k)?.add(usage.get_item(k)?)?)?;
                }
            }
        }
    }
    Ok(result)
}

#[pyfunction]
fn practice_record(
    item: &Obj<'_>,
    node: &Obj<'_>,
    usage: &Obj<'_>,
    elapsed: &Obj<'_>,
    meter: &Obj<'_>,
    outcome: &str,
) -> PyResult<bool> {
    let py = item.py();
    let node_id = usage.getattr("node_id")?;
    if !node.get_item("node_id")?.eq(&node_id)? || !item.get_item("incident_id")?.eq(usage.getattr("key")?)? {
        return Ok(false);
    }
    let attempts = item.call_method1("setdefault", ("attempts", PyList::empty(py)))?;
    let key = usage.getattr("attempt")?;
    let mut prior = None;
    for event in attempts.try_iter()? {
        let event = event?;
        if event.get_item("digest")?.eq(&key)? {
            prior = Some(event);
            break;
        }
    }
    if !outcome.is_empty() {
        let Some(prior) = prior else {
            return Ok(false);
        };
        if usage.getattr("signal")?.eq("correction")?
            || !matches!(outcome, "verified" | "failed")
            || !prior.get_item("outcome")?.eq("unresolved")?
            || !prior.get_item("node")?.eq(&node_id)?
        {
            return Ok(false);
        }
        prior.set_item("outcome", outcome)?;
        for event in py.import("builtins")?.call_method1("reversed", (&attempts,))?.try_iter()? {
            let event = event?;
            if !event.get_item("outcome")?.eq("unresolved")? {
                if event.is(&prior) {
                    clear(item)?;
                    if outcome == "failed" {
                        item.set_item("failed_node", node_id)?;
                    }
                }
                break;
            }
        }
        return Ok(true);
    }
    if prior.is_some() {
        return Ok(false);
    }
    let event = measured(elapsed, meter)?;
    event.set_item("digest", key)?;
    event.set_item("node", node_id)?;
    event.set_item("outcome", "unresolved")?;
    attempts.call_method1("append", (event,))?;
    attempts.del_item(PySlice::new(py, 0, -32, 1))?;
    for a in attempts.try_iter()? {
        if a?.get_item("outcome")?.eq("failed")? {
            return Ok(true);
        }
    }
    clear(item)?;
    Ok(true)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(m, practice_input, practice_sync, practice_match, practice_totals, practice_record);
    Ok(())
}
