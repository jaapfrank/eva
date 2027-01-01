use super::*;
use pyo3::types::{PyBool, PyBytes};

const DRAFT: &str = "EvaComponentImprovementDraft/v1";
const DRAFT_LIMIT: usize = 65536;
const DRAFT_ERROR: &str = "drafts support Python components up to 64 KiB";
const PAGE_LIMIT: usize = 16000;
const ROW_LIMIT: usize = 160;
fn segment(s: &str) -> bool {
    !matches!(s, "" | "." | "..")
        && s.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-'))
}
fn relative(s: &str) -> bool {
    s.is_empty() || (s.len() <= 240 && s.split('/').all(segment))
}
#[pyfunction]
fn component_path(path: &Obj<'_>) -> PyResult<()> {
    if !path.extract::<String>().is_ok_and(|s| relative(&s)) {
        return invalid("component path must be relative to the installed Eva package");
    }
    Ok(())
}
pub(super) fn digest<'p>(raw: &Obj<'p>) -> PyResult<Obj<'p>> {
    raw.py().import("hashlib")?.call_method1("sha256", (raw,))?.call_method0("hexdigest")
}

// Match str.splitlines(keepends=True), without allocating the entire file as
// one string per line. A CRLF is one boundary, including across page ends.
fn lines(text: &str) -> impl Iterator<Item = &str> {
    let mut chars = text.char_indices().peekable();
    let mut start = 0;
    std::iter::from_fn(move || {
        if start == text.len() {
            return None;
        }
        let begin = start;
        start = text.len();
        while let Some((pos, ch)) = chars.next() {
            if matches!(ch,'\n'..='\r'|'\u{1c}'..='\u{1e}'|'\u{85}'|'\u{2028}'|'\u{2029}') {
                start = pos + ch.len_utf8();
                if ch == '\r' && chars.next_if(|(_, c)| *c == '\n').is_some() {
                    start += 1
                }
                break;
            }
        }
        Some(&text[begin..start])
    })
}
#[pyfunction]
fn component_content<'p>(path: &Obj<'p>, raw: &Obj<'p>, start: &Obj<'p>) -> PyResult<Obj<'p>> {
    if !start.is_exact_instance_of::<PyInt>() || start.lt(1)? {
        return invalid("source line must be positive");
    }
    if !raw.is_instance_of::<PyBytes>() || raw.len()? > 1048576 {
        return invalid("component source must be bounded bytes");
    }
    let value = raw.call_method1("decode", ("utf-8",))?;
    let text = value.cast::<PyString>()?.to_str()?;
    let first = start.extract::<usize>().unwrap_or(usize::MAX);
    let (mut count, mut total) = (0, 0);
    let mut available = true;
    let mut page = String::new();
    for line in lines(text) {
        total += 1;
        if total < first || !available {
            continue;
        }
        if count == ROW_LIMIT || page.len() + line.len() > PAGE_LIMIT {
            if count == 0 {
                return invalid("one source line exceeds the read bound");
            }
            available = false;
            continue;
        }
        page.push_str(line);
        count += 1;
    }
    let next = first.saturating_add(count);
    Ok(object!(raw.py(),"kind"=>"python","path"=>path,"source_sha256"=>digest(raw)?,
        "start_line"=>start,"total_lines"=>total,"content"=>page,"next_line"=>(next<=total).then_some(next)))
}
fn artifact<'p>(target: &Obj<'p>, path: &Obj<'p>, baseline: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = target.py();
    let kwargs = object!(py,"relative_path"=>path,"baseline_sha256"=>baseline);
    py.import("eva.contracts.component_target")?.call_method(
        "validate_saved_artifact_target",
        (target,),
        Some(kwargs.cast::<PyDict>()?),
    )
}
fn patch<'p>(before: &Obj<'p>, after: &Obj<'p>, path: &Obj<'p>) -> PyResult<String> {
    let name = path.extract::<String>()?;
    let diff = before.py().import("difflib")?.call_method1(
        "unified_diff",
        (
            before.call_method1("splitlines", (true,))?,
            after.call_method1("splitlines", (true,))?,
            format!("a/{name}"),
            format!("b/{name}"),
        ),
    )?;
    let mut result = String::new();
    for line in diff.try_iter()? {
        let line = line?;
        let s = line.cast::<PyString>()?.to_str()?;
        result.push_str(s);
        if !s.ends_with('\n') {
            result.push_str("\n\\ No newline at end of file\n")
        }
    }
    Ok(result)
}
const PLAN: [&str; 3] = ["problem", "expected_gain", "verification_plan"];
#[pyfunction]
fn component_draft<'p>(
    args: &Obj<'p>,
    raw: &Obj<'p>,
    parent: &Obj<'p>,
    target: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = raw.py();
    if !raw.is_instance_of::<PyBytes>() || !(1..=DRAFT_LIMIT).contains(&raw.len()?) {
        return invalid(DRAFT_ERROR);
    }
    let before = digest(raw)?;
    let installed = raw.call_method1("decode", ("utf-8",))?;
    let mut source = installed.clone();
    let mut lineage = None;
    if parent.is_none() {
        if before.ne(args.get_item("source_sha256")?)? {
            return invalid("installed component changed since it was read");
        }
    } else {
        source = get(parent, "candidate_content")?;
        let tree = group(parent, "candidate_lineage")?;
        let ancestors = tree.call_method1("get", ("ancestor_candidate_sha256s", PyList::empty(py)))?;
        if get(parent, "contract")?.ne(DRAFT)?
            || get(parent, "path")?.ne(args.get_item("path")?)?
            || get(parent, "source_sha256")?.ne(&before)?
            || !source.is_instance_of::<PyString>()
            || source.call_method0("encode")?.len()? > DRAFT_LIMIT
            || digest(&source.call_method0("encode")?)?.ne(get(parent, "candidate_sha256")?)?
            || !ancestors.cast::<PyList>().is_ok_and(|a| a.iter().all(|v| hash(&v)))
        {
            return invalid("parent candidate source binding differs");
        }
        let sha = parent.get_item("candidate_sha256")?;
        if args.get_item("source_sha256")?.ne(&sha)? {
            return invalid("parent candidate changed since it was selected");
        }
        let updated = ancestors.call_method0("copy")?;
        updated.call_method1("append", (&sha,))?;
        lineage = Some(object!(py,"parent_candidate_sha256"=>sha,"ancestor_candidate_sha256s"=>updated));
        if get(parent, "source_target")?.ne(target)? {
            return invalid("parent artifact target binding differs");
        }
    }
    let old = args.get_item("old_text")?;
    let new = args.get_item("new_text")?;
    if !old.is_truthy()? || old.eq(&new)? || source.call_method1("count", (&old,))?.ne(1)? {
        return invalid("component patch requires one exact distinct replacement");
    }
    let candidate = source.call_method1("replace", (old, new, 1))?;
    let encoded = candidate.call_method0("encode")?;
    if encoded.len()? > DRAFT_LIMIT {
        return invalid("candidate exceeds 64 KiB");
    }
    if candidate.eq(&installed)? {
        return invalid("candidate does not change the installed component");
    }
    let path = args.get_item("path")?;
    let result = object!(py,"contract"=>DRAFT,"path"=>&path,"source_sha256"=>&before,
        "candidate_sha256"=>digest(&encoded)?,"patch"=>patch(&installed,&candidate,&path)?,"candidate_content"=>candidate);
    for k in PLAN {
        result.set_item(k, args.get_item(k)?)?
    }
    result.set_item("installed", false)?;
    result.set_item("checks_executed", false)?;
    result.set_item("measured_gain", py.None())?;
    result.set_item("guidance","Bewaar patch, kandidaat en meetplan met de bestaande documenttool. Dit voorstel is niet uitgevoerd of geïnstalleerd; verwachte winst is geen meting.")?;
    if let Some(tree) = lineage {
        result.set_item("candidate_lineage", tree)?
    }
    if !target.is_none() {
        result.set_item("source_target", artifact(target, &path, &before)?)?;
        result.set_item("baseline_content", installed)?;
    }
    Ok(result)
}
fn package<'p>(payload: Obj<'p>) -> PyResult<Obj<'p>> {
    payload.set_item("candidate_package_sha256", canonical(&payload)?)?;
    Ok(payload)
}
#[pyfunction]
fn component_release<'p>(draft: &Obj<'p>, report: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = draft.py();
    if get(draft, "contract")?.ne(DRAFT)?
        || get(report, "contract")?.ne("EvaIsolatedComponentEvaluation/v1")?
        || get(report, "relative_path")?.ne(get(draft, "path")?)?
        || get(report, "baseline_sha256")?.ne(get(draft, "source_sha256")?)?
        || get(report, "candidate_sha256")?.ne(get(draft, "candidate_sha256")?)?
        || get(report, "source_target")?.ne(get(draft, "source_target")?)?
        || digest(&draft.get_item("candidate_content")?.call_method0("encode")?)?
            .ne(draft.get_item("candidate_sha256")?)?
        || !uninstalled(report)?
    {
        return invalid("component release source and measurement bindings differ");
    }
    for name in ["baseline", "candidate"] {
        if !complete(&group(report, name)?, true)? {
            return invalid("component release requires complete successful comparison output");
        }
    }
    let path = draft.get_item("path")?;
    let baseline = draft.get_item("source_sha256")?;
    let payload = object!(py,"contract"=>"EvaComponentReleaseCandidate/v1","path"=>&path,"baseline_sha256"=>&baseline);
    for k in ["candidate_sha256", "candidate_content", "patch"].into_iter().chain(PLAN) {
        payload.set_item(k, draft.get_item(k)?)?;
    }
    payload.set_item("evaluation", report)?;
    payload.set_item("evaluation_sha256", canonical(report)?)?;
    payload.set_item("state", "awaiting_measured_gain_review")?;
    payload.set_item("installed", false)?;
    let saved = draft.contains("source_target")?;
    payload.set_item(
        "required_before_installation",
        vec![
            "independent evidence of the stated benefit",
            "review of this exact candidate and evaluation",
            "unchanged production baseline and a recorded rollback",
            if saved {
                "verified artifact save and reusable designation under current owner authority"
            } else {
                "installation through the existing managed release process"
            },
        ],
    )?;
    payload.set_item("guidance","Bewaar dit exacte pakket met de documenttool. Verwachte winst is geen meting; een nul-exitcode is geen installatiebesluit. Noem de resterende beoordeling expliciet.")?;
    if saved {
        payload
            .set_item("source_target", artifact(&draft.get_item("source_target")?, &path, &baseline)?)?;
        let content = get(draft, "baseline_content")?;
        if !content.is_instance_of::<PyString>()
            || digest(&content.call_method0("encode")?)?.ne(&baseline)?
        {
            return invalid("saved artifact baseline content differs");
        }
        payload.set_item("baseline_content", content)?;
    }
    for k in ["draft_step", "candidate_lineage"] {
        if draft.contains(k)? {
            payload.set_item(k, draft.get_item(k)?)?
        }
    }
    package(payload)
}
#[pyfunction]
pub(crate) fn component_bind_release<'p>(pkg: &Obj<'p>, selection: &Obj<'p>) -> PyResult<Obj<'p>> {
    if get(selection, "contract")?.ne("EvaComponentDevelopmentSelection/v1")?
        || get(selection, "state")?.ne("candidate_selected")?
        || !uninstalled(selection)?
        || get(selection, "path")?.ne(get(pkg, "path")?)?
        || get(selection, "baseline_sha256")?.ne(get(pkg, "baseline_sha256")?)?
        || get(selection, "selected_candidate_sha256")?.ne(get(pkg, "candidate_sha256")?)?
        || get(selection, "selected_draft_step")?.ne(get(pkg, "draft_step")?)?
        || get(selection, "selected_evaluation_step")?
            .ne(get(&pkg.get_item("evaluation")?, "evaluation_step")?)?
        || get(selection, "assessment_sha256")?.ne(get(
            &group(&pkg.get_item("evaluation")?, "development_assessment")?,
            "assessment_sha256",
        )?)?
    {
        return invalid("release differs from selected development winner");
    }
    let payload = pkg.call_method0("copy")?;
    payload.call_method1("pop", ("candidate_package_sha256", pkg.py().None()))?;
    payload.set_item("development_selection", selection)?;
    payload.set_item("development_selection_sha256", canonical(selection)?)?;
    package(payload)
}
fn directory(path: &str, start: &Obj<'_>, r: &Obj<'_>) -> PyResult<bool> {
    if !fields(r, &["kind", "path", "entries", "truncated", "next_line"])? {
        return Ok(false);
    }
    let rows = r.get_item("entries")?;
    let truncated = r.get_item("truncated")?;
    let next = r.get_item("next_line")?;
    if !rows.is_instance_of::<PyList>()
        || !(1..=100).contains(&rows.len()?)
        || !truncated.is_exact_instance_of::<PyBool>()
    {
        return Ok(false);
    }
    if truncated.is_truthy()? {
        if rows.len()? != 100 || !next.is_exact_instance_of::<PyInt>() || next.ne(start.add(100)?)? {
            return Ok(false);
        }
    } else if !next.is_none() {
        return Ok(false);
    }
    let parent = if path.is_empty() { String::new() } else { format!("{path}/") };
    let mut previous = String::new();
    for row in rows.try_iter()? {
        let row = row?;
        if !fields(&row, &["kind", "path"])? {
            return Ok(false);
        }
        let Ok(name) = row.get_item("path")?.extract::<String>() else { return Ok(false) };
        let Some(child) = name.strip_prefix(parent.as_str()) else { return Ok(false) };
        let kind = row.get_item("kind")?;
        if name <= previous
            || name.len() > 240
            || name.starts_with("saved_artifact_")
            || child == "__pycache__"
            || !segment(child)
            || !(kind.eq("directory")? || kind.eq("python")? && name.ends_with(".py"))
        {
            return Ok(false);
        }
        previous = name;
    }
    Ok(true)
}
#[pyfunction]
fn installed_source_page(args: &Obj<'_>, out: &Obj<'_>) -> PyResult<bool> {
    if !fields(out, &["status", "scope", "component_step", "operation_result"])?
        || out.get_item("status")?.ne("verified")?
        || out.get_item("scope")?.ne("source_read")?
        || !out.get_item("component_step")?.is_exact_instance_of::<PyInt>()
        || out.get_item("component_step")?.lt(0)?
    {
        return Ok(false);
    }
    for k in args.try_iter()? {
        if !matches!(k?.extract::<String>().as_deref(), Ok("path" | "start_line" | "resource_path")) {
            return Ok(false);
        }
    }
    let resource = get(args, "resource_path")?;
    if !resource.is_none() && resource.ne("")? {
        return Ok(false);
    }
    let r = out.get_item("operation_result")?;
    let Ok(path) = get(args, "path")?.extract::<String>() else { return Ok(false) };
    let mut start = get(args, "start_line")?;
    if start.is_none() {
        start = 1_i64.into_pyobject(args.py())?.into_any()
    }
    if !r.is_instance_of::<PyDict>()
        || get(&r, "path")?.ne(&path)?
        || !start.is_exact_instance_of::<PyInt>()
        || start.lt(1)?
        || path.starts_with("saved_artifact_")
        || !relative(&path)
    {
        return Ok(false);
    }
    if get(&r, "kind")?.eq("directory")? {
        return directory(&path, &start, &r);
    }
    if !fields(&r, &["kind", "path", "source_sha256", "start_line", "total_lines", "content", "next_line"])?
        || r.get_item("kind")?.ne("python")?
        || !path.ends_with(".py")
        || !hash(&r.get_item("source_sha256")?)
        || !r.get_item("start_line")?.is_exact_instance_of::<PyInt>()
        || r.get_item("start_line")?.ne(&start)?
    {
        return Ok(false);
    }
    let total = r.get_item("total_lines")?;
    let raw = r.get_item("content")?;
    if !total.is_exact_instance_of::<PyInt>() || start.gt(&total)? || !text(&raw, PAGE_LIMIT)? {
        return Ok(false);
    }
    let content = raw.cast::<PyString>()?.to_str()?;
    if content.len() > PAGE_LIMIT {
        return Ok(false);
    }
    let count = lines(content).count();
    let following = start.add(count)?;
    let next = r.get_item("next_line")?;
    Ok((1..=ROW_LIMIT).contains(&count)
        && if following.le(&total)? {
            next.is_exact_instance_of::<PyInt>() && next.eq(following)?
        } else {
            following.eq(total.add(1)?)? && next.is_none()
        })
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(component_path, m)?)?;
    m.add_function(wrap_pyfunction!(component_content, m)?)?;
    m.add_function(wrap_pyfunction!(component_draft, m)?)?;
    m.add_function(wrap_pyfunction!(component_release, m)?)?;
    m.add_function(wrap_pyfunction!(component_bind_release, m)?)?;
    m.add_function(wrap_pyfunction!(installed_source_page, m)?)
}
