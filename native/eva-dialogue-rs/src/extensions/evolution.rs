//! State transitions for the local improvement journal. File locking and
//! durable writes stay with the owner of the journal in Python.
use super::*;

fn text(v: &Obj<'_>, default: &str) -> PyResult<String> {
    if v.is_truthy()? {
        v.str()?.extract()
    } else {
        Ok(default.to_owned())
    }
}
fn field(row: &Obj<'_>, k: &str) -> PyResult<String> {
    text(&get(row, k)?, "")
}
fn clip(s: &str, limit: usize) -> String {
    s.chars().take(limit).collect()
}
fn list<'p>(d: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    let value = get(d, key)?;
    if value.is_truthy()? {
        Ok(value)
    } else {
        Ok(PyList::empty(d.py()).into_any())
    }
}
fn rows<'p>(d: &Obj<'p>, key: &str) -> PyResult<Vec<Obj<'p>>> {
    let mut items = Vec::new();
    for row in list(d, key)?.try_iter()? {
        let row = row?;
        if row.is_instance_of::<PyDict>() {
            items.push(row);
        }
    }
    Ok(items)
}
fn tail<T>(items: &[T], n: usize) -> &[T] {
    &items[items.len().saturating_sub(n)..]
}

#[pyfunction]
fn evolution_state<'p>(parsed: &Obj<'p>, clock: &Obj<'p>) -> PyResult<(Obj<'p>, bool)> {
    let py = parsed.py();
    let doc = if parsed.is_instance_of::<PyDict>() { parsed.clone() } else { PyDict::new(py).into_any() };
    for (name, value) in [("contract", "EvaAide2EvolutionState/v1"), ("updated_at", "")] {
        if !doc.contains(name)? {
            doc.set_item(name, value)?;
        }
    }
    if !doc.contains("trees")? {
        doc.set_item("trees", PyDict::new(py))?;
    }
    for name in ["incidents", "installed_updates", "self_heal_actions"] {
        if !doc.contains(name)? {
            doc.set_item(name, PyList::empty(py))?;
        }
    }
    let mut changed = false;
    for item in rows(&doc, "incidents")? {
        if !get(&item, "status")?.eq("resolved")? && field(&item, "source")?.starts_with("engineering:") {
            item.set_item("status", "resolved")?;
            item.set_item("resolved_at", clock.call0()?)?;
            item.set_item("resolution_note", "Tijdelijke engineering-scriptfout automatisch afgesloten")?;
            changed = true;
        }
    }
    Ok((doc, changed))
}

#[pyfunction]
fn evolution_summary<'p>(doc: &Obj<'p>) -> PyResult<Map<'p>> {
    let py = doc.py();
    let mut open = Vec::new();
    for item in rows(doc, "incidents")? {
        if !item.contains("practice")? && !get(&item, "status")?.eq("resolved")? {
            open.push(item);
        }
    }
    let trees = get(doc, "trees")?;
    let mut ordered = Vec::new();
    if let Ok(trees) = trees.cast::<PyDict>() {
        for (id, tree) in trees.iter() {
            let stamp = if tree.is_instance_of::<PyDict>() {
                tree.call_method1("get", ("updated_at", ""))?.str()?.extract::<String>()?
            } else {
                String::new()
            };
            ordered.push((stamp, id, tree));
        }
    }
    ordered.sort_by(|a, b| a.0.cmp(&b.0));
    let summaries = PyList::empty(py);
    for (_, id, tree) in ordered.iter().rev().take(8) {
        if !tree.is_instance_of::<PyDict>() || id.extract::<&str>()?.starts_with("practice_") {
            continue;
        }
        let count = get(tree, "nodes")?.cast::<PyList>().map(|v| v.len()).unwrap_or_default();
        summaries.append(record!(py,"tree_id"=>id,"goal"=>clip(&field(tree,"goal")?,120),
            "target_kind"=>text(&get(tree,"target_kind")?,"capability")?,"node_count"=>count,
            "best_node_id"=>field(tree,"best_node_id")?,"best_score"=>tree.call_method1("get",("best_score",0))?,
            "updated_at"=>field(tree,"updated_at")?))?;
    }
    let check = get(doc, "skill_check")?;
    Ok(record!(py,"open_incidents_count"=>open.len(),"open_incidents"=>PyList::new(py,tail(&open,6))?,
        "trees_count"=>ordered.len(),"trees"=>summaries,
        "skill_check"=>if check.is_truthy()?{check}else{PyDict::new(py).into_any()},
        "installed_updates"=>PyList::new(py,tail(&rows(doc,"installed_updates")?,6))?,
        "recent_self_heals"=>PyList::new(py,tail(&rows(doc,"self_heal_actions")?,6))?,
        "updated_at"=>field(doc,"updated_at")?))
}

