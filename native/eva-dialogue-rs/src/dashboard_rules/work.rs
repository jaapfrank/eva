//! Owner work contracts. The HTTP host authenticates the exact route before
//! parsing a choice, and checks current privacy on both sides of the call.
use super::*;

fn bounded(d: &Map<'_>, key: &str, max: usize, trim: bool) -> PyResult<bool> {
    let v = get(d, key)?;
    if !v.is_instance_of::<PyString>() {
        return Ok(false);
    }
    let n = if trim { v.call_method0("strip")?.len()? } else { v.len()? };
    Ok((1..=max).contains(&n))
}

fn halt(op: &str) -> bool {
    matches!(op, "stop" | "stop_related" | "schedule_cancel" | "schedule_cancel_chain")
}

#[pyfunction]
fn dashboard_work_request<'p>(
    route: &str,
    op: &str,
    d: &Map<'p>,
    query: bool,
) -> PyResult<(Option<Obj<'p>>, bool)> {
    // The host chooses route. An operation supplied in a path cannot switch
    // to the list, privacy or private-return contract.
    let (valid, error) = match route {
        "operation" => {
            let error = "invalid owner work request";
            let key = match op {
                "schedule_cancel" | "schedule_cancel_chain" => "schedule_id",
                "stop_related" | "related" | "get" | "result" | "stop" | "resume" => "work_id",
                _ => return Err(invalid(error)),
            };
            if query || !shape(d, &[key], &[])? || !bounded(d, key, 256, false)? {
                return Err(invalid(error));
            }
            return Ok((d.get_item(key)?, halt(op)));
        }
        "return" => (
            match op {
                "poll" | "history" => d.is_empty(),
                "ack" => shape(d, &["work_id", "operation_id"], &[])?
                    && bounded(d, "work_id", 240, false)?
                    && owner::digest(&get(d, "operation_id")?),
                _ => false,
            },
            "invalid private return request",
        ),
        "search" => (
            shape(d, &["query"], &["before_work_id"])?
                && bounded(d, "query", 200, true)?
                && (!d.contains("before_work_id")? || bounded(d, "before_work_id", 240, false)?),
            "invalid owner work search",
        ),
        "revise_digital" => (
            shape(d, &["work_id", "instruction"], &[])?
                && bounded(d, "work_id", 240, false)? && bounded(d, "instruction", 2000, true)?,
            "invalid owner correction",
        ),
        "context" => (
            shape(d, &["work_id"], &[])? && bounded(d, "work_id", 240, false)?,
            "work context request is invalid",
        ),
        "conversation" | "traces" => (d.is_empty(), "conversation scope is server-bound"),
        "projects" => (d.is_empty(), "project selection is server-bound"),
        "privacy" | "list" => (d.is_empty(), "work scope is server-bound"),
        _ => return Err(invalid("invalid owner work request")),
    };
    if query || !valid {
        return Err(invalid(error));
    }
    Ok((None, false))
}

#[pyfunction]
fn dashboard_work_response<'p>(op: &str, result: &Map<'p>, shielded: bool) -> PyResult<(u16, Map<'p>)> {
    if shielded {
        if !halt(op) {
            return Err(invalid("private view unavailable"));
        }
        // Even a missing target is private. Do not copy any receipt fields.
        return Ok((200, row!(result.py(), "operation" => op, "private_view" => false)));
    }
    let status = if get(result, "status")?.eq("not_found")? { 404 } else { 200 };
    Ok((status, result.clone()))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(dashboard_work_request, m)?)?;
    m.add_function(wrap_pyfunction!(dashboard_work_response, m)?)
}
