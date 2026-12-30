//! Prepare local onboarding edits. The host checks guest access and owns the
//! journal, signed identity lifecycle and every external effect.
use super::Obj;
use pyo3::{
    prelude::*,
    types::{PyDict, PyList},
};
use std::collections::HashSet;
type Map<'p> = Bound<'p, PyDict>;

fn text(d: &Map<'_>, key: &str, fallback: &str) -> PyResult<String> {
    match d.get_item(key)? {
        Some(v) if v.is_truthy()? => v.str()?.extract(),
        _ => Ok(fallback.to_owned()),
    }
}
fn flag(d: &Map<'_>, key: &str) -> PyResult<bool> {
    d.get_item(key)?.map_or(Ok(false), |v| v.is_truthy())
}
fn list(d: &Map<'_>, key: &str) -> PyResult<Vec<String>> {
    match d.get_item(key)? {
        Some(v) if v.is_truthy()? => v.extract(),
        _ => Ok(Vec::new()),
    }
}
fn limit(s: &str, n: usize) -> String {
    s.chars().take(n).collect()
}
fn change<'p>(py: Python<'p>, kind: &str, title: &str, summary: &str) -> PyResult<Map<'p>> {
    let out = PyDict::new(py);
    out.set_item("kind", kind)?;
    out.set_item("title", title)?;
    out.set_item("summary", summary)?;
    out.set_item("undoable", true)?;
    Ok(out)
}

fn character<'p>(current: &Map<'p>, preset: &str, keep_note: bool) -> PyResult<Map<'p>> {
    let out = PyDict::new(current.py());
    out.set_item("preset_id", preset)?;
    out.set_item("display_name", text(current, "display_name", "Eva")?)?;
    out.set_item("custom_rules", text(current, "custom_rules", "")?)?;
    if keep_note {
        out.set_item("persona_note", text(current, "persona_note", "")?)?;
    }
    Ok(out)
}

#[pyfunction]
fn install_preset<'p>(
    current: &Map<'p>,
    profile: &Map<'p>,
    preset: &Obj<'p>,
) -> PyResult<(Map<'p>, Map<'p>, String)> {
    let id = preset.getattr("preset_id")?.extract::<String>()?;
    let label = preset.getattr("label")?.extract::<String>()?;
    let tagline = preset.getattr("tagline")?.extract::<String>()?;
    let owner = text(profile, "owner_name", "Jaap")?;
    let family = list(profile, "family_members")?;
    let people = if family.is_empty() { String::new() } else { format!(" en {}", family.join(", ")) };
    let sample=match id.as_str(){
        "warm_huisgenoot"=>format!("Zo klink ik als warme huisgenoot, {owner}! Ik let op de gezelligheid voor jou{people}, denk proactief mee en houd het lekker huiselijk."),
        "nuchter_direct"=>format!("Helder, {owner}. Geen omhaal, droge humor waar het past, en direct tot de kern. Zeg maar wat we vandaag regelen."),
        "creatief_nieuwsgierig"=>format!("Oeh, leuk {owner}! Met dit karakter daag ik jullie af en toe speels uit en kom ik met verrassende ideeën voor in huis{people}."),
        "kalm_zorgvuldig"=>format!("Begrepen, {owner}. Ik regel alles stil en betrouwbaar op de achtergrond en trek alleen aan de bel als het echt belangrijk is."),
        _=>format!("Ik ben {}, klaar voor jullie!",text(current,"display_name","Eva")?),
    };
    let record = change(current.py(), "character", &format!("Karakter gekozen · {label}"), &tagline)?;
    Ok((character(current, &id, false)?, record, sample))
}