#[pyfunction]
fn evolution_skill<'p>(doc: &Obj<'p>, result: &Obj<'p>, digest: &Obj<'p>) -> PyResult<Option<Map<'p>>> {
    let tree = doc.get_item("trees")?.call_method1("get", (result.get_item("tree_id")?,))?;
    if !tree.is_truthy()? {
        return Ok(None);
    }
    let id = result.get_item("node")?.get_item("node_id")?;
    for n in tree.get_item("nodes")?.try_iter()? {
        let n = n?;
        if n.get_item("node_id")?.eq(&id)? {
            if !n.get_item("passed")?.is_truthy()? || !n.get_item("candidate_sha256")?.eq(digest)? {
                return Ok(None);
            }
            let patch = record!(doc.py(),"best_node_id"=>id,"best_score"=>n.get_item("score")?);
            tree.call_method1("update", (&patch,))?;
            return Ok(Some(patch));
        }
    }
    Ok(None)
}

#[pyfunction]
fn evolution_queue(
    doc: &Obj<'_>,
    cid: &Obj<'_>,
    digest: &Obj<'_>,
    cases: &Obj<'_>,
    stamp: &str,
) -> PyResult<()> {
    let py = doc.py();
    let pending = doc.call_method1("setdefault", ("pending_skill_checks", PyDict::new(py)))?;
    pending.set_item(cid, record!(py,"sha256"=>digest,"cases"=>cases,"at"=>stamp))?;
    if pending.len()? > 64 {
        let mut oldest = None;
        let mut time = String::new();
        for key in pending.try_iter()? {
            let key = key?;
            if !key.eq(cid)? {
                let at = pending.get_item(&key)?.get_item("at")?.extract::<String>()?;
                if oldest.is_none() || at < time {
                    oldest = Some(key);
                    time = at;
                }
            }
        }
        if let Some(key) = oldest {
            pending.del_item(key)?;
        }
    }
    Ok(())
}

#[pyfunction]
fn evolution_error(source: &Obj<'_>, error: &Obj<'_>) -> PyResult<(String, String)> {
    let py = source.py();
    let clean = PyString::new(py, " ")
        .call_method1("join", (PyString::new(py, &text(error, "")?).call_method0("split")?,))?;
    let clean = clip(clean.extract()?, 600);
    if clean.is_empty() {
        return Ok((clean, String::new()));
    }
    let fingerprint = format!("{}:{}", source.str()?.extract::<&str>()?, clip(&clean, 180));
    let hash =
        py.import("hashlib")?.call_method1("sha256", (fingerprint.as_bytes(),))?.call_method0("hexdigest")?;
    Ok((clean, clip(hash.extract()?, 16)))
}

#[pyfunction]
fn evolution_incident<'p>(
    doc: &Obj<'p>,
    source: &Obj<'p>,
    clean: &str,
    fp: &str,
    context: &Obj<'p>,
    stamp: &str,
) -> PyResult<Obj<'p>> {
    let py = doc.py();
    let mut incidents = Vec::new();
    let mut practice = Vec::new();
    let mut entry = None;
    for row in rows(doc, "incidents")? {
        if entry.is_none() && get(&row, "fingerprint")?.eq(fp)? {
            let count = py.get_type::<PyInt>().call1((row.call_method1("get", ("occurrences", 1))?,))?;
            row.set_item("occurrences", count.add(1)?)?;
            row.set_item("last_seen_at", stamp)?;
            row.set_item("error_text", clean)?;
            if get(&row, "status")?.eq("resolved")? {
                row.set_item("status", "open")?;
            }
            entry = Some(row.clone());
        }
        if row.contains("practice")? {
            practice.push(row);
        } else {
            incidents.push(row);
        }
    }
    let row = if let Some(row) = entry {
        row
    } else {
        let row=record!(py,"incident_id"=>format!("inc_{fp}"),"fingerprint"=>fp,"source"=>clip(source.str()?.extract()?,80),
            "error_text"=>clean,"status"=>"open","occurrences"=>1,"first_seen_at"=>stamp,"last_seen_at"=>stamp,
            "context"=>PyDict::new(py)).into_any();
        incidents.push(row.clone());
        row
    };
    if context.is_truthy()? {
        let saved = PyDict::new(py);
        for pair in context.call_method0("items")?.try_iter()?.take(8) {
            let pair = pair?;
            saved.set_item(pair.get_item(0)?.str()?, clip(pair.get_item(1)?.str()?.extract()?, 200))?;
        }
        row.set_item("context", saved)?;
    }
    let retained = PyList::new(py, tail(&incidents, 32))?;
    for item in practice {
        retained.append(item)?;
    }
    doc.set_item("incidents", retained)?;
    Ok(row)
}

