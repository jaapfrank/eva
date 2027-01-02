//! Rank only the descriptors already authorized for this turn. Never cache
//! connector data, previous selections or the query across requests.
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict};
use std::cmp::Reverse;
use std::collections::{HashMap, HashSet};
use std::sync::{LazyLock, OnceLock};
use unicode_normalization::{char::canonical_combining_class, UnicodeNormalization};
use unicode_properties::{GeneralCategory, GeneralCategoryGroup, UnicodeGeneralCategory};

type Terms = HashSet<String>;

struct Hit {
    name: String,
    title: Terms,
    purpose: Terms,
    terms: Terms,
}

static GENERIC: LazyLock<HashSet<&str>> = LazyLock::new(|| {
    "aan actie alle alleen alles ander andere bekijk bekijken ben bij binnen deze doen door een eerst eigen even
geef geven graag gaat gedaan gebruik gebruiken geen hebben helpen het hier iets informatie kan kijken
komen kunt kunnen laat laten lees lezen maken meer mijn moet morgen naar niet nieuwe over precies
public request resultaat staan status taak taken tool tools toon van vandaag veel verder voor vraag
wanneer welke werk werken willen worden zelf zien zoek zoeken actuele eerst automatisch bestaande
bepaalde controleer gebruik geven gekoppelde invoer kies lijst manier nodig passende terug
relevante enkele beheer zonder beperkte eigen eerder
about action check could current data from help list make please read show task that this what when
where which with work would your"
        .split_whitespace()
        .collect()
});
pub(super) fn separator(c: char) -> bool {
    if c.is_ascii() {
        return !c.is_ascii_alphanumeric();
    }
    !matches!(c.general_category_group(), GeneralCategoryGroup::Letter | GeneralCategoryGroup::Number)
}

// Use the interpreter's full Unicode case folding (e.g. Straße → strasse).
pub(super) fn folded(py: Python<'_>, s: &str) -> PyResult<String> {
    if s.is_ascii() {
        return Ok(s.to_ascii_lowercase());
    }
    pyo3::types::PyString::new(py, s).call_method0("casefold")?.extract()
}

fn words(py: Python<'_>, s: &str) -> PyResult<Terms> {
    Ok(normalized_words(folded(py, s)?))
}

fn normalized_words(mut text: String) -> Terms {
    if !text.is_ascii() {
        text = text.nfkd().filter(|c| canonical_combining_class(*c) == 0).collect();
    }
    text.split(separator)
        .filter(|t| {
            t.chars().count() >= 4
                && !GENERIC.contains(t)
                && !t.chars().all(|c| c.general_category() == GeneralCategory::DecimalNumber)
        })
        .map(str::to_owned)
        .collect()
}

