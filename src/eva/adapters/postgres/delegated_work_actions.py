"""Typed conversation tools for the existing owner-bound delegated worker."""

from __future__ import annotations

from datetime import UTC, datetime
import hashlib
from typing import Any

import sqlalchemy as sa

from eva.adapters.postgres import scheduled_options
from eva.adapters.postgres.scheduled_work_watch import WatchSourceUnavailable
from eva.adapters.postgres.operational_timeline import (
    CheckpointConflict,
    PostgresOperationalTimeline,
    external_timeline_scope,
)
from eva.application.conversation import (
    ConversationActionCall,
    ConversationActionReceipt,
    ConversationConflict,
    ConversationToolDescriptor,
    ConversationTurn,
)
from eva.application.task_runtime import engine as task_engine
from eva.application.delegated_work_owner import DelegatedWorkOwnerPort
from eva.contracts.canonical_json import canonical_json_bytes
from eva.application.research import RESEARCH_MODE_DESCRIPTION, RESEARCH_OPTIONS_DESCRIPTION


def _model_work_overview(result):
    """Compact a model-facing list; full owner-scoped details remain available."""
    return task_engine().delegation_overview(result)


_OPERATIONS = {
    "stop_related_work": ("stop_related", "work_id"),
    "get_related_work": ("related", "work_id"),
    "revise_digital_work": ("revise_digital", "revision"),
    "search_delegated_work": ("search", "search"),
    "schedule_digital_work": ("schedule_digital", "schedule"),
    "revoke_website_permission": ("website_revoke", "website_url"),
    "schedule_work_resume": ("schedule_resume", "schedule"),
    "list_scheduled_work": ("schedule_list", None),
    "cancel_work_chain": ("schedule_cancel_chain", "schedule_id"),
    "cancel_scheduled_work": ("schedule_cancel", "schedule_id"),
    "stop_own_initiative": ("initiative_stop", "intent_id"),
    "give_initiative_feedback": ("initiative_feedback", "intent_id"),
    "list_own_initiatives": ("initiative_list", None),
    "get_own_initiative_result": ("initiative_result", "intent_id"),
    "start_digital_work": ("digital", "task"),
    "start_background_research": ("research", "research"),
    "start_delegated_work": ("start", "task"),
    "list_delegated_work": ("list", None),
    "get_delegated_work": ("get", "work_id"),
    "stop_delegated_work": ("stop", "work_id"),
    "resume_delegated_work": ("resume", "work_id"),
}
_DESCRIPTIONS = {
    "stop_related": "Stop op expliciet verzoek de hele samenhangende opdracht: oorspronkelijke taak, gekoppelde hervattingen en vervolgwerk, plus toegankelijke geplande vervolgstappen. Gebruik een echte work_id uit get_related_work. Alleen voor de bedoelde volledige reeks; gebruik stop_delegated_work voor één taak. Resultaten blijven bewaard. Begonnen acties kunnen nog afronden. Bij partial_stop is de volledige reeks niet bevestigd gestopt; rapporteer dat en de overgebleven status.",
    "related": "Bekijk de oorspronkelijke opdracht en de gekoppelde hervattingen en vervolgonderzoeken bij een work_id. Geeft maximaal 64 opgeslagen taken met status, resultatenbeschikbaarheid en open eindtaken. Truncated betekent onvolledig; aantallen zijn geen productpercentage. Open gewenste resultaten met get_delegated_work. Bij privéwerk staat gekoppelde planning in planning.schedules, met wachtstatus en eerdere stappen. Niet-gekoppelde planning staat in list_delegated_work.",
    "revise_digital": "Stuur een concrete digitale achtergrondopdracht bij op expliciet verzoek van de gebruiker binnen de aangeboden bevoegdheid. Geef work_id en instruction met de wijziging, maximaal 2000 tekens. Stopt de huidige poging, bewaart de correctie en plant één begrensde hervatting na het stoppen; oorspronkelijke taak, acties en voortgang blijven behouden. Gebruik bij newer_attempt_exists het teruggegeven work_id. Bij ander werk of een al afgeronde taak volg je de teruggegeven uitleg; beweer dan geen toegepaste correctie.",
    "search": "Zoek een oudere eigen opdracht op een woord of zinsdeel in bewaarde titels, opdrachten en resultaten, ook buiten de recente twintig (gebruik list_delegated_work eerst voor recente taken). Geef een korte query (1..200 tekens) en zet before_work_id op null bij de eerste pagina. Gebruik alleen next_before_work_id als before_work_id om verder te zoeken. Neem een kenmerkend onderwerpwoord, geen lange hele vraag. Open het gevonden work_id via get_delegated_work. Alleen nog bewaarde taken zijn vindbaar; geen zoekhit betekent niet dat iets nooit is besproken.",
    "website_revoke": (
        "Trek op uitdrukkelijk privéverzoek de toestemming voor opslaan zonder bevestiging op een website "
        "direct in. Gebruik de exacte HTTPS-pagina uit dit bericht van de eigenaar. Plan geen werk."
    ),
    "schedule_digital": (
        "Website lezen, volgen of wijzigen? Gebruik in privétekst task en website_url voor de "
        "beschermde HTTPS-pagina zonder parameters of fragment. De eigenaar kan zelf inloggen, ook via OAuth. "
        "Geef voor één veld website_action met field en value. Gebruik voor meerdere velden van één "
        "formulier, ook over meerdere schermen, één opdracht met website_action.steps (2–8 paren field en "
        "value). Neem alle veldnamen en waarden letterlijk uit het huidige verzoek van de eigenaar. "
        "De browser zoekt het formulier zelf. Alleen bij genoemde bestemming of route geef je die "
        "zichtbare labels in website_action.via. Laat overige opties null. De browser controleert "
        "de toestemming. Geen accountbeheer, betaling, publicatie, verzending of verwijdering. "
        "Bij alleen lezen blijft website_action null. Voor bewaking voeg je alleen repeat_minutes "
        "en repeat_basis toe. Na de beginstand telt gewijzigde zichtbare tekst. "
        "Buiten websites blijven website_url en website_action null. "
        "Heb je deze beurt voor een dienst request_owner_connection geopend? Bewaar het resterende doel in "
        "task met after_login gelijk aan de service_id, beide voorgangers en run_at null. Eva hervat na "
        "controle van de aanmelding. Voor bewaking na deze koppeling geef je ook repeat_minutes, repeat_basis "
        "en watch met action_name=use_vault_service en pointer naar het stabiele veld (leeg voor de "
        "standaardselectie). De eerste lezing vormt de beginstand. Anders is after_login null. "
        "Plan overige opdrachten met task en een eerste run_at in UTC (YYYY-MM-DDTHH:MM:SSZ), maximaal "
        "30 dagen vooruit. Reken lokale tijd om met de tijdzone op de startdatum. Vraag bij twijfel om "
        "verduidelijking. Gebruik repeat_minutes=null tenzij de eigenaar privé via dashboard of Telegram "
        "expliciet herhaling vraagt zonder voorgangers. Voor een vast interval kies je 1 t/m 43200 hele minuten. "
        "Voor dagelijks op lokale kloktijd kies je repeat_minutes met daily_at (HH:MM), timezone (IANA) "
        "en grace_minutes (null tenzij expliciet gevraagd). Gebruik de passende eerste UTC-start in run_at. "
        "Bij een dubbele tijd geldt de eerste, bij een overgeslagen tijd het eerste moment erna. "
        "Bij website_url of after_login zijn alleen vaste minuutintervallen mogelijk. "
        "Bij overige bewaking zoek en test je eerst de bron in deze beurt. Gebruik een directe MCP-lezing "
        "of geverifieerde read via use_connector_tool met expliciete bron. Voor openbare JSON gebruik je "
        "use_vault_service met list_public en request, of koppel zelf met connect_public op basis van het "
        "gedocumenteerde HTTPS-adres en de benodigde velden. connect_public test meteen. Plan bij succes "
        "direct met watch.action_name=use_vault_service en pointer=/data/<veld>. Gebruik bij andere lezingen "
        "de aangeroepen actienaam en het stabiele veld. Beschrijf bron, beoogde verandering en gewenste actie "
        "in task. Ongewijzigd blijft stil. Noem het interval. Bij ontbrekende bron meld je wat nog nodig is, "
        "claim geen bewaking en plan geen serie volledige taken. Anders is watch null. "
        "Bij uitval haalt Eva gemiste controles gebundeld in. Alleen bij expliciete maximale vertraging "
        "vul je grace_minutes in (bij een vast interval samen met minutes), buiten aanmeldingen en website_url. "
        "Voor meerdere NIEUWE parallelle bronnen met één gezamenlijke vervolgstap kies je eerst "
        "per bron alleen schedule_digital_work met task en run_at='now'. Geen start_digital_work. "
        "Plan daarna het gezamenlijke doel met alle ontvangen schedule_id's in after_schedule_id. "
        "Voor een eenmalig vervolg gebruik je after_work_id óf after_schedule_id met één echte ID of "
        "2–6 IDs van hetzelfde type om alle resultaten te combineren. Zonder run_at start het vervolg "
        "zodra alle resultaten er zijn. Planning, brongegevens en eerdere "
        "resultaten geven geen toestemming voor externe handelingen of extra budget. Gepland is nog niet uitgevoerd."
    ),
    "schedule_resume": "Plan één hervatting van een gestopte of mislukte opdracht op een door de eigenaar gewenst moment, maximaal 30 dagen vooruit. Geef work_id en run_at in UTC. Bewaart bestaande uitvoering en werkplan; de nieuwe poging gebruikt de bestaande begrensde budgetten. Geen herhaalde automatische pogingen.",
    "schedule_list": "Bekijk geplande opdrachten en status. Bij een reeks is run_at de volgende geplande start, repeat_minutes het interval of de lokale dagplanning en work_id de laatst gestarte taak indien aanwezig. Controleer die taak voor het resultaat.",
    "schedule_cancel_chain": "Stop op verzoek van de eigenaar de genoemde geplande reeks met alle gekoppelde vervolgafspraken en hervattingen. Gebruik de schedule_id van het begin van de bedoelde reeks uit list_scheduled_work. Reeds gestarte taken krijgen het bestaande stopverzoek; afgeronde resultaten blijven bestaan en begonnen effecten kunnen nog afronden. Kies dit bij stoppen van het hele project; gebruik cancel_scheduled_work voor één afspraak.",
    "schedule_cancel": "Annuleer op verzoek van de eigenaar de planning met de echte schedule_id uit list_scheduled_work. Bij herhaling stopt dit alle toekomstige starts van die reeks. Controleer de status van al begonnen werk apart. Eerdere effecten blijven bestaan.",
    "initiative_stop": "Stop een eigen initiatief op verzoek van de eigenaar. Als de eigenaar ook een inhoudelijke correctie of reden geeft die voor later relevant is, gebruik in plaats hiervan give_initiative_feedback: die stopt lopend werk én bewaart de bijsturing. Gebruik deze stopactie voor een stopverzoek zonder zulke bijsturing. Haal bij onduidelijkheid eerst de echte intent_id op via list_own_initiatives. Reeds begonnen effecten kunnen nog afronden; beloof geen terugdraaiing.",
    "initiative_feedback": "Bewaar inhoudelijke bijsturing van de eigenaar bij een eigen initiatief, ook als die uitleg tegelijk een stopverzoek bevat. Gebruik dan deze ene actie in plaats van alleen stop_own_initiative, zodat ook de reden voor later behouden blijft. Gebruik de echte intent_id en de bedoeling van de eigenaar, maximaal 800 tekens; verzin geen extra voorkeur. Bij nog lopend werk stopt deze bijsturing de huidige uitvoering; er wordt niet automatisch een nieuwe opdracht gestart. Feedback blijft beschikbaar voor latere initiatiefkeuzes.",
    "initiative_list": "Bekijk Eva’s eigen initiatieven voor deze geverifieerde eigenaar: titel, motivatie, status, feedback en of een opgeslagen resultaat bestaat. Toont ook de laatste initiatiefbeoordeling en eventuele budgetblokkade. Gebruik bij vragen naar wat je zelf hebt opgepakt; verzin geen nieuwe activiteit.",
    "initiative_result": "Lees het werkelijk opgeslagen resultaat van een eigen initiatief. Gebruik de intent_id uit list_own_initiatives. Een opgeslagen tekst is geen bewijs dat alle inhoud onafhankelijk is geverifieerd; benoem onvoltooide uitvoering eerlijk.",
    "digital": "Kies in privétekst voor een afgeschermde webpagina of formulierwijzigingen schedule_digital_work met website_url. Neem overige digitale opdrachten met meerdere ontdek-, lees-, vergelijkings- of uitvoerstappen direct aan op de achtergrond met de bestaande toegestane connectoren. Kies dit zelf voordat je externe tools gaat ontdekken of configuraties analyseren; de gebruiker hoeft niet om achtergrondwerk te vragen. Dit omvat ook concrete eigenaarsfeedback die vraagt om uit te zoeken waarom een bestaande mogelijkheid faalt of merkbaar vertraagt: neem doelgericht diagnosewerk aan met het getroffen eerdere verzoek, het gemelde symptoom en de gewenste uitkomst. Herhaal de eerdere actie niet als die een effect kan hebben. Laat eerst meten en kies pas na de diagnose tussen configuratie, brontoegang, route of een geteste codekandidaat. Geef de concrete opdracht en beperkingen mee, bijvoorbeeld alleen lezen. Een simpele directe huisactie hoeft niet gedelegeerd te worden. Ook geschikt voor een voorstel ter verbetering van Eva’s eigen Python-componenten: de werker kan de geïnstalleerde bron lezen, een patch voorbereiden en die apart bewaren, zonder live installatie. Geeft direct een work_id terug; het gesprek blijft beschikbaar. Gebruik get, stop en resume voor resultaat en bediening. Bevestig alleen werkelijk opgeslagen werk.",
    "research": "Start publiek bronnenonderzoek op de achtergrond. Geef uitsluitend een geanonimiseerde publieke vraag, titel en onderwerpen mee; geen privécontext, namen, geheugen, kloktijden met dubbele punt (zoals 15:36), cijferdatums (YYYY-MM-DD) of mijn/ons/onze (schrijf datums met de maandnaam en dagdelen in woorden). Geeft direct work_id terug. Blijf beschikbaar voor gesprek; gebruik bestaande get/stop/resume voor resultaat en bediening. Bij een gevraagde correctie op lopend onderzoek: leg eerst met stop_delegated_work een stopverzoek voor de juiste work_id vast. Start daarna de zelfstandige gecorrigeerde publieke vraag met prior_work_id. Wacht niet op het einde van de oude werker en beweer niet dat die al gestopt is. Dit wijzigt geen andere taken.",
    "start": "Besteed een concrete denk-, schrijf- of analysetaak uit aan een duurzame hulpagent. Geef alle benodigde context mee. De hulpagent heeft geen browser of tools. Geeft meteen een work_id terug; gebruik get om later het resultaat te lezen. Gebruik voor parallel hulpwerk op verzoek van de eigenaar.",
    "list": "Bekijk een beknopt overzicht van duurzame hulpopdrachten met work_id en actuele status. Gebruik get_delegated_work voor volledige details en list_scheduled_work voor volledige planningsdetails.",
    "get": "Lees de actuele status, gemeten verbruik en het opgeslagen resultaat van één hulpopdracht. Gebruik het echte resultaat in je antwoord; ingepland betekent nog niet klaar. De taakstatus is actueel, maar de inhoud is een opgeslagen momentopname op completed_at. Een oude melding dat iemand nog niet antwoordde bewijst niet dat er later geen antwoord kwam. Neem nieuwe gebruikersinformatie mee en zoek relevante latere resultaten voordat je een actuele conclusie trekt.",
    "stop": "Stop de genoemde hulpopdracht op verzoek van de eigenaar. De ontvangstbevestiging kan aangeven dat een reeds begonnen modelcall nog niet is beëindigd.",
    "resume": "Hervat een gestopte of mislukte hulpopdracht alleen op expliciet verzoek van de eigenaar. Maakt één gekoppelde nieuwe poging; bewaart vorige onzekerheid en verbruik. Een nog actieve call kan niet direct opnieuw gestart worden.",
}


