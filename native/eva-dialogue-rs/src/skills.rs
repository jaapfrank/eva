//! Only host-classified errors select recovery instructions. Never interpolate tool text.
use super::Obj;
use pyo3::prelude::*;
use pyo3::types::PyTuple;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(skill_instructions, m)?)?;
    m.add_function(wrap_pyfunction!(recovery_guidance, m)?)
}

#[pyfunction]
pub(crate) fn skill_instructions<'p>(
    py: Python<'p>,
    context: &Obj<'p>,
    available: &Obj<'p>,
    voice: bool,
) -> PyResult<Bound<'p, PyTuple>> {
    let rules = py.import("eva.application.skill_guidance")?;
    let builder = available.contains("build_and_run_capability")?;
    let summary = rules.getattr("SkillSummary")?;
    let hint = rules.getattr("SkillInputHint")?;
    let mut reuse = false;
    let mut lines = Vec::new();
    for line in context.try_iter()? {
        let line = line?;
        if !builder && line.is_instance(&summary)? {
            continue;
        }
        reuse |= line.is_instance(&hint)?;
        lines.push(line);
    }
    if builder {
        let guidance = rules.getattr(if voice {
            "SKILL_GUIDANCE"
        } else if reuse {
            "REUSE_GUIDANCE"
        } else {
            "DEVELOPMENT_GUIDANCE"
        })?;
        if !context.contains(&guidance)? {
            lines.push(guidance);
        }
    }
    PyTuple::new(py, lines)
}

#[pyfunction]
pub(crate) fn recovery_guidance(reason: &str) -> String {
    let step = match reason {
        "public_connection_retry" => return "De eerste openbare koppeling gaf geen geldige meting. Controleer de gedocumenteerde velden. \
            Probeer connect_public één keer opnieuw met dezelfde service_id, URL en query. Corrigeer \
            alleen zo nodig expect_keys. Gebruik uitsluitend de nieuwe geverifieerde meting en voltooi \
            daarmee de oorspronkelijke opdracht, inclusief gevraagde bewaking.".into(),
        "public_schema_changed" => return "De openbare bron heeft een andere veldindeling. Gebruik geen eerdere of geschatte waarden. \
            Alleen bij een door gebruiker of documentatie bevestigde hernoeming met dezelfde betekenis en \
            eenheid gebruik je use_vault_service met dezelfde service_id en operation=repair_public. Geef \
            params_json als JSON-string met dezelfde query, ontvangen source_version en field_map van \
            oude naar nieuwe naam. Controleer de nieuwe uitlezing en gebruik de waarden onder de \
            oorspronkelijke namen. Vraag bij twijfel naar de juiste veldnaam.".into(),
        "public_current_required" => return "De berekening is niet uitgevoerd. Neem de actuele invoer exact over uit de laatste \
            geverifieerde bronlezing. Gebruik dezelfde capability_id en overige gevraagde parameters. \
            Controleer het resultaat voor je antwoord.".into(),
        "public_source_unverified" => return "Er is geen gecontroleerde actuele bronwaarde. Gebruik geen oude gegevens en meld geen \
            geslaagde uitvoering. Respecteer ingetrokken rechten.".into(),
        "fixture_input" | "fixture_output" | "fixture_both" => {
            let field = match reason {
                "fixture_input" => "de proefinvoer",
                "fixture_output" => "_expect",
                _ => "zowel de proefinvoer als _expect",
            };
            format!("De proeven zijn afgekeurd op veldnamen of waarden in {field}. Herstel de bestaande proeven. \
            Gebruik ook genest neutrale sleutels zoals item of result (geen id, name of mail), kleine \
            getallen en abc of xyz. Houd minstens twee verschillende invoeren met volledige juiste \
            _expect. Herschrijf niet steeds de code. Laat de functie neutrale data teruggeven en geef \
            vrije tekst en labels pas in je antwoord. Maak eigen juiste voorbeelden voor deze opdracht.")
        }
        "checks_required" => "Vul _checks aan met twee verschillende fictieve invoeren met elk een volledige onafhankelijk \
            berekende _expect. Alleen veldnamen zijn onvoldoende.".into(),
        "run_required" => "Er is alleen test- of installatiebewijs. Controleer de geteste versie met action=run en de \
            oorspronkelijke actuele invoer.".into(),
        "repair_required" => "Controleer invoervelden, code en de mislukte proef. Maak een fictief tegenvoorbeeld. \
            Corrigeer de oorzaak met action=create_or_update en behoud de bestaande controles. Verzwak de \
            verwachte resultaten niet.".into(),
        _ => return "De uitvoering is onbevestigd. Herhaal geen handeling en meld geen succes. Geef precies aan \
            welk bewijs nog ontbreekt.".into(),
    };
    format!("De huidige opdracht is nog niet aangetoond. {step} Gebruik dezelfde capability_id en \
            oorspronkelijke invoer binnen de bestaande toestemming. Controleer de actuele output. Herhaal \
            geen externe handeling.")
}
