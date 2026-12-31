//! Choose one model or host-selected action without repeating a provider call.
use super::*;

impl<'py> Cycle<'py> {
    fn filtered(&mut self) -> PyResult<()> {
        let defer_research = (self.completed.is_none()
            || name(&self.completed)?.eq("search_public_info")?)
            && self.names.contains("start_background_research")?;
        let mut searched = false;
        for receipt in self.receipts.iter() {
            if name(&receipt)?.eq("search_public_info")? {
                searched = true;
                break;
            }
        }
        let worker = self.names.contains("start_digital_work")?;
        let mut keep = Vec::new();
        for entry in self.names.try_iter()? {
            let entry = entry?;
            if (searched && entry.eq("search_public_info")?)
                || (defer_research && entry.eq("research_current_options")?)
                || (worker && entry.eq("run_reusable_procedure")?)
            {
                continue;
            }
            keep.push(entry);
        }
        self.names = PyTuple::new(self.py, keep)?.into_any();
        Ok(())
    }

    fn history(&self, pending: bool) -> PyResult<Bound<'py, PyList>> {
        let end = if pending {
            self.receipts.len()
        } else {
            self.receipts.len().saturating_sub(1)
        };
        let prior = self.receipts.get_slice(0, end);
        // Retrieval is visible to the next model, but doesn't take a durable
        // action slot, even if a spoken bridge occurred after retrieval.
        if let Some((index, receipt)) = &self.search {
            if !self.completed.is(receipt) {
                prior.insert((*index).min(end), receipt)?;
            }
        }
        Ok(prior)
    }

    fn advise(&self, guidance: &Obj<'py>) -> PyResult<(Obj<'py>, Obj<'py>)> {
        let advisor = self.ports.getattr("runtime")?.getattr("_outcome_advisor")?;
        let recent = self.ports.getattr("recent")?;
        let mut advice = Vec::new();
        let mut measurement = self.none();
        if advisor.is_truthy()? && (!self.completed.is_none() || recent.is_truthy()?) {
            let args = PyDict::new(self.py);
            args.set_item(
                "previous",
                if self.receipts.len() > 1 {
                    self.receipts.get_item(self.receipts.len() - 2)?
                } else {
                    self.none()
                },
            )?;
            let pair = advisor.call((&self.turn, &self.completed, recent), Some(&args))?;
            advice.extend(
                pair.get_item(0)?
                    .try_iter()?
                    .collect::<PyResult<Vec<_>>>()?,
            );
            measurement = pair.get_item(1)?;
        }
        advice.extend(guidance.try_iter()?.collect::<PyResult<Vec<_>>>()?);
        Ok((PyTuple::new(self.py, advice)?.into_any(), measurement))
    }

    pub(super) fn decide(&mut self) -> PyResult<Decision<'py>> {
        let contact = self.ports.getattr("contact")?;
        if !contact.is_none() {
            self.filtered()?;
        }
        self.check()?;
        let pending = !self.completed.is_none() && !self.receipts.contains(&self.completed)?;
        let repairing = pending && self.repaired && status(&self.completed)?.eq("invalid_input")?;
        let prior = self.history(pending)?;
        let guidance = self
            .review
            .call_method1("instructions", (&self.completed, &self.receipts))?;
        let (advice, measurement) = self.advise(&guidance)?;
        let eligible = self
            .py
            .import("eva.application.model_routing")?
            .call_method1(
                "contact_eligible",
                (
                    &contact,
                    &self.actions,
                    &self.turn,
                    &self.completed,
                    &prior,
                    &self.receipts,
                ),
            )?
            .is_truthy()?;
        let use_contact = !advice.is_truthy()? && eligible;
        let model = if use_contact && !contact.is_none() {
            contact.clone()
        } else {
            self.ports.getattr("runtime")?.getattr("_model")?
        };
        let changed = !guidance.is_truthy()? && eligible && !model.is(&contact);
        let promote_memory = !use_contact && !self.memory.is_none() && self.deferred()?;
        Ok(Decision { model, prior, advice, measurement, contact: use_contact, promote_memory, changed, repairing })
    }

    pub(super) fn route(&mut self, factory: Obj<'py>, decision: Decision<'py>) -> PyResult<Attempt<'py>> {
        let Decision { model, prior, advice, measurement, promote_memory, changed, repairing, .. } = decision;
        self.names = self.review.call_method1("authorized", (&self.names,))?;
        let alternative = self.recovery.call_method1(
            "next_action",
            (&self.turn, &self.completed, &self.receipts, &self.names),
        )?;
        let selector = self.optional("select_explicit_command")?;
        let command_result = self.optional("explicit_command_result")?;
        let explicit = if alternative.is_none()
            && self.receipts.is_empty()
            && self.completed.is_none()
            && self.search.is_none()
            && !self.ports.getattr("direct")?.is_truthy()?
            && !self.ports.getattr("guest")?.is_truthy()?
            && self.ports.getattr("initiative")?.is_none()
            && selector.is_callable()
            && command_result.is_callable()
            && factory.is_callable()
        {
            selector.call1((&self.turn, &self.names))?
        } else {
            self.none()
        };
        let direct = explicit.is_instance(&self.api.getattr("ConversationActionCall")?)?;
        let alt = !alternative.is_none();
        let timer_question =
            !direct && !alt && !self.completed.is_none() && self.rejected_timer()?;
        if !measurement.is_none() && (direct || alt || timer_question) {
            measurement.call_method0("bypass")?;
        }
        let (generated, guard) = if direct || alt {
            let (provider, call) = if direct {
                ("eva:direct-command", explicit)
            } else {
                ("eva:authorized-alternative", alternative)
            };
            (
                self.api
                    .call_method1("ConversationModelResult", (self.none(), provider, call))?,
                self.none(),
            )
        } else if timer_question {
            let text = self
                .recovery
                .call_method1("timer_question", (&self.completed, &self.names))?;
            (
                self.api
                    .call_method1("ConversationModelResult", (text, "eva:work-planning"))?,
                self.none(),
            )
        } else {
            // Only a later, substantive tool result may promote a deferred turn.
            if promote_memory {
                self.memory = self.ports.call_method0("initial_memory")?;
                self.check()?;
            }
            conversation_generate(
                &self.ports, &model, &self.memory, &self.names, &self.completed,
                &advice, &prior, &measurement, changed, repairing,
            )?
        };
        Ok(Attempt {
            generated,
            guard,
            factory,
            measurement,
            command_result,
            explicit: direct,
            alternative: alt,
            repairing,
            timer_question,
        })
    }
    pub(super) fn rejected_timer(&self) -> PyResult<bool> {
        self.recovery
            .call_method1("rejected_timer", (&self.completed,))?
            .is_truthy()
    }
}
