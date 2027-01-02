//! Construct scoped recall requests and choose eager, deferred or guest
//! context. Only an unbound private turn may use a personal project scope.
use super::*;
use pyo3::types::PyString;

fn query<'py>(ports: &Obj<'py>, text: &Obj<'py>) -> PyResult<Obj<'py>> {
    let py = ports.py();
    let turn = ports.getattr("turn")?;
    let audience = turn.getattr("audience")?;
    let kind = audience.getattr("kind")?;
    let person = turn.getattr("principal_id")?;
    let project = turn.getattr("project_id")?;
    let binding = turn.getattr("observation_binding")?;
    let mut grounded = if binding.is_none()
        && kind.eq("private_person")?
        && turn.getattr("conversation_id")?.call_method1("startswith", ("dashboard:",))?.is_truthy()?
        && text.eq(turn.getattr("text")?)?
    {
        py.import("eva.application.direct_contact")?.call_method1("routing_text", (text,))?
    } else {
        text.clone()
    };
    if !binding.is_none() {
        let mut words=format!("{}\n{}\nZoek binnen exact deze gebonden foto en onderwerpregio naar eerdere correcties, identiteit en persoonsnaam.",
            text.str()?,binding.getattr("model_context")?.str()?);
        let hints = ports.getattr("hints")?;
        if hints.is_truthy()? {
            words.push_str("\nGebonden retrieval-ankers: ");
            words.push_str(
                &PyString::new(py, ", ")
                    .call_method1("join", (hints,))?
                    .extract::<String>()?,
            );
        }
        grounded = PyString::new(py, &words).into_any();
    }
    let scope = PyDict::new(py);
    if kind.eq("household")? {
        scope.set_item("kind", "household")?;
        scope.set_item("household_id", audience.getattr("household_id")?)?;
    } else if kind.eq("telegram_group")? {
        scope.set_item("kind", "telegram_group")?;
        scope.set_item("group_chat_id", audience.getattr("group_chat_id")?)?;
    } else {
        scope.set_item(
            "kind",
            if project.is_none() {
                "person"
            } else {
                "person_project"
            },
        )?;
        scope.set_item("principal_id", &person)?;
        if !project.is_none() {
            scope.set_item("project_id", &project)?;
        }
        if !binding.is_none() {
            scope.set_item(
                "observation_binding_sha256",
                binding.getattr("binding_sha256")?,
            )?;
        }
    }
    let args = PyDict::new(py);
    for key in ["installation_id", "tenant_id", "conversation_id"] {
        args.set_item(key, turn.getattr(key)?)?;
    }
    args.set_item(
        "recall_id",
        format!("conversation:{}", turn.getattr("message_id")?.str()?),
    )?;
    args.set_item("principal_id", &person)?;
    args.set_item("audience", audience)?;
    args.set_item("query_purpose", "conversation_reply")?;
    args.set_item("requested_valid_at", turn.getattr("occurred_at")?)?;
    args.set_item("project_id", project)?;
    args.set_item("scope", scope)?;
    args.set_item("subject_ids", (person,))?;
    args.set_item("query_text", grounded)?;
    args.set_item("maximum_facts", 12)?;
    py.import(CONVERSATION)?
        .call_method("RecallCurrentFacts", (), Some(&args))
}

#[pyfunction]
pub(crate) fn recall_conversation<'py>(
    ports: &Obj<'py>,
    text: &Obj<'py>,
    fast: bool,
) -> PyResult<Obj<'py>> {
    let request = query(ports, text)?;
    if ports.getattr("guest")?.is_truthy()? {
        return ports.call_method1("blank_memory", (request,));
    }
    let runtime = ports.getattr("runtime")?;
    let memory = runtime.getattr("_memory")?;
    let rapid = optional(&memory, "recall_for_presence_fast")?;
    let recalled = if fast && rapid.is_callable() {
        rapid.call1((request,))?
    } else {
        memory.call_method1("recall_for_presence", (request,))?
    };
    let api = ports.py().import(CONVERSATION)?;
    if !recalled.is_instance(&api.getattr("PresenceMemory")?)? {
        return conflict(&api, "invalid recall result");
    }
    runtime.call_method1(
        "_bound_observation_memory",
        (ports.getattr("turn")?, recalled),
    )
}

impl<'py> Preparation<'py> {
    fn contact_context(&self, text: &Obj<'py>) -> PyResult<(Obj<'py>, Obj<'py>)> {
        let request = query(&self.ports, text)?;
        let source = self.runtime.getattr("_memory")?;
        let reader = optional(&source, "read_contact_context")?;
        let style = optional(&source, "read_style_context")?;
        let active = !self.actions.is_none() && !self.direct;
        let empty = PyTuple::empty(self.py).into_any();
        if reader.is_callable() {
            let load = self.ports.getattr("contact_memory")?;
            if active {
                return self
                    .ports
                    .call_method1("parallel_context", (load, reader, request))?
                    .extract();
            }
            return Ok((load.call1((reader, request))?, empty));
        }
        let mirror = if style.is_callable() {
            style.call1((&request,))?
        } else {
            self.py.None().into_bound(self.py)
        };
        let memory = self.ports.call_method1("blank_memory", (request, mirror))?;
        let context = if active {
            self.actions.call_method1("active_context", (&self.turn,))?
        } else {
            empty
        };
        Ok((memory, context))
    }

    pub(crate) fn prepare_memory(&self, contact: bool) -> PyResult<(Obj<'py>, Obj<'py>)> {
        let start = self.api.call_method0("monotonic")?;
        let text = self.turn.getattr("text")?;
        // On a private interactive turn the deployed tool model can ask for
        // personal history itself. Don't infer a search from the spelling.
        let audience = self.turn.getattr("audience")?;
        let interactive = contact && !self.direct && !self.guest && self.initiative.is_none()
            && self.names.contains("discover_tools")?
            && audience.getattr("kind")?.eq("private_person")?
            && audience.getattr("principal_id")?.eq(self.turn.getattr("principal_id")?)?
            && self.turn.getattr("project_id")?.is_none()
            && self.turn.getattr("reply_context")?.is_none()
            && self.turn.getattr("media_context")?.is_none()
            && optional(&self.contact, "on_demand_history")?.is(PyBool::new(self.py, true));
        let deferred = contact
            && self.receipts.is_empty()
            && self.turn.getattr("observation_binding")?.is_none()
            && (interactive || !self
                .api
                .call_method1("_needs_eager_personal_memory_recall", (&text,))?
                .is_truthy()?);
        let empty = PyTuple::empty(self.py).into_any();
        let (memory, context) = if self.guest {
            (recall_conversation(&self.ports, &text, true)?, empty)
        } else if deferred {
            self.contact_context(&text)?
        } else if self.actions.is_none() {
            (self.ports.call_method0("initial_memory")?, empty)
        } else {
            self.ports
                .call_method1("parallel_context", (self.ports.getattr("initial_memory")?,))?
                .extract()?
        };
        self.ports
            .call_method1("preparation_timing", (start, deferred))?;
        self.py.import(CANCEL)?.call_method0("check_cancellation")?;
        Ok((memory, context))
    }
}
