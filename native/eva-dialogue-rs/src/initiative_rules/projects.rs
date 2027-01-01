use super::*;
const API: &str = "eva.bootstrap.family_projects";

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(initiative_projects, m)?)?;
    m.add_function(wrap_pyfunction!(initiative_project_choices, m)?)
}

#[pyfunction]
fn initiative_projects<'p>(prefs: &Obj<'p>) -> PyResult<Dict<'p>> {
    let py = prefs.py();
    let api = py.import(API)?;
    let main = get(prefs, "project")?;
    let default = api.call_method1("_default_id", (prefs,))?;
    let mut rows = Vec::new();
    if let Ok(p) = main.cast::<PyDict>() {
        let p = p.copy()?;
        p.set_item("project_id", &default)?;
        rows.push(p.into_any());
    }
    if let Ok(extra) = get(prefs, "projects")?.cast::<PyList>() {
        if extra.len() <= 6 {
            rows.extend(extra.iter());
        }
    }
    // Count identifiers before validating paths. A malformed duplicate still
    // invalidates its sibling, including the legacy primary project.
    let mut candidates = Vec::new();
    let ids = api.getattr("_ID")?;
    for row in rows {
        if !row.is_instance_of::<PyDict>() {
            continue;
        }
        let key = get(&row, "project_id")?;
        if key.is_instance_of::<PyString>()
            && ids.call_method1("fullmatch", (&key,))?.is_truthy()?
        {
            candidates.push((key.extract::<String>()?, row));
        }
    }
    let result = PyDict::new(py);
    for (key, row) in &candidates {
        if candidates.iter().filter(|(k, _)| k == key).count() != 1 {
            continue;
        }
        let name = get(row, "name")?;
        if !name.is_instance_of::<PyString>()
            || name.len()? > 60
            || !name.call_method0("isprintable")?.is_truthy()?
        {
            continue;
        }
        let name = name.call_method0("strip")?;
        if !name.is_truthy()? {
            continue;
        }
        let primary = default.eq(key)?;
        let legacy = primary && !main.contains("project_id")?;
        let kind = row.call_method1("get", ("kind", "git"))?;
        let git = kind.eq("git")?;
        if !git && (primary || !kind.eq("outputs")?) {
            continue;
        }
        if !legacy {
            let path = get(row, "path")?;
            if !path.is_instance_of::<PyString>()
                || !path.call_method1("startswith", ("/",))?.is_truthy()?
            {
                continue;
            }
        }
        if git
            && (!legacy || row.contains("branch")?)
            && !api
                .call_method1("valid_branch", (get(row, "branch")?,))?
                .is_truthy()?
        {
            continue;
        }
        let item = row.cast::<PyDict>()?.copy()?;
        item.set_item("name", name)?;
        item.set_item("kind", kind)?;
        result.set_item(key, item)?;
    }
    Ok(result)
}

#[pyfunction]
fn initiative_project_choices<'p>(
    prefs: &Obj<'p>,
    text: &Obj<'p>,
    recent: &Obj<'p>,
    explicit_only: bool,
) -> PyResult<Obj<'p>> {
    let py = prefs.py();
    let api = py.import(API)?;
    let empty = PySet::empty(py)?.into_any();
    let skip = |message: &Obj| api.call_method1("mentions_codex", (message,))?.is_truthy();
    if skip(text)? {
        return Ok(empty);
    }
    let selected = initiative_projects(prefs)?;
    if selected.is_empty() {
        return Ok(empty);
    }
    let names = PyDict::new(py);
    let terms = PyDict::new(py);
    for (key, row) in selected.iter() {
        names.set_item(&key, (row.get_item("name")?, &key))?;
        terms.set_item(key, PyList::empty(py))?;
    }
    use crate::household::household_project_matches as matches;
    let (Some(direct), rest) = matches(text.extract()?, names.as_any())? else {
        return Ok(empty);
    };
    if !direct.is_empty() {
        return Ok(PySet::new(py, direct)?.into_any());
    }
    if explicit_only {
        return Ok(empty);
    }
    let search = |rule: &str| {
        api.getattr(rule)?
            .call_method1("search", (&rest,))?
            .is_truthy()
    };
    let all = || py.import("builtins")?.getattr("set")?.call1((&selected,));
    if search("_PROJECT")? {
        return all();
    }
    let default = api.call_method1("_default_id", (prefs,))?;
    for opening in prefs
        .call_method1("get", ("openings", PyList::empty(py)))?
        .try_iter()?
    {
        let opening = opening?;
        let key = opening.call_method1("get", ("project_id", &default))?;
        if !yes(&get(&opening, "project")?) || !key.is_instance_of::<PyString>() {
            continue;
        }
        let Some(list) = terms.get_item(key)? else {
            continue;
        };
        if let Ok(labels) = get(&opening, "terms")?.cast::<PyList>() {
            for label in labels.iter().take(24) {
                if label.is_instance_of::<PyString>() && label.len()? >= 3 {
                    list.call_method1("append", (label,))?;
                }
            }
        }
    }
    let Some(related) = matches(&rest, terms.as_any())?.0 else {
        return Ok(empty);
    };
    if !related.is_empty() {
        return Ok(PySet::new(py, related)?.into_any());
    }
    if !search("_CONTINUE")? {
        return Ok(empty);
    }
    for index in 1..=recent.len()?.min(10) {
        let message = recent.get_item(-(index as isize))?;
        let role = message.getattr("role")?;
        let history = role.eq("Eerder privégesprek")?;
        if !history && !role.eq("user")? && !role.eq("Gebruiker")? {
            continue;
        }
        let mut content = message.getattr("text")?;
        if history {
            content = content
                .call_method1("partition", ("geen nieuwe opdracht: ",))?
                .get_item(2)?
                .call_method1("partition", ("\nEerdere reactie van ",))?
                .get_item(0)?;
        }
        if skip(&content)? {
            return Ok(empty);
        }
        match matches(content.extract()?, names.as_any())?.0 {
            Some(prior) if prior.len() == 1 => return Ok(PySet::new(py, prior)?.into_any()),
            Some(prior) if prior.is_empty() => {}
            _ => return Ok(empty),
        }
    }
    if selected.len() == 1 {
        all()
    } else {
        Ok(py.None().into_bound(py))
    }
}
