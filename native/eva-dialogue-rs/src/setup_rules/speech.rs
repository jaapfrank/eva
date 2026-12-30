//! Choose compatible Home Assistant speech engines in a single inventory pass.
//! The caller only creates a new pipeline if no existing update succeeded.
use super::*;

struct Engines<'p> {
    stt: Option<(usize, String)>,
    tts: Option<(bool, String)>,
    wake: Option<String>,
    words: Map<'p>,
}
impl<'p> Engines<'p> {
    fn discover(rows: &Obj<'p>, lang: &str) -> PyResult<Self> {
        let py = rows.py();
        let mut out = Self { stt: None, tts: None, wake: None, words: PyDict::new(py) };
        if !rows.is_truthy()? {
            return Ok(out);
        }
        for row in rows.try_iter()? {
            let row = row?;
            let Ok(d) = row.cast::<PyDict>() else { continue };
            let entity = get(d, "entity_id")?;
            let Ok(id) = entity.extract::<&str>() else { continue };
            let available = !get(d, "state")?.eq("unavailable")?;
            if id.starts_with("stt.") && available {
                let key = id.to_lowercase();
                let rank = ["eva", "whisper", "cloud", "vosk", "google"]
                    .iter()
                    .position(|&s| key.contains(s))
                    .unwrap_or(5);
                if out.stt.as_ref().is_none_or(|(best, _)| rank < *best) {
                    out.stt = Some((rank, id.to_owned()));
                }
            } else if id.starts_with("tts.") && available && !matches!(out.tts, Some((true, _))) {
                let mut supported = false;
                if let Ok(attrs) = section(d, "attributes") {
                    let langs = get(&attrs, "supported_languages")?;
                    if langs.is_truthy()? {
                        for value in langs.try_iter()? {
                            if value?.str()?.to_string().to_lowercase().starts_with(lang) {
                                supported = true;
                                break;
                            }
                        }
                    }
                }
                if supported || out.tts.is_none() {
                    out.tts = Some((supported, id.to_owned()));
                }
            } else if id.starts_with("wake_word.") {
                if out.wake.is_none() && available {
                    out.wake = Some(id.to_owned());
                }
                if out.words.contains(id)? {
                    continue;
                }
                out.words.set_item(id, py.None())?;
                if let Ok(attrs) = section(d, "attributes") {
                    let mut words = get(&attrs, "supported_wake_words")?;
                    if !words.is_truthy()? {
                        words = get(&attrs, "wake_words")?;
                    }
                    if words.is_truthy()? {
                        for w in words.try_iter()? {
                            let w = w?;
                            let key = if let Ok(v) = w.cast::<PyDict>() { get(v, "id")? } else { w };
                            let key = key.str()?.to_string();
                            if key.to_lowercase().contains("eva") {
                                out.words.set_item(id, key)?;
                                break;
                            }
                        }
                    }
                }
            }
        }
        Ok(out)
    }

    fn command(
        &self,
        p: &Map<'p>,
        id: usize,
        update: bool,
        language: &str,
        conversation: &str,
    ) -> PyResult<Map<'p>> {
        let py = p.py();
        let name = if update { text(p, "name", "Eva2")? } else { "Eva2".into() };
        let action = if update { "update" } else { "create" };
        let out = row!(py,"id"=>id,"type"=>format!("assist_pipeline/pipeline/{action}"),
            "name"=>name,"language"=>language,"conversation_engine"=>conversation,
            "conversation_language"=>language,"tts_voice"=>get(p,"tts_voice")?,"prefer_local_intents"=>false);
        if update {
            out.set_item("pipeline_id", get(p, "id")?)?;
        }
        for (engine, locale, default, replace) in [
            (
                "stt_engine",
                "stt_language",
                self.stt.as_ref().map(|(_, s)| s),
                matches!(self.stt, Some((0, _))),
            ),
            ("tts_engine", "tts_language", self.tts.as_ref().map(|(_, s)| s), false),
        ] {
            let current = get(p, engine)?;
            let chosen = if current.is_truthy()? && !replace {
                current
            } else if let Some(s) = default {
                PyString::new(py, s).into_any()
            } else {
                py.None().into_bound(py)
            };
            if chosen.is_truthy()? {
                out.set_item(locale, text(p, locale, language)?)?;
            } else {
                out.set_item(locale, py.None())?;
            }
            out.set_item(engine, chosen)?;
        }
        let entity = text(p, "wake_word_entity", self.wake.as_deref().unwrap_or(""))?;
        let mut wake = get(p, "wake_word_id")?;
        if !entity.is_empty() && !wake.is_truthy()? {
            let value = get(&self.words, &entity)?;
            if value.is_truthy()? {
                wake = value;
            }
        }
        out.set_item("wake_word_entity", (!entity.is_empty()).then_some(entity))?;
        out.set_item("wake_word_id", wake)?;
        Ok(out)
    }
}

#[pyfunction]
fn setup_pipeline<'p>(
    rows: &Obj<'p>,
    result: &Obj<'p>,
    conversation: &str,
    language: &str,
    old: Vec<String>,
) -> PyResult<Vec<Map<'p>>> {
    let py = rows.py();
    let engines = Engines::discover(rows, language)?;
    let mut template = PyDict::new(py);
    let mut commands = Vec::new();
    if let Ok(data) = result.cast::<PyDict>() {
        let preferred = get(data, "preferred_pipeline")?;
        let pipelines = get(data, "pipelines")?;
        if pipelines.is_truthy()? {
            let mut selected = false;
            for (index, p) in pipelines.try_iter()?.enumerate() {
                let p = p?;
                let Ok(p) = p.cast::<PyDict>() else { continue };
                let id = get(p, "id")?;
                if !selected && id.eq(&preferred)? {
                    template = p.clone();
                    selected = true;
                } else if index == 0 {
                    template = p.clone();
                }
                if !id.is_truthy()? {
                    continue;
                }
                let cur = text(p, "conversation_engine", "")?;
                if text(p, "name", "")?.to_lowercase().contains("eva")
                    || cur.starts_with("conversation.eva")
                    || old.contains(&cur)
                {
                    commands.push(engines.command(p, commands.len() + 2, true, language, conversation)?);
                }
            }
        }
    }
    commands.push(engines.command(&template, commands.len() + 2, false, language, conversation)?);
    Ok(commands)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(setup_pipeline, m)?)
}