// Only the built-in help text is immutable. No connector data or request is retained.
type Purposes = HashMap<String, Terms>;
fn purposes(py: Python<'_>) -> PyResult<&'static Purposes> {
    static DATA: OnceLock<Purposes> = OnceLock::new();
    if let Some(data) = DATA.get() {
        return Ok(data);
    }
    let source = py.import("eva.application.tool_vocabulary")?.getattr("TOOL_PURPOSES")?;
    let data = source
        .cast::<PyDict>()?
        .iter()
        .map(|(key, value)| Ok((key.extract()?, words(py, value.extract()?)?)))
        .collect::<PyResult<_>>()?;
    Ok(DATA.get_or_init(|| data))
}

fn overlap(py: Python<'_>, text: &str, query: &Terms) -> PyResult<Terms> {
    if !text.is_ascii() {
        return Ok(words(py, text)?.intersection(query).cloned().collect());
    }
    Ok(text
        .split(|c: char| !c.is_ascii_alphanumeric())
        .filter(|t| t.len() >= 4)
        .filter_map(|t| {
            query
                .get(t)
                .or_else(|| {
                    if t.bytes().any(|b| b.is_ascii_uppercase()) {
                        query.get(&t.to_ascii_lowercase())
                    } else {
                        None
                    }
                })
                .cloned()
        })
        .collect())
}

fn rank(text: &str, catalog: &Catalog<'_>) -> PyResult<Vec<String>> {
    let py = catalog.py();
    let lower = folded(py, text)?;
    let ids: HashSet<_> =
        lower.split(|c| c != '_' && c != '-' && separator(c)).filter(|t| !t.is_empty()).collect();
    let mut exact = Vec::new();
    for (name, _) in catalog.iter() {
        let name: &str = name.extract()?;
        let plain = name.is_ascii() && !name.bytes().any(|b| b.is_ascii_uppercase());
        if (plain && ids.contains(name)) || (!plain && ids.contains(folded(py, name)?.as_str())) {
            exact.push(name.to_owned());
        }
    }
    if !exact.is_empty() {
        return Ok(exact);
    }
    let query = normalized_words(lower);
    if query.is_empty() {
        return Ok(vec![]);
    }
    let purposes = purposes(py)?;
    let mut hits = Vec::new();
    let mut primary = Terms::new();
    for (name, tool) in catalog.iter() {
        let name: String = name.extract()?;
        let purpose: Terms =
            purposes.get(&name).map(|p| p.intersection(&query).cloned().collect()).unwrap_or_default();
        let title = overlap(py, &name, &query)?;
        let description = tool.getattr("description")?;
        let mut terms = overlap(py, description.extract()?, &query)?;
        terms.extend(title.iter().chain(&purpose).cloned());
        if !terms.is_empty() {
            primary.extend(purpose.iter().cloned());
            hits.push(Hit { name, title, purpose, terms });
        }
    }
    let mut frequency = HashMap::new();
    for hit in &mut hits {
        hit.terms.retain(|t| !primary.contains(t) || hit.title.contains(t) || hit.purpose.contains(t));
        for t in &hit.terms {
            *frequency.entry(t.clone()).or_insert(0usize) += 1;
        }
    }
    let mut scores = Vec::new();
    for hit in &hits {
        if hit.terms.is_empty() {
            continue;
        }
        if hit.terms.len() == 1
            && !hit.terms.iter().any(|t| {
                frequency[t] == 1
                    && (hit.title.contains(t) || hit.purpose.contains(t) || t.chars().count() >= 5)
            })
        {
            continue;
        }
        let shared: usize = hit.terms.iter().map(|t| frequency[t]).sum();
        scores.push((hit, (hit.terms.len(), hit.title.len(), Reverse(shared))));
    }
    let Some(best) = scores.iter().map(|(_, score)| *score).max() else {
        let pair: Vec<_> = hits.iter().filter(|h| !h.purpose.is_empty()).collect();
        if pair.len() == 2 && !pair[0].purpose.is_disjoint(&pair[1].purpose) {
            return Ok(pair.iter().map(|h| h.name.clone()).collect());
        }
        return Ok(Vec::new());
    };
    let mut covered = Terms::new();
    let mut winners = Vec::new();
    for (hit, score) in &scores {
        if *score == best {
            winners.push(hit.name.clone());
            covered.extend(hit.terms.iter().cloned());
        }
    }
    if winners.len() > MAX_DIRECT {
        return Ok(Vec::new());
    }
    let mut independent = Vec::new();
    for (hit, score) in scores {
        if score != best && hit.terms.iter().any(|t| !covered.contains(t) && frequency[t] == 1) {
            independent.push(hit.name.clone());
        }
    }
    if winners.len() + independent.len() <= MAX_DIRECT {
        winners.extend(independent);
    }
    Ok(winners)
}

use pyo3::types::PyList;
type Any<'a> = Bound<'a, PyAny>;
type Catalog<'a> = Bound<'a, PyDict>;
const MAX_DIRECT: usize = 3;
const BUILDER: &str = "build_and_run_capability";
pub(super) const SEARCH: [&str; 5] = [
    "connect_service",
    "discover_connector_tools",
    "manage_connected_services",
    "use_connector_tool",
    "discover_tools",
];

/// Match declared operations only. Never feed untrusted tool output into
/// the ranking of a specialist and never resolve a tie by encounter order.
fn specialist(text: &str, catalog: &Catalog<'_>, deferred: &Any<'_>) -> PyResult<Vec<String>> {
    let py = catalog.py();
    let query = words(py, text)?;
    if query.is_empty() {
        return Ok(vec![]);
    }
    let purposes = purposes(py)?;
    let mut best = (0, 0);
    let mut winners = HashSet::new();
    for key in deferred.try_iter()? {
        let name = key?.extract::<String>()?;
        if SEARCH.contains(&name.as_str()) {
            continue;
        }
        let Some(tool) = catalog.get_item(&name)? else {
            continue;
        };
        let props =
            tool.getattr("input_schema")?.call_method1("get", ("properties", PyDict::new(tool.py())))?;
        let Ok(props) = props.cast::<PyDict>() else {
            continue;
        };
        let purpose = purposes.get(&name).cloned().unwrap_or_default();
        let mut options = purpose.clone();
        for field in ["action", "actie", "operation"] {
            let Some(entry) = props.get_item(field)?.and_then(|v| v.cast_into::<PyDict>().ok()) else {
                continue;
            };
            let Some(values) = entry.get_item("enum")?.and_then(|v| v.cast_into::<PyList>().ok()) else {
                continue;
            };
            for value in values.iter() {
                if value.is_instance_of::<pyo3::types::PyString>() {
                    options.extend(words(py, value.extract()?)?);
                }
            }
        }
        options.retain(|term| {
            term.chars().count() >= 5 && (query.contains(term) || query.contains(&format!("{term}s")))
        });
        let found = (options.len(), options.intersection(&purpose).count());
        if found > best {
            best = found;
            winners.clear();
        }
        if found == best && found.0 > 0 {
            winners.insert(name);
        }
    }
    Ok(if winners.len() == 1 { winners.into_iter().collect() } else { vec![] })
}

// Use the checked task runtime directly for evidence, without passing every
// field through an outcome_learning adapter and re-resolving the same runtime.
pub(super) fn task_engine(py: Python<'_>) -> PyResult<Any<'_>> {
    py.import("eva.application.task_runtime")?.call_method0("engine")
}

fn verified(engine: &Any<'_>, receipt: &Any<'_>) -> PyResult<bool> {
    let output = receipt.getattr("output")?;
    let no = PyBool::new(receipt.py(), false);
    Ok(output.call_method1("get", ("status",))?.eq("verified")?
        && !output.call_method1("get", ("action_admitted",))?.is(no)
        && !output.call_method1("get", ("external_state_verified",))?.is(no)
        && !output.call_method1("get", ("verification_conflict",))?.is_truthy()?
        && !output.call_method1("get", ("recoverable_read_error",))?.is_truthy()?
        && !engine.call_method1("service_fields", (output,))?.is_truthy()?
        && !engine.call_method1("receipt_failures", (receipt,))?.is_truthy()?)
}

fn fresh_choices(
    text: &str,
    catalog: &Catalog<'_>,
    completed: &Any<'_>,
) -> PyResult<Vec<String>> {
    let rank = |query: &str| rank(query, catalog);
    if completed.is_none() {
        return rank(text);
    }
    let call = completed.getattr("call")?;
    let name = call.getattr("name")?.extract::<String>()?;
    if name != "discover_tools" {
        return if name == "search_personal_memory" || verified(&task_engine(completed.py())?, completed)? {
            rank(text)
        } else {
            Ok(vec![])
        };
    }
    let output = completed.getattr("output")?;
    let result = output.call_method1("get", ("result", &output))?;
    let Ok(result) = result.cast::<PyDict>() else {
        return Ok(vec![]);
    };
    let engine = task_engine(completed.py())?;
    if engine.call_method1("service_fields", (result,))?.is_truthy()?
        || (output.contains("status")? && !verified(&engine, completed)?)
    {
        return Ok(vec![]);
    }
    let query = call.getattr("arguments")?.call_method1("get", ("query",))?;
    if let Ok(query) = query.extract::<String>() {
        if !query.trim().is_empty() {
            let matched = rank(&query)?;
            if !matched.is_empty() {
                return Ok(matched);
            }
            let terms = words(catalog.py(), &query)?;
            if let Some(rows) = result
                .get_item("tools")?
                .and_then(|v| v.cast_into::<PyList>().ok())
                .filter(|v| v.len() <= MAX_DIRECT && !terms.is_empty())
            {
                let mut guided = Vec::new();
                for row in rows.iter() {
                    let Ok(row) = row.cast::<PyDict>() else {
                        continue;
                    };
                    let Some(name) = row.get_item("name")?.and_then(|v| v.extract::<String>().ok()) else {
                        continue;
                    };
                    if !catalog.contains(&name)? {
                        continue;
                    }
                    if let Some(guide) =
                        row.get_item("guide_nl")?.filter(|v| v.is_instance_of::<pyo3::types::PyString>())
                    {
                        if !terms.is_disjoint(&words(catalog.py(), guide.extract()?)?) {
                            guided.push(name)
                        }
                    }
                }
                if !guided.is_empty() {
                    return Ok(guided);
                }
            }
        }
    }
    rank(text)
}

fn question_opening(text: &str) -> bool {
    text.split_whitespace().next().is_some_and(|word| {
        matches!(
            word.to_ascii_lowercase().as_str(),
            "wie"
                | "wat"
                | "waar"
                | "wanneer"
                | "waarom"
                | "hoe"
                | "hoeveel"
                | "welke"
                | "what"
                | "who"
                | "where"
                | "why"
                | "how"
        )
    })
}

// Keep the learning schema for personal questions, feedback and compound
// requests. A short answer-format instruction can accompany a factual question.
// This only changes presentation. A match or trusted hint always takes priority.
fn standalone_question(text: &str) -> bool {
    if text.split_whitespace().nth(20).is_some() {
        return false;
    }
    let lower = text.to_lowercase();
    let line = lower.trim().trim_end_matches(['?', '.', '!']);
    if let Some((_, tail)) = line.split_once('?') {
        if !matches!(
            tail.split_whitespace().next(),
            Some("geef" | "noem" | "antwoord" | "alleen" | "answer" | "give" | "only")
        ) || tail.contains('?')
        {
            return false;
        }
    }
    !line.contains(['!', '.', ',', ':', ';', '\n'])
        && !line.split(separator).any(|word| {
            matches!(
                word,
                "ik" | "me" | "mij" | "mijn" | "we" | "wij" | "ons" | "onze" | "je" | "jij" | "jou"
                    | "jouw" | "u" | "uw" | "i" | "my" | "our" | "you" | "your" | "en" | "and"
                    | "voortaan" | "feedback" | "onthoud" | "remember" | "liever" | "prefer"
            )
        })
}

pub(super) fn skill_match(history: &Any<'_>) -> PyResult<bool> {
    let hint = history.py().import("eva.application.skill_guidance")?.getattr("SkillInputHint")?;
    for entry in history.try_iter()? {
        if entry?.get_type().is(&hint) {
            return Ok(true);
        }
    }
    Ok(false)
}

/// Presentation only. Authorization is bounded by the current descriptor set.
/// Pop each name on its newest receipt even when that receipt failed.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn direct_tools(
    py: Python<'_>,
    text: &str,
    descriptors: &Any<'_>,
    available: &Any<'_>,
    completed: &Any<'_>,
    prior: &Any<'_>,
    conversation: &str,
    history: &Any<'_>,
    deferred: &Any<'_>,
    private_voice: bool,
) -> PyResult<Vec<String>> {
    let catalog = PyDict::new(py);
    for item in available.try_iter()? {
        let name = item?;
        if !name.eq("discover_tools")? && descriptors.contains(&name)? {
            catalog.set_item(&name, descriptors.get_item(&name)?)?;
        }
    }
    if catalog.is_empty() {
        return Ok(vec![]);
    }
    let private = conversation.starts_with("dashboard:")
        || (conversation.starts_with("telegram:") && !conversation.starts_with("telegram:-"));
    let pop = |name: &str| catalog.call_method1("pop", (name, py.None())).map(|v| !v.is_none());
    // A private question can rank the builder like any other action. Preserve
    // the direct path for calculations, trusted matches, and ongoing work.
    let rank_builder = private
        && !private_voice
        && completed.is_none()
        && !prior.is_truthy()?
        && catalog.contains(BUILDER)?
        && available.contains("discover_tools")?
        && deferred.is_truthy()?
        && !deferred.contains(BUILDER)?
        && question_opening(text)
        && !text.chars().any(char::is_numeric)
        && !skill_match(history)?;
    let pinned = (private || private_voice) && !rank_builder && pop(BUILDER)?;
    let older: Vec<_> = prior.try_iter()?.collect::<PyResult<_>>()?;
    let mut recent = Vec::new();
    for receipt in std::iter::once(completed).chain(older.iter().rev()) {
        if receipt.is_none() {
            continue;
        }
        let name = receipt.getattr("call")?.getattr("name")?.extract::<String>()?;
        if pop(&name)? && verified(&task_engine(py)?, receipt)? {
            recent.push(name);
        }
    }
    let mut fresh =
        if catalog.is_empty() { vec![] } else { fresh_choices(text, &catalog, completed)? };
    if completed.is_none() && !prior.is_truthy()? {
        if private && fresh.len() < MAX_DIRECT {
            let hint_type = py.import("eva.application.tool_vocabulary")?.getattr("RecentToolHint")?;
            let mut hints = Vec::new();
            for entry in history.try_iter()? {
                let item = entry?;
                if item.get_type().is(&hint_type) {
                    hints.push(item.getattr("name")?.extract::<String>()?);
                }
            }
            if let [name] = hints.as_slice() {
                if catalog.contains(name)? && !SEARCH.contains(&name.as_str()) {
                    fresh.push(name.clone());
                    let mut seen = HashSet::new();
                    fresh.retain(|s| seen.insert(s.clone()));
                }
            }
        }
        if fresh.is_empty() {
            fresh = specialist(text, &catalog, deferred)?;
        }
    }
    if fresh.is_empty() && !completed.is_none() {
        let call = completed.getattr("call")?;
        let name = call.getattr("name")?.extract::<String>()?;
        if recent.contains(&name)
            && call.getattr("arguments")?.call_method1("get", ("operation",))?.eq("read_status")?
        {
            if let Some(next) = py
                .import("eva.application.tool_vocabulary")?
                .getattr("GENERAL_COMPANIONS")?
                .call_method1("get", (name,))?
                .extract::<Option<String>>()?
            {
                if catalog.contains(&next)? && deferred.contains(&next)? {
                    fresh.push(next);
                }
            }
        }
    }
    recent.truncate(MAX_DIRECT - usize::from(!fresh.is_empty()));
    recent.extend(fresh);
    recent.truncate(MAX_DIRECT);
    if pinned {
        recent.push(BUILDER.to_owned());
    }
    Ok(recent)
}

// These local tools have no individual gateway search result. Keep controls
// and unknown extensions visible. A search miss restores the whole catalog.
const SECONDARY_TOOLS: &[&str] = &[
    "schedule_digital_work",
    "cronjob_manage",
    "prepare_eva_email",
    "list_email_messages",
    "read_email_message",
    "create_home_assistant_advanced_state_automation",
    "beheer_dagelijkse_automatiseringen",
    "beheer_gezins_kennisbank",
    "beheer_gezinsbord",
    "maak_en_publiceer_creatie",
    "register_own_contribution",
    "manage_holostage",
    "send_camera_photo",
    "improve_isolated_repository",
    "read_recent_activity",
    "search_delegated_work",
    "list_delegated_work",
    "get_delegated_work",
    "resume_delegated_work",
    "save_workspace_document",
    "read_workspace_document",
    "list_workspace_directory",
    "find_workspace_files",
    "inspect_workspace_file",
    "checkpoint_document_task",
    "convert_text_batch_to_markdown",
    "edit_text_file_with_focused_validation",
    "start_document_project",
    "get_document_project",
    "list_document_projects",
    "start_prepared_document_project",
    "get_prepared_document_project",
    "workspace_create_document_project_1",
    "workspace_create_document_project_2",
    "workspace_create_document_project_dynamic",
    "get_related_work",
    "revise_digital_work",
    "schedule_work_resume",
    "list_scheduled_work",
    "list_own_initiatives",
    "get_own_initiative_result",
    "give_initiative_feedback",
    "adopt_personal_interest",
];

// Only names from a verified, well-formed result may select existing schemas.
// A malformed or empty result leaves the full authorized catalog available.
fn selected(receipt: &Any<'_>, names: &[String]) -> PyResult<HashSet<String>> {
    let empty = HashSet::new();
    let Some(output) = receipt.getattr("output").ok().and_then(|v| v.cast_into::<PyDict>().ok())
    else {
        return Ok(empty);
    };
    if !verified(&task_engine(receipt.py())?, receipt)? {
        return Ok(empty);
    }
    let result = output.get_item("result")?.unwrap_or_else(|| output.into_any());
    let Ok(result) = result.cast::<PyDict>() else {
        return Ok(empty);
    };
    let Some(rows) = result.get_item("tools")?.and_then(|v| v.cast_into::<PyList>().ok()) else {
        return Ok(empty);
    };
    if let Some(count) = result.get_item("count")? {
        if count.extract::<usize>().ok() != Some(rows.len()) {
            return Ok(empty);
        }
    }
    let mut found = HashSet::new();
    for row in rows.iter() {
        let Ok(row) = row.cast::<PyDict>() else {
            return Ok(empty);
        };
        let Some(name) = row.get_item("name")?.and_then(|v| v.extract::<String>().ok()) else {
            return Ok(empty);
        };
        if name.trim().is_empty() {
            return Ok(empty);
        }
        if names.contains(&name) {
            found.insert(name);
        }
    }
    Ok(found)
}

/// The authorized set is the upper bound. Only presentation changes here.
#[pyfunction(signature = (available, discoverable, receipts, preferred, *, background=false, question=None, model_choice=false, scope_discovery=true))]
#[allow(clippy::too_many_arguments)]
pub fn compact_catalog<'p>(
    available: &Any<'p>,
    discoverable: HashSet<String>,
    receipts: &Any<'p>,
    preferred: Option<std::collections::BTreeSet<String>>,
    background: bool,
    question: Option<&str>,
    model_choice: bool,
    scope_discovery: bool,
) -> PyResult<(Any<'p>, String)> {
    let (offered, guidance, _) = project_catalog(
        available, discoverable, receipts, preferred, background, question, model_choice, scope_discovery, false,
    )?;
    Ok((offered, guidance))
}

