//! Host admission for the data-only interpreter shipped to offline workers.
//! Use the interpreter's actual operations and Python AST classes, never a
//! caller-supplied type name. No program expression is executed during admission.
use super::Obj;
use pyo3::exceptions::{PyKeyError, PyValueError};
use pyo3::prelude::*;
use std::collections::{HashMap, HashSet, VecDeque};

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(validate_steps, m)?)
}

fn fail<T>(reason: &str) -> PyResult<T> {
    Err(PyValueError::new_err(reason.to_owned()))
}

fn truth(node: &Obj<'_>, field: &str) -> PyResult<bool> {
    node.getattr(field)?.is_truthy()
}

fn text(node: &Obj<'_>, field: &str) -> PyResult<String> {
    node.getattr(field)?.extract()
}

const SYNTAX: &str = "Module FunctionDef arguments arg Assign Expr If Return For Pass Raise Import \
    ImportFrom alias Name Load Store Constant Dict List Tuple Call keyword Attribute Subscript Slice \
    UnaryOp BinOp Compare BoolOp And Or IfExp JoinedStr FormattedValue ListComp comprehension";

#[pyfunction]
pub(super) fn validate_steps<'p>(py: Python<'p>, tree: &Obj<'p>, entry: &Obj<'p>) -> PyResult<()> {
    let ast = py.import("ast")?;
    let api = py.import("eva.application.restricted_steps")?;
    let script = entry.is_none();
    let organ = entry.eq("organ_probe")?;
    let callbacks: &[&str] = if script {
        &["print", "eva_tools.call", "eva_tools.call_tool"]
    } else if organ {
        &["channel.request_json"]
    } else if entry.eq("run_capability")? {
        &["ctx.get_state", "ctx.set_state", "ctx.http_json"]
    } else {
        entry.hash()?;
        return Err(PyKeyError::new_err((entry.clone().unbind(),)));
    };

    let mut names: HashSet<String> = callbacks.iter().map(|s| s.to_string()).collect();
    let mut attributes = HashSet::<String>::new();
    let mut include = |functions: Obj<'p>, methods: Obj<'p>| -> PyResult<()> {
        for name in functions.try_iter()? { names.insert(name?.extract()?); }
        for group in methods.call_method0("values")?.try_iter()? {
            for method in group?.try_iter()? { attributes.insert(text(&method?, "__name__")?); }
        }
        Ok(())
    };
    include(api.getattr("_BASIC")?, api.getattr("_METHODS")?)?;
    if !script {
        let extra = api.call_method0("standard_operations")?;
        include(extra.get_item(0)?, extra.get_item(1)?)?;
    }

    let extra = if script { "Try ExceptHandler" } else if organ { "While" } else { "" };
    let mut types = HashMap::new();
    for name in SYNTAX.split_whitespace().chain(extra.split_whitespace()) {
        types.insert(ast.getattr(name)?.as_ptr(), name);
    }
    for table in ["_BINARY", "_UNARY"] {
        for operator in api.getattr(table)?.try_iter()? {
            types.insert(operator?.as_ptr(), "operator");
        }
    }
    let kind = |node: &Obj<'_>| types.get(&node.get_type().as_ptr()).copied().unwrap_or("");
    let body = tree.getattr("body")?;
    let mut helpers = HashMap::new();
    let mut literals = Vec::new();
    for node in body.try_iter()? {
        let node = node?;
        match kind(&node) {
            "FunctionDef" => {
                let args = node.getattr("args")?;
                let name = text(&node, "name")?;
                if truth(&node, "decorator_list")? || truth(&args, "vararg")?
                    || truth(&args, "kwarg")? || truth(&args, "defaults")?
                    || args.getattr("kw_defaults")?.try_iter()?.try_fold(false, |found, kw| {
                        Ok::<_, PyErr>(found || kw?.is_truthy()?)
                    })?
                    || truth(&args, "posonlyargs")? || names.contains(&name)
                    || helpers.insert(name, node).is_some() {
                    return fail("unsupported signature");
                }
            }
            "Assign" if !script => literals.push(node.getattr("value")?),
            "Import" | "ImportFrom" => (),
            "Expr" if !script && kind(&node.getattr("value")?) == "Constant" => (),
            _ if !script => return fail("unsupported module statement"),
            _ => (),
        }
    }
    if !script {
        let expected: &[&str] = if organ { &["channel"] } else { &["ctx", "params"] };
        let Some(function) = helpers.get(&entry.extract::<String>()?) else { return fail("missing entry point"); };
        let spec = function.getattr("args")?;
        let args = spec.getattr("args")?;
        if args.len()? != expected.len() || truth(&spec, "kwonlyargs")? {
            return fail("entry point arguments differ");
        }
        for (i, &name) in expected.iter().enumerate() {
            if !args.get_item(i)?.getattr("arg")?.eq(name)? { return fail("entry point arguments differ"); }
        }
        for value in literals { ast.call_method1("literal_eval", (value,))?; }
    }

    // One breadth-first walk, preserving Python's diagnostic order. Defer
    // call checks until all imports, including aliases in helpers, are known.
    let mut aliases = HashMap::new();
    let mut targets = HashSet::new();
    let mut checks = Vec::new();
    let children = ast.getattr("iter_child_nodes")?;
    let mut pending = VecDeque::from([(tree.clone(), false)]);
    while let Some((node, inside)) = pending.pop_front() {
        let tag = kind(&node);
        match tag {
            "" => return fail(&format!("unsupported syntax {}", node.get_type().name()?)),
            "Import" | "ImportFrom" => {
                for alias in node.getattr("names")?.try_iter()? {
                    let alias = alias?;
                    let name = text(&alias, "name")?;
                    let key = if tag == "ImportFrom" {
                        if truth(&node, "level")? || !truth(&node, "module")? { return fail("relative import"); }
                        format!("{}.{name}", text(&node, "module")?)
                    } else { name.clone() };
                    let prefix = format!("{key}.");
                    if !names.contains(&key) && !names.iter().any(|k| k.starts_with(&prefix)) {
                        return fail(&format!("unsupported import {key}"));
                    }
                    aliases.insert(alias.getattr("asname")?.extract::<Option<String>>()?.unwrap_or(name), key);
                }
            }
            "Call" => { targets.insert(node.getattr("func")?.as_ptr()); }
            _ => (),
        }
        for child in children.call1((&node,))?.try_iter()? {
            pending.push_back((child?, inside || tag == "FunctionDef"));
        }
        if matches!(tag, "Call" | "Attribute" | "FunctionDef" | "Assign" | "For" | "While"
            | "Return" | "Subscript" | "Try" | "FormattedValue" | "ListComp" | "Raise") {
            checks.push((tag, node, inside));
        }
    }
    for (tag, node, inside) in checks {
        match tag {
            "Attribute" if !targets.contains(&node.as_ptr()) => return fail("only calls to approved methods are allowed"),
            "Call" => {
                let f = node.getattr("func")?;
                match kind(&f) {
                    "Name" => {
                        let name = text(&f, "id")?;
                        if !script && name == "isinstance" && node.getattr("args")?.len()? == 2 && !truth(&node, "keywords")? {
                            api.call_method1("_instance_types", (node.getattr("args")?.get_item(1)?,))?;
                        } else if !names.contains(aliases.get(&name).unwrap_or(&name)) && !helpers.contains_key(&name) {
                            return fail(&format!("unsupported function {name}"));
                        }
                    }
                    "Attribute" => {
                        let obj = f.getattr("value")?;
                        let attr = text(&f, "attr")?;
                        if kind(&obj) == "Name" {
                            let name = text(&obj, "id")?;
                            if names.contains(&format!("{}.{attr}", aliases.get(&name).unwrap_or(&name))) { continue; }
                        }
                        if !attributes.contains(&attr) { return fail(&format!("unsupported method {attr}")); }
                    }
                    _ => return fail("indirect call"),
                }
            }
            "FunctionDef" if !body.contains(&node)? => return fail("nested definition"),
            "Assign" if node.getattr("targets")?.len()? != 1 => return fail("multiple assignments"),
            "For" | "While" if truth(&node, "orelse")? => return fail("unsupported loop-else"),
            "Return" if !inside => return fail("return outside a function"),
            "Subscript" if kind(&node.getattr("ctx")?) == "Store" => return fail("unsupported assignment"),
            "Try" => {
                let handlers = node.getattr("handlers")?;
                if handlers.len()? != 1 || truth(&node, "orelse")? || truth(&node, "finalbody")? {
                    return fail("unsupported handler");
                }
                let ty = handlers.get_item(0)?.getattr("type")?;
                if kind(&ty) != "Name" || !ty.getattr("id")?.eq("BaseException")? { return fail("unsupported handler"); }
            }
            "FormattedValue" if !node.getattr("conversion")?.eq(-1)? => return fail("unsupported conversion"),
            "ListComp" => {
                let gens = node.getattr("generators")?;
                if gens.len()? != 1 || truth(&gens.get_item(0)?, "is_async")? { return fail("unsupported comprehension"); }
            }
            "Raise" => {
                let exc = node.getattr("exc")?;
                if kind(&exc) != "Call" { return fail("unsupported exception"); }
                let func = exc.getattr("func")?;
                if kind(&func) != "Name" || !matches!(text(&func, "id")?.as_str(), "ValueError" | "RuntimeError")
                    || !node.getattr("cause")?.is_none() { return fail("unsupported exception"); }
            }
            _ => (),
        }
    }
    Ok(())
}
