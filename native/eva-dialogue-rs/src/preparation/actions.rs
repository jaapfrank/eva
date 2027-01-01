//! Recovered steps retain their order and grants. Unknown outcomes never
//! authorize another effect unless the connector explicitly permits it.
use super::*;

pub(crate) fn conversation_requires_read(ports: &Obj<'_>, receipt: &Obj<'_>) -> PyResult<bool> {
    if !granted(&optional(
        &ports.getattr("actions")?,
        "requires_bound_read",
    )?)? {
        return Ok(false);
    }
    ports
        .py()
        .import(READ)?
        .call_method1("requires_read_grant", (receipt,))?
        .is_truthy()
}

fn permitted(actions: &Obj<'_>, turn: &Obj<'_>, receipt: &Obj<'_>) -> PyResult<bool> {
    let permits = optional(actions, "can_continue_after")?;
    Ok(permits.is_callable() && granted(&permits.call1((turn, receipt))?)?)
}

pub(crate) fn conversation_continuations<'py>(
    ports: &Obj<'py>,
    receipt: &Obj<'py>,
    candidate: &mut Option<(Obj<'py>, Obj<'py>)>,
) -> PyResult<Obj<'py>> {
    *candidate = None;
    let py = ports.py();
    let actions = ports.getattr("actions")?;
    let turn = ports.getattr("turn")?;
    let selector = optional(&actions, "continuation_action_names")?;
    let empty = PyTuple::empty(py).into_any();
    if !selector.is_callable() {
        return Ok(empty);
    }
    let key = name(receipt)?;
    if key.eq("continue_codex_sessions")? {
        return Ok(empty);
    }
    if key.eq("find_codex_sessions")? {
        let only = PyTuple::new(py, ["continue_codex_sessions"])?.into_any();
        return if verified(receipt)? && selector.call1((&turn,))?.eq(&only)? {
            Ok(only)
        } else {
            Ok(empty)
        };
    }
    let receipts = ports.getattr("receipts")?.cast_into::<PyList>()?;
    let contact = !ports.getattr("contact")?.is_none();
    let mut scheduled = false;
    for item in receipts.iter().chain(std::iter::once(receipt.clone())) {
        let name = name(&item)?;
        if name.eq("start_background_research")?
            || name.eq("start_digital_work")?
            || (contact
                && (name.eq("start_delegated_work")? || name.eq("resume_delegated_work")?))
        {
            scheduled = true;
            break;
        }
    }
    let api = py.import(CONVERSATION)?;
    if scheduled {
        if !verified(receipt)? {
            return Ok(empty);
        }
        let choices = api.call_method1("_text_items", (selector.call1((&turn,))?,))?;
        let mut allowed = Vec::new();
        for entry in choices.try_iter()? {
            let entry = entry?;
            if entry.eq("schedule_digital_work")? {
                allowed.push(entry);
            }
        }
        return Ok(PyTuple::new(py, allowed)?.into_any());
    }
    let bound_read = conversation_requires_read(ports, receipt)?;
    if (bound_read || !verified(receipt)?) && !permitted(&actions, &turn, receipt)? {
        return Ok(empty);
    }
    let choices = selector.call1((&turn,))?;
    if bound_read {
        if !turn
            .getattr("audience")?
            .getattr("kind")?
            .eq("private_person")?
            || !choices.is_instance_of::<PyTuple>()
        {
            return Ok(empty);
        }
        let next = py
            .import(READ)?
            .call_method1("alternative_read", (receipts, choices))?;
        return if next.is_none() {
            Ok(empty)
        } else {
            let allowed = PyTuple::new(py, [next.getattr("name")?])?.into_any();
            *candidate = Some((receipt.clone(), next));
            Ok(allowed)
        };
    }
    api.call_method1("_text_items", (choices,))
}

impl<'py> Preparation<'py> {
    pub(super) fn accept(&mut self, receipt: Obj<'py>, reason: &str) -> PyResult<()> {
        if !receipt.is_instance(&self.api.getattr("ConversationActionReceipt")?)? {
            return conflict(&self.api, reason);
        }
        let id = receipt.getattr("call")?.getattr("call_id")?;
        if self.seen.contains(&id)? {
            return conflict(&self.api, "conversation replay has duplicate call IDs");
        }
        self.seen.add(id)?;
        self.receipts.append(&receipt)?;
        self.completed = receipt;
        Ok(())
    }
    pub(super) fn recover(&mut self) -> PyResult<()> {
        self.ports.call_method0("checkpoint")?;
        if self.actions.is_none() {
            return Ok(());
        }
        let first = self.actions.call_method1("pending", (&self.turn,))?;
        if first.is_none() {
            return Ok(());
        }
        self.accept(first, "invalid pending action receipt")?;
        let step = optional(&self.actions, "pending_step")?;
        if !step.is_callable() {
            return Ok(());
        }
        let args = PyDict::new(self.py);
        loop {
            self.ports.call_method0("checkpoint")?;
            if (conversation_requires_read(&self.ports, &self.completed)?
                || !verified(&self.completed)?)
                && !permitted(&self.actions, &self.turn, &self.completed)?
            {
                break;
            }
            args.set_item("step_index", self.receipts.len())?;
            let next = step.call((&self.turn,), Some(&args))?;
            if next.is_none() {
                break;
            }
            self.accept(next, "recovered step returned an invalid receipt")?;
        }
        Ok(())
    }
    pub(super) fn select_actions(&mut self) -> PyResult<()> {
        if self.actions.is_none() || self.direct {
            return Ok(());
        }
        if !self.completed.is_none() {
            self.names = conversation_continuations(&self.ports, &self.completed, &mut self.read_candidate)?;
        } else {
            let select = optional(&self.actions, "available_action_names")?;
            self.names = if select.is_callable() {
                self.api
                    .call_method1("_text_items", (select.call1((&self.turn,))?,))?
            } else {
                self.actions.getattr("action_names")?
            };
        }
        Ok(())
    }
}