#[pyfunction]
fn install_intro<'p>(
    state: &Map<'p>,
    current: &Map<'p>,
    intro: &Map<'p>,
    kind: &str,
) -> PyResult<Option<(Map<'p>, Option<Map<'p>>, Map<'p>)>> {
    if !flag(intro, "owner_name")? && !flag(intro, "family_members")? && !flag(intro, "eva_name")? {
        return Ok(None);
    }
    let py = state.py();
    let profile = state.as_any().get_item("profile")?.cast_into::<PyDict>()?;
    let owner = text(intro, "owner_name", &text(&profile, "owner_name", "Jaap")?)?;
    let mut family = list(&profile, "family_members")?;
    let mut seen: HashSet<_> = family.iter().map(|name| name.to_lowercase()).collect();
    seen.insert(owner.to_lowercase());
    for name in list(intro, "family_members")? {
        if seen.insert(name.to_lowercase()) {
            family.push(name);
        }
    }
    let data = PyDict::new(py);
    data.set_item("owner_name", &owner)?;
    data.set_item("installation_name", text(&profile, "installation_name", &format!("Eva bij {owner}"))?)?;
    data.set_item("family_members", &family)?;
    data.set_item("language", text(&profile, "language", "nl-NL")?)?;
    data.set_item("time_zone", text(&profile, "time_zone", "Europe/Amsterdam")?)?;
    data.set_item("tier", state.as_any().get_item("hardware")?.get_item("tier")?)?;
    let name = text(intro, "eva_name", "")?;
    let preset = text(intro, "preset_hint", "")?;
    let update = if !name.is_empty() || (!preset.is_empty() && kind != "tone_preference") {
        let edit = if preset.is_empty() { current.copy()? } else { character(current, &preset, false)? };
        if preset.is_empty() {
            edit.set_item("preset_id", text(current, "preset_id", "warm_huisgenoot")?)?;
        }
        edit.set_item(
            "display_name",
            if name.is_empty() { text(current, "display_name", "Eva")? } else { name.clone() },
        )?;
        edit.set_item("custom_rules", text(current, "custom_rules", "")?)?;
        Some(edit)
    } else {
        None
    };
    let mut summary = format!("Eigenaar: {owner}");
    if !family.is_empty() {
        summary.push_str(&format!(" · Gezin: {}", family.join(", ")));
    }
    if !name.is_empty() {
        summary.push_str(&format!(" · Naam: {name}"));
    }
    Ok(Some((data, update, change(py, "household_intro", "Ik heb je gehoord · Gezin & Naam", &summary)?)))
}

#[pyfunction]
fn install_preference<'p>(
    current: &Map<'p>,
    intent: &Map<'p>,
) -> PyResult<(String, Option<Map<'p>>, Map<'p>)> {
    let py = current.py();
    let rule = text(intent, "kind", "")? == "household_rule";
    let key = if rule { "rule_text" } else { "summary" };
    let summary = intent.as_any().get_item(key)?.str()?.to_string();
    let (kind, label, edit) = if rule {
        let rules = text(current, "custom_rules", "")?;
        let mut lines: Vec<_> = rules.lines().map(str::trim).filter(|s| !s.is_empty()).collect();
        let lower = summary.to_lowercase();
        if !lines.iter().any(|s| s.to_lowercase() == lower) {
            lines.push(&summary);
        }
        lines.truncate(20);
        let edit = current.copy()?;
        edit.set_item("custom_rules", lines.join("\n"))?;
        ("household_rule", "Huisafspraak", Some(edit))
    } else {
        let preset = text(intent, "preset_hint", "")?;
        let edit = if preset.is_empty() || preset == text(current, "preset_id", "")? {
            None
        } else {
            Some(character(current, &preset, true)?)
        };
        ("tone_preference", "Spreekstijl", edit)
    };
    let undo = format!("{label}: {}", limit(&summary, 60));
    Ok((undo, edit, change(py, kind, &format!("Ik heb je gehoord · {label}"), &summary)?))
}

