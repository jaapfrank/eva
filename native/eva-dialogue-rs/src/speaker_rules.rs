//! Shared speech policy for live conversations and the local realtime bridge.
//! No credentials, household lookups, clocks, or network I/O in this module.
use pyo3::exceptions::PyRuntimeError;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyTuple};
use std::collections::HashSet;

type Row<'p> = Bound<'p, PyDict>;
macro_rules! row {
    ($py:expr, $($k:literal => $v:expr),+ $(,)?) => {{
        let d=PyDict::new($py);
        $(d.set_item($k,$v)?;)+
        d
    }}
}

// Keep required fields and their descriptors together. The same names are
// used in the routing prompt so a renamed tool cannot silently drift apart.
const HOME: &str = "snel_huis_lezen_of_bedienen";
const SKILL: &str = "gebruik_eigen_vaardigheid_of_kluis";
const CORE: &str = "raadpleeg_eva_kern_en_huis";
const CAMERA: &str = "bekijk_camera_beeld";
const PRIVACY: &str = "zet_visite_modus";

enum Param {
    Text(&'static str),
    Optional(&'static str),
    Choice(&'static [&'static str]),
    Flag,
}
use Param::*;

fn tool<'p>(py: Python<'p>, name: &str, description: &str, fields: &[(&str, Param)]) -> PyResult<Row<'p>> {
    let properties = PyDict::new(py);
    let mut required = Vec::new();
    for &(key, ref field) in fields {
        let schema = PyDict::new(py);
        schema.set_item("type", if matches!(field, Flag) { "boolean" } else { "string" })?;
        match field {
            Text(description) | Optional(description) => schema.set_item("description", *description)?,
            Choice(options) => schema.set_item("enum", options.to_vec())?,
            Flag => {}
        }
        if !matches!(field, Optional(_)) {
            required.push(key);
        }
        properties.set_item(key, schema)?;
    }
    let params = row!(py,"type"=>"object","properties"=>properties,"required"=>required);
    Ok(row!(py,"type"=>"function","name"=>name,"description"=>description,"parameters"=>params))
}

#[pyfunction]
fn speaker_tools(py: Python<'_>) -> PyResult<Vec<Row<'_>>> {
    Ok(vec![
        tool(py,HOME,"Lees binnenklimaat, buitenweer of lampstatus via Home Assistant. Bedien lampen, thermostaat of scènes.",&[
            ("actie",Choice(&["lees_klimaat","lees_status","lees_weer","lampen_aan","lampen_uit","dim_lampen","stel_thermostaat_in","activeer_scene"])),
            ("kamer_of_apparaat",Text("Kamer, apparaat of '' voor het hele huis.")),
            ("waarde",Text("Dimpercentage of temperatuur als getal, anders ''.")),
        ])?,
        tool(py,SKILL,"Bestaande Python-skill, kluisdienst (UniFi, agenda, e-mail), modules of gezinskennisbank (handleidingen, codes, recepten, serienummers).",&[
            ("soort",Choice(&["run_capability","list_capabilities","vault_service","knowledge_bank"])),
            ("naam_of_id",Text("Exacte capability_id, service_id of titel/zoekterm.")),
            ("operatie",Text("Dienst bv. summary, clients of today, kennisbank zoeken/opslaan/overzicht, skill run.")),
            ("parameters_json",Text("JSON-object als tekst, bv. {\"inhoud\":\"...\",\"categorie\":\"handleiding\"} of {}.")),
        ])?,
        tool(py,CORE,"Alle overige gesprekken en opdrachten, inclusief geheugen, web, nieuwe koppelingen en programmeren. Wacht stil op het antwoord.",&[
            ("verzoek",Text("Volledig letterlijk verzoek van de spreker.")),
        ])?,
        tool(py,"open_scherm_paneel","Open een paneel op het 3D-scherm.",&[
            ("paneel",Choice(&["integrations","smart_home","rules","family","wizard"])),
        ])?,
        tool(py,CAMERA,"Kijk live via Home Assistant, UniFi Protect of hoofdscherm. Kondig alleen een echte cameracontrole kort aan.",&[
            ("camera_hint",Optional("Naam of plek, 'andere' behalve de vorige, 'alle' voor overzicht of '' voor standaard.")),
            ("vraag",Text("Waarop moet Eva letten?")),
        ])?,
        tool(py,PRIVACY,"Visite-modus en privéschild uitsluitend wijzigen bij expliciet verzoek over visite, gasten, bezoek of privéschild. Nooit bij 'laat maar' of 'dat hoeft niet'.",&[("actief",Flag)])?,
    ])
}

#[pyfunction]
fn speaker_primer<'p>(
    py: Python<'p>,
    lock: &str,
    direction: &str,
    identity: &str,
    name: &str,
    owner: &str,
    user: &str,
    reply: &str,
) -> PyResult<Vec<Row<'p>>> {
    let intro = format!("{lock}\nJe bent {name}, de digitale huisgenoot. {direction} {identity}");
    let mut messages = vec![row!(py,"role"=>"developer","text"=>intro)];
    if !owner.is_empty() {
        messages.push(row!(py,"role"=>"user","text"=>user.replacen("Eva",name,1)));
        messages.push(row!(py,"role"=>"assistant","text"=>reply.replace("{owner}",owner)));
    }
    Ok(messages)
}

