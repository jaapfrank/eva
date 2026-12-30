//! Validate each request against the published tool schema before any device or delivery action.
use super::*;
use pyo3::types::PyFloat;

struct Request<'a, 'p> {
    provider: &'a Obj<'p>,
    turn: &'a Obj<'p>,
    runtime: &'a Obj<'p>,
    buf: &'a Obj<'p>,
    now: &'a Obj<'p>,
    id: Option<String>,
    hint: Option<String>,
    ident: Option<String>,
    prompt: String,
}
fn reject(py: Python, field: &str) -> PyResult<PyErr> {
    Ok(PyErr::from_value(
        py.import("eva.application.conversation")?
            .getattr("ConversationActionInputRejected")?
            .call1(((field,),))?,
    ))
}
fn unavailable<'p>(py: Python<'p>, msg: &str) -> PyResult<Map<'p>> {
    Ok(kw!(py, status = "unavailable", reason = msg))
}
fn scaled(raw: &Map, key: &str, factor: f64) -> PyResult<i64> {
    let x = get(raw, key)?;
    if x.is_instance_of::<PyInt>() || x.is_instance_of::<PyFloat>() {
        return x.call_method0("__int__")?.extract();
    }
    let q = if truth(raw, "quality")? { get(raw, "quality")?.extract::<f64>()? } else { 0. };
    Ok((q.clamp(0., 1.) * factor).round_ties_even() as i64)
}
fn number(raw: &Map, key: &str, default: i64) -> PyResult<i64> {
    if truth(raw, key)? {
        raw.py().import("builtins")?.call_method1("int", (get(raw, key)?,))?.extract()
    } else {
        Ok(default)
    }
}
impl<'p> Request<'_, 'p> {
    fn saved(&self) -> PyResult<Obj<'p>> {
        let filters = kw!(
            self.buf.py(),
            camera_entity_id = self.id.as_deref(),
            area_id = self.hint.as_deref(),
            now = self.now
        );
        self.buf.call_method("get_snapshot", (self.ident.as_deref(),), Some(&filters))
    }
    fn capture(&self, cameras: &Obj<'p>, hint: Option<&str>) -> PyResult<(Obj<'p>, String)> {
        let filters = kw!(self.buf.py(), camera_entity_id = self.id.as_deref(), area_or_hint = hint);
        self.provider.call_method("_capture_any_camera", (cameras,), Some(&filters))?.extract()
    }
    fn enroll(&self, args: &Map, member: bool) -> PyResult<Map<'p>> {
        let py = self.now.py();
        if member {
            return Err(PyErr::from_value(
                py.import("eva.application.conversation")?
                    .getattr("ConversationConflict")?
                    .call1(("Alleen het gezinshoofd mag gezichtsprofielen registreren",))?,
            ));
        }
        let person = text(args, "person_name", "")?.trim().to_owned();
        if person.is_empty() {
            return Err(reject(py, "person_name")?);
        }
        static EXPLICIT: LazyLock<Regex> = LazyLock::new(|| {
            Regex::new(r"(?i)\b(?:registreer|registreren|onthoud|onthouden|opslaan|sla|leer|toevoegen|koppel|inschrijven)\b")
                .expect("enrollment")
        });
        static NEGATIVE: LazyLock<Regex> =
            LazyLock::new(|| Regex::new(r"(?i)\b(?:niet|geen|nooit)\b").expect("negation"));
        let utterance = attr(self.turn, "text")?;
        if !opt(self.turn, "reply_context")?.is_none()
            || attr(self.turn, "conversation_id")?.starts_with("telegram:")
                && (!EXPLICIT.is_match(&utterance) || NEGATIVE.is_match(&utterance))
        {
            return unavailable(
                py,
                "Antwoord op de oorspronkelijke camerafoto met de juiste naam. Er is niets opgeslagen.",
            );
        }
        let cams = if self.ident.is_some() {
            PyList::empty(py).into_any()
        } else {
            self.provider.call_method0("_discover_all_cameras")?
        };
        let mut id = self.id.clone().unwrap_or_default();
        let mut label = self.hint.clone().unwrap_or_else(|| id.clone());
        let mut high = false;
        let mut bytes = py.None().into_bound(py);
        let attempt = (|| -> PyResult<Map<'p>> {
            if self.ident.is_some() {
                let stored = self.saved()?;
                if !stored.is_none() {
                    let meta = stored.get_item(0)?.cast_into::<PyDict>()?;
                    bytes = stored.get_item(1)?;
                    label = text(&meta, "camera_label", &text(&meta, "area_id", &label)?)?;
                    id = text(&meta, "camera_entity_id", &id)?;
                }
                if !bytes.is_truthy()? {
                    return unavailable(
                        py,
                        "De gekozen foto is niet meer beschikbaar. Ik heb geen ander beeld gebruikt.",
                    );
                }
            } else {
                if !cams.is_truthy()? {
                    return unavailable(py, "Geen gekoppelde camera's gevonden voor gezichtsregistratie.");
                }
                let hint = self.hint.as_deref().unwrap_or("voordeur");
                let (raw, area) = self.capture(&cams, Some(hint))?;
                let (snap, name, upgrade): (Obj, String, bool) = self
                    .provider
                    .call_method("_upgrade_snapshot_highres", (raw, area), Some(&kw!(py, hint = hint)))?
                    .extract()?;
                label = name;
                high = upgrade;
                bytes = snap.getattr("data")?;
                if let Ok(eid) = snap.getattr("entity_id") {
                    if eid.is_truthy()? {
                        id = eid.extract()?
                    }
                }
            }
            let role = text(args, "person_role", "bekende")?.trim().to_owned();
            let raw = run!(
                store(py)?,
                enroll_photo,
                person_or_member_id = &person,
                image_bytes = &bytes,
                default_role = &role
            )
            .cast_into::<PyDict>()?;
            let (w, h) = dimensions(&bytes)?;
            let info = kw!(
                py,
                ok = raw.call_method1("get", ("ok", true))?.is_truthy()?,
                member_id = text(&raw, "member_id", "")?,
                display_name = text(&raw, "display_name", &person)?,
                role = text(&raw, "role", &role)?,
                samples = number(&raw, "samples", 1)?,
                quality_pct = scaled(&raw, "quality_pct", 100.)?,
                quality_ppm = scaled(&raw, "quality_ppm", 1000000.)?,
                cloud_storage = truth(&raw, "cloud_storage")?
            );
            Ok(kw!(
                py,
                status = "verified",
                camera_entity_id = &id,
                camera_label = &label,
                used_highres_source = high,
                image_width_px = w,
                image_height_px = h,
                faces_detected = number(&raw, "faces_detected", 1)?,
                largest_face_area_px = number(&raw, "largest_face_area_px", 0)?,
                largest_det_score_pct = number(&raw, "largest_det_score_pct", 0)?,
                enrolled = info
            ))
        })();
        match attempt {
            Ok(data) => Ok(data),
            Err(e) => {
                let out = kw!(
                    py,
                    status = "unavailable",
                    reason = format!("Gezicht kon niet worden geregistreerd ({}).", e.value(py)),
                    camera_entity_id = id,
                    camera_label = label,
                    used_highres_source = high,
                    available_cameras = cams
                );
                if bytes.is_truthy()? {
                    if let Ok(extra) =
                        store(py).and_then(|store| store.call_method1("inspect_photo_diagnostics", (bytes,)))
                    {
                        let _ = out.call_method1("update", (extra,));
                    }
                }
                Ok(out)
            }
        }
    }

    fn observe(&self, all: bool) -> PyResult<Map<'p>> {
        let py = self.turn.py();
        let cams = self.provider.call_method0("_discover_all_cameras")?.cast_into::<PyList>()?;
        let missing = |reason: &str| -> PyResult<Map<'p>> {
            Ok(kw!(py, status = "unavailable", reason = reason, available_cameras = &cams))
        };
        if cams.is_empty() {
            return missing(
                "Er zijn momenteel geen gekoppelde camera's gevonden in Home Assistant of UniFi Protect.",
            );
        }
        let vision = self.provider.call_method1("_vision_bridge", (self.runtime,))?;
        if vision.is_none() {
            return missing("De visuele beeldanalyse-brug is momenteel niet beschikbaar.");
        }
        static OTHER: LazyLock<Regex> = LazyLock::new(|| {
            Regex::new(
                r"(?i)\b(?:andere\s+camera|overige\s+camera|rest\s+van\s+de\s+camera|nog\s+meer\s+camera|andere\s+beelden)\b",
            )
            .expect("other cameras")
        });
        static ALL: LazyLock<Regex> = LazyLock::new(|| {
            Regex::new(
                r"(?i)\b(?:alle\s+camera|allemaal|overzicht\s+van\s+(?:de\s+|alle\s+)?camera|elke\s+camera|rondje\s+langs)\b",
            )
            .expect("all cameras")
        });
        let hint = self.hint.as_deref().unwrap_or_default();
        let query = format!("{} {hint} {}", self.id.as_deref().unwrap_or_default(), attr(self.turn, "text")?);
        let other = OTHER.is_match(&query);
        if !all && !other && !ALL.is_match(&query) {
            let observation = self.capture(&cams, self.hint.as_deref()).and_then(|(snap, area)| {
                let kw = kw!(
                    py,
                    vision = &vision,
                    buf = self.buf,
                    prompt_q = &self.prompt,
                    hint = hint,
                    now = self.now
                );
                self.provider.call_method("_inspect_snapshot_with_face_and_vision", (snap, area), Some(&kw))
            });
            return match observation {
                Ok(data) => Ok(kw!(
                    py,
                    status = "verified",
                    inspected_count = 1,
                    observations = vec![data],
                    available_cameras = &cams
                )),
                Err(e) => missing(&format!("Kon gevraagde camera niet uitlezen ({}).", e.value(py))),
            };
        }
        let mut skip = None;
        let mut targets = vec![];
        if other {
            if cams.len() == 1 {
                let one = cams.get_item(0)?.cast_into::<PyDict>()?;
                let label = text(&one, "label", &text(&one, "camera_entity_id", "")?)?;
                let note=format!("Er is op dit moment slechts één camera gekoppeld ({label}); er zijn geen andere camera's zichtbaar in Home Assistant of UniFi Protect.");
                return Ok(kw!(
                    py,
                    status = "verified",
                    inspected_count = 0,
                    note_nl = note,
                    available_cameras = &cams
                ));
            }
            let recent = run!(self.buf, list_recent, limit = 3, now = self.now);
            if recent.is_truthy()? {
                let prev = recent.get_item(0)?.cast_into::<PyDict>()?;
                let id = text(&prev, "camera_entity_id", "")?;
                let label = text(&prev, "camera_label", "")?.to_lowercase();
                for c in cams.iter() {
                    let row = c.cast::<PyDict>()?;
                    if text(row, "camera_entity_id", "")? != id
                        && text(row, "label", "")?.to_lowercase() != label
                    {
                        targets.push(c);
                        if targets.len() == 5 {
                            break;
                        }
                    }
                }
                if !targets.is_empty() && !id.is_empty() {
                    skip = Some(id)
                }
            }
        }
        if targets.is_empty() {
            targets.extend(cams.iter().take(5))
        }
        let observed = self
            .provider
            .call_method1("_inspect_many", (&cams, targets, vision, self.buf, &self.prompt, self.now))?;
        let mut n = 0;
        for result in observed.try_iter()? {
            if truth(result?.cast::<PyDict>()?, "summary_nl")? {
                n += 1
            }
        }
        Ok(kw!(
            py,
            status = "verified",
            inspected_count = n,
            excluded_previous_camera = skip,
            observations = observed,
            available_cameras = &cams
        ))
    }

    fn send(&self, mode: &str) -> PyResult<Map<'p>> {
        let py = self.now.py();
        let api = py.import("eva.bootstrap.camera_photo_runtime")?;
        let mut saved = if mode == "live" { py.None().into_bound(py) } else { self.saved()? };
        let stale = || -> PyResult<bool> {
            let date = saved.get_item(0)?.get_item("captured_at")?.str()?.to_str()?.replace('Z', "+00:00");
            let ts = self.now.get_type().call_method1("fromisoformat", (date,))?;
            Ok(self.now.sub(ts)?.call_method0("total_seconds")?.extract::<f64>()? > 10800.)
        };
        if mode == "live"
            || (mode == "auto" && (saved.is_none() || (self.ident.is_none() && stale().unwrap_or(false))))
        {
            let live = (|| -> PyResult<Obj<'p>> {
                let pair = run!(
                    api,
                    capture_live_configured_camera,
                    camera_entity_id = self.id.as_deref(),
                    area_or_hint = self.hint.as_deref()
                );
                let snap = pair.get_item(0)?;
                let opts =
                    kw!(py, area_id = pair.get_item(1)?, source_kind = "live_owner_request", now = self.now);
                let meta = self.buf.call_method("record_snapshot", (&snap,), Some(&opts))?;
                Ok((meta, snap.getattr("data")?).into_pyobject(py)?.into_any())
            })();
            match live {
                Ok(pair) => saved = pair,
                Err(e) if mode == "live" => {
                    return unavailable(
                        py,
                        &format!("Live camera snapshot mislukt ({})", e.get_type(py).name()?),
                    )
                }
                Err(_) => saved = self.saved()?,
            }
        }
        if saved.is_none() {
            let out = unavailable(
                py,
                "Er staat nog geen passende camerafoto in de buffer en er kon geen live snapshot worden opgehaald.",
            )?;
            out.set_item("available_cameras", api.call_method0("discover_configured_cameras")?)?;
            return Ok(out);
        }
        let meta = saved.get_item(0)?.cast::<PyDict>()?.copy()?;
        let bytes = saved.get_item(1)?;
        let mut summary = text(&meta, "scene_description", "")?.trim().to_owned();
        if summary.is_empty() {
            let vision = (|| -> PyResult<String> {
                let bridge = self.provider.call_method1("_vision_bridge", (self.runtime,))?;
                if bridge.is_none() {
                    return Ok(String::new());
                }
                let scene = inspect(
                    &bridge,
                    &bytes,
                    &bytes,
                    &text(&meta, "content_type", "image/jpeg")?,
                    &self.prompt,
                )?;
                Ok(attr(&scene, "summary_nl")?.trim().to_owned())
            })();
            summary = vision.unwrap_or_default();
            if !summary.is_empty() {
                meta.set_item("scene_description", &summary)?
            }
        }
        let out = kw!(py, status = "telegram_photo_queued", snapshot = &meta);
        if !summary.is_empty() {
            out.set_item("vision_summary_nl", &summary)?
        }
        let options = kw!(py, meta = &meta, raw_bytes = &bytes);
        if attr(self.turn, "conversation_id")?.starts_with("telegram:") {
            api.call_method(
                "queue_telegram_outbound_photo",
                (attr(self.turn, "message_id")?,),
                Some(&options),
            )?;
        } else {
            options.set_item("caption", &summary)?;
            options.set_item("owner_principal_id", attr(self.runtime, "_dashboard_owner_principal_id")?)?;
            let receipt =
                api.call_method("_deliver_photo_to_verified_telegram", (self.turn,), Some(&options))?;
            if receipt.is_truthy()? {
                out.set_item("telegram_photo_receipt", receipt)?
            } else {
                out.set_item("status", "verified")?
            }
        }
        Ok(out)
    }
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn camera_execute<'p>(
    provider: &Obj<'p>,
    runtime: &Obj<'p>,
    turn: &Obj<'p>,
    args: &Map<'p>,
    schema: &Map<'p>,
    now: &Obj<'p>,
    member: bool,
) -> PyResult<Map<'p>> {
    let py = args.py();
    for k in args.keys().iter() {
        if !schema.contains(k)? {
            return Err(reject(py, "operation")?);
        }
    }
    let op = get(args, "operation")?;
    if !get(schema, "operation")?.get_item("enum")?.contains(&op)? {
        return Err(reject(py, "operation")?);
    }
    let buf = provider.getattr("_buffer_factory")?.call0()?;
    let field = |k: &str| -> PyResult<Option<String>> {
        let s = text(args, k, "")?.trim().to_owned();
        Ok((!s.is_empty()).then_some(s))
    };
    let mode = text(args, "source_mode", "auto")?.trim().to_owned();
    if !matches!(mode.as_str(), "auto" | "recent_event" | "live") {
        return Err(reject(py, "source_mode")?);
    }
    let prompt = clip(
        text(args, "prompt", "Beschrijf vlot en warm in het Nederlands wat of wie je ziet.")?.trim(),
        280,
    );
    let req = Request {
        provider,
        turn,
        runtime,
        buf: &buf,
        now,
        id: field("camera_entity_id")?,
        hint: field("area_or_hint")?,
        ident: field("snapshot_id_or_sha256")?,
        prompt,
    };
    match op.extract::<&str>()? {
        "enroll_face" => req.enroll(args, member),
        "list_snapshots" => {
            let recent = run!(
                buf,
                list_recent,
                camera_entity_id = req.id.as_deref(),
                area_id = req.hint.as_deref(),
                limit = 12,
                now = now
            );
            Ok(kw!(
                py,
                status = "verified",
                recent_snapshots = recent,
                available_cameras = provider.call_method0("_discover_all_cameras")?
            ))
        }
        "inspect_camera" => req.observe(false),
        "inspect_all_cameras" => req.observe(true),
        "send_photo" => req.send(&mode),
        _ => Err(reject(py, "operation")?),
    }
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(camera_execute, m)?)
}