#[pyfunction]
fn install_module_result<'p>(
    result: &Map<'p>,
    voice: bool,
) -> PyResult<(bool, &'static str, &'static str, Map<'p>)> {
    let failed =
        voice && matches!(text(result, "ha_reason", "")?.as_str(), "ha_auth_invalid" | "ha_unconfigured");
    let (panel, preset) = if failed {
        ("smart_home", "home_assistant")
    } else if voice {
        ("integrations", "hey_eva")
    } else {
        ("integrations", "modules")
    };
    let title = if voice { "Hey Eva & Huiskamerspeakers" } else { "Eva-module bijgewerkt" };
    let record = change(
        result.py(),
        "module_toggle",
        &format!("Ik heb je gehoord · {title}"),
        &text(result, "detail", "")?,
    )?;
    Ok((!voice || flag(result, "voice_was_off")?, panel, preset, record))
}

#[pyfunction]
fn install_speaker<'p>(
    members: &Bound<'p, PyList>,
    hint: &Obj<'p>,
) -> PyResult<(String, bool, Option<Map<'p>>)> {
    let py = members.py();
    let mut owner = None;
    let hint = hint.cast::<PyDict>().ok();
    let status = if let Some(h) = hint { text(h, "status", "")? } else { String::new() };
    let selected = if let Some(h) = hint { text(h, "member_id", "")? } else { String::new() };
    let mut name = None;
    for member in members.iter() {
        let Ok(member) = member.cast::<PyDict>() else { continue };
        if owner.is_none() && text(member, "role", "")? == "gezinshoofd" {
            owner = Some((text(member, "member_id", "owner-jaap")?, flag(member, "voice_enrolled")?));
        }
        if !selected.is_empty() && selected == text(member, "member_id", "")? {
            name = Some(text(member, "display_name", "")?);
        }
    }
    let matched = if let (Some(h), Some(display)) =
        (hint, name.filter(|_| status == "household_voice_candidate"))
    {
        let out = PyDict::new(py);
        let percent = if flag(h, "similarity_pct")? {
            let value =
                py.get_type::<pyo3::types::PyInt>().call1((h.as_any().get_item("similarity_pct")?,))?;
            if value.gt(100)? {
                100
            } else if value.lt(0)? {
                0
            } else {
                value.extract::<i32>()?
            }
        } else {
            90
        };
        out.set_item("status", status)?;
        out.set_item("member_id", selected)?;
        out.set_item("display_name", display)?;
        out.set_item("similarity_pct", percent)?;
        Some(out)
    } else if status == "unknown_voice" {
        let out = PyDict::new(py);
        out.set_item("status", status)?;
        out.set_item("similarity_pct", 0)?;
        Some(out)
    } else {
        None
    };
    let (id, enrolled) = owner.unwrap_or_else(|| ("owner-jaap".to_owned(), false));
    Ok((id, enrolled, matched))
}

#[pyfunction]
fn install_identity(profile: &Map<'_>, character: &Map<'_>, catalog: &Obj<'_>) -> PyResult<String> {
    let id = text(character, "preset_id", "")?;
    let mut template = catalog.get_item(0)?.getattr("description_template")?.extract::<String>()?;
    for entry in catalog.try_iter()? {
        let entry = entry?;
        if entry.getattr("preset_id")?.eq(&id)? {
            template = entry.getattr("description_template")?.extract()?;
            break;
        }
    }
    let owner = text(profile, "owner_name", "het gezinshoofd")?;
    let family = list(profile, "family_members")?;
    let location = if family.is_empty() {
        format!("Je bent de persoonlijke digitale huisgenoot van {owner}.")
    } else {
        format!("Je woont digitaal in huis bij {owner} en {}.", family.join(", "))
    };
    let mut parts = vec![template, location];
    match text(character, "proactivity", "balanced")?.as_str() {
        "quiet" => parts.push("Blijf rustig op de achtergrond tot je aangesproken wordt.".into()),
        "proactive" => parts.push("Neem passend en behulpzaam initiatief wanneer iets opvalt.".into()),
        _ => (),
    }
    let rules = text(character, "custom_rules", "")?;
    if !rules.trim().is_empty() {
        parts.push(format!("Huisafspraken: {}", rules.trim().lines().collect::<Vec<_>>().join(" ")));
    }
    Ok(parts.join(" "))
}

