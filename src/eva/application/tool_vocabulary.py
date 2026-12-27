"""Common tool documentation for private model selection and local catalog search."""

# After reading through a provider, its wider service may complete the task.
GENERAL_COMPANIONS = {"control_or_read_smart_home": "home_assistant_request"}

# Describe purposes, never user utterances. Terms in guides, widget themes and
# schema examples are secondary. Leave the bound provider descriptions intact.
TOOL_PURPOSES = {
    "discover_network_and_vault": "Controleer het lokale netwerk, de kluis en beschikbare koppelingen.",
    "prepare_eva_email": (
        "Een e-mail opstellen en als concept klaarzetten voor beoordeling. Iets mailen, e-mailen of "
        "doorsturen naar een mailadres. De eigenaar bevestigt de verzending apart."
    ),
    "home_assistant_request": (
        "Diensten van Home Assistant gebruiken en teruglezen. Apparaten en automatiseringen beheren, "
        "serviceaanroepen controleren en een afspraak toevoegen aan een agenda of kalender."
    ),
    "read_personal_source": (
        "Lees afspraken in de persoonlijke agenda of kalender (calendar) en recente mail en mailtjes in de inbox "
        "(email). Een afspraak, vergadering of e-mail kan buiten de beperkte selectie e-mails of "
        "agendapunten vallen."
    ),
    "use_vault_service": (
        "Gekoppelde diensten voor bestanden, mappen, apparaten en actuele huisgegevens zoals het weer, "
        "regen, wind, temperatuur (warm of koud), sensoren, lampen en lichten. Gebruik voor "
        "huisgegevens eerst de aangeboden directe bron. Lees bij informatievragen alleen de status."
    ),
    "beheer_dagelijkse_automatiseringen": (
        "Plan dagelijks terugkerende taken en briefings. Verstuur een weerbericht of dagoverzicht "
        "alleen op verzoek."
    ),
    "beheer_gezinsbord": "Beheer de boodschappenlijst, weekfocus en gezinsnotities.",
    "beheer_gezins_kennisbank": "Zoek een opgeslagen recept, handleiding of serienummer voor het gezin.",
    "build_and_run_capability": (
        "Zoek en hergebruik eigen rekenvaardigheden en andere vaardigheden voor berekeningen en omzettingen. "
        "Gebruik action=list met enkele vaktermen in het query-veld van params_json."
    ),
    "maak_en_publiceer_creatie": "Maak of publiceer een dashboard, rapport of webapp.",
    "lees_webpagina_diep": "Lees de inhoud van een openbare pagina of website met een bekende URL.",
    "beheer_werkgeheugen_en_skills": "Laad of bewaar een herbruikbaar stappenplan in Markdown.",
}


class RecentToolHint(str):
    """Existing historical context with a host-selected schema name, never a call."""
    __slots__ = ("name",)
    name: str

    def __new__(cls, context: str, name: str):
        item = super().__new__(cls, context)
        item.name = name
        return item
