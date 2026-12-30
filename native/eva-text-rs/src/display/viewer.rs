//! Scoped screens use their own grant. Local dashboard fallback is never valid on the LAN proxy.
use super::*;

fn loopback(host: &str) -> bool {
    let host = host.trim().to_ascii_lowercase();
    if host.is_empty() || host == "::1" {
        return true;
    }
    let (name, port) = if let Some(rest) = host.strip_prefix("[::1]") {
        if rest.is_empty() {
            return true;
        }
        let Some(port) = rest.strip_prefix(':') else { return false };
        ("[::1]", port)
    } else {
        host.split_once(':').unwrap_or((&host, "80"))
    };
    matches!(name, "localhost" | "127.0.0.1" | "[::1]" | "testserver") && port.parse::<u16>().is_ok()
}
#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn display_viewer<'p>(
    request: &Obj<'p>,
    access: &Obj<'p>,
    mgr: &Obj<'p>,
    authority: bool,
    mode: &str,
    modes: &Obj<'p>,
    cookie: &str,
    model: &Obj<'p>,
) -> PyResult<Obj<'p>> {
    let py = request.py();
    let headers = request.getattr("headers")?;
    let token = headers.call_method1("get", ("x-holostage-token",))?;
    let from_cookie = !token.is_truthy()?;
    let token = if from_cookie { request.getattr("cookies")?.call_method1("get", (cookie,))? } else { token };
    if token.is_truthy()? {
        let grant = mgr.call_method1("authenticate_device_token", (token.call_method0("strip")?,))?;
        if !grant.is_none() {
            let d = grant.cast::<PyDict>()?;
            let kind = if grant.get_item("allow_private_cards_when_alone")?.is_truthy()? {
                "private_stage"
            } else {
                "ambient_stage"
            };
            let form = get(d, "form_factor")?;
            let ff = if modes.contains(&form)? { form.extract::<&str>()? } else { mode };
            let attrs = kw!(
                py,
                kind = kind,
                label = grant.get_item("label")?.str()?,
                form_factor = ff,
                used_cookie = from_cookie,
                grant_id = grant.get_item("grant_id")?.str()?,
                room_id = text(d, "room_id", "woonkamer")?,
                allow_owner_voice = truth(d, "allow_owner_voice")?
            );
            return model.call((), Some(&attrs));
        }
        if !from_cookie {
            return Err(deny("Ongeldige of verlopen HoloStage-schermkoppeling"));
        }
    }
    let host = headers.call_method1("get", ("host", ""))?.extract::<String>()?;
    if headers.call_method1("get", ("x-holostage-lan-proxy",))?.eq("1")? || !loopback(&host) {
        return Err(deny("HoloStage-schermkoppeling vereist op het thuisnetwerk"));
    }
    if !access.getattr("token")?.is_none() {
        access.call_method1("require", (request,))?;
    } else if !authority {
        return Err(deny("HoloStage-authenticatie vereist"));
    }
    model.call(
        (),
        Some(&kw!(
            py,
            kind = "owner",
            label = "Gezinshoofd Cockpit",
            form_factor = mode,
            used_cookie = false
        )),
    )
}

