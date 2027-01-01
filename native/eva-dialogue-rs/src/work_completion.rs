//! Terminal delivery is distinct from an in-progress or cancelled operation.
//! The journal binds the exact Dutch text, including punctuation and whitespace.
use super::Obj;
use pyo3::prelude::*;
use pyo3::types::PyString;

const API: &str = "eva.application.work_failure_notice";

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(delivery_outcome, m)?)?;
    m.add_function(wrap_pyfunction!(checked_explanation, m)?)?;
    m.add_function(wrap_pyfunction!(step_limit_notice, m)?)
}

fn field(work: &Obj<'_>, name: &str) -> PyResult<String> {
    match work.getattr_opt(name)? {
        Some(value) if value.is_instance_of::<PyString>() => value.extract(),
        _ => Ok(String::new()),
    }
}

#[pyfunction]
pub(crate) fn step_limit_notice(count: i64) -> String {
    let previous = match count {
        0 => String::new(),
        1 => "Ik heb één eerdere terugmelding uit die reeks bewaard. ".into(),
        _ => format!("Ik heb {count} eerdere terugmeldingen uit die reeks bewaard. "),
    };
    format!("Door de staplimiet is de volgende stap niet gestart. {previous}De opdracht is nog niet af.")
}

fn explanation(work: &Obj<'_>, state: &str, code: &str) -> PyResult<Option<String>> {
    Ok(match (state, code) {
        ("needs_help", "deadline_expired")
            if work.getattr_opt("call_id")?.is_some_and(|id| id.is_none())
                && work
                    .py()
                    .import(API)?
                    .getattr("PRE_CALL_DEADLINE")?
                    .eq(field(work, "error_fingerprint")?)? =>
        {
            Some("De tijdslimiet was al verstreken. Ik ben deze poging niet gestart.".into())
        }
        ("failed", "budget_exceeded")
            if work
                .py()
                .import(API)?
                .getattr("_STEP_LIMIT")?
                .eq(field(work, "error_fingerprint")?)? =>
        {
            // A free-form report is never a host-authored continuity message.
            let report = field(work, "failure_report")?;
            (0..=32)
                .any(|n| step_limit_notice(n) == report)
                .then_some(report)
        }
        ("ambiguous", "internal_error") => {
            let value = field(work, "execution_check")?;
            (value.chars().count() <= 200 && !value.trim_matches(blank).is_empty()).then_some(value)
        }
        _ => None,
    })
}

#[pyfunction]
pub(crate) fn checked_explanation(work: &Obj<'_>) -> PyResult<Option<String>> {
    let reason = explanation(work, &field(work, "state")?, &field(work, "error_code")?)?;
    if let Some(text) = &reason {
        let api = work.py().import(API)?;
        if api.getattr("BLOCKED_BEFORE_DISPATCH")?.eq(text.as_str())?
            && api
                .getattr("_UNADMITTED")?
                .eq(field(work, "error_fingerprint")?)?
        {
            return Ok(Some("Ik probeerde een hulpmiddel via de verkeerde route te gebruiken. Die stap is niet gestart. De opdracht is nog niet af.".into()));
        }
    }
    Ok(reason)
}

