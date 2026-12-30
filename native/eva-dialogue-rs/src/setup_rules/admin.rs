//! Authenticated administrator actions and maintenance outcomes. No subprocess,
//! token validation or update operation is performed in this module.
use super::*;

#[pyfunction]
fn setup_action<'p>(d: &Map<'p>, state: &Map<'p>) -> PyResult<(&'static str, Map<'p>)> {
    let py = d.py();
    let op = text(d, "operation", "status")?.trim().to_lowercase();
    match op.as_str() {
        "status" | "list" | "overzicht" => Ok(("status", PyDict::new(py))),
        "connect_ha_hey_eva" | "link_hey_eva" | "koppel_hey_eva" | "hey_eva" => {
            let args = d.copy()?;
            args.set_item("skip_core_restart", true)?;
            Ok(("voice", args))
        }
        "enable_module" | "disable_module" | "toggle_module" | "zet_aan" | "zet_uit" => {
            let id = text(d, "module_id", &text(d, "module", "")?)?.trim().to_lowercase();
            let id = match id.as_str() {
                "spraak" | "hey_eva" | "huiskamerspeakers" | "speakers" => "voice",
                "home_assistant" | "slim_huis" => "smart_home",
                "schermen" | "podium" => "holostage",
                "werk" | "browser" | "zelfstandig_werk" => "digital_work",
                "email" | "e-mail" => "mail",
                other => other,
            };
            let on = match op.as_str() {
                "disable_module" | "zet_uit" => false,
                "enable_module" | "zet_aan" => true,
                _ => d.get_item("enabled")?.map_or(Ok(true), |v| v.is_truthy())?,
            };
            Ok(("toggle", row!(py,"module_id"=>id,"enabled"=>on,"skip_core_restart"=>true)))
        }
        "reload_after_self_update" => Ok(("reload", PyDict::new(py))),
        "modify_eva_setting" => {
            let k = text(d, "kind", "")?.trim().to_lowercase();
            let value = text(d, "value", "")?.trim().to_owned();
            let (action, success, summary) = match k.as_str() {
                "voice" if !value.is_empty() => {
                    ("setting_voice", true, format!("Eva's stemprofiel bijgewerkt naar '{value}'."))
                }
                "character_preset" if !value.is_empty() => {
                    ("setting_character", true, format!("Eva's karakterprofiel bijgewerkt naar '{value}'."))
                }
                "add_rule" if !value.is_empty() => {
                    ("setting_rule", true, format!("Nieuwe huisafspraak toegevoegd: {value}"))
                }
                _ => ("setting_unknown", false, format!("Onbekende instelling '{k}'.")),
            };
            let out = row!(py,"ok"=>success,"summary_nl"=>summary,"value"=>value);
            if action == "setting_voice" {
                let current = section(state, "realtime_voice").unwrap_or_else(|_| PyDict::new(py));
                out.set_item("model", text(d, "model", &text(&current, "model", "gpt-realtime-2.1")?)?)?;
            }
            Ok((action, out))
        }
        _ => Err(bad(py, &format!("onbekende module-actie: {op}"))),
    }
}

#[pyfunction]
fn setup_update_status<'p>(
    py: Python<'p>,
    current: &str,
    remote: &str,
    fetch: bool,
    count: &str,
    log: &str,
    checked_at: &str,
    simulated: bool,
) -> PyResult<Map<'p>> {
    let current = if current.is_empty() { "onbekend" } else { current };
    let remote = if remote.is_empty() { current } else { remote };
    let behind = if current != remote { count.parse::<u64>().unwrap_or_default() } else { 0 };
    let lines = log.lines().map(str::trim).filter(|s| !s.is_empty()).collect::<Vec<_>>();
    let out = row!(py,"ok"=>true,"current_commit"=>current,"remote_commit"=>remote,
        "update_available"=>behind>0,"behind_count"=>behind,"commits"=>lines,"checked_at"=>checked_at);
    if !simulated {
        out.set_item("fetch_ok", fetch)?;
    }
    Ok(out)
}

