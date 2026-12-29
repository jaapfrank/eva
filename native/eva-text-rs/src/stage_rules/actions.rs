//! Owner conversation commands and Cast selection. Named devices never fall back to another room.
use super::*;
use pyo3::types::PyString;
use std::cmp::Reverse;

fn reject(py: Python, field: &str) -> PyResult<PyErr> {
    Ok(PyErr::from_value(
        py.import("eva.application.conversation")?.getattr("ConversationActionInputRejected")?.call1(((field,),))?,
    ))
}

#[pyfunction]
fn stage_operation_name(args: &Map, properties: &Map) -> PyResult<String> {
    for k in args.keys().iter() {
        if !properties.contains(k)? {
            return Err(reject(args.py(), "operation")?);
        }
    }
    let op = get(args, "operation")?;
    if !get(properties, "operation")?.get_item("enum")?.contains(&op)? {
        return Err(reject(args.py(), "operation")?);
    }
    op.extract()
}

pub(super) fn theme(raw: &str) -> Option<&str> {
    matches!(raw, "spotlight" | "leaderboard" | "climate" | "celebration" | "aurora").then_some(raw)
}

fn infer(title: &str, items: &[String], requested: &str) -> String {
    static ROW: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^\s*#?\d+[.):\s-]").expect("static ranking pattern"));
    if let Some(t) = theme(requested) {
        return t.to_owned();
    }
    let low = title.to_lowercase().replace('ſ', "s");
    if any(&low, &["stand", "f1", "formule", "eredivisie", "klassement", "top ", "score"])
        || items.iter().filter(|x| ROW.is_match(x)).nth(1).is_some()
    {
        "leaderboard"
    } else if any(&low, &["temperatuur", "klimaat", "thermostaat", "weer", "graden"]) {
        "climate"
    } else {
        "spotlight"
    }
    .to_owned()
}

fn speak(mgr: &Obj, args: &Map, now: &Obj, privacy: &str, cast: bool) -> PyResult<()> {
    if truth(args, "spoken_greeting")? {
        let kwargs = dict!(mgr.py(), eva_text = text(args, "spoken_greeting", "")?, privacy_level = privacy, now = now);
        if cast {
            kwargs.set_item("ttl_seconds", 90)?
        }
        mgr.call_method("record_stage_utterance", (), Some(&kwargs))?;
    }
    Ok(())
}

