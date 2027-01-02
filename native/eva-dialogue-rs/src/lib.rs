//! Foreground conversation state machine. Rust owns the order and the early
//! returns. Python owns the context managers and the existing signed adapters.
//! Keep all per-turn state local, including when a model calls back on another
//! thread. Propagate errors to the caller without replaying an admitted turn.
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyTuple};

type Obj<'py> = Bound<'py, PyAny>;
mod assessment_rules;
mod causal;
mod connector_rules;
mod durable_goals;
mod home_state;
mod install_rules;
mod presence_rules;
mod procedure_rules;
mod provider_rules;
mod model_effort;
mod speaker_rules;
mod stage_rules;
mod storage_rules;
mod working_set;
mod jobs;
mod chain;
mod action_validation;
mod plan_validation;
mod family_context;
mod people_memory;
mod recollection;
mod skill_logic;
mod school;
mod somtoday;
mod tool_program;
mod tool_review;
mod public_facts;
mod action_outcome;
mod restricted;
mod component_work;
mod attention;
mod chain_checks;
mod stored_pages;
mod improvement;
mod conversation_rules;
mod dashboard_rules;
mod memory_rules;
mod sensor_rules;
mod dispatch_rules;
mod continuity_rules;
mod initiative_rules;
mod tool_evidence;
mod setup_rules;
mod delegation;
mod journal;
mod home_events;
mod household;
mod messaging;
mod schedule_rules;
mod extensions;
mod person;
mod actions;
mod action_jobs;
mod appliance;
mod artifact_pages;
mod authority;
pub mod policy;
mod boundary;
mod channel;
mod consolidation;
mod context_plan;
mod cycle;
mod deferred_reads;
mod gate;
mod microphone;
mod numbers;
mod preparation;
mod receipt_index;
mod receipt_input;
mod receipt_projection;
mod receipt_render;
mod receipt_slices;
mod retention;
mod rooms;
mod runtime_tasks;
mod scheduling;
mod telegram;
mod timeline;
mod evidence;
mod rejections;
mod related;
mod recovery;
mod skills;
mod discovery;
mod work;
mod work_completion;
mod work_strategy;
mod working_budget;
mod working_context;
mod working_reads;
const CANCEL: &str = "eva.application.cancellation";
const CONVERSATION: &str = "eva.application.conversation";
const INITIATIVE: &str = "eva.application.initiative_execution";
const CONTEXT: &str = "eva.bootstrap.dialogue_runtime";