#[pyfunction]
fn install_awareness(
    modules: &Map<'_>,
    hostname: &str,
    cpu: usize,
    ram: &str,
    health: &str,
    probe: &Obj<'_>,
    services: &Obj<'_>,
    skills: usize,
    creations: usize,
    summary: &Map<'_>,
) -> PyResult<Vec<String>> {
    let instruction="Handel zelfstandig: voer duidelijke opdrachten direct uit zonder overbodige tegenvraag. Alleen bij een open ontwerp- of bouwwens (zoals een nieuw dashboard) mag je eerst 1-2 korte vragen stellen als het doel nog openstaat.";
    let host=format!("Eigen omgeving: Je draait lokaal op thuisnetwerk-host '{hostname}' ({cpu} CPU-cores, {ram} GB RAM, lokale Postgres & Hindsight). Vraag het gezin nooit of je lokaal, op een externe server of in Docker draait.");
    let smart = modules.as_any().get_item("smart_home")?.cast_into::<PyDict>()?;
    let url = text(&smart, "url", "")?;
    let home = if !probe.is_none() {
        let probe = probe.cast::<PyDict>()?;
        let reach = if flag(probe, "reachable")? {
            format!("al gevonden op {}", text(probe, "url", "")?)
        } else {
            "nog niet gekoppeld".to_owned()
        };
        format!("Home Assistant: {reach}, wacht op koppeling. Vraag NOOIT tokens in de chat en zeg NOOIT dat je niet kunt koppelen: wijs naar het beveiligde 'Koppelingen & Kluis'-venster rechts.")
    } else if health == "auth_invalid" {
        format!("Home Assistant: bereikbaar op {url}, maar het opgeslagen Long-Lived Token geeft HTTP 401 (verlopen of ingetrokken). Wijs rustig naar de 1-klik herstelkaart rechts op het scherm (geen token in chat!).")
    } else {
        let mode = if flag(&smart, "allow_effects")? { "lezen en bedienen" } else { "alleen lezen" };
        format!("Home Assistant: ACTIEF gekoppeld op {url} ({mode}). Gebruik direct je Home Assistant-tools om sensoren te lezen of lampen/schakelaars te bedienen.")
    };
    let mut titles = Vec::new();
    for service in services.try_iter()? {
        let service = service?;
        let d = service.cast::<PyDict>()?;
        if flag(d, "has_credential")? {
            titles.push(service.get_item("title")?.extract::<String>()?);
        }
        if titles.len() == 6 {
            break;
        }
    }
    let names =
        if titles.is_empty() { "nog geen extra kluis-diensten".to_owned() } else { titles.join(", ") };
    let vault=format!("Koppelingen & Kluis: Actief ({names}). Voor Samba (`smb`), SSH/SFTP (`ssh`), UniFi, agenda, e-mail of REST-API's: gebruik `use_vault_service`, `$EVA_SVC_<ID>_*` in je shell, of `request_owner_connection`.");
    let counts = if skills > 0 || creations > 0 {
        format!(" ({skills} skills, {creations} creaties)")
    } else {
        String::new()
    };
    let build=format!("Volledige Omgevingscontrole{counts}: Gebruik `voer_systeem_en_engineering_uit` (`bash` + `sudo`), `use_vault_service` (`home_assistant`/`smb`/`ssh`), `bestuur_echte_browser` (incl. lokaal HA-scherm) en `maak_en_publiceer_creatie`. Meld echte auth-blokkades 1x kort zonder herhaalscripts.");
    let trees = summary.as_any().get_item("trees_count")?.str()?.to_string();
    let incidents = summary.as_any().get_item("open_incidents_count")?.str()?.to_string();
    let repair=format!("AIDE² Zelfherstel & Zelf-Update ({trees} bomen, {incidents} open fouten): Loop je vast op een fout of wil je jezelf of een vaardigheid verbeteren/updaten? Gebruik direct `aide2_zelfontwikkeling_en_herstel` (sandbox AST/pytest + auto-rollback)!");
    let voice = modules.as_any().get_item("voice")?.cast_into::<PyDict>()?;
    let status = if !flag(&voice, "enabled")? {
        "uit"
    } else if flag(&voice, "ha_auto_configured")? {
        "gekoppeld"
    } else {
        "aan"
    };
    let work = modules.as_any().get_item("digital_work")?.cast_into::<PyDict>()?;
    let active = if flag(&work, "enabled")? { "AAN" } else { "UIT" };
    let capabilities=format!("Eigen Eva-modules: Browser/3D-Podium WebRTC Live-Stem (juniper)=ACTIEF; HA VoicePE-satellieten={status}; Zelfstandig Werk={active}. Zet modules zo nodig zelf aan via `use_vault_service(service_id='eva_modules')`.");
    Ok([instruction, &host, &home, &vault, &capabilities, &build, &repair]
        .into_iter()
        .map(|s| limit(s, 270))
        .collect())
}