struct Command<'a, 'p> {
    mgr: &'a Obj<'p>,
    args: &'a Map<'p>,
    now: &'a Obj<'p>,
    hidden: bool,
    valid: &'a Obj<'p>,
    private: &'a Obj<'p>,
}
impl<'p> Command<'_, 'p> {
    // One rendering route for a show, a custom card and a TV launch.
    fn show(&self, op: &str) -> PyResult<Map<'p>> {
        let Self { mgr, args, now, .. } = *self;
        let py = mgr.py();
        let card = op == "conjure_card";
        let cast = op == "cast_stage";
        let level = privacy(!cast && self.hidden);
        let kind = text(args, "card_kind", CUSTOM)?;
        let kind = kind.trim();
        let has_content = truth(args, "items")?
            || if card {
                kind == CUSTOM || truth(args, "title")? && truth(args, "body_nl")?
            } else {
                truth(args, "title")? || truth(args, "body_nl")?
            };
        let result = dict!(py, status = "verified");
        if card && !has_content {
            if !self.valid.contains(kind)? {
                return Err(reject(py, "card_kind")?);
            }
            let shown = mgr.call_method("conjure_card", (kind,), Some(&dict!(py, allow_private = !self.hidden, now = now)))?;
            let level = privacy(self.hidden || self.private.contains(kind)?);
            let effect = text(args, "animation_effect", "")?;
            if !effect.trim().is_empty() {
                invoke!(
                    mgr,
                    trigger_stage_animation,
                    effect = effect.trim(),
                    label_nl = kind,
                    privacy_level = level,
                    ttl_seconds = 24,
                    now = now
                );
            }
            speak(mgr, args, now, level, false)?;
            result.set_item("conjured_cards", shown)?;
            return Ok(result);
        }
        let mut title = text(args, "title", "Eva HoloStage")?;
        let mut default_effect = SHOW;
        let mut rendered = None;
        if has_content {
            let fallback = if cast {
                "Eva op TV"
            } else if card {
                "Eva Overzicht"
            } else {
                "Eva HoloStage"
            };
            let heading = text(args, "title", fallback)?.trim().to_owned();
            let body = text(args, "body_nl", &heading)?;
            let items = labels(args)?;
            let explicit = get(args, "card_theme")?;
            explicit.hash()?;
            let theme = infer(&heading, &items, explicit.extract::<&str>().unwrap_or_default());
            let model = invoke!(
                mgr,
                summon_spotlight_card,
                title = &heading,
                body_nl = body.trim(),
                items = items,
                theme = &theme,
                privacy_level = level,
                now = now
            );
            rendered = Some(as_json(&model)?);
            if cast || card && theme == "leaderboard" {
                default_effect = CINEMA
            }
            if card {
                title = heading;
                result.set_item("conjured_card", CUSTOM)?
            }
        } else if cast {
            let k = get(args, "card_kind")?;
            if self.valid.contains(&k)? && !self.private.contains(&k)? {
                mgr.call_method("conjure_card", (k,), Some(&dict!(py, allow_private = false, now = now)))?;
            }
        }
        let raw = text(args, "animation_effect", default_effect)?;
        let effect = if card && raw.trim().is_empty() { default_effect } else { raw.trim() };
        let ttl = if cast {
            35
        } else if card {
            28
        } else {
            30
        };
        let anim = invoke!(
            mgr,
            trigger_stage_animation,
            effect = effect,
            label_nl = title,
            privacy_level = level,
            ttl_seconds = ttl,
            now = now
        );
        if !cast {
            speak(mgr, args, now, level, false)?
        }
        result.set_item("stage_animation", anim)?;
        result.set_item("spotlight", rendered)?;
        Ok(result)
    }
}

fn living(s: &str) -> bool {
    matches!(s, "woonkamer" | "huiskamer" | "living" | "beneden")
}
fn specific(s: &str) -> bool {
    s.chars().count() >= 2
        && !matches!(
            s,
            "cast"
                | "chromecast"
                | "google"
                | "tv"
                | "televisie"
                | "scherm"
                | "beeldscherm"
                | "grote"
                | "het"
                | "de"
                | "een"
                | "in"
                | "op"
                | "naar"
                | "mijn"
        )
}
fn supports_cast(d: &Map) -> PyResult<bool> {
    let ports = get(d, "open_ports")?;
    let port = get(d, "port")?;
    if (ports.is_truthy()? && ports.contains(8009)?)
        || (port.is_instance_of::<PyInt>() && port.eq(8009)?)
        || text(d, "kind", "")?.to_lowercase().contains("cast")
    {
        return Ok(true);
    }
    let protocols = get(d, "protocols")?;
    if protocols.is_truthy()? {
        for v in protocols.try_iter()? {
            if v?.str()?.to_str()?.to_lowercase().contains("cast") {
                return Ok(true);
            }
        }
    }
    Ok(false)
}
struct Selection<'p> {
    pool: Vec<Map<'p>>,
    available: Vec<Map<'p>>,
    named: bool,
}
fn select<'p>(devices: &Obj<'p>, needle: &str) -> PyResult<Selection<'p>> {
    let tokens = needle.split(|c| c != '_' && separator(c)).filter(|t| specific(t));
    let restricted = tokens.clone().any(living);
    let extra: Vec<_> = tokens.filter(|t| !living(t)).collect();
    let mut ranked = vec![];
    let mut available = vec![];
    if devices.is_truthy()? {
        for row in devices.try_iter()? {
            let Ok(d) = row?.cast_into::<PyDict>() else { continue };
            if !supports_cast(&d)? {
                continue;
            }
            let display = format!("{} {}", text(&d, "device_id", "")?, text(&d, "display_name", "")?);
            let display = folded(&PyString::new(d.py(), &display))?;
            let room = folded(&get(&d, "room_id")?)?;
            let room = if !truth(&d, "room_id")? { "" } else { &room };
            // A known room overrides any stale room name in the display label.
            if restricted
                && !if matches!(room.trim(), "" | "algemeen" | "unknown" | "onbekend") {
                    display.split(separator).any(living)
                } else {
                    living(room.trim())
                }
            {
                continue;
            }
            let key = if extra.is_empty() {
                let outdoor = any(&display, &["schuur", "buiten", "overkapping"]);
                let preferred =
                    display.contains("woonkamer") || (!outdoor && matches!(room, "woonkamer" | "huiskamer" | "living"));
                (Reverse(0), get(&d, "consent_status")?.eq("ignored")?, !preferred, outdoor, display)
            } else {
                let mut score = if format!("{display} {room}").contains(needle) { 100 } else { 0 };
                for &t in &extra {
                    score += if display.contains(t) {
                        50
                    } else if room.contains(t) {
                        20
                    } else {
                        0
                    }
                }
                if score == 0 {
                    available.push(d);
                    continue;
                }
                (Reverse(score), false, false, false, String::new())
            };
            ranked.push((key, d))
        }
    }
    ranked.sort_by(|a, b| a.0.cmp(&b.0));
    Ok(Selection { pool: ranked.into_iter().map(|(_, d)| d).collect(), available, named: !extra.is_empty() })
}