#[pyfunction]
fn display_post(request: &Obj) -> PyResult<Option<(u16, String)>> {
    if request.getattr("query_params")?.is_truthy()? {
        return Ok(Some((422, "Queryparameters niet toegestaan op POST-acties".into())));
    }
    let headers = request.getattr("headers")?;
    let header = |k: &str| headers.call_method1("get", (k, ""))?.extract::<String>();
    if !header("content-type")?
        .split(';')
        .next()
        .unwrap_or("")
        .trim()
        .eq_ignore_ascii_case("application/json")
    {
        return Ok(Some((415, "JSON-verzoek vereist".into())));
    }
    if header("x-holostage-client")? != "1" {
        return Ok(Some((403, "Ontbrekende X-HoloStage-Client beveiligingsheader".into())));
    }
    let origin = header("origin")?;
    if !origin.is_empty() {
        let parsed = request.py().import("urllib.parse")?.call_method1("urlsplit", (origin,))?;
        let source = attr(&parsed, "netloc")?.to_lowercase();
        let host = header("host")?.to_lowercase();
        let default = match attr(&parsed, "scheme")?.as_str() {
            "https" => ":443",
            "http" => ":80",
            _ => "",
        };
        let normalized =
            if !source.ends_with(default) { host.strip_suffix(default).unwrap_or(&host) } else { &host };
        if source.is_empty() || !normalized.is_empty() && source != normalized {
            return Ok(Some((403, "Cross-origin verzoek geweigerd".into())));
        }
    }
    Ok(None)
}
#[pyfunction]
fn display_summary<'p>(snapshot: &Map<'p>) -> PyResult<Map<'p>> {
    let py = snapshot.py();
    let window = get(snapshot, "release_window")?.cast_into::<PyDict>().unwrap_or_else(|_| PyDict::new(py));
    let metrics =
        get(snapshot, "symbiotic_metrics")?.cast_into::<PyDict>().unwrap_or_else(|_| PyDict::new(py));
    let totals = PyDict::new(py);
    let convert = py.import("builtins")?.getattr("int")?;
    for k in ["turns_jaap", "turns_lola", "turns_shared_household"] {
        totals.set_item(k, convert.call1((metrics.call_method1("get", (k, 0))?,))?)?
    }
    Ok(kw!(
        py,
        release_window = &window,
        owner_accepted = truth(&window, "f2_2_owner_accepted")?,
        totals = totals
    ))
}

#[pyfunction]
fn display_shared(
    mgr: &Obj,
    viewer: &Obj,
    mode: &str,
    utterance: &str,
    effects: Vec<String>,
    shielded: bool,
) -> PyResult<String> {
    let reply = if !effects.is_empty() {
        let names =
            effects.iter().map(|s| s.trim_start_matches(['+', '-', ' '])).collect::<Vec<_>>().join(", ");
        format!("Staat erop! Ik heb {names} bijgewerkt.")
    } else if utterance.to_lowercase().contains("boodschap") {
        let state = run!(
            mgr,
            build_stage_state,
            viewer_kind = viewer.getattr("kind")?,
            viewer_label = viewer.getattr("label")?,
            form_factor = mode,
            allow_owner_voice = viewer.getattr("allow_owner_voice")?
        );
        let mut open = vec![];
        for item in rows(state.get_item("cards")?.cast::<PyDict>()?, "shopping_list")? {
            if !truth(&item, "checked")? {
                open.push(text(&item, "label", "")?)
            }
        }
        if open.is_empty() {
            "De boodschappenlijst is op dit moment leeg.".into()
        } else {
            format!("Op de boodschappenlijst staat nu: {}.", open.join(", "))
        }
    } else if shielded {
        "Het privéschild staat nu aan omdat er een omstander of onbekende stem aanwezig is. Gedeelde kaarten zoals de boodschappenlijst werken gewoon; privézaken blijven afgeschermd.".into()
    } else {
        "Dit scherm staat in gedeelde huiskamermodus. Zeg bijvoorbeeld wat ik op de boodschappenlijst mag zetten, of gebruik Start gesprek op je pc voor een volledig gesprek.".into()
    };
    let private = (viewer.getattr("kind")?.eq("owner")?
        || viewer.getattr("allow_owner_voice")?.is_truthy()?)
        && (shielded
            || mgr
                .getattr("biometrics")?
                .call_method0("is_privacy_shield_active")?
                .get_item(0)?
                .is_truthy()?);
    run!(
        mgr,
        record_stage_utterance,
        eva_text = &reply,
        speaker_text = if private { "" } else { utterance },
        privacy_level = "shared"
    );
    Ok(reply)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(display_viewer, m)?)?;
    m.add_function(wrap_pyfunction!(display_post, m)?)?;
    m.add_function(wrap_pyfunction!(display_summary, m)?)?;
    m.add_function(wrap_pyfunction!(display_shared, m)?)
}
