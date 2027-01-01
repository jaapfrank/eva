//! Descriptive catalog search only. Never invoke a handler or execute skill source.
use super::Obj;
use pyo3::exceptions::{PyRecursionError, PySyntaxError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString};
use std::collections::BTreeSet;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(skill_input_fields, m)?)?;
    m.add_function(wrap_pyfunction!(tool_search_score, m)?)?;
    m.add_function(wrap_pyfunction!(search_builtin_tools, m)?)
}

#[pyfunction]
fn skill_input_fields(code: &Obj<'_>) -> PyResult<String> {
    let py = code.py();
    let ast = py.import("ast")?;
    let tree = match ast.call_method1("parse", (code,)) {
        Ok(tree) => tree,
        Err(err)
            if err.is_instance_of::<PySyntaxError>(py)
                || err.is_instance_of::<PyValueError>(py)
                || err.is_instance_of::<PyRecursionError>(py) =>
        {
            return Ok(String::new())
        }
        Err(err) => return Err(err),
    };
    let function = ast.getattr("FunctionDef")?;
    let subscript = ast.getattr("Subscript")?;
    let call = ast.getattr("Call")?;
    let attribute = ast.getattr("Attribute")?;
    let name = ast.getattr("Name")?;
    let constant = ast.getattr("Constant")?;
    let mut keys = BTreeSet::new();
    for entry in tree.getattr("body")?.try_iter()? {
        let entry = entry?;
        if !entry.is_instance(&function)? || !entry.getattr("name")?.eq("run_capability")? {
            continue;
        }
        let args = entry.getattr("args")?.getattr("args")?;
        if args.len()? != 2 {
            continue;
        }
        let param = args.get_item(1)?.getattr("arg")?;
        for node in ast.call_method1("walk", (&entry,))?.try_iter()? {
            let node = node?;
            let (obj, key) = if node.is_instance(&subscript)? {
                (node.getattr("value")?, node.getattr("slice")?)
            } else if node.is_instance(&call)? {
                let func = node.getattr("func")?;
                let args = node.getattr("args")?;
                if !func.is_instance(&attribute)?
                    || !func.getattr("attr")?.eq("get")?
                    || args.len()? == 0
                {
                    continue;
                }
                (func.getattr("value")?, args.get_item(0)?)
            } else {
                continue;
            };
            if obj.is_instance(&name)?
                && obj.getattr("id")?.eq(&param)?
                && key.is_instance(&constant)?
            {
                let value = key.getattr("value")?;
                if value.is_instance_of::<PyString>()
                    && value.call_method0("isidentifier")?.is_truthy()?
                {
                    keys.insert(value.extract::<String>()?);
                }
            }
        }
    }
    Ok(keys.into_iter().collect::<Vec<_>>().join(" "))
}

type Score = (usize, usize, usize);

struct Search<'p> {
    text: Obj<'p>,
    ids: Obj<'p>,
    terms: Obj<'p>,
    fold: Obj<'p>,
    words: Obj<'p>,
}

impl<'p> Search<'p> {
    fn new(query: &Obj<'p>) -> PyResult<Self> {
        let api = query.py().import("eva.operations.mcp_plugins.discovery")?;
        Ok(Self {
            text: query.getattr("text")?,
            ids: query.getattr("ids")?,
            terms: query.getattr("terms")?,
            fold: api.getattr("_fold")?,
            words: api.getattr("_WORDS")?,
        })
    }

    fn score(
        &self,
        name: &Obj<'p>,
        title: &Obj<'p>,
        body: &Obj<'p>,
        operations: &Obj<'p>,
        substring: bool,
    ) -> PyResult<Option<Score>> {
        if self.ids.contains(name)? {
            return Ok(Some((3, 0, 0)));
        }
        let has_text = self.text.is_truthy()?;
        if has_text && operations.contains(&self.text)? {
            return Ok(Some((2, 0, 0)));
        }
        let headline = self.fold.call1((format!("{name} {title}"),))?;
        let body = self.fold.call1((body,))?;
        let fields = |text: &Obj<'p>| self.words.call_method1("findall", (text,));
        let primary = self
            .terms
            .call_method1("intersection", (fields(&headline)?,))?;
        let matched = primary.call_method1(
            "union",
            (self.terms.call_method1("intersection", (fields(&body)?,))?,),
        )?;
        let literal = substring
            && has_text
            && (headline.contains(&self.text)? || body.contains(&self.text)?);
        let count = matched.len()?;
        Ok((count > 0 || literal).then_some((1, count, primary.len()?)))
    }
}

#[pyfunction]
fn tool_search_score<'p>(
    query: &Obj<'p>,
    name: &Obj<'p>,
    title: &Obj<'p>,
    description: &Obj<'p>,
    operations: &Obj<'p>,
    substring: bool,
) -> PyResult<Option<Score>> {
    Search::new(query)?.score(name, title, description, operations, substring)
}

#[pyfunction]
fn search_builtin_tools<'p>(
    query: &Obj<'p>,
    tools: &Obj<'p>,
    guides: &Obj<'p>,
    purposes: &Obj<'p>,
) -> PyResult<Vec<Bound<'p, PyDict>>> {
    let py = query.py();
    let search = Search::new(query)?;
    let searching = search.text.is_truthy()?;
    let mut rows = Vec::new();
    let mut best = (0, 0, 0);
    for tool in tools.try_iter()? {
        let tool = tool?;
        let name = tool.get_item("name")?;
        let description = tool.get_item("description")?;
        let guidance = tool.get_item("completion_guidance")?;
        let mut guide = guides.call_method1("get", (&name,))?;
        if !guide.is_truthy()? {
            guide = guidance.str()?.into_any();
        }
        let schema = tool.get_item("input_schema")?;
        let required = schema.get_item("required")?;
        if searching {
            let purpose = purposes.call_method1("get", (&name, ""))?;
            let title = if purpose.is_truthy()? {
                &purpose
            } else {
                &description
            };
            let details = PyList::new(py, [&description, &guide, &guidance])?;
            details.call_method1("extend", (&required,))?;
            let operations = PyList::empty(py);
            for item in schema
                .get_item("properties")?
                .call_method0("items")?
                .try_iter()?
            {
                let pair = item?;
                let field = pair.get_item(1)?;
                if !field.contains("enum")? {
                    continue;
                }
                let values = field.get_item("enum")?;
                details.call_method1("extend", (&values,))?;
                if matches!(
                    pair.get_item(0)?.extract::<&str>()?,
                    "actie" | "action" | "operation"
                ) {
                    operations.call_method1("extend", (&values,))?;
                }
            }
            let body = PyString::new(py, " ").call_method1("join", (details,))?;
            let Some(score) = search.score(&name, title, &body, operations.as_any(), true)? else {
                continue;
            };
            if score < best {
                continue;
            }
            if score > best {
                rows.clear();
                best = score;
            }
            if purpose.is_truthy()? {
                guide = PyString::new(py, &format!("{purpose} {guide}")).into_any();
            }
        }
        let row = PyDict::new(py);
        row.set_item("name", name)?;
        row.set_item("operation_kind", tool.get_item("operation_kind")?)?;
        row.set_item("description", description)?;
        row.set_item(
            "annotations",
            tool.get_item("annotations")?.call_method0("copy")?,
        )?;
        row.set_item("required_params", required)?;
        row.set_item("guide_nl", guide)?;
        rows.push(row);
    }
    Ok(rows)
}
