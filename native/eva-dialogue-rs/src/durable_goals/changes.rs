//! Decide what may be appended, without reading or mutating the timeline.
//! A replay returns its disposition and no write. The host checks revision
//! against the length of this exact event sequence before applying a change.
use super::*;

type Decision<'p> = PyResult<(&'static str, Option<Dict<'p>>)>;
fn replay<'p>(result: &'static str) -> Decision<'p> {
    Ok((result, None))
}

fn valid_digest(value: &Obj<'_>) -> PyResult<()> {
    let valid = value
        .extract::<&str>()
        .is_ok_and(|s| s.len() == 64 && s.bytes().all(|c| c.is_ascii_digit() || matches!(c, b'a'..=b'f')));
    need(value.py(), valid, "document plan digest is invalid")
}
fn binding<'p>(history: &History<'p>, goal: &Obj<'p>) -> PyResult<Option<(Obj<'p>, Obj<'p>)>> {
    let Some(value) = history.payload("GOAL_DOCUMENT_PLAN_BOUND")? else {
        return Ok(None);
    };
    let py = goal.py();
    need(
        py,
        value.len()? == 3
            && value.contains("goal_sha256")?
            && value.contains("plan_sha256")?
            && value.contains("authority_configuration_sha256")?,
        "document plan binding is malformed",
    )?;
    need(py, get(&value, "goal_sha256")?.eq(goal.getattr("sha256")?)?, "document plan goal binding differs")?;
    let plan = get(&value, "plan_sha256")?;
    let config = get(&value, "authority_configuration_sha256")?;
    valid_digest(&plan)?;
    valid_digest(&config)?;
    Ok(Some((plan, config)))
}
#[pyfunction]
pub(super) fn goal_binding<'p>(goal: &Obj<'p>, events: &Obj<'p>) -> PyResult<Option<(Obj<'p>, Obj<'p>)>> {
    binding(&History::new(events)?, goal)
}

fn key<'p>(
    kind: &str,
    goal: &Obj<'p>,
    hash: &Obj<'p>,
    artifact: &Obj<'p>,
    previous: Option<&Obj<'p>>,
) -> PyResult<String> {
    let d = PyDict::new(goal.py());
    d.set_item("goal_sha256", hash)?;
    match kind {
        "effect" => attrs(&d, goal, &["goal_id"])?,
        "followup" => {
            let value = match previous {
                Some(hash) => hash.clone(),
                None => digest(&artifact.call_method0("to_payload")?)?,
            };
            d.set_item("previous_artifact_sha256", value)?;
        }
        "delivery" => {
            d.set_item("artifact_sha256", artifact.getattr("content_sha256")?)?;
            d.set_item("recipient", goal.getattr("delivery_recipient")?)?;
        }
        _ => return fail(goal.py(), "unknown goal key"),
    }
    Ok(format!("goal-{kind}:{}", digest(&d)?))
}
#[pyfunction]
pub(super) fn goal_key<'p>(kind: &str, goal: &Obj<'p>, artifact: &Obj<'p>) -> PyResult<String> {
    key(kind, goal, &goal.getattr("sha256")?, artifact, None)
}
fn now<'p>(obj: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = obj.py();
    let kw = PyDict::new(py);
    kw.set_item("microsecond", 0)?;
    py.import("eva.adapters.postgres.durable_goals")?
        .getattr("datetime")?
        .call_method1("now", (obj.getattr("created_at")?.getattr("tzinfo")?,))?
        .call_method("replace", (), Some(&kw))
}

