//! Assemble instructions in policy order from the shared, immutable text.
//! Only tools available on this turn may influence the guidance supplied.
use super::*;
use pyo3::types::PyString;

fn extend<'py>(values: &mut Vec<Obj<'py>>, source: &Obj<'py>) -> PyResult<()> {
    for item in source.try_iter()? {
        values.push(item?);
    }
    Ok(())
}

impl<'py> Preparation<'py> {
    pub(super) fn apply_guidance(&mut self, context: &Obj<'py>) -> PyResult<()> {
        let py = self.py;
        let cues = py.import("eva.application.conversation_guidance")?;
        let mut lines = Vec::new();
        extend(&mut lines, context)?;
        extend(
            &mut lines,
            &py.import("eva.application.voice_origin")?
                .call_method1("origin_cue", (&self.turn,))?,
        )?;
        extend(
            &mut lines,
            &py.import("eva.application.preference_feedback")?
                .call_method1("current_cue", (&self.turn, self.ports.getattr("recent")?))?,
        )?;
        if self.direct {
            lines.push(cues.getattr("DIRECT")?);
        } else if !self.contact.is_none() {
            lines.push(cues.getattr("CONTACT")?);
        }
        if self.names.contains("send_telegram_message")? {
            lines.push(cues.getattr("TELEGRAM")?);
        } else if self
            .turn
            .getattr("text")?
            .call_method0("casefold")?
            .contains("telegram")?
        {
            lines.push(cues.getattr("NO_TELEGRAM")?);
        }
        let skills = py.import("eva.application.skill_guidance")?;
        if self.names.contains("use_vault_service")? {
            lines.push(skills.getattr("PUBLIC_CONNECTION_GUIDANCE")?);
            if self.voice.is_none()
                && self.names.contains("schedule_digital_work")?
                && self.names.contains("request_owner_connection")?
                && self
                    .turn
                    .getattr("audience")?
                    .getattr("kind")?
                    .eq("private_person")?
                && self
                    .turn
                    .getattr("conversation_id")?
                    .call_method1("startswith", (("dashboard:", "telegram:"),))?
                    .is_truthy()?
            {
                lines.push(skills.getattr("PRIVATE_LOGIN_GUIDANCE")?);
            }
        }
        if !self.voice.is_none() {
            let args = PyDict::new(py);
            args.set_item("voice", true)?;
            let revised = skills.call_method(
                "skill_instructions",
                (PyTuple::new(py, lines.drain(..))?, &self.names),
                Some(&args),
            )?;
            extend(&mut lines, &revised)?;
        }
        if self.names.contains("start_digital_work")? {
            let work = py.import("eva.application.independent_work")?;
            if self.voice.is_none() && self.receipts.is_empty() {
                extend(
                    &mut lines,
                    &work.call_method1("group_guidance", (&self.turn,))?,
                )?;
            }
            lines.push(work.getattr("DIGITAL_WORK_GUIDANCE")?);
        }
        if self.names.contains("start_background_research")? {
            lines.push(cues.getattr("RESEARCH")?);
        }
        if self.names.is_truthy()? {
            lines.push(cues.getattr("FRESH")?);
        }
        let provider = optional(&self.actions, "conversation_instructions")?;
        if provider.is_callable() && !self.direct {
            let instructions = provider.call1((&self.turn, &self.names))?;
            extend(
                &mut lines,
                &self.api.call_method1("_text_items", (instructions,))?,
            )?;
        }
        if self.names.contains("search_public_info")? {
            lines.push(cues.getattr("PUBLIC")?);
        }
        let voice_api = py.import(VOICE)?;
        let bridge = voice_api.getattr("SPEAK_AND_CONTINUE")?;
        let mut offered = false;
        for receipt in self.receipts.iter() {
            if name(&receipt)?.eq(&bridge)? {
                offered = true;
                break;
            }
        }
        self.ports.setattr("bridge", offered)?;
        if !self.voice.is_none() {
            extend(&mut lines, &self.voice.call_method0("instructions")?)?;
            let mut names = Vec::new();
            extend(&mut names, &self.names)?;
            if self.voice.getattr("allow_interim_speech")?.is_truthy()? && !offered {
                names.push(bridge);
            }
            if !self.voice.getattr("request_identity")?.is_none() {
                names.push(voice_api.getattr("VERIFY_VOICE")?);
            }
            if self.voice.getattr("active_work")?.is_truthy()? {
                names.push(voice_api.getattr("STOP_VOICE_WORK")?);
            }
            self.names = PyTuple::new(py, names)?.into_any();
        }
        if !self.initiative.is_none() {
            lines.push(self.initiative.call_method0("instructions")?);
        }
        self.ports.setattr("context", PyTuple::new(py, lines)?)
    }
}

#[pyfunction]
pub(crate) fn conversation_commentary<'py>(
    ports: &Obj<'py>,
    result: &Obj<'py>,
    names: Obj<'py>,
    offered: bool,
) -> PyResult<(Obj<'py>, bool)> {
    let py = ports.py();
    let voice = ports.getattr("voice")?;
    if voice.is_none()
        || !voice.getattr("allow_interim_speech")?.is_truthy()?
        || offered
        || !result.getattr("text_phase")?.eq("commentary")?
    {
        return Ok((names, offered));
    }
    let delivered = voice.call_method1("offer_commentary", (result.getattr("text")?,))?;
    if delivered.is_none() {
        return Ok((names, offered));
    }
    let bridge = py.import(VOICE)?.getattr("SPEAK_AND_CONTINUE")?;
    let mut keep = Vec::new();
    for entry in names.try_iter()? {
        let entry = entry?;
        if !entry.eq(&bridge)? {
            keep.push(entry);
        }
    }
    let args = PyDict::new(py);
    args.set_item("ensure_ascii", false)?;
    let encoded = py
        .import("json")?
        .call_method("dumps", (delivered,), Some(&args))?;
    let mut lines = Vec::new();
    extend(&mut lines, &ports.getattr("context")?)?;
    let prefix = py
        .import("eva.application.conversation_guidance")?
        .getattr("COMMENTARY")?;
    lines.push(PyString::new(py, &format!("{}{}", prefix.str()?, encoded.str()?)).into_any());
    ports.setattr("context", PyTuple::new(py, lines)?)?;
    // Delivery can observe a stop or a revoked grant before the next effect.
    ports.call_method0("checkpoint")?;
    py.import(CANCEL)?.call_method0("check_cancellation")?;
    Ok((PyTuple::new(py, keep)?.into_any(), true))
}