#[pymodule]
fn eva_dialogue_rs(module: &Bound<'_, PyModule>) -> PyResult<()> {
    jobs::register(module)?;
    chain::register(module)?;
    action_validation::register(module)?;
    plan_validation::register(module)?;
    family_context::register(module)?;
    people_memory::register(module)?;
    recollection::register(module)?;
    skill_logic::register(module)?;
    school::register(module)?;
    somtoday::register(module)?;
    tool_program::register(module)?;
    tool_review::register(module)?;
    public_facts::register(module)?;
    action_outcome::register(module)?;
    restricted::register(module)?;
    component_work::register(module)?;
    attention::register(module)?;
    chain_checks::register(module)?;
    stored_pages::register(module)?;
    improvement::register(module)?;
    assessment_rules::register(module)?;
    connector_rules::register(module)?;
    module.add_function(wrap_pyfunction!(durable_goals::goal_state, module)?)?;
    module.add_function(wrap_pyfunction!(durable_goals::goal_journal, module)?)?;
    home_state::register(module)?;
    install_rules::register(module)?;
    presence_rules::register(module)?;
    module.add_function(wrap_pyfunction!(causal::causal_edges, module)?)?;
    procedure_rules::register(module)?;
    provider_rules::register(module)?;
    module.add_function(wrap_pyfunction!(cycle::timer_question, module)?)?;
    module.add_function(wrap_pyfunction!(cycle::work_schedule, module)?)?;
    module.add_function(wrap_pyfunction!(model_effort::request_effort, module)?)?;
    speaker_rules::register(module)?;
    stage_rules::register(module)?;
    storage_rules::register(module)?;
    working_set::register(module)?;
    conversation_rules::register(module)?;
    dashboard_rules::register(module)?;
    memory_rules::register(module)?;
    sensor_rules::register(module)?;
    dispatch_rules::register(module)?;
    continuity_rules::register(module)?;
    initiative_rules::register(module)?;
    tool_evidence::register(module)?;
    setup_rules::register(module)?;
    delegation::register(module)?;
    journal::register(module)?;
    home_events::register(module)?;
    household::register(module)?;
    messaging::register(module)?;
    schedule_rules::register(module)?;
    extensions::register(module)?;
    retention::register(module)?;
    person::register(module)?;
    actions::register(module)?;
    appliance::register(module)?;
    consolidation::register(module)?;
    authority::register(module)?;
    runtime_tasks::register(module)?;
    scheduling::register(module)?;
    timeline::register(module)?;
    evidence::register(module)?;
    rejections::register(module)?;
    module.add_function(wrap_pyfunction!(related::related_work, module)?)?;
    module.add_function(wrap_pyfunction!(related::stop_related_work, module)?)?;
    recovery::register(module)?;
    skills::register(module)?;
    discovery::register(module)?;
    work::register(module)?;
    work_completion::register(module)?;
    work_strategy::register(module)?;
    rooms::register(module)?;
    microphone::register(module)?;
    module.add_function(wrap_pyfunction!(numbers::spoken_numbers, module)?)?;
    module.add_function(wrap_pyfunction!(numbers::dashboard_number, module)?)?;
    module.add("ROOM_SIGNAL_VERSION", 1)?;
    context_plan::register(module)?;
    module.add("INTERFACE_VERSION", 2)?;
    module.add("CHANNEL_VERSION", 1)?;
    module.add("MODEL_CYCLE_VERSION", 1)?;
    module.add("PREPARATION_VERSION", 1)?;
    module.add("DIRECT_CYCLE_VERSION", 2)?;
    module.add("CONTEXT_SELECTION_VERSION", 1)?;
    module.add("RECEIPT_INDEX_VERSION", 1)?;
    module.add("RECEIPT_RENDER_VERSION", 1)?;
    module.add("RECEIPT_INPUT_VERSION", 1)?;
    module.add("WORKING_CONTEXT_VERSION", 1)?;
    module.add_function(wrap_pyfunction!(
        working_budget::retain_working_reads,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        receipt_input::receipt_navigation,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(receipt_input::receipt_pairs, module)?)?;
    module.add_function(wrap_pyfunction!(
        receipt_input::receipt_phase_input,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(receipt_render::render_receipts, module)?)?;
    module.add_function(wrap_pyfunction!(receipt_render::referenced_calls, module)?)?;
    module.add_function(wrap_pyfunction!(
        receipt_projection::receipt_projection,
        module
    )?)?;
    module.add_class::<receipt_index::ReceiptIndex>()?;
    module.add_function(wrap_pyfunction!(receipt_slices::literal_view, module)?)?;
    module.add_function(wrap_pyfunction!(
        receipt_slices::receipt_slice_candidates,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(working_reads::rank_working_reads, module)?)?;
    module.add_function(wrap_pyfunction!(preparation::prepare_conversation, module)?)?;
    module.add_function(wrap_pyfunction!(
        preparation::memory::recall_conversation,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(channel::build_shared_room_turn, module)?)?;
    module.add_function(wrap_pyfunction!(channel::shared_room_turn, module)?)?;
    module.add_function(wrap_pyfunction!(channel::dashboard_turn, module)?)?;
    module.add_function(wrap_pyfunction!(
        channel::dashboard_stop_conversation,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(
        channel::dashboard_erase_conversation_message,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(channel::request_turn_stop, module)?)?;
    module.add_function(wrap_pyfunction!(
        telegram::respond_telegram_delegated_work,
        module
    )?)?;
    module.add_function(wrap_pyfunction!(retention::after_response, module)?)?;
    module.add_function(wrap_pyfunction!(boundary::admit_turn_audience, module)?)?;
    module.add_function(wrap_pyfunction!(boundary::admit_voice_turn, module)?)?;
    module.add_function(wrap_pyfunction!(boundary::respond, module)?)?;
    module.add_function(wrap_pyfunction!(respond_admitted, module)?)?;
    Ok(())
}

#[pyfunction]
fn respond_admitted<'py>(
    py: Python<'py>,
    runtime: &Obj<'py>,
    turn: &Obj<'py>,
    recent_messages: &Obj<'py>,
) -> PyResult<Obj<'py>> {
    py.import(INITIATIVE)?
        .call_method1("require_initiative_context", (turn,))?;
    py.import(CANCEL)?.call_method0("check_cancellation")?;
    runtime.call_method1("admit_turn_audience", (turn,))?;
    let journal = runtime.call_method1("_journal", (turn,))?;
    let scope = journal.call_method1("execution", (turn,))?;
    py.import(CONTEXT)?.call_method1(
        "inside",
        (
            scope,
            wrap_pyfunction!(execute, py)?,
            runtime,
            turn,
            recent_messages,
            journal,
        ),
    )
}

// A Python partial makes the callback's references visible to cyclic GC.
// The one-element list belongs to this turn alone. Save usage even if the
// authority check immediately afterwards raises a stop.
#[pyfunction]
fn checkpoint(
    py: Python<'_>,
    runtime: &Obj<'_>,
    journal: &Obj<'_>,
    latest: &Bound<'_, PyList>,
    current: &Obj<'_>,
    usage: &Obj<'_>,
) -> PyResult<()> {
    let conversation = py.import(CONVERSATION)?;
    if usage.is_instance(&conversation.getattr("ConversationModelUsage")?)? {
        latest.set_item(0, usage)?;
    }
    py.import(CANCEL)?.call_method0("check_cancellation")?;
    py.import(INITIATIVE)?
        .call_method1("require_initiative_context", (current,))?;
    runtime.call_method1("admit_turn_audience", (current,))?;
    journal.call_method1("ensure_running", (current,))?;
    Ok(())
}

#[pyfunction]
fn execute<'py>(
    py: Python<'py>,
    runtime: &Obj<'py>,
    turn: &Obj<'py>,
    incoming: &Obj<'py>,
    journal: &Obj<'py>,
) -> PyResult<Obj<'py>> {
    let conversation = py.import(CONVERSATION)?;
    py.import(CANCEL)?.call_method0("check_cancellation")?;
    let postgres = py
        .import("eva.adapters.postgres.conversation_journal")?
        .getattr("PostgresConversationJournal")?;
    let replay = if journal.get_type().is(&postgres) {
        journal.call_method1("admit_or_replay", (turn,))?
    } else {
        journal.call_method1("admit", (turn,))?;
        journal.call_method1("committed_reply", (turn,))?
    };
    if !replay.is_none() {
        return Ok(replay);
    }
    let voice = py
        .import("eva.application.voice_context")?
        .call_method0("current_voice_context")?;
    if voice.is_none() {
        let stopped = py
            .import("eva.bootstrap.conversation_stop")?
            .call_method1("stop_command", (runtime, journal, turn))?;
        if !stopped.is_none() {
            return Ok(stopped);
        }
    }

    let initial = conversation
        .getattr("ConversationModelUsage")?
        .call_method0("unmeasured")?;
    let latest = PyList::new(py, [&initial])?;
    let check = py.import("functools")?.call_method1(
        "partial",
        (wrap_pyfunction!(checkpoint, py)?, runtime, journal, &latest),
    )?;
    let candidate = match run_turn(runtime, turn, incoming, journal, &voice, &check) {
        Ok(reply) => reply,
        Err(err) => {
            let error = err.value(py);
            let (provider, text, usage) = if error
                .is_instance(&conversation.getattr("ConversationExecutionLimitReached")?)?
            {
                ("runtime:conversation-limit",
                 "Deze opdracht is nog niet af. Ik heb de ingestelde uitvoergrens bereikt en start daarom geen nieuwe stappen.",
                 journal.call_method1("model_usage", (turn,))?)
            } else if error.is_instance(&conversation.getattr("ConversationStopped")?)?
                || error.is_instance(&py.import(CANCEL)?.getattr("WorkInterrupted")?)?
            {
                let durable = journal.call_method1("model_usage", (turn,))?;
                let usage = if durable.getattr("measurement")?.eq("unmeasured")? {
                    latest.get_item(0)?
                } else {
                    durable
                };
                ("runtime:conversation-stop",
                 "Ik start geen verdere stappen voor deze opdracht. Een stap die al in behandeling is, kan nog afronden.",
                 usage)
            } else {
                return Err(err);
            };
            conversation.getattr("GroundedReply")?.call1((
                turn.getattr("conversation_id")?,
                turn.getattr("message_id")?,
                text,
                PyTuple::empty(py),
                turn.getattr("occurred_at")?,
                provider,
                usage,
            ))?
        }
    };
    // A failed final commit is never translated into a second attempt.
    journal.call_method1("commit_reply", (turn, candidate))
}

fn run_turn<'py>(
    runtime: &Obj<'py>,
    turn: &Obj<'py>,
    incoming: &Obj<'py>,
    journal: &Obj<'py>,
    voice: &Obj<'py>,
    check: &Obj<'py>,
) -> PyResult<Obj<'py>> {
    let py = turn.py();
    let local_reply = |source: &str, answer: Obj<'py>| -> PyResult<Option<Obj<'py>>> {
        // Recovery can revisit a turn after an upgrade or a change in context.
        // Never replace an earlier model attempt with a zero-cost answer.
        let prior = journal.call_method1("model_usage", (turn,))?;
        if !prior.getattr("measurement")?.eq("unmeasured")? {
            return Ok(None);
        }
        let conversation = py.import(CONVERSATION)?;
        let usage = conversation.getattr("ConversationModelUsage")?.call1(("measured", 0, 0, 0, 0))?;
        check.call1((turn, &usage))?;
        conversation.getattr("GroundedReply")?.call1((
            turn.getattr("conversation_id")?, turn.getattr("message_id")?, answer,
            PyTuple::empty(py), turn.getattr("occurred_at")?, source, usage,
        )).map(Some)
    };
    let public_reply = |answer| local_reply("core:public-computation", answer);
    let mut room_question = None;
    if voice.is_none() && permits_computation(turn)? {
        let text = turn.getattr("text")?;
        if turn.getattr("conversation_id")?.extract::<String>()?.starts_with("dashboard:") {
            let answer = py.import("eva.bootstrap.delegated_work_commands")?
                .call_method1("wall_task_reply", (runtime, turn, authority::private_text(turn)?))?;
            if !answer.is_none() {
                if let Some(reply) = local_reply("core:private-task", answer)? { return Ok(reply); }
            }
        }
        if turn.getattr("audience")?.getattr("kind")?.eq("household")? {
            // An admitted shared speaker can calculate, never read private room data here.
            if let Some(answer) = numbers::spoken_numbers(py, text.extract()?)? {
                if let Some(reply) = public_reply(answer.into_pyobject(py)?.into_any())? { return Ok(reply); }
            }
        } else {
            let direct = py.import("eva.application.direct_contact")?;
            let verified = !text.contains(direct.getattr("UNBOUND_TURN")?)?
                && !authority::guest_turn(turn)?
                && turn.getattr("audience")?.getattr("principal_id")?.eq(turn.getattr("principal_id")?)?;
            let utterance = if verified {
                direct.call_method1("routing_text", (&text,))?
            } else {
                direct.call_method1("current_utterance", (&text,))?
            };
            let (answer, plan): (Obj<'py>, Obj<'py>) = py
                .import("eva.operations.public_computation")?
                .call_method1("classify_public", (&utterance,))?
                .extract()?;
            if answer.is_truthy()? {
                if let Some(reply) = public_reply(answer)? { return Ok(reply); }
            } else if utterance.len()? <= 240 || direct.call_method1("screen_frame", (&text,))?.is_truthy()? {
                room_question = Some((utterance, verified, plan));
            }
        }
    }
    if let Some((source, answer)) = household::resident_answer(runtime, turn, voice)? {
        if let Some(reply) = local_reply(source, answer.into_pyobject(py)?.into_any())? {
            return Ok(reply);
        }
    }
    let mut recent = if voice.is_none() {
        merge_history(turn, incoming, journal)?
    } else {
        voice.getattr("recent")?
    };
    for (module, enrich) in [
        (
            "eva.bootstrap.private_continuity",
            "with_private_continuity",
        ),
        ("eva.bootstrap.family_life", "with_family_context"),
        (
            "eva.bootstrap.household_continuity",
            "with_household_continuity",
        ),
    ] {
        recent = py
            .import(module)?
            .call_method1(enrich, (runtime, turn, recent))?;
    }

    // Reuse the already authorized timeline. A standing instruction or an
    // open question still requires ordinary conversation, even for dates.
    if let Some((question, calendar, plan)) = room_question {
        let facts = py.import("eva.bootstrap.room_facts")?;
        let answer = facts.call_method1("room_answer", (runtime, turn, &question, &recent, plan, true))?;
        let answer = if answer.is_none() && calendar {
            py.import("eva.operations.public_computation")?
                .call_method1("calendar_answer", (&question, &recent))?
        } else {
            answer
        };
        if !answer.is_none() {
            // A measurement is local, but still requires the speaker recheck.
            let source = if answer.is_instance(&facts.getattr("RoomUnavailable")?)? {
                "core:room-unavailable"
            } else if answer.is_instance(&facts.getattr("RoomMeasurement")?)? {
                "core:room-measurement"
            } else {
                "core:public-computation"
            };
            if let Some(reply) = local_reply(source, answer)? { return Ok(reply); }
        }
    }
    let scope = py
        .import("eva.bootstrap.codex_work")?
        .call_method1("codex_scope", (turn,))?;
    let candidate = py.import(CONTEXT)?.call_method1(
        "inside",
        (
            scope,
            wrap_pyfunction!(ask, py)?,
            runtime,
            turn,
            recent,
            check,
            journal,
        ),
    )?;
    check.call1((turn, candidate.getattr("model_usage")?))?;
    Ok(candidate)
}

