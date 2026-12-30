//! Device and viewer policy for HoloStage. No files, raw images or device
//! secrets are retained. The ephemeral cache owns only bounded textual summaries.
use super::Obj;
use pyo3::{
    exceptions::PyValueError,
    prelude::*,
    types::{PyBool, PyBytes, PyDict, PyList},
};
use std::collections::VecDeque;
use std::time::Instant;

type Dict<'p> = Bound<'p, PyDict>;
macro_rules! row {
    ($py:expr, $($field:ident=$v:expr),* $(,)?)=>{{
        let d=PyDict::new($py);
        $(d.set_item(stringify!($field),$v)?;)*
        d
    }}
}
fn bad(message: &'static str) -> PyErr {
    PyValueError::new_err(message)
}
fn clip(s: &str, n: usize) -> String {
    s.chars().take(n).collect()
}
fn clean(s: &str, n: usize) -> String {
    clip(&s.split_whitespace().collect::<Vec<_>>().join(" "), n)
}
fn text(d: &Dict, k: &str, fallback: &str) -> PyResult<String> {
    if let Some(v) = d.get_item(k)? {
        if v.is_truthy()? {
            return v.str()?.extract();
        }
    }
    Ok(fallback.to_owned())
}
fn listing<'p>(d: &Dict<'p>, k: &str) -> PyResult<Obj<'p>> {
    if let Some(v) = d.get_item(k)? {
        if v.is_truthy()? {
            return d.py().import("builtins")?.call_method1("list", (v,));
        }
    }
    Ok(PyList::empty(d.py()).into_any())
}

#[pyfunction]
fn stage_origin(raw: &str, public: bool, safe_lan: &Obj) -> PyResult<String> {
    let s = raw.trim().trim_end_matches('/');
    let length = if public { 12..=160 } else { 10..=128 };
    if !length.contains(&s.len()) || !s.bytes().all(|c| c.is_ascii_graphic()) {
        return Err(bad(if public {
            "Ongeldige publieke HTTPS HoloStage-origin"
        } else {
            "Ongeldige LAN HoloStage-origin"
        }));
    }
    let invalid = || {
        bad(if public {
            "Publieke HoloStage-origin moet https://<domein> zijn"
        } else {
            "LAN HoloStage-origin moet http(s)://<lan-ip>:<poort> zijn"
        })
    };
    let (scheme, authority) = s.split_once("://").ok_or_else(invalid)?;
    if !(scheme.eq_ignore_ascii_case("https") || (!public && scheme.eq_ignore_ascii_case("http")))
        || authority.contains(['@', '/', '\\', '?', '#'])
    {
        return Err(invalid());
    }
    let (host, port) = match authority.split_once(':') {
        Some((host, port)) if !port.is_empty() && port.bytes().all(|c| c.is_ascii_digit()) => {
            (host, Some(port.parse::<u16>().map_err(|_| invalid())?))
        }
        Some(_) => return Err(invalid()),
        None => (authority, None),
    };
    if host.is_empty() {
        return Err(invalid());
    }
    if public {
        if !host.contains('.') || host == "127.0.0.1" {
            return Err(invalid());
        }
        if !matches!(port, None | Some(443 | 8443 | 10000)) {
            return Err(bad("Publieke HTTPS HoloStage-poort moet 443, 8443 of 10000 zijn"));
        }
    } else {
        if !safe_lan.call1((host,))?.is_truthy()? {
            return Err(bad("LAN HoloStage-origin vereist een veilig lokaal RFC1918 IPv4-adres"));
        }
        if port.is_some_and(|p| p < 1024) {
            return Err(bad("LAN HoloStage-poort moet tussen 1024 en 65535 liggen"));
        }
    }
    Ok(s.into())
}

