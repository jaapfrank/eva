//! Dashboard request validation and synchronous device actions, after session and CSRF validation.
use super::*;
use std::time::Instant;
type Response<'p> = (String, Map<'p>);
fn enabled(data: &Map, key: &str) -> PyResult<bool> {
    Ok(get(data, key)?.is(PyBool::new(data.py(), true)))
}
fn integer<'p>(d: &Map<'p>, key: &str, fallback: i32) -> PyResult<Obj<'p>> {
    let raw = get(d, key)?;
    if raw.is_instance_of::<PyInt>() && !raw.is_instance_of::<PyBool>() {
        Ok(raw)
    } else {
        Ok(fallback.into_pyobject(d.py())?.into_any())
    }
}
fn camera<'p>(viewer: &Obj<'p>, mgr: &Obj<'p>, d: &Map<'p>, kind: &str) -> PyResult<Map<'p>> {
    if kind == "ambient_stage" {
        return Err(PyPermissionError::new_err("Gedeelde tv-/cast-schermen mogen geen cameratracklets insturen"));
    }
    let py = d.py();
    let raw = get(d, "faces")?;
    let input = raw.cast::<PyList>().map_err(|_| PyValueError::new_err("faces moet een lijst zijn"))?;
    let faces = PyList::empty(py);
    let form = viewer.getattr("form_factor")?;
    let (source, room) = if kind == "private_stage" {
        // A paired screen may provide observations, never a trusted identity or room.
        for item in input.iter().take(8) {
            let Ok(row) = item.cast::<PyDict>() else { continue };
            let clean = row.copy()?;
            clean.set_item("status", "unknown")?;
            clean.set_item("person_label", py.None())?;
            clean.set_item("similarity_ppm", 0)?;
            clean.set_item("margin_ppm", 0)?;
            faces.append(clean)?;
        }
        let grant = viewer.getattr("grant_id")?;
        let source = if grant.is_truthy()? { grant } else { form };
        (format!("stage.{}", source.str()?), viewer.getattr("room_id")?.extract::<String>()?)
    } else {
        for item in input.iter().take(8) {
            faces.append(item)?
        }
        (text(d, "source_id", &format!("stage.{}", form.str()?))?, text(d, "room_id", "woonkamer")?)
    };
    let snap = invoke!(mgr.getattr("biometrics")?, observe_camera_frame, source_id = source, room_id = room, faces = faces);
    if kind == "owner" {
        Ok(dict!(py, biometrics = snap))
    } else {
        Ok(PyDict::new(py))
    }
}

fn cast<'p>(mgr: &Obj<'p>, d: &Map<'p>, launch: bool, query: &Obj<'p>, web: &str, media: &str) -> PyResult<Response<'p>> {
    let id = text(d, "device_id", "")?;
    let mut grant = None;
    let mut url = None;
    if launch {
        let explicit = text(d, "stage_url", "")?;
        if explicit.trim().is_empty() {
            let origin = mgr.call_method0("get_lan_stage_origin")?;
            if !origin.is_truthy()? {
                return Err(PyValueError::new_err("Geen LAN HoloStage-adres ingesteld voor Chromecast-weergave"));
            }
            let issued = tv_grant(mgr, &id, "woonkamer", None)?;
            url = Some(format!("{}{}", origin.str()?, issued.get_item("pair_path")?.str()?));
            grant = Some(issued);
        } else {
            url = Some(explicit.trim().to_owned())
        }
    }
    let app = text(d, "app_id", if url.is_some() { web } else { media })?;
    let kwargs = dict!(d.py(), device_id = id, stage_url = url, app_id = app);
    let result = query.call((mgr.getattr("proprioception")?,), Some(&kwargs)).inspect_err(|_| {
        if let Some(g) = grant {
            let _ = revoke(mgr, &g, None);
        }
    })?;
    Ok((format!("📺 3D Eva staat nu op '{}'.", result.get_item("label")?.str()?), dict!(d.py(), cast = result)))
}