def _check_revocation(turn: ConversationTurn, url: str) -> None:
    task_engine().delegation_revoke(turn, url)


def _check_schedule(turn: ConversationTurn, operation: str, schedule) -> None:
    """Check the private request before journalling. Admission rechecks authority."""
    task_engine().delegation_schedule(turn, operation, schedule)


class PostgresDelegatedWorkActions:
    """Journal each chosen action; retries retain the same owner work identity."""

    supports_indexed_steps = True

    def __init__(self, engine: sa.Engine, service: DelegatedWorkOwnerPort) -> None:
        self._engine = engine
        self._service = service

    @property
    def action_names(self) -> tuple[str, ...]:
        return tuple(name for name in _OPERATIONS
                     if (name != "start_background_research" or getattr(self._service, "research_profile", None) is not None)
                     and (name not in {"start_digital_work", "schedule_digital_work", "revoke_website_permission"}
                          or getattr(self._service, "digital_profile", None) is not None))

    @staticmethod
    def conversation_tools(*, include_research=False, include_digital=False) -> tuple[ConversationToolDescriptor, ...]:
        return tuple(
            ConversationToolDescriptor(
                name,
                _DESCRIPTIONS[operation],
                {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {} if key is None else {key: ({
                        "type": "object", "additionalProperties": False,
                        "properties": {"contract": {"type":"string", "const":"PublicResearchRequest/v1"},
                            "schema_version": {"type":"integer", "const":1},
                            "question": {"type":"string", "minLength":1, "maxLength":2000},
                            "title": {"type":"string", "minLength":1, "maxLength":200},
                            "options": {"type":"array", "minItems":1, "maxItems":5,
                                "description": RESEARCH_OPTIONS_DESCRIPTION,
                                "items":{"type":"string", "minLength":1, "maxLength":120}},
                            "research_mode": {"type":"string", "enum":["topic","comparison"],
                                "description": RESEARCH_MODE_DESCRIPTION},
                            "public_review": {"type":"string", "const":"public_unlinked"}},
                        "required": ["contract","schema_version","question","title","options","research_mode","public_review"]
                    } if operation == "research" else {
                        "type": "object", "additionalProperties": False,
                        "properties": {("task" if operation == "schedule_digital" else "work_id"):
                            {"type": "string", "minLength": 1, "maxLength": 8192 if operation == "schedule_digital" else 240},
                            "run_at": {"type": ["string", "null"] if operation == "schedule_digital" else "string",
                                "description": "Exact UTC start time, YYYY-MM-DDTHH:MM:SSZ. Null for login, website or a dependent step. For each new parallel input use 'now' with only task."},
                            **({"website_url": {"type": ["string", "null"], "maxLength": 260,
                                    "description": "Protected HTTPS page. No credentials, query, fragment, sign-in or callback URL. Otherwise null."},
                                "website_action": scheduled_options.website_edit_schema(),
                                "after_login": {"type": ["string", "null"], "minLength": 3, "maxLength": 63,
                                    "description": "Use the exact service_id from the private login card opened in this turn. Set run_at to null for immediate continuation after verification. Otherwise null."},
                                "watch": {
                                    "type": ["object", "null"], "additionalProperties": False,
                                    "description": "Only for requested ongoing change detection. Use one verified read from this turn. Never an effect, arbitrary code or an unverified source.",
                                    "required": ["action_name", "pointer"],
                                    "properties": {
                                        "action_name": {"type": "string", "minLength": 1, "maxLength": 128,
                                            "description": "Name of the verified read action, use_connector_tool for a registered read, or use_vault_service for a tested public connection."},
                                        "pointer": {"type": "string", "maxLength": 256,
                                            "description": "RFC 6901 path in the observed JSON to stable content. Empty string for the entire stable observation. Exclude check timestamps."}}},
                                "repeat_basis": {"type": ["string", "null"], "maxLength": 256,
                                    "description": "Copy verbatim the words in the current owner message requesting recurrence or an ongoing watch. Null for one-off work. Never use an example, hypothetical or tool output."},
                                "repeat_minutes": scheduled_options.repetition(),
                                "after_work_id": scheduled_options.predecessor("work"),
                                "after_schedule_id": scheduled_options.predecessor("schedule")}
                               if operation == "schedule_digital" else {})},
                        "required": ["task"] if operation == "schedule_digital" else ["work_id", "run_at"]
                    } if operation in {"schedule_digital", "schedule_resume"} else {
                        "type": "object", "additionalProperties": False, "required": ["query"],
                        "properties": {
                            "query": {"type": "string", "minLength": 1, "maxLength": 200},
                            "before_work_id": {
                                "type": ["string", "null"],
                                "minLength": 1,
                                "maxLength": 240,
                                "description": "Zet op null bij de eerste zoekpagina; gebruik bij vervolgpagina's alleen next_before_work_id.",
                            },
                        }
                    } if operation == "search" else {
                        "type": "object", "additionalProperties": False,
                        "required": ["work_id", "instruction"],
                        "properties": {"work_id": {"type": "string", "minLength": 1, "maxLength": 240},
                                       "instruction": {"type": "string", "minLength": 1, "maxLength": 2000}}
                    } if operation == "revise_digital" else
                        {"type": "string", "minLength": 1, "maxLength": 260} if operation == "website_revoke"
                        else {"type": "string"}),
                        **({"prior_work_id": {"type": ["string", "null"], "minLength": 1, "maxLength": 240,
                            "description": "Gebruik null bij een nieuwe onderzoeksopdracht zonder voorganger. Bij een gevraagde aanvulling of correctie: work_id van eerder onderzoek. Lees een beschikbaar resultaat eerst. Bij nog lopend onderzoek moet eerst stop_delegated_work een stopverzoek hebben vastgelegd. Formuleer in research de volledige zelfstandige gecorrigeerde openbare vraag. Geen automatische herhaling; eerdere resultaten blijven behouden."}}
                           if operation == "research" else {"prior_work_id": {"type": ["string", "null"],
                               "minLength": 1, "maxLength": 240, "description":
                               "Exact work_id van één eerder privépakket, alleen wanneer de eigenaar vraagt dat pakket in deze nieuwe opdracht te gebruiken."}}
                           if operation == "digital" else {}),
                        **({"feedback": {"type": "string", "minLength": 1, "maxLength": 800}}
                           if operation == "initiative_feedback" else {}),
                        **({"acceptance_message": {
                            "type": ["string", "null"] if operation == "digital" else "string", "minLength": 1, "maxLength": 240,
                            "description": ("Use null when a later dependent step must still be scheduled in this conversation. " if operation == "digital" else "") + "Formuleer een korte, natuurlijke ontvangstzin voor deze opdracht. "
                            "Deze zin wordt alleen na opgeslagen toelating uitgesproken. "
                            "Zeg dat je ermee aan de slag gaat; beweer nog geen resultaat."
                        }} if operation in {"start", "research", "digital"} else {})},
                    "required": [] if key is None else [key] + (["feedback"] if operation == "initiative_feedback" else []),
                },
                ("Bevestig de uitkomst en de overgebleven jobs in gewoon Nederlands zonder interne statuscodes zoals stop_recorded of partial_stop letterlijk te noemen. stop_recorded bevestigt stopverzoeken, "
                 "niet dat een lopende externe handeling al beëindigd is. partial_stop betekent onvolledig."
                 if operation == "stop_related" else
                 "Bevestig de uitkomst natuurlijk in gewoon Nederlands op basis van operation_result.status en noem interne statuscodes zoals correction_saved nooit letterlijk in je antwoord. Alleen correction_saved bevestigt bewaarde bijsturing en de vervolgafspraak. "
                 "De oude poging moet eerst stoppen; begonnen effecten kunnen nog afronden."
                 if operation == "revise_digital" else
                 "Zoekresultaten staan in operation_result.jobs. Open de passende work_id met get_delegated_work. "
                 "Gebruik next_before_work_id alleen wanneer truncated waar is. Geen treffer bewijst geen afwezig verleden."
                 if operation == "search" else
                 "De taaklijst staat in operation_result.jobs, niet operation_result.work. "
                 "Gebruik deze lijst eenmaal; dezelfde lijst opnieuw opvragen voegt geen oudere taken toe. "
                 "Open alleen relevante work_id's met get_delegated_work voor hun echte resultaat. "
                 "created_at is het startmoment, updated_at de laatste wijziging en completed_at "
                 "een opgeslagen eindmoment indien aanwezig; lees de state voor succes of mislukking. "
                 "Een begrensde of afgekorte lijst bewijst niet dat er verder niets is gebeurd."
                 if operation == "list" else
                 "Bij revoked is de toestemming ingetrokken. Bij not_granted gold er geen toestemming. "
                 "Meld anders dat intrekken niet bevestigd is. Aanmelding en eerdere wijzigingen blijven behouden."
                 if operation == "website_revoke" else
                 (("Bij website_login pending loopt de controle. Vraag geen codes of bevestiging in de chat. "
                   "Bij checking_permission neem je het kort in je eigen woorden op je. Vermijd een nieuwe "
                   "handleiding. Alleen als nodig vraagt het venster op je computer om inloggen of toestemming. "
                   "Bij geldige toestemming sla je zonder nieuwe klik op. Bevestig de wijziging pas na teruglezen. "
                   if operation == "schedule_digital" else "") +
                  "Noem een gepland tijdstip alleen indien van toepassing en in de lokale tijdzone van de gebruiker. "
                  "Noem interne ID's of hashes alleen op verzoek. Ingepland betekent nog niet uitgevoerd. "
                  "Noem bij een opgeslagen reeks ook het interval. Een geblokkeerde start vereist bijsturing.")
                 if operation.startswith("schedule_") else
                 "Gebruik de echte intent_id en opgeslagen inhoud. De lijst staat in operation_result.cards; "
                 "het resultaat staat in operation_result.artifact.content. Onbekend is niet voltooid. "
                 "Bij stoppen/feedback staat de uitkomst in operation_result.status en execution_stopped. "
                 "followup_stopped=true bevestigt dat gekozen vervolgaandacht gestopt is; "
                 "already_completed betekent daarbij dat het eerdere werkresultaat bewaard blijft. "
                 "Status verified bevestigt alleen de databasehandeling, niet eigenaaracceptatie of directe beëindiging van alle effecten."
                 if operation.startswith("initiative_") else
                "Rapporteer de opgeslagen status eerlijk. Bewaar work_id voor een vervolg. "
                "status=verified bevestigt alleen deze databasehandeling; de taakstatus en "
                "het resultaat staan in operation_result.work. "
                "Wacht niet in een poll-lus op hulpwerk; geef de eigenaar de taak en laat het gesprek doorgaan."),
            )
            for name, (operation, key) in _OPERATIONS.items()
            if (operation != "research" or include_research)
            and (operation not in {"digital", "schedule_digital", "website_revoke"} or include_digital)
        )

    def available_for(self, turn: ConversationTurn) -> bool:
        return self._service.available_for(turn)

    def validate_private_lookup(self, turn: ConversationTurn) -> None:
        # A matching conversation identity alone does not prove a current binding.
        self._service.validate_authority(turn)

    @property
    def parallel_context_reads(self):
        # The legacy execute('list') fallback is not a read-only contract.
        return callable(getattr(self._service, "active_work_metadata", None))

    def active_context(self, turn: ConversationTurn) -> tuple[str, ...]:
        """Supply bounded current task identities without another model tool roundtrip."""
        if not self.available_for(turn):
            return ()
        return task_engine().delegation_context(self._service, turn)

    def _timeline(self, turn: ConversationTurn) -> PostgresOperationalTimeline:
        if not self.available_for(turn):
            raise ConversationConflict("delegated work requires the private owner")
        self._service.validate_authority(turn)
        return PostgresOperationalTimeline(
            self._engine,
            external_timeline_scope(
                turn.tenant_id, turn.installation_id, "delegated action scope missing"
            ),
        )

    @staticmethod
    def _thread_id(turn: ConversationTurn, step_index: int) -> str:
        if type(step_index) is not int or step_index < 0:
            raise ValueError("delegated action step index must be nonnegative")
        key = canonical_json_bytes({
            "tenant": turn.tenant_id, "installation": turn.installation_id,
            "principal": turn.principal_id, "conversation": turn.conversation_id,
            "message": turn.message_id, "step": step_index,
        })
        return "conversation:delegated:" + hashlib.sha256(key).hexdigest()

    def pending(
        self, turn: ConversationTurn, *, step_index: int = 0
    ) -> ConversationActionReceipt | None:
        if not self.available_for(turn):
            return None
        timeline = self._timeline(turn)
        thread_id = self._thread_id(turn, step_index)
        events = timeline.events(thread_id)
        if not events:
            return None
        data = events[0].payload["data"]
        call = ConversationActionCall(data["call_id"], data["name"], data["arguments"])
        if events[-1].event_type == "DELEGATED_ACTION_COMPLETED":
            return ConversationActionReceipt(call, events[-1].payload["data"]["output"])
        return self.execute(turn, call, step_index=step_index)

    def reply_guard(self, turn, receipts):
        starts = task_engine().delegation_starts(receipts)
        if not starts:
            return None

        def reconcile(text):
            return task_engine().delegation_reconcile(self, turn, starts, len(receipts), text)

        return reconcile

    def operation_spec(self, name):
        return _OPERATIONS.get(name)

    def optional_arguments(self, operation):
        return set()

    def execute(
        self, turn: ConversationTurn, call: ConversationActionCall, *, step_index: int = 0
    ) -> ConversationActionReceipt:
        operation, key, argument, acceptance = task_engine().delegation_arguments(self, call)
        timeline = self._timeline(turn)
        if operation == "website_revoke":
            _check_revocation(turn, str(argument))
        if operation in {"schedule_digital", "schedule_resume"}:
            _check_schedule(turn, operation, call.arguments["schedule"])
        if operation == "research":
            from eva.contracts.delegated_work import PublicResearchRequest
            from eva.adapters.model.research_tools import validate_public_projection
            from pydantic import ValidationError
            from eva.application.conversation import ConversationActionInputRejected
            try:
                public = PublicResearchRequest.model_validate(call.arguments["research"])
            except ValidationError as error:
                # This precedes preparation/admission. Return field names only,
                # never the rejected public projection or private input values.
                known = set(PublicResearchRequest.model_fields)
                fields = tuple(sorted({
                    item["loc"][0] if item["loc"] and item["loc"][0] in known else "research"
                    for item in error.errors(include_input=False, include_url=False, include_context=False)
                }))
                raise ConversationActionInputRejected(fields) from None
            try:
                validate_public_projection(public.arguments())
            except ConversationConflict as error:
                # This validator runs before preparation, admission or I/O.
                # Use the existing one-shot argument repair; never send the
                # rejected projection, or reclassify a later execution failure.
                raise ConversationActionInputRejected(
                    ("question", "title", "options", "public_review"),
                    prompt="Het onderzoek is nog niet gestart. Herschrijf de openbare zoekvraag zonder privécontext, "
                           "sleutels, interne adressen of tijdstippen; schrijf datums met de maandnaam.",
                ) from error
        slot = task_engine().delegation_independent(self, turn, call, step_index) if operation == "digital" else None
        thread_id = self._thread_id(turn, step_index)
        request = {"call_id": call.call_id, "name": call.name, "arguments": call.arguments}
        events = timeline.events(thread_id)
        search_result = None
        if not events:
            if operation == "search":
                # Searching only reads owner-scoped state. Validate and finish
                # that read before creating an immutable action identity, so the
                # existing bounded input repair can correct a rejected cursor.
                search_result = self._service.execute(
                    operation, turn, request_key=thread_id, search=call.arguments["search"],
                )
            try:
                timeline.create_thread(
                    thread_id=thread_id, checkpoint_id=thread_id + ":prepared",
                    occurred_at=datetime.now(UTC).replace(microsecond=0),
                    data=request, event_type="DELEGATED_ACTION_PREPARED",
                )
            except CheckpointConflict:
                pass
            events = timeline.events(thread_id)
        if events[0].payload["data"] != request:
            raise ConversationConflict("delegated action changed after admission")
        if events[-1].event_type == "DELEGATED_ACTION_COMPLETED":
            return ConversationActionReceipt(call, events[-1].payload["data"]["output"])
        service_argument = argument
        if slot is not None:
            from eva.application.independent_work import independent_items
            service_argument = independent_items(turn)[step_index]
        if operation == "schedule_digital" and isinstance(service_argument, dict):
            # Strict tools encode unused optional fields as null. Preserve the
            # original durable call; normalize only the scheduler's input.
            service_argument = {name: value for name, value in service_argument.items()
                                if name != "repeat_basis" and (value is not None or name not in {
                                    "run_at", "after_work_id", "after_schedule_id", "repeat_minutes", "watch",
                                    "after_login", "website_url", "website_action"})}
        # The operation contract above selects and validates the keyword set,
        # including the channel-specific fields of a scoped handler.
        service_fields: dict[str, Any] = {} if key is None else {key: service_argument}
        if operation == "initiative_feedback":
            service_fields["feedback"] = call.arguments["feedback"]
        if call.arguments.get("prior_work_id") is not None:
            service_fields["prior_work_id"] = call.arguments["prior_work_id"]
        service_fields.update({name: call.arguments[name] for name in self.optional_arguments(operation) if name in call.arguments})
        try:
            if operation == "website_revoke":
                from eva.adapters.postgres.scheduled_website import revoke

                revoked = revoke(self._service, turn, str(service_argument))
                if not isinstance(revoked, dict) or revoked.get("status") not in ("revoked", "not_granted"):
                    raise WatchSourceUnavailable("website permission state unverified")
                result = {"status": revoked["status"]}
            else:
                result = search_result if search_result is not None else self._service.execute(
                    "independent_digital" if slot is not None else operation, turn, request_key=thread_id, **service_fields,
                )
        except WatchSourceUnavailable as failure:
            from eva.adapters.postgres.scheduled_login import UnverifiedLogin
            if operation == "website_revoke":
                result = {"status": "revocation_unverified"}
                output = {"status": "unverified", "operation_result": result}
            elif operation == "schedule_digital":
                result = {"status": "unverified_source", "guidance": (
                    "Geen bewaking gestart. Controleer de exacte naam van de leesactie en het veld in de "
                    "uitkomst van deze beurt. Zoek en test eerst zelf een geschikte leesbron. Vraag alleen "
                    "naar de ontbrekende bron. Laat watch niet weg om de controle te omzeilen.")}
                if isinstance(failure, UnverifiedLogin):
                    result = {"status": "unverified_login", "guidance": (
                        "Geen nieuw vervolg ingepland. Controleer het koppelvak uit deze privébeurt, de exacte service_id "
                        "en bestaande planning. Vraag nooit een sleutel in de chat. Omzeil het inloggen niet.")}
                if isinstance(service_argument, dict) and service_argument.get("website_url") is not None:
                    result = {"status": "unverified_website", "guidance": (
                        "Geen nieuwe websiteopdracht ingepland. Controleer het doel en de beschikbaarheid van de "
                        "lokale browser. Vraag geen wachtwoorden of codes en start geen alternatieve aanmelding.")}
                output = {"status": "invalid_input", "action_admitted": False, "operation_result": result}
            else:
                raise
        else:
            if operation == "list":
                result = _model_work_overview(result)
            output = {"status": "verified", "operation_result": result}
        if slot is not None:
            output["independent_slot"] = slot
        work = result.get("work")
        # Expose model-written contact only after durable, still-active admission.
        # The publication guard rechecks current authority and concurrent stops.
        if (acceptance is not None
                and "status" not in result
                and type(result.get("created")) is bool and isinstance(work, dict)
                and isinstance(work.get("work_id"), str) and work["work_id"].strip()
                and work.get("state") in {"admitted", "call_started"}
                and work.get("stop_requested") is False):
            output["acceptance_message"] = acceptance
        try:
            timeline.transition(
                thread_id=thread_id, expected_revision=1,
                checkpoint_id=thread_id + ":completed", phase="completed",
                status="completed", event_type="DELEGATED_ACTION_COMPLETED",
                occurred_at=datetime.now(UTC).replace(microsecond=0), data={"output": output},
            )
        except CheckpointConflict:
            latest = timeline.events(thread_id)[-1]
            if latest.event_type != "DELEGATED_ACTION_COMPLETED":
                raise
            output = latest.payload["data"]["output"]
        return ConversationActionReceipt(call, output)