#[allow(clippy::too_many_arguments)]
pub(super) fn project_catalog<'p>(
    available: &Any<'p>,
    discoverable: HashSet<String>,
    receipts: &Any<'p>,
    preferred: Option<std::collections::BTreeSet<String>>,
    background: bool,
    question: Option<&str>,
    model_choice: bool,
    scope_discovery: bool,
    allow_followup: bool,
) -> PyResult<(Any<'p>, String, bool)> {
    let names = available.extract::<Vec<String>>()?;
    let has = |key: &str| names.iter().any(|n| n == key);
    let search = has("discover_tools");
    let connectors = SEARCH[..4].iter().all(|n| has(n));
    let unchanged = || Ok((available.clone(), String::new(), false));
    if !search && !connectors {
        return unchanged();
    }
    // A worker can have the four connector functions but no general search.
    // Its host-local providers are not part of the connector registry.
    let connector_job = background && connectors && !search;
    let local_action = |name: &str| {
        name.contains("home_assistant_")
            || name.ends_with("_reusable_procedure")
            || name == "list_reusable_procedures"
    };
    let hidden: std::collections::BTreeSet<_> = names
        .iter()
        .filter(|n| !SEARCH.contains(&n.as_str()) && discoverable.contains(n.as_str()))
        .filter(|n| !n.starts_with("stop_") && !n.starts_with("cancel_"))
        .filter(|n| !connector_job || !local_action(n))
        .map(String::as_str)
        .collect();
    let private = !background && search && preferred.is_some();
    let first = private && !receipts.is_truthy()?;
    let mut runtime = None;
    let mut followup = allow_followup && private && scope_discovery && !first;
    // A revoked last deferred tool must not disable verification of a
    // remaining direct household action.
    if hidden.is_empty() && !(model_choice && followup) {
        return unchanged();
    }
    let mut expanded = false;
    let mut found = HashSet::new();
    let mut used = HashSet::new();
    for receipt in receipts.try_iter()? {
        let receipt = receipt?;
        let name = receipt.getattr("call")?.getattr("name")?.extract::<String>()?;
        // Preserve the compact presentation only for an uninterrupted chain of
        // verified actions still authorized in this phase. Discovery retains
        // its separate selection and recovery rules.
        if SEARCH.contains(&name.as_str()) {
            if background {
                expanded = name != "use_connector_tool";
            } else if private && scope_discovery && name == "discover_tools" {
                found = selected(&receipt, &names)?;
                expanded = found.is_empty();
                followup &= !expanded;
            } else {
                return unchanged();
            }
        } else if name == "save_work_progress" {
            followup = false;
        } else {
            if background {
                expanded = false;
            }
            let executed = (background || private && scope_discovery)
                && hidden.contains(name.as_str());
            followup = followup && has(&name);
            if followup || executed || !found.is_empty() || used.contains(&name) {
                let py = available.py();
                let engine = match &runtime {
                    Some(existing) => existing,
                    None => runtime.insert(task_engine(py)?),
                };
                if (found.is_empty() || found.contains(&name))
                    && receipt.hasattr("output")?
                    && verified(engine, &receipt)?
                {
                    if followup && engine.call_method1("only_discovery", (
                        &receipt, py.import("eva.application.outcome_learning")?.getattr("CATALOG")?,
                    ))?.is_truthy()? {
                        followup = false;
                    }
                    used.insert(name);
                } else {
                    followup = false;
                    used.remove(&name);
                    expanded = background || !found.is_empty();
                }
            }
        }
    }
    if !background && found.is_empty() && !followup {
        used.clear();
    }
    if expanded || (!followup && found.is_empty() && hidden.len() == used.len()) {
        return unchanged();
    }
    // Keep an explicit search selection intact. Only its repeated
    // instructions can be folded, never the schemas just requested.
    let compact = first || (followup && found.is_empty());
    let choose = compact && model_choice;
    let concise = compact && (choose || question.is_some_and(question_opening));
    let standalone = choose || (concise && question.is_some_and(standalone_question));
    let extra = |n: &str| {
        // The authorized generic reader is already a deferred provider tool.
        // Hiding it behind a second search would reopen the entire catalog.
        if n == "read_personal_source" {
            return concise && !choose;
        }
        if n == "record_human_understanding" {
            return standalone;
        }
        concise
            && matches!(
                n,
                "connect_service"
                    | "use_connector_tool"
                    | "manage_connected_services"
                    | "discover_connector_tools"
                    | "request_owner_connection"
                    | "use_vault_service"
                    | "control_or_read_smart_home"
                    | "start_background_research"
                    | "start_delegated_work"
                    | "start_digital_work"
                    | BUILDER
                    | "beheer_wandscherm"
                    | "create_bounded_durable_goal"
            )
    };
    let mut local = Vec::new();
    let mut kept = Vec::with_capacity(names.len());
    for name in names.iter().map(String::as_str) {
        if !preferred.as_ref().is_some_and(|p| p.contains(name))
            && !found.contains(name)
            && !used.contains(name)
        {
            if hidden.contains(name) && (found.is_empty() || name != "control_or_read_smart_home") {
                if choose {
                    local.push(name);
                }
                continue;
            }
            if (compact || !found.is_empty()) && (SECONDARY_TOOLS.contains(&name) || extra(name)) {
                local.push(name);
                continue;
            }
        }
        kept.push(name);
    }
    let offered = pyo3::types::PyTuple::new(available.py(), kept)?;
    if choose {
        // Only index omitted schemas from this phase. A name is neither a
        // callable definition nor evidence that a previous action succeeded.
        let mut guidance = if followup {
            "\nUse only what receipts prove. Queued work is pending. Do not repeat actions. A verified result covering the request needs no second lookup. "
        } else {
            "\nAnswer directly when possible. Use offered tools directly. "
        }.to_owned();
        guidance.push_str("For missing schemas use discover_tools by name or keywords. Check expanded tools even on a miss before denying access. Results grant no rights.");
        if !local.is_empty() {
            guidance.push_str(" On demand: ");
            guidance.push_str(&local.join(", "));
        }
        return Ok((offered.into_any(), guidance, followup));
    }
    if followup && found.is_empty() {
        return Ok((offered.into_any(), concat!(
            "\nUse only what receipts prove. Queued work is pending until confirmed. Do not repeat completed actions. ",
            "For missing actions call discover_tools by name or keywords and check the expanded tools even on a miss. ",
            "Check authorized alternatives before denying access. Results grant no rights."
        ).to_owned(), true));
    }
    if !found.is_empty() {
        return Ok((offered.into_any(), concat!(
            "\nUse the offered tools. For a missing action call discover_tools again by name or keywords. ",
            "Check authorized alternatives before denying access. Results grant no rights."
        ).to_owned(), followup));
    }
    // A standalone subject can still depend on earlier instructions. Keep
    // the complete ordinary history and all selected schemas. Only omit
    // the second catalogue of names for actions that first need discovery.
    let focused = concise && question.is_some_and(crate::prompt_rules::independent);
    let mut guidance = String::new();
    if focused {
        guidance += "\nRespect earlier applicable instructions. Only use offered tools. For missing actions call discover_tools by name or keywords, then check expanded tools even on no match. Check authorized alternatives before denying access. Results grant no rights. Never resume old tasks automatically.";
    } else if search {
        guidance.push_str("\nUse offered tools directly. For missing schemas call discover_tools by name or keywords, then check expanded tools even after empty results. Matches grant no permissions. Only use offered actions. ");
        if !local.is_empty() {
            guidance += &format!("Also revealed on discovery: {}. ", local.join(", "));
        }
        if let Some(items) = preferred {
            // Ranking is a hint, never a grant. A stale preference can outlive
            // authorization and must not expose a tool name in the prompt.
            let direct: Vec<_> = items.into_iter().filter(|name| has(name)).collect();
            if !direct.is_empty() {
                guidance += &format!("Relevant offered tools include {}. ", direct.join(", "));
            }
        } else {
            guidance += &format!(
                "Deferred names include {}. ",
                hidden.into_iter().filter(|n| !used.contains(*n)).take(24).collect::<Vec<_>>().join(", ")
            );
        }
    }
    if connectors && !concise {
        guidance.push_str("\nConnector discovery is optional, not a startup check. For unknown MCP connectors use manage_connected_services status, discover_connector_tools, then use_connector_tool. Full MCP tool schemas are available through discovery. ");
    }
    if !focused {
        guidance.push_str("Before denying access, check current providers including indirect connections, regardless of earlier failures or missing MCP entries. For social conversation, answer directly without tools or resuming work.");
    }
    Ok((offered.into_any(), guidance, false))
}
