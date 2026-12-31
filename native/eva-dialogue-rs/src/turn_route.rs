//! A local candidate carries only the current turn's interpretation. Source
//! access and history checks stay after admission and context enrichment.
use super::{authority, numbers, Obj};
use pyo3::prelude::*;

const PUBLIC: &str = "eva.operations.public_computation";

pub(super) enum Route<'p> {
    Ordinary,
    Clarify,
    Immediate(Obj<'p>),
    Deferred {
        question: Obj<'p>,
        facts: Obj<'p>,
        calendar: bool,
        public_only: bool,
    },
}

impl<'p> Route<'p> {
    pub(super) fn select(turn: &Obj<'p>, voice: &Obj<'p>) -> PyResult<Self> {
        let streaming = !voice.is_none();
        let py = turn.py();
        let audience = turn.getattr("audience")?;
        let kind = audience.getattr("kind")?;
        let household = kind.eq("household")?;
        let channel: String = turn.getattr("conversation_id")?.extract()?;
        // A live session supplies its own history. Reuse public computation,
        // never the private room lookup, and preserve task and identity turns.
        let allowed = if streaming {
            channel.starts_with("voice:")
                && turn
                    .getattr("message_id")?
                    .extract::<&str>()?
                    .starts_with(&format!("{channel}:"))
                && kind.eq("private_person")?
                && audience
                    .getattr("principal_id")?
                    .eq(turn.getattr("principal_id")?)?
                && voice.getattr("request_identity")?.is_none()
                && !voice.getattr("active_work")?.is_truthy()?
                && !voice.getattr("known_results")?.is_truthy()?
                && !voice.getattr("literal_speech")?.is_truthy()?
        } else if household {
            channel.starts_with("household:")
                && turn
                    .getattr("principal_id")?
                    .extract::<String>()?
                    .starts_with("household-device:")
        } else {
            kind.eq("private_person")?
                && [
                    "dashboard:",
                    "voice:room:",
                    "household:member:",
                    "household:guest:",
                ]
                .iter()
                .any(|prefix| channel.starts_with(prefix))
        };
        if !allowed {
            return Ok(Self::Ordinary);
        }
        let text = turn.getattr("text")?;
        if (household && text.len()? > 240) || text.contains("\n")? {
            return Ok(Self::Ordinary);
        }
        for field in [
            "media_context",
            "reply_context",
            "project_id",
            "observation_binding",
        ] {
            if !turn.getattr(field)?.is_none() {
                return Ok(Self::Ordinary);
            }
        }
        // A shared speaker may calculate here but cannot read private room data.
        if household {
            return Self::calculate(&text);
        }
        let direct = py.import("eva.application.direct_contact")?;
        // A speaker boundary can leave the subject intact but severs assent.
        // Never expose tools for a bare confirmation with no bound proposal.
        let interrupted = text.contains(direct.getattr("UNBOUND_TURN")?)?;
        if interrupted {
            let frame = direct.call_method1("screen_utterance", (&text,))?;
            if let Some((words, true)) = frame.extract::<Option<(String, bool)>>()? {
                let plain = words
                    .trim()
                    .trim_end_matches(['.', '!', '?', ',', '…', ' ']);
                if matches!(
                    plain.to_lowercase().as_str(),
                    "ja" | "ja graag"
                        | "ja, graag"
                        | "graag"
                        | "ok"
                        | "oké"
                        | "oke"
                        | "akkoord"
                        | "doe maar"
                        | "ja doe maar"
                        | "ja, doe maar"
                        | "doe dat maar"
                ) {
                    return Ok(Self::Clarify);
                }
            }
        }
        let input = direct.call_method1("split_device", (&text,))?.get_item(1)?;
        let question = direct.call_method1("current_utterance", (input,))?;
        if !(1..=240).contains(&question.len()?) {
            return Ok(Self::Ordinary);
        }
        if let route @ Self::Immediate(_) = Self::calculate(&question)? {
            return Ok(route);
        }
        let (answer, facts): (Obj<'p>, Obj<'p>) = py
            .import(PUBLIC)?
            .call_method1("inspect_facts", (&question,))?
            .extract()?;
        if !answer.is_none() {
            return Ok(Self::Immediate(answer));
        }
        let calendar = !interrupted
            && !authority::guest_turn(turn)?
            && audience
                .getattr("principal_id")?
                .eq(turn.getattr("principal_id")?)?;
        Ok(Self::Deferred {
            question,
            facts,
            calendar,
            public_only: streaming,
        })
    }

    fn calculate(question: &Obj<'p>) -> PyResult<Self> {
        let py = question.py();
        match numbers::spoken_numbers(py, question.extract()?)? {
            Some(answer) => Ok(Self::Immediate(answer.into_pyobject(py)?.into_any())),
            None => Ok(Self::Ordinary),
        }
    }

    pub(super) fn inventory(
        &self,
        runtime: &Obj<'p>,
        turn: &Obj<'p>,
        recent: &Obj<'p>,
    ) -> PyResult<Option<Obj<'p>>> {
        let Self::Deferred { question, .. } = self else {
            return Ok(None);
        };
        let channel = turn.getattr("conversation_id")?;
        if !channel.str()?.to_str()?.starts_with("dashboard:")
            || authority::guest_turn(turn)?
            || !turn
                .getattr("audience")?
                .getattr("principal_id")?
                .eq(turn.getattr("principal_id")?)?
            || !turn.getattr("reply_context_sha256")?.is_none()
            || !turn.getattr("media_context_sha256")?.is_none()
        {
            return Ok(None);
        }
        let answer = turn
            .py()
            .import("eva.bootstrap.room_facts")?
            .call_method1("device_answer", (runtime, turn, question, recent))?;
        Ok((!answer.is_none()).then_some(answer))
    }

    pub(super) fn after_history(
        self,
        runtime: &Obj<'p>,
        turn: &Obj<'p>,
        recent: &Obj<'p>,
    ) -> PyResult<Option<Obj<'p>>> {
        let Self::Deferred {
            question,
            facts,
            calendar,
            public_only,
        } = self
        else {
            return Ok(None);
        };
        let py = turn.py();
        // A negative parse has no room source to open. A missing parse (e.g.
        // a one-word request) still needs the ordinary room interpretation.
        if !public_only && (facts.is_none() || facts.getattr("needs_room")?.is_truthy()?) {
            let answer = py
                .import("eva.bootstrap.room_facts")?
                .call_method1("room_answer", (runtime, turn, &question, recent, facts))?;
            if !answer.is_none() {
                return Ok(Some(answer));
            }
        }
        if calendar {
            let answer = py
                .import(PUBLIC)?
                .call_method1("calendar_answer", (question, recent))?;
            if !answer.is_none() {
                return Ok(Some(answer));
            }
        }
        Ok(None)
    }
}
