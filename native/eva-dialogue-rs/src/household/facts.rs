//! Exact resident facts within a journal-admitted turn. A display label or
//! default dashboard profile never authorizes reading another person's facts.
use super::*;

type Answer = Option<(&'static str, String)>;

fn request(turn: &Obj<'_>, voice: &Obj<'_>) -> PyResult<Option<(String, bool)>> {
    let py = turn.py();
    let audience = turn.getattr("audience")?;
    let raw = turn.getattr("text")?;
    if raw.len()? > 1400
        || raw.contains("\n[Eerder in dit lopende spraakgesprek:")?
        || raw.contains("\r")?
        || !audience.getattr("kind")?.eq("private_person")?
        || !audience
            .getattr("principal_id")?
            .eq(turn.getattr("principal_id")?)?
        || crate::authority::guest_turn(turn)?
        || (!voice.is_none() && voice.getattr("literal_speech")?.is_truthy()?)
    {
        return Ok(None);
    }
    for key in [
        "project_id",
        "reply_context",
        "reply_context_sha256",
        "media_context",
        "media_context_sha256",
        "observation_binding",
    ] {
        if !turn.getattr(key)?.is_none() {
            return Ok(None);
        }
    }
    let direct = py.import("eva.application.direct_contact")?;
    let parts = direct.call_method1("split_device", (raw,))?;
    let words = parts.get_item(1)?;
    if direct
        .call_method1("after_unbound_turn", (&words,))?
        .is_truthy()?
    {
        return Ok(None);
    }
    let question = direct.call_method1("current_utterance", (words,))?;
    py.import("eva.adapters.local_tokenizer")?
        .call_method0("native_text")?
        .call_method1("resident_fact", (question,))?
        .extract()
}

pub(crate) fn resident_answer(
    runtime: &Obj<'_>,
    turn: &Obj<'_>,
    voice: &Obj<'_>,
) -> PyResult<Answer> {
    let Some((key, bare)) = request(turn, voice)? else {
        return Ok(None);
    };
    let py = turn.py();
    if !py
        .import(crate::INITIATIVE)?
        .call_method1("require_initiative_context", (turn,))?
        .is_none()
    {
        return Ok(None);
    }
    let host = py.import("eva.bootstrap.room_facts")?;
    let snapshot = || host.call_method1("resident_snapshot", (runtime, turn));
    let before = snapshot()?;
    if before.is_none() {
        return Ok(None);
    }
    let (state, pid, binding): (Obj<'_>, String, String) = before.extract()?;
    let channel: String = turn.getattr("conversation_id")?.extract()?;
    let tg = channel.strip_prefix("telegram:");
    let (mut me, mut head, mut names) = (None, None, Vec::new());
    for m in rows(&state, "members")? {
        let own = get(&m, "principal_id")?.eq(&pid)?;
        if own && !get(&m, "principal_binding_id")?.eq(&binding)? {
            return Ok(None);
        }
        if let Some(n) = tg {
            if own != (text(&m, TG)? == n) {
                return Ok(None);
            }
        }
        let role = text(&m, "role")?;
        if !get(&m, "status")?.eq("active")? || !matches!(role.as_str(), HEAD | "gezin") {
            if own {
                return Ok(None);
            }
            continue;
        }
        if own && (text(&m, "member_id")?.is_empty() || me.replace(m.clone()).is_some()) {
            return Ok(None);
        }
        if role == HEAD && head.replace(m.clone()).is_some() {
            return Ok(None);
        }
        names.push(text(&m, "display_name")?);
    }
    let Some(me) = me else { return Ok(None) };
    let mut source = "core:resident-profile";
    let (prefix, value) = match key.as_str() {
        "my_name" => ("Je heet", text(&me, "display_name")?),
        "assistant_name" => ("Ik heet", text(&state.get_item(PROFILE)?, "display_name")?),
        "residents" => {
            if names.iter().any(|n| n.trim().is_empty())
                || names
                    .iter()
                    .map(|n| n.trim().to_lowercase())
                    .collect::<BTreeSet<_>>()
                    .len()
                    != names.len()
            {
                return Ok(None);
            }
            let last = names.pop().unwrap();
            let list = if names.is_empty() {
                last
            } else {
                format!("{} en {last}", names.join(", "))
            };
            ("In het gezinsprofiel staan:", list)
        }
        "my_town" | "home_town" => {
            let personal = key == "my_town";
            let mut town = if personal {
                text(&me, "home_location")?
            } else {
                String::new()
            };
            if town.is_empty() {
                if let Some(h) = head {
                    town = text(&h, "home_location")?;
                }
            }
            if town.is_empty() {
                town = host
                    .call_method1("resident_town", (runtime, turn))?
                    .extract()?;
                source = "core:home-zone";
            }
            (
                if personal {
                    "Je woont in"
                } else {
                    "Jullie wonen in"
                },
                town,
            )
        }
        _ => return Ok(None),
    };
    let value = value.trim();
    if value.is_empty() || value.contains(['\n', '\r']) || !before.eq(snapshot()?)? {
        return Ok(None);
    }
    Ok(Some((
        source,
        if bare {
            value.to_owned()
        } else {
            format!("{prefix} {value}.")
        },
    )))
}