#[pyfunction]
fn speaker_prompt(
    codex: bool,
    opening: &str,
    closing: &str,
    mut lines: Vec<String>,
    house: &str,
    recent: Vec<String>,
    owner: Vec<String>,
    rules: &str,
    work: Vec<String>,
    handoff: &str,
) -> String {
    lines.insert(0, opening.to_owned());
    if !codex {
        // The tool schemas describe their arguments. Don't send them twice
        // or instruct the model to speak while the Core is working.
        lines.push(format!(
            "Antwoord kort in de ingestelde taal. Gebruik {HOME} voor klimaat, weer, lampen, thermostaat en scènes. \
             Gebruik {CAMERA} voor camera's en {SKILL} voor bestaande skills, kluis, kennisbank en modules. \
             Modules via vault_service, eva_modules, connect_ha_hey_eva of enable_module met module_id. \
             Gebruik {PRIVACY} uitsluitend op expliciet verzoek over visite, gasten, bezoek of privéschild.\n\
             Geef alle overige verzoeken letterlijk aan {CORE}, ook begroetingen, meedenken, uitleg, firmware, hardwarecontroles, \
             automatisering, Atelier en nieuwe vaardigheden. Kies direct de passende route zonder ongevraagde keuzemenu's. \
             Wacht stil en spreek alleen het vrijgegeven antwoord één keer woordelijk uit. Verzin geen gegevens, resultaten of beloftes.\n\
             Bij duidelijk afscheid zoals 'doei' of 'stop het gesprek' geef je één warme slotzin zonder tegenvraag."
        ));
        lines.push(house.to_owned());
    }
    lines.extend(owner);
    if !codex && !recent.is_empty() {
        lines.push(format!(
            "Recente eigen camerawaarnemingen van jou (onthoud dat je dit net zelf hebt gezien!): {}",
            recent.join(" | ")
        ));
    }
    if !rules.is_empty() {
        lines.push(rules.to_owned());
    }
    if codex {
        lines.push("VERWIJZINGEN: Gebruik eerder werk alleen als de spreker daar duidelijk naar verwijst. Het is geen actueel bewijs.".to_owned());
    }
    lines.extend(work);
    if codex {
        lines.push(handoff.to_owned());
    }
    lines.push(closing.to_owned());
    lines.join("\n")
}

// Plan a complete transition before mutating the session registry. Stable input
// order breaks equal-age ties. A reader never counts as a microphone and never
// survives its parent, including on client replacement and capacity eviction.
type Session = (String, String, String, f64, bool);
#[pyfunction]
fn speaker_retirements(
    rows: Vec<Session>,
    now: f64,
    ttl: f64,
    operation: &str,
    client: &str,
    render: bool,
) -> Vec<String> {
    let mut drop = HashSet::new();
    let mut parents = HashSet::new();
    let mut oldest: Option<(&str, f64)> = None;
    for (id, source, parent, born, exited) in &rows {
        let retire = if operation == "stop" {
            client.is_empty() || id == client
        } else {
            *exited || now - *born > ttl || (operation == "open" && !client.is_empty() && client == source)
        };
        if retire {
            drop.insert(id.as_str());
        } else if parent.is_empty() {
            parents.insert(id.as_str());
            if oldest.is_none_or(|(_, stamp)| *born < stamp) {
                oldest = Some((id.as_str(), *born));
            }
        }
    }
    if operation == "open" && !render && parents.len() >= 2 {
        if let Some((id, _)) = oldest {
            drop.insert(id);
            parents.remove(id);
        }
    }
    rows.iter()
        .filter(|(id, _, parent, _, _)| {
            drop.contains(id.as_str()) || (!parent.is_empty() && !parents.contains(parent.as_str()))
        })
        .map(|r| r.0.clone())
        .collect()
}

#[pyfunction]
fn speaker_models(model: &str, codex: bool) -> Vec<String> {
    let mut result = vec![model.to_owned()];
    let aliases: &[&str] = match (codex, model) {
        (true, "gpt-live-1-codex") => &[],
        (true, _) => &["gpt-live-1-codex"],
        (false, "gpt-realtime-2.1") => &["gpt-realtime", "gpt-4o-realtime-preview"],
        (false, "gpt-realtime-2.1-mini") => &["gpt-realtime-mini", "gpt-4o-mini-realtime-preview"],
        _ => &[],
    };
    result.extend(aliases.iter().map(|s| s.to_string()));
    result
}