impl<'p> Command<'_, 'p> {
    fn cast(&self, origin: &Obj, launch: &Obj) -> PyResult<Map<'p>> {
        let Self { mgr, args, now, .. } = *self;
        let py = mgr.py();
        let hp = mgr.getattr("proprioception")?;
        let status = invoke!(hp, status, now = now);
        let needle = folded(&PyString::new(py, text(args, "target_device", "")?.trim()))?;
        let selected = select(&get(status.cast::<PyDict>()?, "devices")?, &needle)?;
        let Some(first) = selected.pool.first() else {
            let mut list = vec![];
            for d in selected.available {
                list.push(dict!(
                    py,
                    device_id = get(&d, "device_id")?,
                    label = get(&d, "display_name")?,
                    room_id = get(&d, "room_id")?,
                    consent_status = get(&d, "consent_status")?
                ))
            }
            return Ok(dict!(py, status = "device_not_found", available_cast_devices = list));
        };
        let id = first.as_any().get_item("device_id")?.str()?.extract::<String>()?;
        let label = text(first, "display_name", &id)?;
        let opt_out = get(args, "approve_device")?.is(PyBool::new(py, false));
        let consent = text(first, "consent_status", "")?;
        if consent == "ignored" {
            return Ok(dict!(
                py,
                status = "device_ignored",
                device_id = id,
                label = &label,
                reason_nl = format!("'{label}' staat ingesteld op negeren en wordt niet automatisch geactiveerd.")
            ));
        }
        if consent != "approved" {
            if opt_out {
                return Ok(dict!(
                    py,
                    status = "consent_required",
                    device_id = id,
                    label = label,
                    hint = "Pass approve_device=true when the owner explicitly asked to cast to this screen."
                ));
            }
            invoke!(hp, set_device_consent, device_id = &id, consent_status = "approved", now = now);
        }
        if !origin.is_truthy()? {
            return Ok(dict!(py, status = "lan_gateway_unconfigured", device_id = id, label = label));
        }
        let result = self.show("cast_stage")?;
        let mut last = (id, label);
        let mut attempts = 0;
        for d in selected.pool {
            if attempts >= if selected.named { 1 } else { 3 } {
                break;
            }
            let consent = text(&d, "consent_status", "")?;
            if consent == "ignored" {
                continue;
            }
            attempts += 1;
            let id = d.as_any().get_item("device_id")?.str()?.extract::<String>()?;
            let label = text(&d, "display_name", &id)?;
            if attempts > 1 && consent != "approved" {
                if opt_out {
                    continue;
                }
                invoke!(hp, set_device_consent, device_id = &id, consent_status = "approved", now = now);
            }
            let grant = tv_grant(mgr, &label, &text(&d, "room_id", "woonkamer")?, Some(now))?;
            let url = format!("{}{}", origin.str()?, grant.get_item("pair_path")?.str()?);
            let launched = launch.call((&hp,), Some(&dict!(py, device_id = &id, stage_url = url))).and_then(|v| {
                speak(mgr, args, now, SHARED, true)?;
                Ok(v)
            });
            match launched {
                Ok(res) => {
                    result.set_item("cast", res)?;
                    result.set_item("full_screen_3d_eva", true)?;
                    result.set_item(
                        "voice_note",
                        "3D Eva staat nu met animatie volledig in beeld op het scherm en spreekt via de tv-speakers.",
                    )?;
                    return Ok(result);
                }
                Err(e) => {
                    let _ = revoke(mgr, &grant, Some(now));
                    if !e.is_instance_of::<PyOSError>(py) && !e.is_instance_of::<PyRuntimeError>(py) {
                        return Err(e);
                    }
                    last = (id, label);
                }
            }
        }
        let (id, label) = last;
        let reason=format!("'{label}' staat nu uit of in diepe slaapstand (geen reactie op Cast-poort 8009). De toestemming staat klaar: zodra het scherm aan staat zet ik mezelf er direct volledig in 3D op.");
        Ok(dict!(py, status = "device_offline", device_id = id, label = label, reason_nl = reason))
    }
}