#[pyfunction]
fn install_vault_service<'p>(
    d: &Map<'p>,
    id: &str,
    secret: &str,
    probe: bool,
) -> PyResult<Option<Map<'p>>> {
    if !d.as_any().call_method1("get", ("service_id",))?.eq(id)? || !flag(d, "default_url")? {
        return Ok(None);
    }
    let mode = text(d, "auth_mode", "api_key")?;
    let (user, secret) = if matches!(mode.as_str(), "basic_auth" | "imap_password") {
        secret.split_once(':').unwrap_or(("", secret))
    } else {
        ("", secret)
    };
    let config = PyDict::new(d.py());
    config.set_item("service_id", id)?;
    config.set_item("title", text(d, "title", id)?)?;
    config.set_item("service_kind", text(d, "service_kind", "rest_api")?)?;
    config.set_item("base_url", text(d, "default_url", "")?)?;
    config.set_item("auth_mode", mode)?;
    config.set_item("username", user)?;
    config.set_item("secret", secret)?;
    config.set_item("run_probe", probe)?;
    Ok(Some(config))
}

#[pyfunction]
fn install_vault_reply<'p>(py: Python<'p>, id: &str, saved: bool) -> PyResult<Map<'p>> {
    let changes = PyList::empty(py);
    let response = PyDict::new(py);
    if saved {
        let note = change(
            py,
            "vault_secret",
            "🔐 Versleuteld opgeslagen in Kluis",
            &format!("Geheime sleutel gekoppeld aan '{id}'"),
        )?;
        note.set_item("undoable", false)?;
        note.set_item("change_id", "")?;
        changes.append(note)?;
        response.set_item("conjure_panel", py.None())?;
        response.set_item("reply_text",format!("Veilig AES-256 versleuteld opgeslagen in mijn kluis voor '{id}' — volledig buiten het taalmodel en het gesprekslogboek om!"))?;
    } else {
        response.set_item("conjure_panel", "integrations")?;
        response.set_item("reply_text","Gebruik het beveiligde Koppelingen & Kluis-venster rechts op je scherm, of typ `/kluis <dienst-id> <wachtwoord-of-sleutel>`.")?;
    }
    response.set_item("ok", true)?;
    response.set_item("applied_changes", changes)?;
    response.set_item("voice_enrolled", false)?;
    response.set_item("speaker_match", py.None())?;
    Ok(response)
}

// The file settings and the public live character share normalization but not
// a schema. Only explicit presentation fields are allowed in the live file.
fn list_or<'p>(d: &Map<'p>, key: &str, fallback: &Obj<'p>) -> PyResult<Obj<'p>> {
    let values = match d.get_item(key)? {
        Some(value) if value.is_truthy()? => value,
        _ => fallback.clone(),
    };
    d.py().get_type::<PyList>().call1((values,))
}