#[pyfunction]
fn setup_maintenance<'p>(
    py: Python<'p>,
    update: bool,
    simulated: bool,
    blocked: &Obj<'p>,
    restarting: bool,
    services: Vec<String>,
    before: &str,
    after: &str,
) -> PyResult<Map<'p>> {
    let out = row!(py,"ok"=>true,"restarting"=>restarting);
    let detail = if !blocked.is_none() {
        let wait = if update {
            "Wacht een paar seconden tot dit klaar is, of klik op 'Toch direct bijwerken'."
        } else {
            "Wacht heel even tot dit klaar is, of kies 'Toch direct herstarten'."
        };
        out.set_item("deferred_active_work", true)?;
        out.set_item("force_available", true)?;
        out.set_item("active_summary", blocked)?;
        if update {
            out.set_item("updated", false)?;
        }
        format!("Eva is nu bezig met {}. {wait}", blocked.str()?)
    } else if update {
        out.set_item("previous_commit", before)?;
        out.set_item("new_commit", after)?;
        out.set_item("updated", before != after)?;
        if simulated {
            "Simulatie: Eva is bijgewerkt naar de nieuwste versie.".into()
        } else {
            out.set_item("restarted_services", services)?;
            let mut detail = if before != after {
                format!("Eva bijgewerkt van {before} naar {after}.")
            } else {
                format!("Eva staat op versie {after}.")
            };
            detail.push_str(if restarting {
                " De Wizard wordt herstart."
            } else {
                " Herstart van de Wizard kon niet worden ingepland."
            });
            detail
        }
    } else if simulated {
        out.set_item(
            "restarted_services",
            vec!["eva2-local-core.service", "eva2-local-worker.service", "eva2-appliance-wizard.service"],
        )?;
        "Simulatie: Eva-services zijn fris herstart.".into()
    } else {
        let any = restarting || !services.is_empty();
        out.set_item("restarted_services", services)?;
        if any {
            "Eva-services worden fris herstart (~6 sec); het scherm ververst daarna automatisch.".into()
        } else {
            "Herstart aangevraagd; ververs het scherm om de nieuwste versie te laden.".into()
        }
    };
    out.set_item("detail", detail)?;
    Ok(out)
}

#[pyfunction]
fn setup_health<'p>(
    py: Python<'p>,
    installed: bool,
    alive: bool,
    ready: bool,
    body: &Obj<'p>,
    memory: bool,
    health: &Obj<'p>,
    dashboard: bool,
    telegram: bool,
) -> PyResult<Map<'p>> {
    let probe = body.cast::<PyDict>().cloned().unwrap_or_else(|_| PyDict::new(py));
    let hs = health.cast::<PyDict>().cloned().unwrap_or_else(|_| PyDict::new(py));
    let out = row!(py,"installed"=>installed,"core_alive"=>alive,
        "core_ready"=>ready&&get(&probe,"ready")?.is_truthy()?,
        "hindsight_healthy"=>memory&&get(&hs,"status")?.eq("healthy")?,
        "dashboard_proxy_ready"=>dashboard,"telegram_ready"=>telegram,
        "dashboard_url"=>"/internal/v1/dashboard","conversation_url"=>"/internal/v1/dashboard/conversation","holostage_url"=>"/");
    for key in ["database", "memory_projection", "model_provider"] {
        out.set_item(key, probe.get_item(key)?.unwrap_or_else(|| PyString::new(py, "unknown").into_any()))?;
    }
    Ok(out)
}

#[pyfunction]
fn setup_api<'p>(d: &Map<'p>, endpoint: &str, host: &str) -> PyResult<Map<'p>> {
    let mut secret = clean(d, "api_key", "")?;
    if secret.is_empty() && matches!(host, "127.0.0.1" | "::1" | "localhost" | "host.docker.internal") {
        secret = "eva-local-keyless-endpoint".into();
    }
    Ok(row!(d.py(),"kind"=>clean(d,"kind","openai_compatible")?,"label"=>clean(d,"label","Eigen API-model")?,
        "model"=>clean(d,"model","")?,"endpoint"=>endpoint,"api_key"=>secret))
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(setup_action, m)?)?;
    m.add_function(wrap_pyfunction!(setup_update_status, m)?)?;
    m.add_function(wrap_pyfunction!(setup_maintenance, m)?)?;
    m.add_function(wrap_pyfunction!(setup_health, m)?)?;
    m.add_function(wrap_pyfunction!(setup_api, m)?)
}