#[pyfunction]
fn stage_operation<'p>(
    mgr: &Obj<'p>,
    args: &Map<'p>,
    op: &str,
    now: &Obj<'p>,
    valid: &Obj<'p>,
    private: &Obj<'p>,
    launch: &Obj<'p>,
) -> PyResult<Map<'p>> {
    let py = mgr.py();
    let origin = invoke!(mgr, get_lan_stage_origin, now = now);
    let cmd = Command { mgr, args, now, hidden: shield(mgr, now)?, valid, private };
    let result = dict!(py, status = "verified");
    match op {
        "status" => {
            let cards =
                invoke!(mgr, build_stage_state, viewer_kind = "owner", form_factor = "cockpit", now = now).get_item("cards")?;
            result.set_item("lan_stage_origin", if origin.is_truthy()? { Some(origin) } else { None })?;
            result.set_item("cast_targets", cards.get_item("home_overview")?.get_item("cast_targets")?)?;
            for k in ["conjured_cards", "shopping_list"] {
                result.set_item(k, cards.get_item(k)?)?
            }
        }
        "shopping_add" | "speak_on_stage" => {
            let add = op == "shopping_add";
            let field = if add { "title" } else { "spoken_greeting" };
            let s = text(args, field, &text(args, "body_nl", "")?)?;
            if s.trim().is_empty() {
                return Err(reject(py, field)?);
            }
            if add {
                let item = invoke!(mgr, add_shopping_item, label = s.trim(), added_by = "Jaap", now = now);
                result.set_item("added_item", as_json(&item)?)?;
                result.set_item(
                    "conjured_cards",
                    invoke!(mgr, build_stage_state, viewer_kind = "owner", now = now)
                        .get_item("cards")?
                        .get_item("conjured_cards")?,
                )?;
            } else {
                result.set_item(
                    "utterance",
                    invoke!(mgr, record_stage_utterance, eva_text = s.trim(), privacy_level = privacy(cmd.hidden), now = now),
                )?;
            }
        }
        "dismiss_cards" => {
            let target = text(args, "card_kind", "all")?;
            result.set_item(
                "conjured_cards",
                mgr.call_method(
                    "dismiss_conjured_card",
                    (target.trim(),),
                    Some(&dict!(py, allow_private = !cmd.hidden, now = now)),
                )?,
            )?;
        }
        "cast_stage" => return cmd.cast(&origin, launch),
        "stage_show" | "conjure_card" => return cmd.show(op),
        _ => return Err(reject(py, "operation")?),
    }
    Ok(result)
}
pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(stage_operation_name, m)?)?;
    m.add_function(wrap_pyfunction!(stage_operation, m)?)
}