#[pyfunction]
fn stage_grant<'p>(
    py: Python<'p>,
    digest: &str,
    label: &str,
    form: &str,
    room: &str,
    private: bool,
    voice: bool,
    created: &str,
    expires: &str,
) -> PyResult<Dict<'p>> {
    let mut name = String::new();
    let mut sep = false;
    for c in room.chars().flat_map(char::to_lowercase) {
        if c.is_ascii_lowercase() || c.is_ascii_digit() || matches!(c, '-' | '_') {
            if sep {
                name.push('_');
                sep = false
            }
            name.push(c);
        } else {
            sep = true
        }
    }
    let name = clip(name.trim_matches('_'), 40);
    Ok(row!(
        py,
        grant_id = format!("stg_{}", clip(digest, 12)),
        token_sha256 = digest,
        label = label,
        form_factor = form,
        room_id = if name.is_empty() { "woonkamer" } else { name.as_str() },
        allow_private_cards_when_alone = private,
        allow_owner_voice = voice,
        status = "active",
        created_at = created,
        expires_at = expires
    ))
}
#[pyfunction]
fn stage_utterance<'p>(
    py: Python<'p>,
    id: &str,
    spoken: &str,
    user: &str,
    privacy: &str,
    created: &str,
    expires: &str,
) -> PyResult<Dict<'p>> {
    Ok(row!(
        py,
        utterance_id = format!("utt_{id}"),
        speaker_text = clean(user, 300),
        eva_text = clip(spoken, 900),
        privacy_level = privacy,
        created_at = created,
        expires_at = expires
    ))
}

struct Observation {
    key: String,
    id: String,
    summary: String,
    source: String,
    digest: String,
    created: String,
    expires: String,
    at: i64,
    until: i64,
}
impl Observation {
    fn public<'p>(&self, py: Python<'p>, now: i64) -> PyResult<Dict<'p>> {
        Ok(row!(
            py,
            observation_id = &self.id,
            summary_nl = &self.summary,
            source_label = &self.source,
            image_sha256 = &self.digest,
            captured_at = &self.created,
            expires_at = &self.expires,
            age_seconds = (now - self.at).max(0),
            remaining_seconds = (self.until - now).max(0)
        ))
    }
}
// Keep the cache attached to the interpreter; concurrent requests share a
// single bounded collection, with no callbacks or I/O while updating it.
#[pyclass(module = "eva_dialogue_rs")]
#[derive(Default)]
struct StageVisuals {
    entries: VecDeque<Observation>,
}
#[pymethods]
impl StageVisuals {
    #[new]
    fn new() -> Self {
        Self::default()
    }
    fn clear(&mut self, key: &str) -> bool {
        let count = self.entries.len();
        self.entries.retain(|e| e.key != key);
        self.entries.len() != count
    }
    fn put<'p>(
        &mut self,
        py: Python<'p>,
        key: &str,
        id: &str,
        summary: &str,
        source: &str,
        digest: &str,
        created: &str,
        expires: &str,
        at: i64,
        ttl: i64,
    ) -> PyResult<Dict<'p>> {
        let source = clean(source, 64);
        let entry = Observation {
            key: key.into(),
            id: format!("vis_{id}"),
            summary: clip(summary, 950),
            source: if source.is_empty() { "Eva Pocket Camera".into() } else { source },
            digest: clip(digest, 64),
            created: created.into(),
            expires: expires.into(),
            at,
            until: at.saturating_add(ttl.clamp(10, 180)),
        };
        let result = entry.public(py, at)?;
        self.clear(key);
        if self.entries.len() >= 16 {
            self.entries.pop_front();
        }
        self.entries.push_back(entry);
        Ok(result)
    }
    fn get<'p>(&mut self, py: Python<'p>, key: &str, now: i64) -> PyResult<Option<Dict<'p>>> {
        let Some(i) = self.entries.iter().position(|e| e.key == key) else {
            return Ok(None);
        };
        let entry = &self.entries[i];
        if entry.until <= now {
            self.entries.remove(i);
            return Ok(None);
        }
        if now < entry.at.saturating_sub(2) {
            return Ok(None);
        }
        entry.public(py, now).map(Some)
    }
}

const DAYS: [&str; 7] = ["maandag", "dinsdag", "woensdag", "donderdag", "vrijdag", "zaterdag", "zondag"];