#[pyfunction]
fn install_style_input<'p>(
    stored: &Obj<'p>,
    profile: &Map<'p>,
    preset: &Obj<'p>,
    pack: &Obj<'p>,
    now: &str,
) -> PyResult<(Map<'p>, Map<'p>)> {
    let py = profile.py();
    let live = pack.is_none();
    let current = if stored.is_none() { PyDict::new(py) } else { stored.cast::<PyDict>()?.copy()? };
    let preset_id = if live {
        "warm_huisgenoot".to_owned()
    } else {
        preset.getattr("preset_id")?.extract::<String>()?
    };
    let id = text(&current, "preset_id", &preset_id)?;
    let display =
        if live { "Eva".to_owned() } else { pack.getattr("display_name")?.extract::<String>()? };
    let name = text(&current, "display_name", &display)?;
    let initiative = text(&current, "proactivity", &preset.getattr("proactivity")?.extract::<String>()?)?;
    let humour = text(&current, "humour", &preset.getattr("humour")?.extract::<String>()?)?;
    let qualities = list_or(&current, "voice_qualities", &preset.getattr("voice_qualities")?)?;
    let traits = list_or(&current, "temperament", &preset.getattr("temperament")?)?;
    let mut owner = text(profile, "owner_name", "de eigenaar")?;
    let mut family = list(profile, "family_members")?;
    if live {
        owner = owner.trim().to_owned();
        if owner.is_empty() {
            owner = "de eigenaar".into();
        }
        family = family.into_iter().map(|n| n.trim().to_owned()).filter(|n| !n.is_empty()).collect();
    }
    let style = PyDict::new(py);
    style.set_item("preset_id", id)?;
    style.set_item("display_name", name)?;
    style.set_item("proactivity", initiative)?;
    style.set_item("humour", humour)?;
    style.set_item("voice_qualities", qualities)?;
    style.set_item("temperament", traits)?;
    let result = if live {
        let public = style.copy()?;
        public.set_item("contract", "EvaCharacterLive/v1")?;
        public.set_item("updated_at", now)?;
        public
    } else {
        if stored.is_none() {
            current.update(style.as_mapping())?;
            current.set_item("pronouns", py.get_type::<PyList>().call1((pack.getattr("pronouns")?,))?)?;
            current.set_item("language", pack.getattr("language")?)?;
            current.set_item("custom_rules", "")?;
        }
        current.set_item("pack_version", pack.getattr("pack_version")?)?;
        current
    };
    style.set_item("owner_name", owner)?;
    style.set_item("family_members", family)?;
    let source = if live { stored.cast::<PyDict>()? } else { &result };
    style.set_item("persona_note", text(source, "persona_note", "")?)?;
    if let Some(axes) = source.get_item("personality_axes")? {
        if axes.is_instance_of::<PyDict>() {
            style.set_item("axes", axes)?;
        }
    }
    Ok((result, style))
}

#[pyfunction]
fn install_provider_mode<'p>(
    model: &Map<'p>,
    settings: &Map<'p>,
    subscription: &Map<'p>,
) -> PyResult<(bool, Option<String>, String, String)> {
    let mode = text(model, "mode", "codex")?.trim().to_lowercase();
    let candidate = text(model, "selected_api_id", "")?.trim().to_owned();
    let mut provider = text(subscription, "selected_provider", "openai_codex")?;
    if mode == "codex"
        || !matches!(provider.as_str(), "openai_codex" | "gemini_argon" | "claude_subscription")
    {
        provider = "openai_codex".to_owned();
    }
    let current = settings.get_item("selected_id")?;
    let clear = mode == "codex" && current.as_ref().is_some_and(|id| !id.is_none());
    let select = if mode == "api" && !candidate.is_empty() {
        match settings.get_item("connections")? {
            Some(options) if options.is_truthy()? && options.contains(&candidate)? => {
                !settings.as_any().call_method1("get", ("selected_id",))?.eq(&candidate)?
            }
            _ => false,
        }
    } else {
        false
    };
    Ok((clear || select, select.then_some(candidate), mode, provider))
}