#[pyfunction]
fn ask<'py>(
    py: Python<'py>,
    runtime: &Obj<'py>,
    turn: &Obj<'py>,
    recent: &Obj<'py>,
    check: &Obj<'py>,
    journal: &Obj<'py>,
) -> PyResult<Obj<'py>> {
    let kwargs = PyDict::new(py);
    kwargs.set_item("before_step", check)?;
    kwargs.set_item("model_journal", journal)?;
    runtime
        .getattr("_conversation")?
        .call_method("respond", (turn, recent), Some(&kwargs))
}

fn permits_computation(turn: &Obj<'_>) -> PyResult<bool> {
    let channel: String = turn.getattr("conversation_id")?.extract()?;
    let kind = turn.getattr("audience")?.getattr("kind")?;
    let allowed = if kind.eq("household")? {
        channel.starts_with("household:")
            && turn.getattr("principal_id")?.extract::<String>()?.starts_with("household-device:")
            && turn.getattr("text")?.len()? <= 240
    } else {
        kind.eq("private_person")?
            && ["dashboard:", "voice:room:", "household:member:", "household:guest:"]
                .iter()
                .any(|prefix| channel.starts_with(prefix))
    };
    if !allowed || turn.getattr("text")?.contains("\n")? {
        return Ok(false);
    }
    for field in [
        "media_context",
        "reply_context",
        "project_id",
        "observation_binding",
    ] {
        if !turn.getattr(field)?.is_none() {
            return Ok(false);
        }
    }
    Ok(true)
}

