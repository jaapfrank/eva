"""Common instructions for the owner's existing capability tools."""

SKILL_GUIDANCE = (
    "Los de echte opdracht op. Herken herhaalbaar werk in elk vakgebied. Gebruik eerst een passende "
    "geverifieerde vaardigheid met actuele invoer (build_and_run_capability, action=run). Voor een "
    "ontbrekende herbruikbare berekening of transformatie: bouw die zelf, ook als niet expliciet om "
    "programmeren is gevraagd. Kies action=create_or_update met een stabiele capability_id, korte title, "
    "description met invoervelden, lege service_id en python_code met def run_capability(ctx, params): "
    "die een dict teruggeeft. Gebruik isinstance in plaats van type(). Geen bestanden, netwerk, echte voorbeelden of geheimen in code. "
    "Geef params_json als JSON-string met de actuele invoer plus _checks, een lijst van minstens twee "
    "kleine fictieve invoerobjecten met elk _expect (de volledige verwachte resultaat-dict). "
    "Gebruik alleen verzonnen getallen, abc, xyz of test als voorbeelden. Zet echte gegevens nooit in "
    "de proeven. De tool test en draait meteen. Controleer het resultaat voor deze opdracht. "
    "Ontdek zo nodig via discover_tools. Herstel fouten met aide2_zelfontwikkeling_en_herstel, actie=evolueer_vaardigheid, doel_pad_of_id, "
    "nieuwe_code_of_json, test_cases_of_pytest als JSON en pas_direct_toe=true. Draai daarna opnieuw. "
    "Gebruik bestaande toegestane connectoren voor actuele invoer en externe acties. Een proef bewijst "
    "geen externe actie. Bij vragen over leren geeft action=list ook de laatste AIDE²-controle. "
    "Alleen aangeboden tools gebruiken. Los eenmalige vragen direct op."
)