fn owner_only(action: &str) -> bool {
    matches!(
        action,
        "issue_device_token"
            | "revoke_device_grant"
            | "set_device_owner_voice"
            | "enroll_voice_pcm"
            | "enroll_voice_embedding"
            | "delete_voiceprint"
            | "classify_visitor"
            | "set_privacy_shield"
            | "set_lan_stage_origin"
            | "set_public_stage_origin"
            | "cast_query"
            | "cast_launch"
    )
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn stage_dashboard<'p>(
    mgr: &Obj<'p>,
    viewer: &Obj<'p>,
    d: &Map<'p>,
    runtime: &Obj<'p>,
    authority: bool,
    valid: &Obj<'p>,
    modes: &Obj<'p>,
    max_pcm: usize,
    query: &Obj<'p>,
    web: &str,
    media: &str,
) -> PyResult<Response<'p>> {
    let py = mgr.py();
    let kind = viewer.getattr("kind")?.extract::<String>()?;
    let owner = kind == "owner";
    let action = text(d, "action", "")?;
    let action = action.trim();
    if owner_only(action) && (!owner || !authority) {
        return Err(PyPermissionError::new_err(
            "Alleen het gezinshoofd kan biometrie, schermkoppelingen en Cast-acties beheren",
        ));
    }
    let bio = mgr.getattr("biometrics")?;
    let private =
        (owner || kind == "private_stage") && !bio.call_method0("is_privacy_shield_active")?.get_item(0)?.is_truthy()?;
    let field = |k: &str| text(d, k, "");
    let empty = |msg: &str| Ok((msg.to_owned(), PyDict::new(py)));
    match action {
        "conjure_card" | "dismiss_cards" => {
            let show = action == "conjure_card";
            let key = text(d, "card_kind", if show { "" } else { "all" })?;
            let key = key.trim();
            if show && !valid.contains(key)? {
                return Err(PyValueError::new_err("Onbekend kaarttype"));
            }
            mgr.call_method(
                if show { "conjure_card" } else { "dismiss_conjured_card" },
                (key,),
                Some(&dict!(py, allow_private = private)),
            )?;
            empty(if show { "✨ Kaart op het scherm getoverd." } else { "✓ Kaart verborgen." })
        }
        "spoken_side_effects" => {
            let msg = field("text")?;
            let start = Instant::now();
            let effects = mgr.call_method(
                "apply_spoken_stage_side_effects",
                (msg.trim(),),
                Some(&dict!(py, speaker_name = viewer.getattr("label")?, allow_private = private)),
            )?;
            if effects.is_truthy()? {
                if let Ok(ledger) = runtime.getattr("_household_observation") {
                    let _ = ledger.call_method(
                        "record_reflex_hit",
                        (),
                        Some(&dict!(py, latency_ms = start.elapsed().as_secs_f64() * 1000.)),
                    );
                }
            }
            Ok(("✓ Spraakactie verwerkt.".into(), dict!(py, effects = effects)))
        }
        "set_lan_stage_origin" => {
            let saved = mgr.call_method1("set_lan_stage_origin", (field("origin")?,))?;
            Ok(("✓ LAN HoloStage-adres opgeslagen.".into(), dict!(py, lan_stage_origin = saved)))
        }
        "set_public_stage_origin" => {
            let saved = mgr.call_method1("set_public_stage_origin", (field("origin")?,))?;
            Ok(("✓ Publiek HTTPS HoloStage-adres opgeslagen.".into(), dict!(py, public_stage_origin = saved)))
        }
        "shopping_add" => {
            let item = invoke!(
                mgr,
                add_shopping_item,
                label = field("label")?,
                quantity = field("quantity")?,
                added_by = viewer.getattr("label")?
            );
            Ok((
                format!("✓ '{}' op de boodschappenlijst gezet.", item.getattr("label")?.str()?),
                dict!(py, item = as_json(&item)?),
            ))
        }
        "shopping_toggle" | "shopping_remove" | "shopping_clear_checked" => {
            invoke!(
                mgr,
                toggle_or_remove_shopping_item,
                target = field("target")?,
                action = action.trim_start_matches("shopping_")
            );
            empty("✓ Boodschappenlijst bijgewerkt.")
        }
        "summon_spotlight" => {
            let level = privacy(owner && get(d, "privacy_level")?.eq(PRIVATE)?);
            let card = invoke!(
                mgr,
                summon_spotlight_card,
                title = field("title")?,
                body_nl = field("body_nl")?,
                items = labels(d)?,
                theme = text(d, "theme", "spotlight")?,
                privacy_level = level,
                ttl_minutes = integer(d, "ttl_minutes", 60)?
            );
            Ok((
                format!("✨ Kaart '{}' op het podium getoverd.", card.getattr("title")?.str()?),
                dict!(py, card = as_json(&card)?),
            ))
        }
        "dismiss_spotlight" => {
            mgr.call_method("dismiss_spotlight_card", (field("card_id")?,), Some(&dict!(py, allow_private = private)))?;
            empty("✓ Podiumkaart gesloten.")
        }
        "observe_camera_frame" => Ok(("✓ Cameratracklet verwerkt.".into(), camera(viewer, mgr, d, &kind)?)),
        "issue_device_token" => {
            let raw = field("form_factor")?;
            let mode = if modes.contains(raw.as_str())? { raw.as_str() } else { "unifi_screen" };
            let grant = invoke!(
                mgr,
                issue_device_token,
                label = field("label")?,
                form_factor = mode,
                room_id = text(d, "room_id", "woonkamer")?,
                allow_private_cards_when_alone = enabled(d, "allow_private_cards_when_alone")?,
                allow_owner_voice = enabled(d, "allow_owner_voice")?,
                ttl_hours = integer(d, "ttl_hours", 720)?
            );
            let origin = |key: &str| -> PyResult<Option<Obj<'p>>> {
                let s = mgr.call_method0(key)?;
                Ok(s.is_truthy()?.then_some(s))
            };
            let lan = origin("get_lan_stage_origin")?;
            let public = origin("get_public_stage_origin")?;
            let preferred = if mode == "tv_cast" { lan.as_ref().or(public.as_ref()) } else { public.as_ref().or(lan.as_ref()) };
            Ok((
                "🔗 Eenmalige schermkoppeling aangemaakt.".into(),
                dict!(
                    py,
                    issued = grant,
                    lan_stage_origin = lan.as_ref(),
                    public_stage_origin = public.as_ref(),
                    recommended_origin = preferred
                ),
            ))
        }
        "revoke_device_grant" => {
            mgr.call_method1("revoke_device_grant", (field("grant_id")?,))?;
            empty("✓ Schermkoppeling ingetrokken.")
        }
        "set_device_owner_voice" => {
            let grant = mgr.call_method(
                "set_device_owner_voice",
                (field("grant_id")?,),
                Some(&dict!(py, allow_owner_voice = enabled(d, "allow_owner_voice")?)),
            )?;
            let status = if grant.get_item("allow_owner_voice")?.is_truthy()? { "ingeschakeld" } else { "uitgeschakeld" };
            Ok((format!("🎙️ Live spraak {status} voor '{}'.", grant.get_item("label")?.str()?), dict!(py, grant = grant)))
        }
        "enroll_voice_pcm" | "enroll_voice_embedding" => {
            let member = field("member_id")?;
            let speaker = bio.getattr("speaker")?;
            let (result, msg) = if action == "enroll_voice_pcm" {
                let pcm = py
                    .import("base64")?
                    .call_method("b64decode", (field("audio_pcm_b64")?,), Some(&dict!(py, validate = true)))
                    .map_err(|_| PyValueError::new_err("Ongeldige base64 PCM-audio"))?;
                if pcm.len()? > max_pcm {
                    return Err(PyValueError::new_err("Audiofragment overschrijdt 10s limiet"));
                }
                (invoke!(speaker, enroll_pcm, member_id = member, pcm_bytes = pcm), "Lokale stemafdruk bijgewerkt")
            } else {
                let embedding = get(d, "embedding")?;
                if !embedding.is_instance_of::<PyList>() {
                    return Err(PyValueError::new_err("embedding moet een lijst van getallen zijn"));
                }
                (
                    invoke!(speaker, enroll_embedding, member_id = member, embedding = embedding),
                    "Lokale stem-embedding opgeslagen",
                )
            };
            Ok((format!("🎙️ {msg} voor {}.", result.get_item("display_name")?.str()?), dict!(py, enrollment = result)))
        }
        "delete_voiceprint" => {
            let deleted = bio.getattr("speaker")?.call_method1("delete_voiceprint", (field("member_id")?,))?;
            empty(if deleted.is_truthy()? { "🗑️ Stemprofiel gewist." } else { "Geen stemprofiel aanwezig." })
        }
        "classify_visitor" => {
            let class = text(d, "classification", "bekende_buur")?;
            if !matches!(class.as_str(), "unreviewed" | "bekende_buur" | "bezorger" | "genegeerd") {
                return Err(PyValueError::new_err("Ongeldige bezoekersclassificatie"));
            }
            invoke!(
                bio,
                classify_visitor,
                visitor_id = field("visitor_id")?,
                classification = class,
                note_nl = field("note_nl")?
            );
            empty("✓ Bezoekerskaartje bijgewerkt.")
        }
        "clear_visual_context" => {
            if !owner && !viewer.getattr("allow_owner_voice")?.is_truthy()? {
                return Err(PyPermissionError::new_err(
                    "Alleen het persoonlijke apparaat van het gezinshoofd beheert cameracontext",
                ));
            }
            mgr.call_method0("clear_ephemeral_visual_context")?;
            empty("👁️ Tijdelijke cameracontext gewist.")
        }
        "set_privacy_shield" => {
            let locked = truth(d, "locked")?;
            bio.call_method1("set_manual_privacy_shield", (locked,))?;
            if locked {
                mgr.call_method0("clear_ephemeral_visual_context")?;
            }
            empty("🛡️ Privéschild bijgewerkt.")
        }
        "cast_query" | "cast_launch" => cast(mgr, d, action == "cast_launch", query, web, media),
        _ => Err(PyValueError::new_err("Onbekende HoloStage-actie")),
    }
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(stage_dashboard, m)?)
}
