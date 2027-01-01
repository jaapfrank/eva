//! One effort decision for the current utterance and its actual receipts.
use crate::Obj;
use pyo3::prelude::*;
use pyo3::types::{PyFrozenSet, PyString};

// Match the host's Unicode word boundaries and casefold semantics exactly.
const DEEP: &str = concat!(
    r"\b(?:diepgaand|uitgebreid|grondig|deep|thorough)\w* (?:onderzoek|research|analyse|review|audit|investigation)\b",
    r"|\b(?:oorzaakanalyse|root cause analysis|architectuurreview|systeemanalyse|security audit)\b"
);
const WORK: &str = concat!(
    r"\b(?:analyseer|onderzoek|onderbouw|vergelijk|debug|implementeer|refactor|optimaliseer|",
    r"programmeer|ontwerp|ontwikkel|repareer|diagnose|migreer|los op|stappenplan|oorzaak|",
    r"compare|investigate|implement|troubleshoot|analy[sz]e|trade-offs?|migratieplan)\b",
    r"|\b(?:los|zoek)\b.{1,120}\b(?:op|uit waarom)\b",
    r"|\b(?:en daarna|vervolgens|stap voor stap|op basis van|met elkaar vergelijken)\b"
);
const FAILED: [&str; 8] = [
    "failed", "unavailable", "invalid_input", "read_already_failed",
    "target_not_found", "ambiguous_target", "effect_unconfirmed", "conflict",
];

#[pyfunction(signature = (text, completed=None, prior=None))]
pub(super) fn request_effort(
    text: &Obj<'_>,
    completed: Option<&Obj<'_>>,
    prior: Option<&Obj<'_>>,
) -> PyResult<&'static str> {
    let py = text.py();
    let direct = py.import("eva.application.direct_contact")?;
    let utterance = direct.call_method1("current_utterance", (direct.call_method1("routing_text", (text,))?,))?;
    let words = utterance.call_method0("casefold")?.call_method0("split")?;
    let clause = PyString::new(py, " ").call_method1("join", (&words,))?;
    let mut failures = 0;
    if prior.is_some() || completed.is_some() {
        let failed = PyFrozenSet::new(py, FAILED)?;
        let is_failure = |item: &Obj<'_>| {
            failed.contains(item.getattr("output")?.call_method1("get", ("status",))?)
        };
        if let Some(history) = prior {
            for item in history.try_iter()? {
                failures += usize::from(is_failure(&item?)?);
            }
        }
        if let Some(item) = completed {
            failures += usize::from(is_failure(item)?);
        }
    }
    let re = py.import("re")?;
    let matches = |pattern: &str| re.call_method1("search", (pattern, &clause))?.is_truthy();
    if failures >= 2 || matches(DEEP)? {
        Ok("max")
    } else if failures > 0 || matches(WORK)? || words.len()? >= 80 {
        Ok("high")
    } else {
        Ok("low")
    }
}