#[pyfunction]
fn stage_view<'p>(
    raw: &Dict<'p>,
    bio: &Dict<'p>,
    profile: &Dict<'p>,
    viewer: (String, String, String, bool),
    observed: &str,
    weekday: usize,
    visible: &Obj<'p>,
    home: &Obj<'p>,
    admin: &Obj<'p>,
    visual: &Obj<'p>,
) -> PyResult<Dict<'p>> {
    let py = raw.py();
    let (kind, label, form, voice) = viewer;
    let owner = kind == "owner";
    let shield = bio.as_any().get_item("privacy_shield_active")?.is_truthy()?;
    let private = matches!(kind.as_str(), "owner" | "private_stage") && !shield;
    let personal = owner || voice;
    let control = personal && form != "tv_cast";
    let day = DAYS.get(weekday).ok_or_else(|| bad("invalid stage weekday"))?;
    let today = if private {
        let cooks = weekday < 2;
        let message = if cooks { "Lola kookt vanavond!" } else { "gewone gezinsdag voor Jaap & Lola." };
        Some(row!(
            py,
            weekday_nl = *day,
            lola_cooking_today = cooks,
            headline_nl = format!("Vandaag ({day}): {message}"),
            notes = listing(raw, "household_notes")?
        ))
    } else {
        None
    };
    let visitors = if private { listing(bio, "visitors_review")? } else { PyList::empty(py).into_any() };
    let active = visible.get_item(1)?;
    let focus =
        if active.is_truthy()? { active.get_item(0)?.str()?.extract::<String>()? } else { "none".into() };
    let hidden = visible.get_item(4)?.extract::<usize>()? + if private { 0 } else { 2 };
    let access = row!(
        py,
        kind = kind,
        label = label,
        form_factor = form,
        private_cards_visible = private,
        can_use_camera = control,
        can_use_owner_voice = control,
        redacted_cards_count = hidden
    );
    let visual = if private && personal && !visual.is_none() {
        let summary = row!(py, active = true);
        for k in ["observation_id", "source_label", "expires_at", "remaining_seconds"] {
            summary.set_item(k, visual.get_item(k)?)?
        }
        summary
    } else {
        row!(
            py,
            active = false,
            observation_id = py.None(),
            source_label = py.None(),
            expires_at = py.None(),
            remaining_seconds = 0
        )
    };
    let eva = row!(
        py,
        display_name = text(profile, "display_name", "Eva")?,
        persona_summary = text(profile, "persona_summary", "")?,
        glb_asset_url = "/internal/v1/dashboard/holostage/assets/eva.glb"
    );
    let privacy = row!(
        py,
        active = shield,
        reason = bio.as_any().get_item("privacy_shield_reason")?,
        gaze_to_talk_active = bio.as_any().get_item("gaze_to_talk_active")?,
        household_candidate = if private { bio.get_item("household_candidate")? } else { None }
    );
    let cards = row!(
        py,
        active_focus = focus,
        conjured_cards = active,
        shopping_list = listing(raw, "shopping_list")?,
        household_today = today,
        home_overview = row!(py, rooms = home.get_item(0)?, cast_targets = home.get_item(1)?),
        visitors_review = visitors,
        spotlights = visible.get_item(0)?
    );
    Ok(row!(
        py,
        contract = "EvaHoloStageState/v1",
        observed_at = observed,
        viewer = access,
        visual_copilot = visual,
        eva = eva,
        privacy_shield = privacy,
        live_utterance = visible.get_item(2)?,
        stage_animation = visible.get_item(3)?,
        cards = cards,
        biometrics_admin = if owner { bio.get_item("speaker_biometrics")? } else { None },
        device_grants = if owner { admin.get_item(0)? } else { PyList::empty(py).into_any() },
        lan_stage_origin = if owner { Some(admin.get_item(1)?) } else { None },
        public_stage_origin = if owner { Some(admin.get_item(2)?) } else { None }
    ))
}
#[pyfunction]
fn stage_initial_state<'p>(py: Python<'p>, now: &str) -> PyResult<Dict<'p>> {
    let notes = PyList::empty(py);
    notes.append(row!(
        py,
        note_id = "lola_kookdagen",
        member = "Lola",
        title = "Lola's vaste kookdagen",
        detail_nl = "Maandag en dinsdag kookt Lola (favoriet: verse sushi & pokébowls).",
        days = PyList::new(py, &DAYS[..2])?
    ))?;
    notes.append(row!(
        py,
        note_id = "gezin_kern",
        member = "Jaap & Lola",
        title = "Gezinsagenda & Somtoday",
        detail_nl = "Alleen zichtbaar wanneer geen onbekenden of gasten meekijken.",
        days = PyList::empty(py)
    ))?;
    Ok(row!(
        py,
        contract = "EvaHoloStageStore/v1",
        revision = 1,
        updated_at = now,
        active_card_focus = "none",
        lan_stage_origin = "",
        conjured_cards = PyList::empty(py),
        live_utterance = py.None(),
        stage_animation = py.None(),
        shopping_list = PyList::empty(py),
        household_notes = notes,
        spotlights = PyList::empty(py),
        device_grants = PyList::empty(py)
    ))
}