const LOCAL_MODEL: &str = "gpt-6.1-sol";
const LOCAL_PROVIDER: &str = "eva_voice";
#[pyfunction]
fn speaker_worker_config(url_json: &str, secret_json: &str) -> String {
    let base="experimental_realtime_webrtc_call_base_url = \"https://chatgpt.com/backend-api/codex\"\nweb_search = \"disabled\"\n\n[features]\nshell_tool = false\napps = false\nplugins = false\nremote_plugin = false\n";
    if url_json.is_empty() || secret_json.is_empty() {
        return base.to_owned();
    }
    format!(
        "model_provider = \"{LOCAL_PROVIDER}\"\nmodel = \"{LOCAL_MODEL}\"\n{base}\n\
         [model_providers.{LOCAL_PROVIDER}]\nname = \"EVA voice bridge\"\nbase_url = {url_json}\n\
         wire_api = \"responses\"\nrequires_openai_auth = true\nsupports_websockets = false\n\
         request_max_retries = 0\nstream_max_retries = 0\n\n\
         [model_providers.{LOCAL_PROVIDER}.http_headers]\n\"X-Eva-Voice-Bridge\" = {secret_json}\n"
    )
}

// Generate only the public request bodies. The host resolves the credential
// pair atomically and supplies it to the login request at the point of use.
#[pyfunction]
fn speaker_bootstrap<'p>(
    py: Python<'p>,
    cwd: &str,
    role: &str,
    local: bool,
) -> PyResult<(Row<'p>, Row<'p>)> {
    let init = row!(py,
        "clientInfo"=>row!(py,"name"=>"eva_stage_realtime","version"=>"1.0.0"),
        "capabilities"=>row!(py,"experimentalApi"=>true));
    let thread = row!(py,"ephemeral"=>true,"cwd"=>cwd,"approvalPolicy"=>"never","sandbox"=>"read-only",
        "environments"=>PyList::empty(py),"dynamicTools"=>PyList::empty(py),"baseInstructions"=>role);
    if local {
        thread.set_item("model", LOCAL_MODEL)?;
        thread.set_item("modelProvider", LOCAL_PROVIDER)?;
        thread.set_item("baseInstructions",format!("{role} Laat alle redenering en acties via de lokale Nederlandse provider lopen. Gebruik geen ingebouwde tools."))?;
    }
    Ok((init, thread))
}

// Separate a previously observed identity from an actual admission. Freshness
// is necessary, but an unknown speaker still has no access to household data.
const CANDIDATE: &str = "household_voice_candidate";
fn text(d: &Row<'_>, k: &str) -> String {
    d.get_item(k).ok().flatten().and_then(|v| v.extract().ok()).unwrap_or_default()
}

#[pyfunction]
fn speaker_observation<'p>(record: &Bound<'p, PyAny>, now: f64, ttl: f64) -> PyResult<Option<Row<'p>>> {
    let Ok(items) = record.cast::<PyTuple>() else {
        return Ok(None);
    };
    if items.len() != 2 {
        return Ok(None);
    }
    let stamp = items.get_item(0)?;
    if !(stamp.is_instance_of::<PyFloat>() || stamp.is_instance_of::<PyInt>())
        || !stamp.extract::<f64>().is_ok_and(|at| super::gate::fresh(at, now, ttl))
    {
        return Ok(None);
    }
    let Ok(identity) = items.get_item(1)?.cast_into::<PyDict>() else {
        return Ok(None);
    };
    if matches!(text(&identity, "status").as_str(), CANDIDATE | "unknown_voice") {
        return Ok(Some(identity.copy()?));
    }
    Ok(None)
}

// A shared microphone must be registered to the observed client. A profile
// preview has no active lease yet, so it additionally requires an owner ID.
#[pyfunction]
fn speaker_access(
    evidence: &Bound<'_, PyAny>,
    observed: &str,
    registry: &Bound<'_, PyAny>,
    session: &str,
    preview: Option<&str>,
) -> PyResult<(&'static str, String)> {
    let deny = |why: &'static str| -> PyResult<(&'static str, String)> { Ok((why, String::new())) };
    let Ok(identity) = evidence.cast::<PyDict>() else {
        return deny("no_current_match");
    };
    if identity.is_empty() {
        return deny("no_current_match");
    }
    if text(identity, "status") != CANDIDATE
        || identity
            .get_item("matched")?
            .is_some_and(|v| v.is_exact_instance_of::<PyBool>() && !v.is_truthy().unwrap_or(true))
    {
        return deny("unverified");
    }
    let member = text(identity, "member_id");
    if let Some(client) = preview {
        if client.is_empty() || observed != client {
            return deny("other_client");
        }
        if member != "owner" && !member.starts_with("owner-") {
            return deny("unverified_audience");
        }
    } else if !session.is_empty() {
        if let Ok(bindings) = registry.cast::<PyDict>() {
            if observed.is_empty() || text(bindings, session) != observed {
                return deny("other_client");
            }
        } else if !observed.is_empty() {
            return deny("other_client");
        }
    }
    Ok(("", member))
}

