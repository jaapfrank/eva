//! First private screen presentation. Keep source readers, approvals, home
//! actions, session controls and speech in place. Discovery reopens the current
//! authorized catalog, even on a miss. Never infer authority from a label.
use super::*;

const STARTS: [&str; 6] = [
    "start_background_research",
    "start_delegated_work",
    "start_digital_work",
    "create_bounded_durable_goal",
    "connect_service",
    "manage_connected_services",
];

fn short_request(text: &str) -> bool {
    if text.len() > 200 || text.chars().any(char::is_control) {
        return false;
    }
    let lower = text.to_lowercase();
    let line = lower.trim().trim_end_matches(['?', '.', '!']);
    if matches!(
        line,
        "korter"
            | "korter graag"
            | "iets korter"
            | "iets korter graag"
            | "nog korter"
            | "nog korter graag"
            | "in één zin"
            | "in een zin"
            | "zeg dat nog eens"
            | "herhaal dat"
            | "iets langzamer"
            | "langzamer graag"
    ) {
        return true;
    }
    let topic = [
        "nee, ik bedoelde ",
        "nee ik bedoelde ",
        "nee, ik bedoel ",
        "nee ik bedoel ",
        "ik bedoelde ",
        "ik bedoel ",
    ]
    .iter()
    .find_map(|prefix| line.strip_prefix(*prefix));
    let phrase = topic.unwrap_or(line);
    if topic.is_some() {
        if !phrase.starts_with("de ") && !phrase.starts_with("het ") {
            return false;
        }
    } else if !relevance::question_opening(phrase) {
        return false;
    }
    if !relevance::standalone_question(phrase)
        || phrase.split_whitespace().count() < 3
        || !phrase
            .chars()
            .all(|c| c.is_alphabetic() || matches!(c, ' ' | '-' | '\''))
    {
        return false;
    }
    // Preserve the full first phase on requests for work, account changes,
    // tool guidance, status, and potentially conflicting corrections.
    !phrase.split([' ', '-']).any(|word| {
        [
            "achtergrond",
            "onderzoek",
            "uitzoek",
            "opdracht",
            "taak",
            "project",
            "programmeer",
            "werk",
            "maak",
            "start",
            "stop",
            "schakel",
            "stuur",
            "plan",
            "koppel",
            "verbind",
            "installeer",
            "dienst",
            "account",
            "toegang",
            "login",
            "beheer",
            "automatis",
            "goal",
            "job",
            "research",
            "create",
            "begin",
            "connect",
            "link",
            "run",
            "build",
            "task",
            "service",
            "manage",
            "schedule",
            "digital",
            "deleg",
            "status",
            "voortgang",
        ]
        .iter()
        .any(|stem| word.starts_with(*stem))
    })
}

pub(super) fn project<'p>(
    turn: &Obj<'p>,
    offered: &Obj<'p>,
    preferred: &BTreeSet<String>,
    context: &Obj<'p>,
    guidance: &mut String,
    labelled: Option<(String, bool)>,
) -> PyResult<Obj<'p>> {
    let py = turn.py();
    let audience = turn.getattr("audience")?;
    if guidance.is_empty()
        || !offered.contains("discover_tools")?
        || !turn
            .getattr("conversation_id")?
            .extract::<&str>()?
            .starts_with("dashboard:")
        || !audience.getattr("kind")?.eq("private_person")?
        || !audience
            .getattr("principal_id")?
            .eq(turn.getattr("principal_id")?)?
        || !turn.getattr("observation_binding")?.is_none()
        || !plain(turn)?
    {
        return Ok(offered.clone());
    }
    if let Some((words, unbound)) = labelled {
        // A broken session does not provide a referent for an edit. Require
        // a fresh explanatory question; never infer or splice a prior topic.
        if unbound && !crate::prompt_rules::independent(&words) {
            return Ok(offered.clone());
        }
        if !short_request(&words) {
            return Ok(offered.clone());
        }
    } else {
        let session = py
            .import("eva.application.voice_context")?
            .call_method0("current_voice_context")?;
        if session.is_none()
            || !session.getattr("request_identity")?.is_none()
            || session.getattr("active_work")?.is_truthy()?
            || session.getattr("known_results")?.is_truthy()?
            || session.getattr("literal_speech")?.is_truthy()?
        {
            return Ok(offered.clone());
        }
        let direct = py.import("eva.application.direct_contact")?;
        let raw = turn.getattr("text")?;
        let rest = direct.call_method1("split_device", (&raw,))?.get_item(1)?;
        if direct.call_method1("after_unbound_turn", (&rest,))?.is_truthy()?
            || !short_request(
                &direct
                    .call_method1("current_utterance", (rest,))?
                    .extract::<String>()?,
            )
        {
            return Ok(offered.clone());
        }
    }
    for line in context.try_iter()? {
        if !line?.is_exact_instance_of::<pyo3::types::PyString>() {
            return Ok(offered.clone());
        }
    }
    let mut later = Vec::new();
    let mut keep = Vec::new();
    for name in offered.extract::<Vec<String>>()? {
        if STARTS.contains(&name.as_str()) && !preferred.contains(&name) {
            later.push(name);
        } else {
            keep.push(name);
        }
    }
    if later.is_empty() {
        return Ok(offered.clone());
    }
    guidance.push_str(&format!(
        "\nFor {} call discover_tools first, then inspect the expanded list even on no match.",
        later.join(", ")
    ));
    Ok(PyTuple::new(py, keep)?.into_any())
}