// Python str.strip and Unicode regex \s additionally recognize record separators.
fn blank(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

fn excerpt(report: &str, limit: usize) -> String {
    // Bound allocations even for a very long report with no word boundaries.
    let mut space = false;
    let mut chars = report
        .chars()
        .skip_while(|c| blank(*c))
        .filter_map(|c| {
            if blank(c) {
                space = true;
                return None;
            }
            let prefix = std::mem::take(&mut space).then_some(' ');
            Some(prefix.into_iter().chain(std::iter::once(c)))
        })
        .flatten();
    let mut head: String = chars.by_ref().take(limit).collect();
    if chars.next().is_none() {
        return head;
    }
    head.pop();
    let head = head.trim_end();
    for sep in [". ", "! ", "? "] {
        if let Some(i) = head.rfind(sep) {
            if head[..i].chars().count() >= limit / 2 {
                return head[..=i].to_owned();
            }
        }
    }
    let cut = head.rsplit_once(' ').map_or(head, |(s, _)| {
        s.trim_end_matches(&[' ', ',', ';', ':', '-'][..])
    });
    if cut.is_empty() {
        String::new()
    } else {
        format!("{cut}…")
    }
}

#[pyfunction]
pub(crate) fn delivery_outcome<'py>(work: &Obj<'py>, include_execution_check: bool) -> PyResult<Obj<'py>> {
    let py = work.py();
    if !work.getattr("stop_requested_at")?.is_none() {
        return Ok(py.None().into_bound(py));
    }
    let state: String = work.getattr("state")?.extract()?;
    match state.as_str() {
        "succeeded" | "verified" => return work.getattr("result"),
        "failed" | "needs_help" | "ambiguous" => {}
        _ => return Ok(py.None().into_bound(py)),
    }
    let api = py.import(API)?;
    let redact = |s: &str| {
        api.getattr("_INTERNAL_WORK_ID_RE")?
            .call_method1("sub", ("", s))?
            .extract::<String>()
    };
    let title: String = work
        .getattr("title")?
        .extract::<String>()?
        .chars()
        .take(160)
        .collect();
    let mut context = title.trim_matches(blank).to_owned();
    let code = field(work, "error_code")?;
    let repair = work.getattr_opt("repair_notice")?;
    let has_repair = repair.as_ref().map_or(Ok(false), |v| v.is_truthy())?;
    let report =
        if state == "failed" && matches!(code.as_str(), "budget_exceeded" | "incomplete_work") {
            field(work, "failure_report")?
        } else {
            String::new()
        };
    let text = if state == "ambiguous" {
        context = redact(&context)?.trim_matches(blank).to_owned();
        let reason = if include_execution_check {
            explanation(work, &state, &code)?
        } else {
            None
        };
        reason.unwrap_or_else(|| {
            let msg = match code.as_str() {
                "timed_out" => "De tijdslimiet verstreek voordat ik het resultaat kon controleren.",
                "cancelled" => "De uitvoering werd onderbroken voordat ik het resultaat kon controleren.",
                "provider_unavailable" => "De verbinding viel weg voordat ik het resultaat kon controleren.",
                "provider_transient" => "Ik ontving geen definitieve terugmelding van de dienst.",
                _ => "De uitvoering is afgebroken zonder bevestigd eindresultaat.",
            };
            format!("{msg} Een mogelijke wijziging moet ik eerst teruglezen, zodat ik die niet nog eens uitvoer.")
        })
    } else if has_repair
        && repair
            .as_ref()
            .is_some_and(|v| v.is_instance_of::<PyString>())
    {
        field(work, "repair_notice")?
    } else if !report.trim_matches(blank).is_empty()
        && !report.starts_with("input_budget_exceeded:")
    {
        context = redact(&context)?.trim_matches(blank).to_owned();
        let prefix = if code == "budget_exceeded" {
            "De limiet voor deze poging is bereikt. "
        } else {
            "Nog open. "
        };
        let overhead = if context.is_empty() {
            0
        } else {
            7 + context.chars().count()
        };
        let part = excerpt(
            &redact(report.trim_matches(blank))?,
            390 - overhead - prefix.chars().count(),
        );
        format!(
            "{prefix}{}",
            if part.is_empty() {
                "Er ontbreekt een controleerbaar resultaat."
            } else {
                &part
            }
        )
    } else if let Some(reason) = explanation(work, &state, &code)?.filter(|_| state == "needs_help")
    {
        context = redact(&context)?.trim_matches(blank).to_owned();
        reason
    } else {
        match code.as_str() {
            "provider_transient" => "De modeldienst kon de volgende stap tijdelijk niet aannemen. De eerdere stappen zijn bewaard; de opdracht is nog niet af.",
            "provider_unavailable" => "De dienst die ik nodig had was niet bereikbaar.",
            "timed_out" | "deadline_expired" => "Het duurde te lang en de uitvoering is gestopt. Een begonnen handeling kan al uitgevoerd zijn.",
            "budget_exceeded" => "Ik kreeg deze opdracht niet af binnen mijn limiet voor deze poging.",
            _ => "Ik liep vast bij het uitvoeren en heb dit niet afgemaakt.",
        }.to_owned()
    };
    let output = if !context.is_empty() && (!has_repair || state == "ambiguous") {
        format!("Over {context}: {text}")
    } else {
        text
    };
    let spec = work.getattr("spec")?;
    api.getattr("WorkFailureNotice")?.call1((
        spec.getattr("work_id")?,
        spec.getattr("sha256")?,
        state,
        work.getattr("updated_at")?.call_method0("isoformat")?,
        output,
    ))
}
