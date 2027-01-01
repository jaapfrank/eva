//! Dispatch one validated effect and determine whether its durable receipt
//! permits a reply, an authorized continuation, or a pre-admission repair.
use super::*;

impl<'py> Cycle<'py> {
    fn slot(&self) -> PyResult<usize> {
        let mut slot = 0;
        let voice = [
            self.voice_api.getattr("STOP_VOICE_WORK")?,
            self.voice_api.getattr("SPEAK_AND_CONTINUE")?,
            self.voice_api.getattr("VERIFY_VOICE")?,
        ];
        for receipt in self.receipts.iter() {
            let key = name(&receipt)?;
            if !key.eq(&voice[0])? && !key.eq(&voice[1])? && !key.eq(&voice[2])? {
                slot += 1;
            }
        }
        Ok(slot)
    }
    fn execute(&self, call: &Obj<'py>, slot: usize, alternative: RecoveryKind) -> PyResult<Obj<'py>> {
        if slot == 0 {
            // Voice events may interrupt the turn after model selection.
            self.py.import(CANCEL)?.call_method0("check_cancellation")?;
            let receipt = self.actions.call_method1("execute", (&self.turn, call))?;
            return self
                .api
                .call_method1("_first_action_receipt", (call, receipt));
        }
        let step = self.optional("execute_step")?;
        if !step.is_callable() {
            return self.conflict("conversation continuation is unavailable");
        }
        if alternative == RecoveryKind::Read {
            // The route already selected this read. Recheck only at the dispatch boundary,
            // after callbacks that may revoke the source or its alternative.
            if self.receipts.is_empty()
                || !self.completed.is(&self.receipts.get_item(self.receipts.len() - 1)?)
            {
                return self.conflict("read alternative lost its source receipt");
            }
            self.py
                .import("eva.application.read_alternative")?
                .call_method1(
                    "recheck_alternative",
                    (&self.actions, &self.turn, &self.receipts, call),
                )?;
        }
        let args = PyDict::new(self.py);
        args.set_item("step_index", slot)?;
        self.py.import(CANCEL)?.call_method0("check_cancellation")?;
        let result = step.call((&self.turn, call), Some(&args))?;
        if !result.is_instance(&self.api.getattr("ConversationActionReceipt")?)?
            || !result.getattr("call")?.eq(call)?
        {
            return self.conflict("conversation step returned another call");
        }
        Ok(result)
    }
    fn clarification(&mut self, err: PyErr, call: &Obj<'py>, generated: &Obj<'py>) -> Step<'py> {
        let reason = err.value(self.py);
        if !reason.is_instance(&self.api.getattr("ConversationClarificationRequired")?)? {
            return Err(err);
        }
        let read = reason.is_instance(&self.api.getattr("ConversationReadAlreadyFailed")?)?;
        let rejected = reason.is_instance(&self.api.getattr("ConversationActionInputRejected")?)?;
        if !self.repaired && (read || rejected) {
            self.repaired = true;
            let out = PyDict::new(self.py);
            out.set_item("action_admitted", false)?;
            if read {
                out.set_item("status", "read_already_failed")?;
                out.set_item("instruction", reason.getattr("instruction")?)?;
            } else {
                self.prompt = reason.getattr("prompt")?;
                out.set_item("status", "invalid_input")?;
                out.set_item("reason", &self.prompt)?;
                out.set_item(
                    "invalid_fields",
                    self.py
                        .import("builtins")?
                        .call_method1("list", (reason.getattr("fields")?,))?,
                )?;
                out.set_item("instruction",format!("Call {} again right now with corrected arguments matching reason and its schema. Do not reply with plain text. This step did not start. Do not repeat earlier effects.",call.getattr("name")?.str()?))?;
            }
            self.completed = self
                .api
                .call_method1("ConversationActionReceipt", (call, out))?;
            return Ok(None);
        }
        let mut text = reason.getattr("prompt")?;
        if rejected {
            text = self.api.call_method1(
                "_human_input_rejection_text",
                (call, reason.getattr("fields")?, text, &self.receipts),
            )?;
        }
        self.ports
            .call_method1("emit", (text, generated.getattr("provider")?, &self.memory))
            .map(Some)
    }

    fn event(&self, key: &Obj<'py>, finished: bool) -> PyResult<()> {
        if !self.voice.is_none() {
            let event = PyDict::new(self.py);
            event.set_item("name", key)?;
            event.set_item(
                "type",
                if finished {
                    "action_finished"
                } else {
                    "action_started"
                },
            )?;
            if finished {
                event.set_item(
                    "status",
                    self.completed
                        .getattr("output")?
                        .call_method1("get", ("status", "unknown"))?,
                )?;
            }
            self.voice.call_method1("event", (event,))?;
        }
        Ok(())
    }

    fn record(&self, slot: usize, start: f64) -> PyResult<()> {
        let now = self.api.call_method0("monotonic")?.extract::<f64>()?;
        let args = PyDict::new(self.py);
        args.set_item(
            "phase_index",
            self.ports.getattr("timings")?.len()?.saturating_sub(1),
        )?;
        self.api.getattr("action_timing")?.call_method(
            "completed",
            (
                self.api.getattr("_INITIAL_MEMORY_TIMING_LOG")?,
                &self.turn,
                &self.completed,
                slot + 1,
                ((now - start) * 1000.0).round_ties_even() as u64,
            ),
            Some(&args),
        )?;
        Ok(())
    }