fn decode<'p>(py: Python<'p>, raw: &str) -> PyResult<Bound<'p, PyBytes>> {
    Ok(py
        .import("binascii")?
        .call_method("a2b_base64", (raw,), Some(&row!(py, strict_mode = true)))?
        .cast_into::<PyBytes>()?)
}

/// Speech is an optional observation and cannot confer ownership. Invalid
/// samples do not block text. Shared screens never decode microphone samples.
#[pyfunction]
fn stage_turn_request<'p>(
    payload: &Dict<'p>,
    personal: bool,
    maximum: usize,
) -> PyResult<(String, Option<Bound<'p, PyBytes>>)> {
    let prompt = text(payload, "text", "")?.trim().to_owned();
    if !(1..=4096).contains(&prompt.chars().count()) {
        return Err(bad("Berichttekst moet tussen 1 en 4096 tekens zijn"));
    }
    let audio = if personal {
        payload.get_item("audio_pcm_b64")?.and_then(|v| {
            let raw = v.extract::<&str>().ok()?;
            if raw.len() > maximum.div_ceil(3) * 4 {
                return None;
            }
            decode(payload.py(), raw).ok().filter(|pcm| (6400..=maximum).contains(&pcm.as_bytes().len()))
        })
    } else {
        None
    };
    Ok((prompt, audio))
}

// Observation attribution is not authorization. Prefer exact identifiers.
// An ambiguous alias cannot identify a speaker, even in a private session.
#[pyfunction]
fn stage_select_member(
    active: &Dict,
    speaker: &Obj,
    owner: bool,
    pocket: bool,
) -> PyResult<Option<String>> {
    if let Ok(candidate) = speaker.cast::<PyDict>() {
        if text(candidate, "status", "")? == "household_voice_candidate" {
            let raw = text(candidate, "member_id", "")?;
            let id = raw.trim();
            if id.is_empty() {
                return Ok(None);
            }
            if active.contains(id)? {
                return Ok(Some(id.into()));
            }
            let name = id.to_lowercase();
            let mut found = None;
            for (key, member) in active.iter() {
                let key = key.extract::<String>()?;
                let short = key.strip_prefix("owner-").unwrap_or(&key);
                let short = short.strip_prefix("family-").unwrap_or(short);
                let display = text(member.cast::<PyDict>()?, "display_name", "")?;
                if name == short.to_lowercase() || name == display.trim().to_lowercase() {
                    if found.is_some() {
                        return Ok(None);
                    }
                    found = Some(key);
                }
            }
            return Ok(found
                .or_else(|| (id.starts_with("owner-") || id.starts_with("family-")).then(|| id.into())));
        }
    }
    let mut first = None;
    for (key, member) in active.iter() {
        let id = key.extract::<String>()?;
        if owner {
            if id.starts_with("owner-")
                || matches!(text(member.cast::<PyDict>()?, "role", "")?.as_str(), "owner" | "gezinshoofd")
            {
                return Ok(Some(id));
            }
            if first.is_none() {
                first = Some(id)
            }
        } else if pocket && id.starts_with("family-") {
            return Ok(Some(id));
        }
    }
    Ok(first)
}

