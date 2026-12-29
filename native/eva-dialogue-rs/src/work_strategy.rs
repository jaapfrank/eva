//! Select guidance only for routes offered in this phase of the job.
//! The host supplies the names. No task text or tool result grants access.
use pyo3::prelude::*;
use pyo3::types::PyTuple;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(work_strategy_context, m)?)
}

#[pyfunction]
fn work_strategy_context<'py>(available: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyTuple>> {
    let mut lines = Vec::with_capacity(4);
    if available.contains("use_connector_tool")? {
        lines.push("Controleer aangeboden bronnen vóór je gegevens vraagt. Ongelezen informatie blijft \
            ontbrekend onderzoek. Het MCP-register dekt niet alle providers. Controleer actuele \
            integraties, apparaten en verbindingen. Een bronhash of link bewijst geen aansluiting. \
            Gebruik directe systeem-, bron- of kluistools. Open opgegeven openbare handleidingen \
            rechtstreeks in de beheerde browser indien beschikbaar. Zoek alleen ontbrekende feiten. \
            Pas de handleiding toe zonder omweg via curl, menu of nieuwe toestemming. Rond bij \
            leesproblemen onafhankelijke lokale controles af.");
    }
    if available.contains("write_programming_file")?
        || available.contains("use_programming_tool")?
        || available.contains("draft_own_component_improvement")?
    {
        lines.push("Bij een bouwopdracht maak en test je de toegestane lokale kandidaat. Een login \
            voor latere activatie verhindert geen code, configuratieschema of lokale contractcontrole. \
            Bewaar bestanden en metingen voor beoordeling. Dit geeft geen extra toegang of \
            installatiebevoegdheid en bewijst geen aangesloten dienst.");
    }
    if available.contains("save_workspace_document")? || available.contains("save_private_draft")? {
        lines.push("Werk gevraagde documenten via de schrijftool bij vóór detailonderzoek. Behoud \
            inhoud en voeg bevestigde bevindingen met bronnen toe. Onderscheid feiten, open vragen \
            en latere voorwaarden. Een tussenversie of opslagbevestiging volstaat niet. Gebruik \
            een onafhankelijk geverifieerde teruglezing. Lees alleen opnieuw bij onvoldoende bewijs.");
    }
    if available.contains("save_work_progress")? {
        lines.push(
            "Maak voor grotere opdrachten via save_work_progress een kort plan \
            met bestaande stap-ID's en actualiseer bij betekenisvolle voortgang. Markeer afgerond \
            onderzoek done, oude stappen buiten de opdracht skipped met reden, en alleen een echt \
            beletsel voor het huidige doel blocked met hervatactie. Werknotities vervangen het \
            gevraagde resultaat niet.",
        );
    }
    PyTuple::new(available.py(), lines)
}