#[pyfunction]
fn evolution_resolve(doc: &Obj<'_>, needle: &str, note: &Obj<'_>, stamp: &str) -> PyResult<bool> {
    let mut changed = false;
    for item in rows(doc, "incidents")? {
        if item.contains("practice")? || get(&item, "status")?.eq("resolved")? {
            continue;
        }
        let lower = |key| -> PyResult<String> {
            PyString::new(doc.py(), &field(&item, key)?).call_method0("lower")?.extract()
        };
        let source = lower("source")?;
        if lower("incident_id")? == needle
            || lower("fingerprint")? == needle
            || if needle.starts_with("capability:") { source == needle } else { source.contains(needle) }
        {
            item.set_item("status", "resolved")?;
            item.set_item("resolved_at", stamp)?;
            item.set_item("resolution_note", clip(note.str()?.extract()?, 260))?;
            changed = true;
        }
    }
    Ok(changed)
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn evolution_node<'p>(
    doc: &Obj<'p>,
    tree_id: &Obj<'p>,
    goal: &Obj<'p>,
    target: &Obj<'p>,
    stage: &Obj<'p>,
    hypothesis: &Obj<'p>,
    passed: &Obj<'p>,
    score: f64,
    candidate: &Obj<'p>,
    parent: &Obj<'p>,
    metrics: &Obj<'p>,
    trace: &Obj<'p>,
    id: &str,
    stamp: &str,
) -> PyResult<Map<'p>> {
    let py = doc.py();
    let mut tid = String::new();
    let mut replaced = false;
    for c in
        PyString::new(py, &text(tree_id, "aide2_default")?).call_method0("lower")?.extract::<&str>()?.chars()
    {
        if c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_' || c == '-' {
            tid.push(c);
            replaced = false;
        } else if !replaced {
            tid.push('_');
            replaced = true;
        }
    }
    let clean = clip(tid.trim_matches(['_', '-']), 60);
    let name = if clean.is_empty() { "aide2_tree" } else { &clean };
    let trees = doc.call_method1("setdefault", ("trees", PyDict::new(py)))?;
    let mut tree = get(&trees, name)?;
    if !tree.is_instance_of::<PyDict>() {
        tree=record!(py,"tree_id"=>name,"goal"=>clip(&text(goal,name)?,200),"target_kind"=>text(target,"capability")?,
            "created_at"=>stamp,"updated_at"=>stamp,"best_node_id"=>"","best_score"=>-1.0,"nodes"=>PyList::empty(py)).into_any();
        trees.set_item(name, &tree)?;
    }
    let nodes = rows(&tree, "nodes")?;
    let mut base = text(parent, "")?;
    if base.is_empty() {
        base = field(&tree, "best_node_id")?;
    }
    if base.is_empty() {
        if let Some(last) = nodes.last() {
            base = last.get_item("node_id")?.str()?.extract()?;
        }
    }
    let kind = match stage.extract::<&str>() {
        Ok(s @ ("draft" | "debug" | "improve")) => s,
        _ => "draft",
    };
    let metrics = if metrics.is_truthy()? {
        py.get_type::<PyDict>().call1((metrics,))?
    } else {
        PyDict::new(py).into_any()
    };
    let success = passed.is_truthy()?;
    let node = record!(py,"node_id"=>id,"parent_node_id"=>base,"stage"=>kind,"hypothesis"=>clip(&text(hypothesis,"")?,280),
        "passed"=>success,"score"=>score,"candidate_sha256"=>clip(candidate.str()?.extract()?,64),
        "metrics"=>&metrics,"error_trace"=>clip(&text(trace,"")?,400),"created_at"=>stamp);
    let retained = PyList::new(py, tail(&nodes, 23))?;
    retained.append(&node)?;
    tree.set_item("nodes", &retained)?;
    tree.set_item("updated_at", stamp)?;
    if goal.is_truthy()? {
        tree.set_item("goal", clip(goal.str()?.extract()?, 200))?;
    }
    // A score on a different suite cannot select a new installed policy.
    let promote = success
        && !get(&metrics, "suite_sha256")?.is_truthy()?
        && score
            > py.get_type::<pyo3::types::PyFloat>()
                .call1((tree.call_method1("get", ("best_score", -1.0))?,))?
                .extract::<f64>()?;
    if promote {
        tree.set_item("best_node_id", id)?;
        tree.set_item("best_score", score)?;
    }
    Ok(
        record!(py,"tree_id"=>name,"node"=>node,"promoted_as_best"=>promote,"best_node_id"=>tree.get_item("best_node_id")?,
        "best_score"=>tree.get_item("best_score")?,"total_nodes"=>retained.len()),
    )
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    expose!(
        m,
        evolution_state,
        evolution_summary,
        evolution_skill,
        evolution_queue,
        evolution_error,
        evolution_incident,
        evolution_resolve,
        evolution_node
    );
    Ok(())
}