#[pyfunction]
fn speaker_release(
    registry: &Bound<'_, PyAny>,
    session: &str,
    client: &str,
    tag: &str,
    unresolved: bool,
) -> PyResult<&'static str> {
    let Ok(bindings) = registry.cast::<PyDict>() else {
        return Ok("clear");
    };
    if session.starts_with("rt_gem_") && !bindings.contains(session)? {
        return Ok("ignore");
    }
    if !session.is_empty() && !client.is_empty() && !unresolved {
        if let Some((other, turn)) = tag.split_once(':') {
            if !other.is_empty() && !turn.is_empty() && session != other && text(bindings, other) == client
            {
                return Ok("preserve");
            }
        }
    }
    Ok("clear")
}

const HISTORY: &str = "\n[Eerder in dit lopende spraakgesprek:";
fn fresh(s: &str) -> &str {
    s.split_once(HISTORY).map_or(s, |pair| pair.0).trim()
}
fn fits(s: &str) -> bool {
    s.len() <= 4096 && s.chars().nth(1800).is_none()
}
#[pyfunction]
fn speaker_text(s: &str) -> (&str, Option<&str>) {
    let heard = fresh(s);
    // Drop optional history if needed. Never truncate the speaker's words.
    (heard, if fits(s) { Some(s) } else { fits(heard).then_some(heard) })
}

// An SDP response may precede the RPC acknowledgement. Keep only the most
// recent SDP for the current thread. A terminal event always wins.
#[pyclass(module = "eva_dialogue_rs")]
struct SpeakerRpc {
    target: i64,
    thread: String,
    terminal: bool,
    early: Option<Py<PyDict>>,
}
#[pymethods]
impl SpeakerRpc {
    #[new]
    fn new(target: i64, thread: &str) -> Self {
        Self { target, thread: thread.to_owned(), terminal: false, early: None }
    }
    fn receive<'p>(&mut self, msg: &Row<'p>) -> PyResult<Option<(Row<'p>, Option<Py<PyDict>>)>> {
        if !self.thread.is_empty()
            && msg
                .get_item("params")?
                .and_then(|v| v.cast_into::<PyDict>().ok())
                .is_some_and(|d| text(&d, "threadId") == self.thread)
        {
            match text(msg, "method").as_str() {
                "thread/realtime/error" | "thread/realtime/closed" => self.terminal = true,
                "thread/realtime/sdp" => self.early = Some(msg.clone().unbind()),
                _ => {}
            }
        }
        if !msg.get_item("id")?.is_some_and(|v| v.eq(self.target).unwrap_or(false)) {
            return Ok(None);
        }
        if self.terminal {
            return Err(PyRuntimeError::new_err("ChatGPT Live sloot de verbinding tijdens het openen."));
        }
        if let Some(error) = msg.get_item("error")? {
            let message = error
                .cast::<PyDict>()
                .ok()
                .and_then(|d| d.get_item("message").ok().flatten())
                .filter(|value| value.is_truthy().unwrap_or(false))
                .and_then(|v| v.str().ok()?.extract::<String>().ok())
                .unwrap_or_else(|| "Realtime fout".to_owned());
            return Err(PyRuntimeError::new_err(message));
        }
        let result = match msg.get_item("result")?.filter(|v| v.is_truthy().unwrap_or(false)) {
            Some(v) => msg.py().get_type::<PyDict>().call1((v,))?.cast_into::<PyDict>()?,
            None => PyDict::new(msg.py()),
        };
        Ok(Some((result, self.early.take())))
    }
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<SpeakerRpc>()?;
    m.add_function(wrap_pyfunction!(speaker_tools, m)?)?;
    m.add_function(wrap_pyfunction!(speaker_primer, m)?)?;
    m.add_function(wrap_pyfunction!(speaker_prompt, m)?)?;
    m.add_function(wrap_pyfunction!(speaker_worker_config, m)?)?;
    m.add_function(wrap_pyfunction!(speaker_bootstrap, m)?)?;
    m.add_function(wrap_pyfunction!(speaker_models, m)?)?;
    m.add_function(wrap_pyfunction!(speaker_retirements, m)?)?;
    m.add_function(wrap_pyfunction!(speaker_observation, m)?)?;
    m.add_function(wrap_pyfunction!(speaker_access, m)?)?;
    m.add_function(wrap_pyfunction!(speaker_release, m)?)?;
    m.add_function(wrap_pyfunction!(speaker_text, m)?)?;
    Ok(())
}
