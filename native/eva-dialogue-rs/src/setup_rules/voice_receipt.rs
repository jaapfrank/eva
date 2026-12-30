//! Keep persisted voice settings separate from the one-time setup result.
use super::*;

#[pyfunction]
fn setup_voice_receipt<'p>(
    voice: &Map<'p>,
    url: &str,
    home: &str,
    previously_off: bool,
    health: &str,
    satellites: &Bound<'p, PyList>,
    config: &Obj<'p>,
    now: &str,
) -> PyResult<Map<'p>> {
    let py = voice.py();
    let result = row!(py,"ok"=>true,"voice_was_off"=>previously_off,"ha_connected"=>!config.is_none(),
        "eva_voice_url"=>url,"discovered_satellites"=>satellites);
    if config.is_none() {
        let invalid = health == "auth_invalid";
        let home = if home.is_empty() { "http://homeassistant.local:8123" } else { home };
        let msg = if invalid {
            format!("Ik heb mijn 'Hey Eva' spraakpoort ({url}) en het eva2_voice-pakket meteen klaargezet! Alleen weigert Home Assistant op {home} op dit moment het opgeslagen token (HTTP 401). Plak een vers Long-Lived Access Token in het Home Assistant-herstelvak op je scherm — zodra die klopt, koppel ik je Hey Eva speakers direct automatisch!")
        } else {
            "Ik heb de module 'Spraak & Huiskamerspeakers (Hey Eva)' alvast voor je aangezet! Koppel eerst even Home Assistant met je token, dan koppel ik daarna direct automatisch je Hey Eva speakers.".into()
        };
        result.set_item("ha_auto_configured", false)?;
        result.set_item("ha_reason", if invalid { "ha_auth_invalid" } else { "ha_unconfigured" })?;
        result.set_item("detail", msg)?;
        return Ok(result);
    }
    let cfg = config.cast::<PyDict>()?;
    let linked = get(cfg, "configured")?.is_truthy()?;
    let synced = get(cfg, "pipeline_synced")?.is_truthy()?;
    let entity = text(cfg, "entity_id", "")?;
    voice.set_item("enabled", true)?;
    voice.set_item("eva_voice_url", url)?;
    voice.set_item("ha_entry_id", text(cfg, "entry_id", "")?)?;
    voice.set_item("last_linked_at", now)?;
    for out in [voice, &result] {
        out.set_item("ha_auto_configured", linked)?;
        out.set_item("pipeline_synced", synced)?;
        out.set_item("ha_entity_id", &entity)?;
    }
    result.set_item("ha_reason", text(cfg, "reason", "")?)?;
    let mut names = Vec::new();
    for satellite in satellites.iter() {
        names.push(satellite.get_item("name")?.extract::<String>()?);
    }
    let names = names.join(", ");
    let prefix = if previously_off {
        "Ik zag dat de module 'Spraak & Huiskamerspeakers' nog uitstond, dus die heb ik meteen voor je aangezet! "
    } else {
        ""
    };
    let msg = if satellites.is_empty() {
        format!("{prefix}Mijn huiskamer-spraakpoort staat actief op {url}, maar ik zie in Home Assistant ({home}) op dit moment nog geen `assist_satellite.*` speakers (zoals Home Assistant Voice PE). Zodra je speaker online is in Home Assistant kun je met één klik koppelen.")
    } else if linked {
        let pipeline = if synced { " en de Eva-spraakpipeline bijgewerkt" } else { "" };
        format!("{prefix}'Hey Eva' in Home Assistant is direct gekoppeld op {url} voor {names} ({} speaker(s)){pipeline}!",satellites.len())
    } else {
        format!("{prefix}Spraakpoort staat klaar op {url} voor {names}! Plaats alleen nog eenmalig het `eva2_voice`-pakketje in Home Assistant `custom_components/` (te downloaden in het Koppelingen-paneel) en klik opnieuw op Koppelen.")
    };
    result.set_item("detail", msg)?;
    Ok(result)
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(setup_voice_receipt, m)?)
}
