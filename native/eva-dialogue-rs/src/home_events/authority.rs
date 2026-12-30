//! Read-only family membership is not permission to control a device. Always
//! check the current principal and audience again before releasing a reply.
use super::*;
fn fast(py: Python<'_>) -> PyResult<Bound<'_, PyModule>> {
    py.import("eva.providers.smart_home_fast_actions")
}
fn attr<'p>(obj: &Obj<'p>, key: &str) -> PyResult<Obj<'p>> {
    match obj.getattr(key) {
        Ok(v) => Ok(v),
        Err(e) if e.is_instance_of::<pyo3::exceptions::PyAttributeError>(obj.py()) => Ok(none(obj.py())),
        Err(e) => Err(e),
    }
}
#[pyfunction]
fn ha_authority(provider: &Obj<'_>, turn: &Obj<'_>, mode: &str) -> PyResult<bool> {
    let py = provider.py();
    let ha = provider.getattr("_ha")?;
    if ha.is_none() {
        return Ok(false);
    }
    let normal = matches!(mode, "read" | "write");
    if normal
        && (fast(py)?.call_method1("guest_turn", (turn,))?.is_truthy()?
            || !ha.getattr("endpoint_url")?.is_truthy()?
            || !ha.getattr("credential")?.is_truthy()?
            || !fast(py)?.call_method1("require_initiative_context", (turn,))?.is_none()
            || !attr(turn, "project_id")?.is_none())
    {
        return Ok(false);
    }
    let principal = attr(turn, "principal_id")?;
    if !principal.is_truthy()? {
        return Ok(false);
    }
    let principal = principal.str()?;
    let audience = turn.getattr("audience")?;
    if !attr(&audience, "principal_id")?.eq(&principal)? {
        return Ok(false);
    }
    let permitted =
        ha.getattr("effect_principal_sha256_allowlist")?.contains(sha_text(principal.as_any())?)?;
    if mode == "allowlist" {
        return Ok(permitted);
    }
    let kind = attr(&audience, "kind")?.extract::<String>().unwrap_or_default();
    let id = attr(turn, "conversation_id")?;
    let conversation = if id.is_none() { String::new() } else { id.str()?.to_string() };
    if mode == "calendar" {
        return Ok(kind == "private_person" && !conversation.starts_with("household:guest:") && permitted);
    }
    if !normal || !matches!(kind.as_str(), "private_person" | "household") || conversation.contains(":-") {
        return Ok(false);
    }
    if mode == "write" {
        return Ok(permitted && ha.getattr("effects_enabled")?.is_truthy()?);
    }
    if permitted {
        return Ok(true);
    }
    if kind != "private_person" {
        return Ok(false);
    }
    let family = || -> PyResult<bool> {
        let settings =
            py.import("eva.application.household_head_settings")?.call_method0("HouseholdHeadSettings")?;
        if !settings.getattr("state_file")?.call_method0("is_file")?.is_truthy()? {
            return Ok(true);
        }
        let options = row!(py,"principal_id"=>principal,"conversation_id"=>conversation);
        let ctx = settings.call_method("build_turn_context", (), Some(&options))?;
        Ok(get(&ctx, "allowed")?.is_truthy()?
            && matches!(val(&ctx, "speaker_role")?.as_str(), "gezinshoofd" | "gezin"))
    };
    match family() {
        Err(e) if e.is_instance_of::<pyo3::exceptions::PyException>(py) => Ok(false),
        result => result,
    }
}
#[pyfunction]
fn ha_reply_status(
    provider: &Obj<'_>,
    turn: &Obj<'_>,
    receipt: &Obj<'_>,
    continuation: bool,
) -> PyResult<bool> {
    let name = fast(turn.py())?.getattr("SMART_HOME_LIVE")?.getattr("name")?;
    if !receipt.getattr("call")?.getattr("name")?.eq(name)? {
        return Ok(false);
    }
    let status = val(&receipt.getattr("output")?, "status")?;
    let allowed = matches!(status.as_str(), "verified" | "partial")
        || continuation
            && matches!(status.as_str(), "authentication_failed" | "target_not_found" | "unavailable");
    Ok(allowed && provider.call_method1("available_for", (turn,))?.is_truthy()?)
}
#[pyfunction]
fn ha_reply<'p>(provider: &Obj<'p>, turn: &Obj<'p>, receipts: &Tup<'p>, text: &Obj<'p>) -> PyResult<Obj<'p>> {
    let py = provider.py();
    let module = fast(py)?;
    let name = module.getattr("SMART_HOME_LIVE")?.getattr("name")?;
    let message = |s: &str| PyString::new(py, s).into_any();
    if !provider.call_method1("available_for", (turn,))?.is_truthy()? {
        return Err(conflict(py, "Smart home authority is unavailable"));
    }
    let mut unconfirmed = false;
    for item in receipts.iter() {
        if !item.getattr("call")?.getattr("name")?.eq(&name)? {
            continue;
        }
        let output = item.getattr("output")?;
        match val(&output, "status")?.as_str() {
            "effect_recovered" => {
                if !provider
                    .call_method("_is_authorized", (turn,), Some(&row!(py,"write_effect"=>true)))?
                    .is_truthy()?
                {
                    return Err(conflict(py, "Light permission has changed"));
                }
                return Ok(message(if flag(&output, "external_state_verified")? {
                    "Ik heb de verlichting opnieuw gecontroleerd. De gevraagde stand is nu bevestigd."
                } else {
                    "De gevraagde stand is niet bevestigd. Ik heb de schakelopdracht niet herhaald."
                }));
            }
            "effect_unconfirmed" => unconfirmed = true,
            _ => {}
        }
    }
    let learned = module.getattr("learned_controls")?;
    if receipts.len() == 1 {
        let item = receipts.get_item(0)?;
        let call = item.getattr("call")?;
        let id = call.getattr("call_id")?.extract::<String>()?;
        if id.starts_with("eva_saved_") {
            let admitted = get(&item.getattr("output")?, "action_admitted")?;
            if admitted.is_instance_of::<PyBool>() && !admitted.is_truthy()? {
                return Ok(text.clone());
            }
            if !provider.call_method1("_may_reuse", (turn, call))?.is_truthy()? {
                return Err(conflict(py, "Device authority changed"));
            }
            let result = learned.call_method1("result", (item,))?;
            return Ok(if result.is_truthy()? {
                result
            } else {
                message("Ik heb nog geen bevestiging van het apparaat.")
            });
        }
        if id.starts_with("eva_lights_") {
            if !provider.call_method1("explicit_action", (turn,))?.eq(call)? {
                return Err(conflict(py, "Light control permission has changed"));
            }
            return module.getattr("house_lights")?.call_method1("light_reply", (turn, item));
        }
    }
    if unconfirmed {
        return Ok(message(
            "Ik heb de stand opnieuw gecontroleerd. De gevraagde wijziging is nog niet bevestigd.",
        ));
    }
    let ha = provider.getattr("_ha")?;
    if !ha.is_none()
        && !receipts.is_empty()
        && provider
            .call_method1("_may_reuse", (turn, receipts.get_item(receipts.len() - 1)?.getattr("call")?))?
            .is_truthy()?
    {
        learned.call_method1("learn", (turn, ha.getattr("endpoint_url")?, receipts, name))?;
    }
    Ok(text.clone())
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    exports!(m, ha_authority, ha_reply_status, ha_reply)
}
