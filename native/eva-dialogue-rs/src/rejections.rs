//! Only fixed messages may leave the host. Never interpolate invalid values.
use crate::Obj;
use pyo3::prelude::*;
use std::collections::HashSet;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(human_rejection, m)?)
}

const HOME: &str = "control_or_read_smart_home";
const LOOKUP: &str = "search_delegated_work";
const TARGET: &str = "Welk apparaat of welke kamer bedoel je precies?";

fn research(name: &str) -> bool {
    matches!(
        name,
        "search_public_info" | "research_current_options" | "start_background_research"
    )
}

fn operation(call: &Obj<'_>, value: &str) -> PyResult<bool> {
    call.getattr("arguments")?
        .call_method1("get", ("operation",))?
        .eq(value)
}

#[pyfunction]
fn human_rejection(
    call: &Obj<'_>,
    invalid: HashSet<String>,
    prompt: &str,
    receipts: &Obj<'_>,
) -> PyResult<String> {
    let name = call.getattr("name")?.extract::<String>()?;
    let has = |key: &str| invalid.contains(key);
    let only = |key: &str| invalid.len() == 1 && has(key);
    if research(&name) || name == LOOKUP {
        let mut repeat = false;
        for row in receipts.try_iter()? {
            let previous = row?.getattr("call")?.getattr("name")?.extract::<String>()?;
            if previous == name || name != LOOKUP && research(&previous) {
                repeat = true;
                break;
            }
        }
        if name == LOOKUP {
            return Ok((if repeat {
                "Ik kreeg de volgende zoekopdracht niet goed verwerkt. Welke eerdere taak zoek je?"
            } else {
                "De zoekopdracht is nog niet gestart. Welke eerdere taak zoek je?"
            })
            .into());
        }
        let prefix = if repeat {
            "De vervolgvraag is nog niet verstuurd. "
        } else {
            "Dit onderzoek is nog niet gestart. "
        };
        let reason = if prompt.contains("privécontext") {
            "Er staan mogelijk privégegevens in de openbare zoekvraag."
        } else if prompt.contains("kloktijden") {
            "Ik kreeg de zoekvraag niet vrij van persoonlijke details of tijdsaanduidingen."
        } else if only("options") {
            "De opgegeven bronnen zijn niet duidelijk genoeg."
        } else {
            "Ik kreeg de zoekvraag niet goed geformuleerd."
        };
        return Ok(format!("{prefix}{reason}"));
    }
    let count = receipts.len()?;
    let message = match name.as_str() {
        HOME | "read_home_assistant_inventory" | "home_assistant_request" => {
            if name == HOME && operation(call, "read_calendars")? {
                if only("target") {
                    return Ok("Ik kan dit per agenda nakijken. Welke agenda bedoel je?".into());
                }
                if only("calendar_query") {
                    return Ok(
                        "Op welke woorden uit de titel van de afspraak kan ik zoeken?".into(),
                    );
                }
                if only("calendar_date") {
                    return Ok("Ik kon die periode niet uitlezen. Ik kan tot 31 dagen terug en vijf jaar vooruit kijken.".into());
                }
            }
            if count > 0 {
                let prior = receipts.get_item(count - 1)?;
                let action = prior.getattr("call")?;
                if action.getattr("name")?.eq(HOME)? {
                    let status = prior.getattr("output")?.call_method1("get", ("status",))?;
                    if status.eq("effect_unconfirmed")? {
                        return Ok("De eerdere wijziging is nog niet bevestigd.".into());
                    }
                    if status.eq("target_not_found")? || status.eq("ambiguous_target")? {
                        let query = if !operation(&action, "control_lights")? {
                            TARGET
                        } else if status.eq("ambiguous_target")? {
                            "Er passen meerdere lampen bij die naam. Welke bedoel je?"
                        } else {
                            "Ik vind die lamp niet. Welke lamp of kamer bedoel je precies?"
                        };
                        return Ok(query.into());
                    }
                }
            }
            if has("brightness_pct") {
                "Hoe helder wil je het licht hebben, van 1 tot 100 procent?"
            } else if has("color_temp_kelvin") || has("rgb_color") {
                "Ik kreeg de kleurinstelling niet goed door. Welke lichtkleur wil je?"
            } else if has("temperature_c") {
                "Op hoeveel graden wil je de temperatuur instellen?"
            } else if has("volume_pct") {
                "Hoe hard wil je het geluid hebben, van 0 tot 100 procent?"
            } else if has("calendar_date") {
                "Voor welke datum wil je de agenda bekijken?"
            } else {
                match (
                    has("target") || has("target_query"),
                    operation(call, "control_lights")?,
                ) {
                    (true, true) => "Welke lamp of kamer bedoel je precies?",
                    (true, false) => TARGET,
                    (false, true) => {
                        "Ik kreeg de lichtinstelling niet goed door. Welke stand wil je?"
                    }
                    _ => "De instellingen voor deze stap kloppen niet.",
                }
            }
        }
        "send_camera_photo" if has("person_name") => "Welke naam hoort bij deze persoon?",
        "send_camera_photo" if has("source_mode") => "Wil je een livebeeld of een eerdere opname?",
        "send_camera_photo" => "Wat wil je dat ik met de camerabeelden doe?",
        _ if has("contact_ref") => "Voor dit bericht is de ontvanger of de tekst nog onduidelijk.",
        _ if has("local_date") => "Welke datum bedoel je precies?",
        _ if has("path") || has("resource_path") => {
            "Ik kon de opgegeven bestandslocatie niet gebruiken."
        }
        _ if count > 0 => "De gegevens voor de volgende stap kloppen niet.",
        _ => "Deze stap is nog niet gestart. Ik kreeg de gegevens niet goed verwerkt.",
    };
    Ok(message.into())
}