fn merge_history<'py>(
    turn: &Obj<'py>,
    incoming: &Obj<'py>,
    journal: &Obj<'py>,
) -> PyResult<Obj<'py>> {
    let py = turn.py();
    let kwargs = PyDict::new(py);
    kwargs.set_item("exclude_message_id", turn.getattr("message_id")?)?;
    let history = journal.call_method("recent", (turn,), Some(&kwargs))?;
    let merged = PyList::empty(py);
    if incoming.is_truthy()?
        && turn
            .getattr("conversation_id")?
            .call_method1("startswith", ("telegram:",))?
            .is_truthy()?
        && turn
            .getattr("audience")?
            .getattr("kind")?
            .eq("private_person")?
    {
        // Stable ordering on equal timestamps: the journal comes first.
        merged.call_method1("extend", (&history,))?;
        merged.call_method1("extend", (incoming,))?;
        let key = py
            .import("operator")?
            .call_method1("attrgetter", ("occurred_at",))?;
        let sort = PyDict::new(py);
        sort.set_item("key", key)?;
        merged.call_method("sort", (), Some(&sort))?;
    } else {
        merged.call_method1("extend", (incoming,))?;
        merged.call_method1("extend", (&history,))?;
    }
    let count = merged.len();
    Ok(merged
        .get_slice(count.saturating_sub(12), count)
        .to_tuple()
        .into_any())
}

fn valid_sha256(s: &str) -> bool {
    s.len() == 64 && s.bytes().all(|c| matches!(c, b'0'..=b'9' | b'a'..=b'f'))
}