impl<'p> History<'p> {
    fn active(&self, py: Python<'p>) -> PyResult<()> {
        need(py, self.terminal.is_none(), "terminal durable goal cannot advance")
    }
    fn recorded(&self, event: &str, d: &Dict<'p>, msg: &str) -> PyResult<bool> {
        let Some(old) = self.payload(event)? else {
            return Ok(false);
        };
        need(d.py(), old.eq(d)?, msg)?;
        Ok(true)
    }
    fn append(
        &self,
        d: &Dict<'p>,
        event: &str,
        phase: &str,
        status: &str,
        at: &Obj<'p>,
        suffix: &str,
        result: &'static str,
    ) -> Decision<'p> {
        self.active(d.py())?;
        let kw = PyDict::new(d.py());
        kw.set_item("event_type", event)?;
        kw.set_item("phase", phase)?;
        kw.set_item("status", status)?;
        kw.set_item("occurred_at", at)?;
        kw.set_item("suffix", suffix)?;
        kw.set_item("data", d)?;
        Ok((result, Some(kw)))
    }
    fn terminal_write(
        &self,
        d: &Dict<'p>,
        event: &str,
        phase: &str,
        status: &str,
        at: &Obj<'p>,
        msg: &str,
    ) -> Decision<'p> {
        if let Some(previous) = &self.terminal {
            need(d.py(), previous.getattr("event_type")?.eq(event)? && data(previous)?.eq(d)?, msg)?;
            return replay(match phase {
                "cancelled" => "already_cancelled",
                "needs_help" => "already_needs_help",
                _ => "already_recorded",
            });
        }
        if phase == "cancelled" {
            return self.append(d, event, "goal_cancelled", status, at, "cancelled", "cancelled");
        }
        if phase == "needs_help" {
            return self.append(d, event, "goal_needs_help", status, at, "needs-help", "needs_help");
        }
        self.append(d, event, &format!("goal_{phase}"), status, &now(at)?, &phase.replace('_', "-"), "recorded")
    }
}

