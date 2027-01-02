//! Memory search and ephemeral voice controls never allocate a durable slot.
use super::*;

impl<'py> Cycle<'py> {
    pub(super) fn deferred(&self) -> PyResult<bool> {
        self.memory
            .getattr("recall")?
            .getattr("projection_version")?
            .eq(self.api.getattr("DEFERRED_MEMORY_PROJECTION")?)
    }
    pub(super) fn lookup(&mut self, generated: &Obj<'py>, call: &Obj<'py>) -> PyResult<()> {
        let denied = || PyRuntimeError::new_err("conversation memory search is unavailable");
        if self.ports.getattr("guest")?.is_truthy()?
            || self.ports.getattr("direct")?.is_truthy()?
            || self.search.is_some()
        {
            return Err(denied());
        }
        let bridge = self.voice_api.getattr("SPEAK_AND_CONTINUE")?;
        for receipt in self.receipts.iter() {
            if !self.model_selected_memory && !name(&receipt)?.eq(&bridge)? {
                return Err(denied());
            }
        }
        let args = call.getattr("arguments")?;
        let query = args.call_method1("get", ("query_text",))?;
        if args.len()? != 1 || !nonempty(&query)? || query.extract::<String>()?.len() > 1024 {
            return Err(PyRuntimeError::new_err(
                "conversation memory search request is invalid",
            ));
        }
        self.commentary(generated)?;
        let text = format!(
            "{}\nSemantische zoekconcepten: {}",
            self.turn.getattr("text")?.str()?,
            query.str()?
        );
        let expanded = self.ports.call_method1("recall", (text,))?;
        let facts = expanded.getattr("confirmed_facts")?;
        if facts.is_truthy()? || self.deferred()? {
            self.memory = expanded;
        }
        let history = self.ports.getattr("runtime")?.getattr("_history_search")?;
        let exchanges = PyList::empty(self.py);
        if !history.is_none()
            && self
                .turn
                .getattr("audience")?
                .getattr("kind")?
                .eq("private_person")?
            && self.turn.getattr("project_id")?.is_none()
        {
            for row in history.call1((&self.turn, query))?.try_iter()? {
                let row = row?;
                let item = PyDict::new(self.py);
                for key in ["occurred_at", "text"] {
                    item.set_item(key, row.getattr(key)?)?;
                }
                exchanges.append(item)?;
            }
        }
        let out = PyDict::new(self.py);
        out.set_item("result_count", facts.len()?)?;
        out.set_item("conversation_exchanges", exchanges)?;
        out.set_item(
            "history_search_scope",
            "bounded_retained_private_source_matches",
        )?;
        self.completed = self
            .api
            .call_method1("ConversationActionReceipt", (call, out))?;
        self.search = Some((self.receipts.len(), self.completed.clone()));
        Ok(())
    }
    pub(super) fn spoken(&mut self, call: &Obj<'py>) -> PyResult<bool> {
        if self.voice.is_none() {
            return Ok(false);
        }
        let key = call.getattr("name")?;
        for (constant, method) in [
            ("VERIFY_VOICE", "verify_identity"),
            ("SPEAK_AND_CONTINUE", "speak_and_continue"),
            ("STOP_VOICE_WORK", "stop_work"),
        ] {
            if !key.eq(self.voice_api.getattr(constant)?)? || !self.names.contains(&key)? {
                continue;
            }
            let spoken = constant == "SPEAK_AND_CONTINUE";
            let withhold = spoken && self.review.call_method1(
                "interim_claim", (call.getattr("arguments")?.call_method1("get", ("text",))?,)
            )?.is_truthy()?;
            if !withhold {
                self.completed = self.voice.call_method1(method, (call,))?;
                self.receipts.append(&self.completed)?;
                if spoken {
                    self.spoken_index = Some(self.receipts.len() - 1);
                }
            }
            // A withheld draft consumes the single opportunity to speak, but
            // never occupies an action slot or supplies a receipt.
            self.bridge |= spoken;
            if constant != "STOP_VOICE_WORK" {
                let mut keep = Vec::new();
                for entry in self.names.try_iter()? {
                    let entry = entry?;
                    if !entry.eq(&key)? {
                        keep.push(entry);
                    }
                }
                self.names = PyTuple::new(self.py, keep)?.into_any();
            }
            return Ok(true);
        }
        Ok(false)
    }
}