    pub(super) fn effect(&mut self, attempt: Attempt<'py>, call: &Obj<'py>) -> Step<'py> {
        let key = call.getattr("name")?;
        if self.actions.is_none() || !self.names.contains(&key)? {
            return Err(PyRuntimeError::new_err(
                "conversation model requested an unavailable action",
            ));
        }
        if !self
            .review
            .call_method1("allows", (self.review_inputs()?.1, call))?
            .is_truthy()?
        {
            if self.review.call_method0("retry_source")?.is_truthy()? {
                return Ok(None);
            }
            let generated = self
                .review
                .call_method1("unconfirmed", (attempt.generated,))?;
            return self.finish(&generated, &attempt.guard).map(Some);
        }
        let key_str = key.extract::<String>()?;
        if ![
            "control_or_read_",
            "manage_holostage",
            "set_",
            "read_",
            "search_public_info",
            "create_",
        ]
        .iter()
        .any(|prefix| key_str.starts_with(prefix))
        {
            self.commentary(&attempt.generated)?;
        }
        self.event(&key, false)?;
        let start = self.api.call_method0("monotonic")?.extract::<f64>()?;
        let slot = self.slot()?;
        self.completed = match self.execute(call, slot, attempt.alternative) {
            Ok(receipt) => receipt,
            Err(error) => return self.clarification(error, call, &attempt.generated),
        };
        if !attempt.measurement.is_none() {
            attempt
                .measurement
                .call_method1("result", (call, &self.completed))?;
        }
        self.rejected_timer = self.rejected_timer()?;
        if self.rejected_timer {
            self.names = conversation_continuations(&self.ports, &self.completed, &mut self.read_candidate)?;
            return Ok(None);
        }
        self.receipts.append(&self.completed)?;
        if attempt.repairing
            && self.voice.is_none()
            && key_str == "use_connector_tool"
            && status(&self.completed)?.eq("verified")?
            && !self
                .py
                .import("eva.application.background_execution")?
                .call_method1("background_execution_namespace", (&self.turn,))?
                .is_none()
        {
            self.repaired = false;
        }
        self.record(slot, start)?;
        self.event(&key, true)?;
        if let Some(result) = self.guarded_result(&attempt)? {
            return Ok(Some(result));
        }
        self.names = conversation_continuations(&self.ports, &self.completed, &mut self.read_candidate)?;
        if !self.voice.is_none() && self.voice.getattr("active_work")?.is_truthy()? {
            let stop = self.voice_api.getattr("STOP_VOICE_WORK")?;
            self.names = self.names.call_method1("__add__", ((stop,),))?;
        }
        Ok(None)
    }

    fn guarded_result(&self, attempt: &Attempt<'py>) -> Step<'py> {
        let after_lookup = self.receipts.len() == 2
            && name(&self.receipts.get_item(0)?)?.eq("discover_tools")?
            && self.voice.is_none()
            && self
                .turn
                .getattr("audience")?
                .getattr("kind")?
                .eq("private_person")?;
        let reader = if after_lookup {
            self.optional("discovered_read_result")?
        } else {
            attempt.command_result.clone()
        };
        if (self.receipts.len() == 1 || after_lookup)
            && self.search.is_none()
            && !self.ports.getattr("guest")?.is_truthy()?
            && self.ports.getattr("initiative")?.is_none()
            && reader.is_callable()
            && attempt.factory.is_callable()
            && !conversation_requires_read(&self.ports, &self.completed)?
            && !self
                .py
                .import("eva.application.outcome_learning")?
                .call_method1("receipt_failures", (&self.completed,))?
                .is_truthy()?
        {
            self.check()?;
            let input = if after_lookup {
                self.tuple()?.into_any()
            } else {
                self.completed.clone()
            };
            let direct = reader.call1((&self.turn, input))?;
            let guard = if direct.is_truthy()? {
                attempt.factory.call1((&self.turn, self.tuple()?))?
            } else {
                self.none()
            };
            if nonempty(&direct)? && guard.is_callable() {
                let provider = if attempt.explicit {
                    PyString::new(self.py, "eva:direct-command").into_any()
                } else {
                    attempt.generated.getattr("provider")?
                };
                let generated = self
                    .api
                    .call_method1("ConversationModelResult", (direct, provider))?;
                let usages = self.ports.getattr("usages")?;
                if attempt.explicit && !usages.is_truthy()? {
                    let zero = PyDict::new(self.py);
                    for name in [
                        "model_attempts",
                        "tool_calls",
                        "input_tokens",
                        "output_tokens",
                    ] {
                        zero.set_item(name, 0)?;
                    }
                    let measured = self.api.getattr("ConversationModelUsage")?.call_method(
                        "measured",
                        (),
                        Some(&zero),
                    )?;
                    usages.call_method1("append", (measured,))?;
                    self.ports.setattr("_direct_bypass", true)?;
                }
                return self.finish(&generated, &guard).map(Some);
            }
        }
        let acceptance = self
            .recovery
            .call_method1("accepted_work", (&self.completed,))?;
        if !acceptance.is_none() && attempt.factory.is_callable() {
            let guard = attempt.factory.call1((&self.turn, self.tuple()?))?;
            if !guard.is_none() {
                let args = PyDict::new(self.py);
                args.set_item("text", acceptance)?;
                args.set_item("action_call", self.none())?;
                args.set_item("text_phase", self.none())?;
                let generated =
                    self.api
                        .call_method("replace", (&attempt.generated,), Some(&args))?;
                return self.finish(&generated, &guard).map(Some);
            }
        }
        Ok(None)
    }
}