#[pyfunction]
pub(super) fn goal_change<'p>(
    goal: &Obj<'p>,
    events: &Obj<'p>,
    op: &str,
    arg: &Obj<'p>,
    aux: &Obj<'p>,
    reason: &Obj<'p>,
) -> Decision<'p> {
    let py = goal.py();
    let history = History::new(events)?;
    if op == "recovery" {
        history.active(py)?;
        return replay("retryable_failure");
    }
    let d = PyDict::new(py);
    let hash = goal.getattr("sha256")?;
    d.set_item("goal_sha256", &hash)?;
    let follow = goal.getattr("followup_instruction")?;
    let wake = goal.getattr("wake")?;
    let required_evidence = || -> PyResult<Obj<'p>> {
        match history.evidence()? {
            Some(e) => Ok(e),
            None => fail(py, "durable goal evidence is missing"),
        }
    };
    let required_artifact = |second: bool| -> PyResult<Obj<'p>> {
        match history.artifact(second)? {
            Some(a) => Ok(a),
            None => fail(py, "durable goal artifact is missing"),
        }
    };
    match op {
        "bind" => {
            valid_digest(arg)?;
            valid_digest(aux)?;
            need(py, !follow.is_none(), "document plan requires a two-step goal")?;
            if let Some((plan, config)) = binding(&history, goal)? {
                need(py, plan.eq(arg)? && config.eq(aux)?, "document plan binding differs")?;
                return replay("already_bound");
            }
            history.active(py)?;
            need(
                py,
                !history.latest.contains_key("GOAL_EFFECT_PREPARED"),
                "document plan must precede effect preparation",
            )?;
            d.set_item("plan_sha256", arg)?;
            d.set_item("authority_configuration_sha256", aux)?;
            history.append(
                &d,
                "GOAL_DOCUMENT_PLAN_BOUND",
                "goal_document_bound",
                "active",
                &goal.getattr("created_at")?,
                "document-plan-bound",
                "bound",
            )
        }
        "schedule" => {
            d.set_item("wake", wake.call_method0("to_payload")?)?;
            if history.recorded("GOAL_WAKE_SCHEDULED", &d, "durable wake condition differs")? {
                return replay("already_scheduled");
            }
            history.append(
                &d,
                "GOAL_WAKE_SCHEDULED",
                "goal_waiting",
                "active",
                &goal.getattr("created_at")?,
                "wake-scheduled",
                "scheduled",
            )
        }
        "wake" => {
            need(py, history.latest.contains_key("GOAL_WAKE_SCHEDULED"), "durable wake was not scheduled")?;
            history.active(py)?;
            need(
                py,
                arg.getattr("provider")?.eq(wake.getattr("provider")?)?
                    && arg.getattr("resource")?.eq(wake.getattr("resource")?)?,
                "goal evidence crossed its wake scope",
            )?;
            let payload = arg.call_method0("to_payload")?;
            let fingerprint = digest(&payload)?;
            d.set_item("condition_matched", matches_wake(&wake, arg)?)?;
            d.set_item("evidence", payload)?;
            d.set_item("evidence_sha256", &fingerprint)?;
            let mut seen = false;
            for ev in events.try_iter()? {
                let ev = ev?;
                if ev.getattr("event_type")?.ne("GOAL_EVIDENCE_READ")? {
                    continue;
                }
                let old = data(&ev)?;
                if get(&old, "evidence_sha256")?.eq(&fingerprint)? {
                    need(py, !seen && old.eq(&d)?, "durable wake evidence differs")?;
                    seen = true;
                }
            }
            if seen {
                return replay("already_recorded");
            }
            let suffix = format!("evidence-{}", &fingerprint.extract::<&str>()?[..16]);
            history.append(
                &d,
                "GOAL_EVIDENCE_READ",
                "goal_evidence_read",
                "active",
                &arg.getattr("observed_at")?,
                &suffix,
                "recorded",
            )
        }
        "pivot" => {
            need(py, arg.eq(goal.getattr("pivot_instruction")?)?, "durable goal pivot is outside plan")?;
            d.set_item("selected_instruction", arg)?;
            if history.recorded("GOAL_PLAN_PIVOTED", &d, "durable goal pivot differs")? {
                return replay("already_pivoted");
            }
            history.active(py)?;
            history.append(
                &d,
                "GOAL_PLAN_PIVOTED",
                "goal_pivoted",
                "active",
                &required_evidence()?.getattr("observed_at")?,
                "pivoted",
                "pivoted",
            )
        }
        "prepare_effect" => {
            if history.latest.contains_key("GOAL_EFFECT_COMPLETED") {
                return replay("already_completed");
            }
            let evidence = required_evidence()?;
            need(py, matches_wake(&wake, &evidence)?, "durable goal wake condition is not satisfied")?;
            let selected = history.instruction(goal, "durable goal pivot differs")?;
            need(py, arg.eq(&selected)?, "durable goal selected instruction differs")?;
            d.set_item("evidence_sha256", evidence.getattr("sha256")?)?;
            d.set_item("idempotency_key", key("effect", goal, &hash, arg, None)?)?;
            d.set_item("selected_instruction", selected)?;
            if history.recorded("GOAL_EFFECT_PREPARED", &d, "durable goal effect preparation differs")? {
                return replay("already_prepared");
            }
            history.append(
                &d,
                "GOAL_EFFECT_PREPARED",
                "goal_effect_prepared",
                "active",
                &evidence.getattr("observed_at")?,
                "effect-prepared",
                "prepared",
            )
        }
        "effect" | "followup" => {
            let completed = format!("GOAL_{}_COMPLETED", op.to_ascii_uppercase());
            let payload = arg.call_method0("to_payload")?;
            d.set_item("artifact_sha256", payload.get_item("content_sha256")?)?;
            d.set_item("artifact", payload)?;
            let msg = if op == "effect" {
                "durable goal artifact differs"
            } else {
                "durable goal followup artifact differs"
            };
            if history.recorded(&completed, &d, msg)? {
                return replay("already_recorded");
            }
            if op == "followup" {
                history.active(py)?;
            }
            need(
                py,
                history.latest.contains_key(&format!("GOAL_{}_PREPARED", op.to_ascii_uppercase())),
                &format!("durable goal {op} was not prepared"),
            )?;
            history.append(
                &d,
                &completed,
                &format!("goal_{op}_completed"),
                "active",
                &arg.getattr("created_at")?,
                &format!("{op}-completed"),
                "recorded",
            )
        }
        "prepare_followup" => {
            history.active(py)?;
            need(py, !follow.is_none(), "durable goal has no followup")?;
            let previous = required_artifact(false)?;
            let prior = digest(&previous.call_method0("to_payload")?)?;
            d.set_item("previous_artifact_sha256", &prior)?;
            d.set_item("selected_instruction", follow)?;
            d.set_item("idempotency_key", key("followup", goal, &hash, &previous, Some(&prior))?)?;
            if history.recorded("GOAL_FOLLOWUP_PREPARED", &d, "durable goal followup preparation differs")? {
                return replay("already_prepared");
            }
            history.append(
                &d,
                "GOAL_FOLLOWUP_PREPARED",
                "goal_followup_prepared",
                "active",
                &previous.getattr("created_at")?,
                "followup-prepared",
                "prepared",
            )
        }
        "reserve" => {
            history.active(py)?;
            need(py, !follow.is_none(), "dispatch accounting requires a two-step goal")?;
            let second = arg.is_truthy()?;
            let step = if second { "FOLLOWUP" } else { "EFFECT" };
            let msg = "durable goal dispatch is outside prepared step";
            let Some(prepared) = history.payload(&format!("GOAL_{step}_PREPARED"))? else {
                return fail(py, msg);
            };
            need(py, !history.latest.contains_key(&format!("GOAL_{step}_COMPLETED")), msg)?;
            d.set_item("step", if second { 2 } else { 1 })?;
            d.set_item("idempotency_key", prepared.get_item("idempotency_key")?)?;
            history.append(
                &d,
                "GOAL_EFFECT_DISPATCH_RESERVED",
                "goal_effect_dispatch",
                "active",
                &now(goal)?,
                &format!("dispatch-{}", history.reservations + 1),
                "reserved",
            )
        }
        "prepare_delivery" | "delivery" => {
            let prepare = op == "prepare_delivery";
            if prepare && history.latest.contains_key("GOAL_COMPLETED") {
                return replay("already_completed");
            }
            let accepted = aux.eq("accepted")?;
            if !prepare {
                need(py, accepted || aux.eq("rejected")?, "durable goal delivery status is invalid")?;
                need(
                    py,
                    if accepted { reason.is_none() } else { reason.is_truthy()? && reason.len()? <= 240 },
                    "durable goal delivery reason is invalid",
                )?;
            }
            let artifact = required_artifact(!follow.is_none())?;
            d.set_item("artifact_sha256", arg.getattr("content_sha256")?)?;
            d.set_item("recipient", goal.getattr("delivery_recipient")?)?;
            if prepare {
                need(py, artifact.eq(arg)?, "durable goal delivery artifact differs")?;
                d.set_item("idempotency_key", key("delivery", goal, &hash, arg, None)?)?;
                if history.recorded("GOAL_DELIVERY_PREPARED", &d, "durable goal delivery preparation differs")? {
                    return replay("already_prepared");
                }
                return history.append(
                    &d,
                    "GOAL_DELIVERY_PREPARED",
                    "goal_delivery_prepared",
                    "active",
                    &arg.getattr("created_at")?,
                    "delivery-prepared",
                    "prepared",
                );
            }
            need(
                py,
                artifact.eq(arg)? && history.latest.contains_key("GOAL_DELIVERY_PREPARED"),
                "durable goal delivery was not prepared",
            )?;
            d.set_item("reason", reason)?;
            d.set_item("status", aux)?;
            let (event, phase, status) = if accepted {
                ("GOAL_COMPLETED", "completed", "completed")
            } else {
                ("GOAL_DELIVERY_FAILED", "delivery_failed", "failed")
            };
            history.terminal_write(&d, event, phase, status, arg, "durable goal terminal state differs")
        }
        "cancel" => {
            d.set_item("reason", arg)?;
            if history.terminal.is_none()
                && follow.is_none()
                && history.latest.contains_key("GOAL_EFFECT_COMPLETED")
            {
                return fail(py, "completed goal effect cannot be cancelled");
            }
            history.terminal_write(
                &d,
                "GOAL_CANCELLED",
                "cancelled",
                "completed",
                aux,
                "terminal durable goal cannot be cancelled",
            )
        }
        "help" => {
            d.set_item("blocker_owner", format!("{}:{}", wake.getattr("provider")?, wake.getattr("resource")?))?;
            d.set_item("reason", arg)?;
            d.set_item("wake", wake.call_method0("to_payload")?)?;
            history.terminal_write(
                &d,
                "GOAL_NEEDS_HELP",
                "needs_help",
                "needs_help",
                aux,
                "durable goal already reached a terminal state",
            )
        }
        _ => fail(py, "unknown durable goal transition"),
    }
}