type Frame<'p> = (Bound<'p, PyBytes>, String, String, String, bool);
#[pyfunction]
fn stage_frame_request<'p>(payload: &Dict<'p>) -> PyResult<Frame<'p>> {
    let py = payload.py();
    let invalid = || bad("Ongeldig of te groot camerabeeld");
    let image = payload.get_item("image_b64")?.ok_or_else(invalid)?;
    let raw = image.extract::<&str>().map_err(|_| invalid())?.trim();
    if !(64..=1750000).contains(&raw.len()) {
        return Err(invalid());
    }
    let bytes = decode(py, raw).map_err(|_| bad("Ongeldige base64-afbeelding"))?;
    if !(64..=1250000).contains(&bytes.as_bytes().len()) {
        return Err(bad("Camerabeeld valt buiten de toegestane grootte (max 1.25 MB)"));
    }
    let mime = text(payload, "media_type", "image/jpeg")?.trim().to_lowercase();
    if !matches!(mime.as_str(), "image/jpeg" | "image/png") {
        return Err(bad("Alleen JPEG- en PNG-camerabeelden worden ondersteund"));
    }
    let prompt = clip(text(payload, "text", "")?.trim(), 2000);
    let source = clip(text(payload, "source_label", "")?.trim(), 64);
    let context = payload.get_item("context_only")?.is_some_and(|v| v.is(PyBool::new(py, true)));
    Ok((bytes, mime, prompt, if source.is_empty() { "Eva Pocket camera".into() } else { source }, context))
}

#[pyfunction]
fn stage_effects<'p>(
    manager: &Obj<'p>,
    viewer: &Obj<'p>,
    prompt: &str,
    speaker: &Obj<'p>,
    vision: bool,
) -> PyResult<(bool, Obj<'p>, f64)> {
    let py = manager.py();
    let shield = manager
        .getattr("biometrics")?
        .call_method0("is_privacy_shield_active")?
        .get_item(0)?
        .is_truthy()?;
    if vision && (shield || prompt.is_empty()) {
        return Ok((shield, PyList::empty(py).into_any(), 0.));
    }
    let private = vision || matches!(viewer.getattr("kind")?.extract::<&str>()?, "owner" | "private_stage");
    let mut label = viewer.getattr("label")?.extract::<String>()?;
    if private {
        if let Ok(candidate) = speaker.cast::<PyDict>() {
            if text(candidate, "status", "")? == "household_voice_candidate" {
                label = text(candidate, "display_name", &label)?
            }
        }
    }
    let start = Instant::now();
    let effects = manager.call_method(
        "apply_spoken_stage_side_effects",
        (prompt,),
        Some(&row!(py, speaker_name = label, allow_private = private && !shield)),
    )?;
    Ok((shield, effects, start.elapsed().as_secs_f64() * 1000.))
}

#[pyfunction]
fn stage_vision_ack<'p>(
    context: &Dict<'p>,
    receipt: &Obj<'p>,
    stage: &Dict<'p>,
    effects: &Obj<'p>,
    context_only: bool,
) -> PyResult<Dict<'p>> {
    let reply = row!(
        stage.py(),
        observation_id = context.as_any().get_item("observation_id")?,
        expires_at = context.as_any().get_item("expires_at")?,
        vision_backend = receipt.getattr("backend")?,
        vision_latency_ms = receipt.getattr("latency_ms")?,
        stage = stage
    );
    if context_only {
        reply.set_item("contract", "EvaHoloStageVisionTurn/v1")?;
        reply.set_item("context_only", true)?;
    } else {
        reply.set_item("type", "vision_ack")?;
        reply.set_item("effects", effects)?;
    }
    Ok(reply)
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<StageVisuals>()?;
    m.add_function(wrap_pyfunction!(stage_turn_request, m)?)?;
    m.add_function(wrap_pyfunction!(stage_initial_state, m)?)?;
    m.add_function(wrap_pyfunction!(stage_origin, m)?)?;
    m.add_function(wrap_pyfunction!(stage_grant, m)?)?;
    m.add_function(wrap_pyfunction!(stage_utterance, m)?)?;
    m.add_function(wrap_pyfunction!(stage_view, m)?)?;
    m.add_function(wrap_pyfunction!(stage_select_member, m)?)?;
    m.add_function(wrap_pyfunction!(stage_frame_request, m)?)?;
    m.add_function(wrap_pyfunction!(stage_effects, m)?)?;
    m.add_function(wrap_pyfunction!(stage_vision_ack, m)?)
}
