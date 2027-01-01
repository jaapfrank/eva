//! One decision for the latest receipt, after review has fixed the available tools.
use super::*;

const SCHEDULE: &str = "schedule_digital_work";

#[derive(Clone, Copy, PartialEq, Eq)]
pub(crate) enum RecoveryKind {
    None,
    Read,
    Timer,
}

pub(super) enum Recovery<'py> {
    None,
    Action(RecoveryKind, Obj<'py>),
    Question(Obj<'py>),
}

fn rejected_timer(receipt: &Obj<'_>) -> PyResult<bool> {
    if receipt.is_none() || !name(receipt)?.eq("cronjob_manage")? || !status(receipt)?.eq("invalid_input")? {
        return Ok(false);
    }
    let admitted = receipt.getattr("output")?.call_method1("get", ("action_admitted",))?;
    Ok(admitted.is_instance_of::<PyBool>() && !admitted.is_truthy()?)
}

fn recurring(args: &Bound<'_, PyDict>) -> PyResult<bool> {
    Ok(args.call_method1("get", ("trigger_kind", "one_shot"))?.ne("one_shot")?
        || args.call_method1("get", ("cron_expr",))?.is_truthy()?)
}

fn schedule<'py>(turn: &Obj<'py>, receipt: &Obj<'py>, available: &Obj<'py>) -> PyResult<Obj<'py>> {
    let py = turn.py();
    let none = || py.None().into_bound(py);
    if !available.contains(SCHEDULE)?
        || !turn.getattr("audience")?.getattr("kind")?.eq("private_person")?
        || !turn.getattr("project_id")?.is_none()
    {
        return Ok(none());
    }
    let args = receipt.getattr("call")?.getattr("arguments")?.cast_into::<PyDict>()?;
    let prompt = args.call_method1("get", ("prompt",))?;
    let at = args.call_method1("get", ("fire_at",))?;
    if !args.call_method1("get", ("action",))?.eq("add")?
        || !args.call_method1("get", ("execution_mode",))?.eq("agent")?
        || recurring(&args)?
        || !nonempty(&prompt)? || prompt.len()? > 800 || !at.is_instance_of::<PyString>()
    {
        return Ok(none());
    }
    for (key, value) in args.iter() {
        let Ok(key) = key.extract::<&str>() else { return Ok(none()) };
        match key {
            "action" | "name" | "execution_mode" | "prompt" | "fire_at" | "trigger_kind" | "timezone_name" => (),
            "target_member" | "cron_expr" | "match_config" | "message" | "trigger_id" | "max_tokens"
                if !value.is_truthy()? => (),
            _ => return Ok(none()),
        }
    }
    py.import("eva.application.turn_recovery")?.call_method1("_schedule_call", (turn, receipt, prompt, at))
}

#[pyfunction]
pub(crate) fn work_schedule<'py>(turn: &Obj<'py>, receipt: &Obj<'py>, available: &Obj<'py>) -> PyResult<Obj<'py>> {
    if rejected_timer(receipt)? {
        schedule(turn, receipt, available)
    } else {
        Ok(turn.py().None().into_bound(turn.py()))
    }
}

fn question<'py>(receipt: &Obj<'py>, available: &Obj<'py>, rejected: bool) -> PyResult<Obj<'py>> {
    let output = receipt.getattr("output")?;
    let answer = output.call_method1("get", ("answer",))?;
    if rejected && answer.is_instance_of::<PyString>() && (1..=180).contains(&answer.len()?) {
        let conflict = output.call_method1("get", ("time_conflict",))?;
        if conflict.eq("past")? || conflict.eq("quiet")? {
            return Ok(answer);
        }
    }
    let args = receipt.getattr("call")?.getattr("arguments")?.cast_into::<PyDict>()?;
    let set = |key: &str| args.call_method1("get", (key,))?.is_truthy();
    let allowed = available.contains(SCHEDULE)?;
    let message = if set("target_member")? {
        "De werkplanning hoort bij je eigen account. Voor wie is de opdracht bedoeld?"
    } else if recurring(&args)? {
        if allowed {
            "Wanneer moet ik de eerste keer beginnen en met welk vast interval moet ik dit herhalen?"
        } else {
            "Voor deze herhaling is geen digitale opdracht ingepland."
        }
    } else if !allowed {
        "Werk plannen is voor dit gesprek niet beschikbaar. Ik heb geen vervangende herinnering ingesteld."
    } else if !set("prompt")? || !args.call_method1("get", ("execution_mode",))?.eq("agent")? || set("message")? {
        "Wil je op dat moment een herinnering krijgen of moet ik dan iets uitvoeren?"
    } else if set("max_tokens")? || set("match_config")? || set("trigger_id")? {
        "Die extra voorwaarden passen niet in de werkplanning. Ik heb ze niet stilzwijgend weggelaten."
    } else {
        "Welke datum en tijd in de komende dertig dagen bedoel je precies?"
    };
    Ok(PyString::new(receipt.py(), message).into_any())
}

#[pyfunction]
pub(crate) fn timer_question<'py>(receipt: &Obj<'py>, available: &Obj<'py>) -> PyResult<Obj<'py>> {
    question(receipt, available, rejected_timer(receipt)?)
}

impl<'py> Cycle<'py> {
    pub(in super::super) fn rejected_timer(&self) -> PyResult<bool> {
        rejected_timer(&self.completed)
    }

    pub(super) fn recover(&mut self) -> PyResult<Recovery<'py>> {
        let receipt = &self.completed;
        if self.rejected_timer {
            let call = schedule(&self.turn, receipt, &self.names)?;
            return if call.is_none() {
                Ok(Recovery::Question(question(receipt, &self.names, true)?))
            } else {
                Ok(Recovery::Action(RecoveryKind::Timer, call))
            };
        }
        if receipt.is_none() || self.receipts.is_empty()
            || !receipt.is(&self.receipts.get_item(self.receipts.len() - 1)?)
        {
            return Ok(Recovery::None);
        }
        // A bound read is already selected when narrowing the tool list.
        // Recheck the grant and the receipt against the live provider at dispatch.
        if let Some((source, action)) = self.read_candidate.take() {
            if source.is(receipt) && self.names.contains(action.getattr("name")?)? {
                return Ok(Recovery::Action(RecoveryKind::Read, action));
            }
        }
        let reads = self.py.import("eva.application.read_alternative")?;
        let mut call = reads.call_method1("alternative_read", (&self.receipts, &self.names))?;
        if call.is_none() {
            call = reads.call_method1("verification_read", (&self.turn, &self.receipts, &self.names))?;
        }
        Ok(if call.is_none() { Recovery::None } else { Recovery::Action(RecoveryKind::Read, call) })
    }
}