// This decision is deliberately independent of the model. The hint is for
// display and quick responses only; host-side audience checks remain mandatory.
#[pyfunction]
fn install_early_turn<'p>(
    speaker: &Obj<'p>,
    profile: &Map<'p>,
    guest: bool,
    input: &str,
) -> PyResult<Option<(String, String)>> {
    if guest
        || input.is_empty()
        || input.starts_with('/')
        || input
            .split("\n[Eerder in dit lopende spraakgesprek:")
            .next()
            .unwrap_or("")
            .chars()
            .take(281)
            .count()
            > 280
    {
        return Ok(None);
    }
    let mut name = text(profile, "owner_name", "Jaap")?;
    let mut member = String::new();
    if let Ok(hint) = speaker.cast::<PyDict>() {
        if text(hint, "status", "")? == "household_voice_candidate" {
            name = text(hint, "display_name", &name)?;
        }
        member = text(hint, "member_id", "")?;
    }
    Ok(Some((name, member)))
}

#[pyfunction]
fn install_status<'p>(
    state: &Map<'p>,
    status: &Map<'p>,
    ai: bool,
    telegram: &Map<'p>,
    bot: bool,
    ha: bool,
    health: &str,
    lan: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let out = PyDict::new(state.py());
    out.set_item("contract", "EvaLivingStage/v1")?;
    for key in ["wizard_completed", "awakening_completed"] {
        out.set_item(key, flag(state, key)?)?;
    }
    let turns = state.as_any().call_method1("get", ("awakening_turns", 0))?;
    out.set_item("awakening_turns", state.py().get_type::<pyo3::types::PyInt>().call1((turns,))?)?;
    out.set_item("ai_ready", ai)?;
    out.set_item("core_ready", flag(status, "core_ready")?)?;
    out.set_item("applied", flag(state, "last_applied_at")?)?;
    let modules = state.as_any().get_item("modules")?;
    let py = state.py();
    let smart = modules.as_any().get_item("smart_home")?.cast_into::<PyDict>()?;
    let tg = modules.as_any().get_item("telegram")?.cast_into::<PyDict>()?;
    let chat = PyDict::new(py);
    chat.set_item("token_saved", bot)?;
    chat.set_item("bot_username", text(&tg, "bot_username", "")?)?;
    chat.set_item(
        "contacts",
        telegram.get_item("contacts")?.unwrap_or_else(|| PyList::empty(py).into_any()),
    )?;
    let home = PyDict::new(py);
    home.set_item("enabled", flag(&smart, "enabled")?)?;
    home.set_item("url", smart.as_any().call_method1("get", ("url", "http://homeassistant.local:8123"))?)?;
    home.set_item("allow_effects", flag(&smart, "allow_effects")?)?;
    home.set_item("secret_present", ha)?;
    home.set_item("health_status", health)?;
    home.set_item("lan_detected", lan)?;
    home.set_item("family_calendar_entity", text(&smart, "family_calendar_entity", "")?)?;
    let channels = PyDict::new(py);
    channels.set_item("telegram", chat)?;
    channels.set_item("smart_home", home)?;
    out.set_item("channels", channels)?;
    Ok(out)
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(install_preset, m)?)?;
    m.add_function(wrap_pyfunction!(install_intro, m)?)?;
    m.add_function(wrap_pyfunction!(install_preference, m)?)?;
    m.add_function(wrap_pyfunction!(install_module_result, m)?)?;
    m.add_function(wrap_pyfunction!(install_speaker, m)?)?;
    m.add_function(wrap_pyfunction!(install_identity, m)?)?;
    m.add_function(wrap_pyfunction!(install_awareness, m)?)?;
    m.add_function(wrap_pyfunction!(install_vault_service, m)?)?;
    m.add_function(wrap_pyfunction!(install_vault_reply, m)?)?;
    m.add_function(wrap_pyfunction!(install_style_input, m)?)?;
    m.add_function(wrap_pyfunction!(install_provider_mode, m)?)?;
    m.add_function(wrap_pyfunction!(install_early_turn, m)?)?;
    m.add_function(wrap_pyfunction!(install_status, m)?)?;
    Ok(())
}
