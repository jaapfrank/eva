# Eva | Een digitale huisgenoot op je eigen server

**Eva kan een gesprek onthouden, een opdracht uitvoeren en later met het resultaat terugkomen.** Je praat met haar via de browser, een wandscherm of Telegram. Dezelfde installatie kan een privégesprek voeren en een gedeeld gezinsbord tonen. Wie er meedoet bepaalt welke informatie Eva mag gebruiken.

[Installeren](#installeren) · [Privacybeleid](PRIVACY.md) · [Licentie](LICENSE) · [Architectuur](#architectuur) · [Zelfverbetering](#hoe-eva-verbeteringen-test) · [Ontwikkelplan](https://github.com/jaapfrank/eva/issues/194) · [Tests en builds](https://github.com/jaapfrank/eva/actions/workflows/ci.yml)

## Wat gebeurt er na ‘Eva, doe de lampen in de woonkamer uit’?

Stel dat Home Assistant drie lampen in de woonkamer kent. Twee gaan uit. De derde reageert niet. Wat kan Eva dan met zekerheid vertellen?

1. **Wie vraagt het?** De gesprekskern bepaalt voor wie de beurt bedoeld is en welke handelingen voor die persoon en dit scherm zijn toegestaan. Een gedeeld scherm heeft andere toegang dan een privégesprek.
2. **Welke lampen?** De [Home Assistant-koppeling](src/eva/adapters/connectors/home_assistant.py) koppelt het verzoek aan concrete apparaten. Voor de groep legt Eva de gekozen apparaten en de verwachte toestand `off` vast.
3. **Is het gelukt?** Na de opdracht leest de koppeling de toestand van de lampen parallel terug. Als één lamp nog `on` meldt, krijgt de groep de uitkomst `conflict`. De waargenomen toestand per lamp blijft beschikbaar.
4. **Wat als de verbinding wegvalt?** De [uitvoeringslogica](src/eva/application/orchestration.py) bewaart voorbereiding, aanroep en controle als aparte stappen. Bij herstel kan Eva eerst de actuele toestand opvragen. Dat verkleint de kans dat ze een al uitgevoerde handeling herhaalt.

De [uitvoeringstests](development/tests/application/test_orchestration.py) laten zien wat er gebeurt bij vertraagd bewijs, een afwijkende toestand en een herstart tussen twee stappen. De lampen zijn één voorbeeld. Dezelfde manier van controleren is bruikbaar voor andere diensten met een terugleesbare uitkomst.

## Architectuur

```mermaid
flowchart TD
    A["Eva Pocket · gezinsbord · Telegram"] --> B["Identiteit, publiek en rechten"]
    B --> C["Living Core · gesprek en taakverdeling"]
    C <--> D["Taalmodel"]
    C <--> E["Hindsight · herinneringen"]
    C --> F["Directe actie of achtergrondtaak"]
    F <--> G["MCP en dienstkoppelingen"]
    F --> H["Controle van het resultaat"]
    C <--> I[("PostgreSQL")]
    H --> I
    H --> C
```

[Living Core](src/eva/bootstrap/runtime.py) brengt de onderdelen samen. De [Python-kern](pyproject.toml) gebruikt **FastAPI** voor de API, **PydanticAI** voor de modelintegratie en **SQLAlchemy** met **Alembic** voor PostgreSQL. De database bewaart de geschiedenis van gesprekken en handelingen. Het gekozen taalmodel helpt de vraag te begrijpen en een volgende stap te kiezen. De uitvoerder controleert welke acties beschikbaar zijn.

### Eén huishouden, verschillende gesprekken

Met Eva Pocket kun je op je telefoon een privégesprek voeren. Op het [gezinsbord](src/eva/adapters/api/wall_family_board.js) deel je bijvoorbeeld een kalender of boodschappenlijst. Een privéafspraak heeft een eigen publiek. [MemoryAudience](src/eva/application/memory_audience.py) beschrijft voor wie informatie bestemd is. De [persoonskoppeling](src/eva/bootstrap/person_directory_bridge.py) verbindt iemands identiteit met de gebruikte kanalen.

Je kunt ook kiezen hoe Eva met je praat. In privétekst via Telegram of het dashboard houdt ze de [ingestelde stijl](src/eva/adapters/model/private_contact.py) vast tijdens het gesprek, na een zoekopdracht en als ze op achtergrondwerk terugkomt. De instelling *droog en gevat* geeft haar ruimte voor een licht sarcastische opmerking over de situatie. Bij tegenslag of een misverstand krijgt luisteren of herstellen voorrang. De [gesprekstests](development/tests/model/test_private_contact_payload.py) controleren welke aanwijzingen het model daadwerkelijk ontvangt.

Eva bewaart twee soorten informatie die elk een andere vraag beantwoorden.

| Vraag | Waar Eva kijkt |
| --- | --- |
| ‘Waar hadden we het vorige week over?’ | [Hindsight](src/eva/adapters/projection/hindsight.py) haalt relevante herinneringen op uit de daarvoor beschikbare gesprekken. De koppeling houdt rekening met de bron en het toegestane publiek. |
| ‘Heb je die opdracht uitgevoerd?’ | [PostgreSQL](src/eva/adapters/postgres/operational_timeline.py) bewaart per stap gebeurtenissen, controlepunten en uitkomsten. De [voortgang van achtergrondwerk](src/eva/adapters/postgres/background_work_progress.py) en [privéterugmelding](src/eva/adapters/postgres/private_work_return.py) hebben een eigen registratie. |

### Wanneer Eva zelf iets oppakt

Een aanleiding kan een eerder gesprek, een openstaand doel of een verandering in huis zijn. De [initiatiefmodule](src/eva/application/free_will.py) weegt de context en kan ook kiezen om stil te blijven. Voor [zelfstandig achtergrondwerk](src/eva/bootstrap/native_initiative_work.py) bepaalt het ingestelde mandaat wat Eva mag doen. Voor aflevering tellen onder andere ontvanger en rustige uren mee. [Bekijk de proeven met uitgestelde bezorging](development/tests/bootstrap/test_initiative_quiet_delivery.py).

### Spraak en lokale verwerking

De [3D-browserinterface](src/eva/adapters/api/immersive_stage_html.py) gebruikt WebRTC voor live audio. Op een ander apparaat heb je een geschikte browser, microfoontoegang en een beveiligde verbinding nodig. De gekozen spraakdienst bepaalt waar de audio verder wordt verwerkt.

- **Rust** verzorgt onder andere [wekwoordverwerking en Wyoming-audio voor satellieten](native/eva-edge-rs/src) en [signaalbewerking](native/eva-native-rs/src/lib.rs). De bibliotheek normaliseert 16 kHz mono-audio, berekent een spectrum en vergelijkt kenmerken van stemmen.
- **ONNX** maakt [lokale gezichtsvergelijking op de CPU](src/eva/operations/local_arcface_onnx.py) mogelijk bij een ingestelde camera en passende modellen. Bij een persoonsmelding kan Eva uit [één korte UniFi Protect-stream](src/eva/operations/protect_person.py) maximaal zes beelden vergelijken. Voor een naam bij zo’n reeks zijn twee verschillende, bruikbare opnamen nodig. De [lokale selectie](src/eva/operations/camera_frames.py) weegt onder meer gezichtshoek, scherpte en overeenkomst met een bestaand profiel. Een correctie geldt voor de getoonde foto. De rest van de reeks blijft buiten het profiel.
- **Lean 4** bevat [formele bewijzen voor afzonderlijke beleidsregels](native/eva-policy-lean/EvaPolicy.lean), bijvoorbeeld over gasttoegang, gescheiden privégeheugen, achtergrondbudget en de overstap naar een betaalde aanbieder. Voor de aansluiting van die regels op de draaiende software zijn ook integratietests nodig.

### Een nieuwe dienst of vaardigheid aansluiten

Met het **Model Context Protocol (MCP)** kan Eva de functies van een [geregistreerde dienst](src/eva/providers/mcp_registration.py) opvragen. Je kunt toegang pauzeren of intrekken. Voor specifieke diensten bestaan ook eigen koppelingen, zoals [AgentMail](src/eva/providers/agentmail.py) en [Home Assistant](src/eva/providers/home_assistant.py). Voor aanmeldgegevens is er een [met AES-256-GCM versleutelde kluis](src/eva/application/home_proprioception.py). Gebruik de daarvoor bestemde invoer buiten het gesprek.

In een privégesprek via Telegram of het dashboard kun je Eva vragen een bron te blijven volgen. Ze kan zelf een [openbare JSON-API zonder inlog](src/eva/operations/mcp_plugins/vault_public.py) aansluiten en testen of een toegestane MCP-leesactie gebruiken. Bij de afgesproken controles vergelijkt de [planner](src/eva/adapters/postgres/work_watch_source.py) het gekozen veld met de laatste geldige meting. Gelijke waarden kosten geen modelaanroep. Na een storing controleert Eva opnieuw op het volgende tijdstip. Bij een verandering start ze de opdracht en leest ze de bron opnieuw. De [integratietest](development/tests/postgres/test_connected_watch.py) laat zien hoe dit na een herstart werkt.

Heeft de bron een aanmelding nodig, dan kan Eva de [resterende opdracht bewaren](src/eva/adapters/postgres/scheduled_login.py) terwijl je zelf inlogt via het koppelvak. Het vak is tien minuten geldig. De kluis test de verbinding en bindt de uitkomst aan die ene aanvraag. Pas dan gaat Eva verder in het oorspronkelijke privégesprek. Bij bewaking vormt de eerste geldige lezing de beginstand. Deze route ondersteunt onder meer beveiligde JSON-API’s met een API-sleutel of token, IMAPS en CalDAV. Voor een website met een eigen inlogscherm of een OAuth-doorverwijzing van de website kan Eva ook een [apart Chromium-profiel](src/eva/operations/website_browser.py) gebruiken.

### Meerdere opdrachten combineren en gemist werk inhalen

Vraag bijvoorbeeld ‘Zoek de levertermijn en de retourvoorwaarden apart uit en maak daarna één advies.’ In een privégesprek kan Eva [twee tot zes opdrachten combineren](src/eva/adapters/postgres/scheduled_join.py). De laatste stap wacht op alle gecontroleerde uitkomsten. De volgorde van je vraag blijft behouden, ook wanneer het tweede onderzoek als eerste klaar is. Als een deelopdracht stopt, zie je bij de vervolgtaak welke informatie ontbreekt.

Bij [terugkerend werk](src/eva/adapters/postgres/scheduled_catchup.py) kan Eva na een onderbreking de gemiste rondes in één actuele controle inhalen. Zeg bijvoorbeeld ‘Controleer dit elk uur, sla een controle over als die meer dan tien minuten te laat is.’ De volgende controle blijft op het oorspronkelijke ritme staan. Een bron die alleen de huidige stand levert kan veranderingen tijdens de uitval missen.

Eva houdt bij welke handeling ze heeft aangevraagd en welk resultaat ze terugkreeg. Als een [lokaal programma](src/eva/adapters/postgres/tool_program_actions.py) onbruikbare uitvoer geeft vóór de eerste aanroep, kan ze binnen dezelfde opdracht direct een ander hulpmiddel gebruiken. Een eerder gestarte wijziging vraagt eerst om bewijs van het resultaat. De [controle van eerdere stappen](src/eva/adapters/postgres/work_execution_check.py) werkt ook bij een vervolgvraag in Telegram.

### Een afgeschermde webpagina lezen

Vraag Eva in een privégesprek om de pagina te lezen of veranderingen te volgen. Geef het vaste HTTPS-adres van de doelpagina. Op de computer waar Eva draait verschijnt zo nodig **Eva · koppelen**. Controleer het adres, kies **Sta aanmelden toe** en log rechtstreeks bij de website in. Ga terug naar het eerste tabblad en kies **Geef terug aan Eva**. Het venster is maximaal tien minuten beschikbaar. [De planner](src/eva/adapters/postgres/scheduled_website.py) controleert de toegang met en zonder aanmelding en levert het resultaat in het oorspronkelijke gesprek af. Bij een volgende vraag in dat gesprek kan Eva dezelfde sessie hergebruiken als je hetzelfde volledige adres opgeeft.

Deze leesroute werkt op Linux of WSLg met een lokaal scherm, Playwright voor Python en Chromium met sandbox. Stel `EVA_WEBSITE_PYTHON` zo nodig in op de geïsoleerde Python-interpreter met Playwright. Een eerste meting bij doorlopende bewaking blijft stil. De vergelijking gebruikt het eerste zichtbare tekstfragment van maximaal 6.000 UTF-8-bytes. Wisselende tekst zoals een teller kan dus ook een melding geven. Sommige websites weigeren geautomatiseerde browsers, hebben alleen dynamische adressen of vereisen een aparte API-client. Deze route geeft Eva geen eigen OAuth-tokens en voert geen wijzigingen op de site uit.

### Een websiteformulier in één keer aanpassen

Vraag Eva in je privégesprek via Telegram of het dashboard om bijvoorbeeld ‘Zet op https://voorbeeld.example/ontwerp de projectnaam op Winterfeest, de kleur op Groen en de opmerking op December en sla op.’ Gebruik het vaste HTTPS-adres van de pagina en de veldnamen zoals je ze op het formulier ziet.

Begin je op een overzichtspagina, dan kan Eva [zichtbare links verkennen](src/eva/operations/website_visual.py) naar het formulier. Je kunt ook een route meegeven, zoals ‘Ga via Projecten naar Ontwerp’. Eva controleert in Chromium of de tekst of het pictogram zichtbaar en aanklikbaar is, test de klik offline en verifieert het doel. Ze volgt maximaal vijf links op dezelfde website. Bij meerdere gelijkwaardige routes stopt ze. De schermafbeeldingen van de links blijven lokaal in het werkgeheugen.

Eva vindt de velden en doorloopt zelf de [invulschermen en de overzichtsstap](src/eva/operations/website_wizard.py). Bij een eerste aanmelding log je zelf in op Eva’s computer. Daarna zie je in één overzicht de pagina, alle opslagadressen in volgorde en per veld de huidige en de nieuwe waarde. Kies **Eenmalig opslaan** of vink **Deze combinatie van velden 30 dagen zonder nieuwe bevestiging laten aanpassen** aan. Ook een enkel veld blijft mogelijk.

Een volgende duidelijke opdracht in hetzelfde privégesprek kan die [toestemming](src/eva/operations/website_permission.py) hergebruiken. Noem opnieuw de pagina, de velden en de gewenste waarden. Ook als je ze in een andere volgorde noemt, controleert Eva of de combinatie, aanmelding, schermen en opslagroute gelijk zijn. Met ‘Trek de toestemming voor automatisch wijzigen op https://voorbeeld.example/ontwerp in’ trek je de toestemming voor die pagina in en blijf je ingelogd.

Eva ondersteunt één tot acht tekstvelden, tekstvakken, keuzelijsten en vinkjes binnen één formulier. Naast [gewone HTML-formulieren](src/eva/operations/website_forms.py) met POST kan ze [JavaScript-formulieren](src/eva/operations/website_dynamic.py) bedienen die de stappen op hetzelfde adres doorlopen. Ze probeert invullen en klikken eerst zonder netwerk uit. Een website mag alles tegelijk opslaan of bij afzonderlijke knoppen als **Volgende** of **Opslaan**. Per opslagstap ondersteunt Eva één POST-, PUT- of PATCH-verzoek naar dezelfde website, als formuliergegevens of een vlak JSON-object.

Voor elke verzending controleert Eva de toestemming, de waarden en de opslagroute opnieuw. Ze slaat een stap over als alle velden ervan al goed staan. Na elke wijziging opent ze de pagina opnieuw om de waarden terug te lezen. Bij een onverwacht verschil stopt ze. Een [vastgelegde verzendpoging](src/eva/operations/website_dispatch.py) voorkomt dat ze hetzelfde werk blind herhaalt. Eerdere stappen kunnen dan al zijn opgeslagen. De [proeven met meerdere opslagstappen](development/tests/operations/test_website_stages.py) gebruiken een lokale HTTPS-testsite.

Na het navigeren moeten de invulstappen op hetzelfde formulieradres blijven en moeten de opgeslagen waarden onafhankelijk terug te lezen zijn. Als de bevestiging van een gewoon HTML-formulier uitblijft, probeert Eva de waarde terug te lezen zonder het formulier opnieuw te verzenden. Automatisch opslaan tijdens het typen of verlaten van een veld, betalingen, publiceren, berichten versturen, accountbeheer en verwijderen vallen buiten deze functie.

Een [`SKILL.md`-pakket](src/eva/application/skill_packages.py) beschrijft een herbruikbare werkwijze. Eva controleert het pakket en geeft het door aan de [bestaande uitvoerder](src/eva/application/skill_package_execution.py). De rechten van de opdracht blijven gelden.

### Hoe Eva een ontbrekende vaardigheid leert

In een privégesprek en tijdens toegestaan achtergrondwerk kan Eva een terugkerende berekening of gegevensbewerking zelf als tool maken. Ze zoekt eerst op doel en invoervelden. Als een passende tool ontbreekt, schrijft het model een kleine functie. De lokale uitvoerder draait die zonder netwerk, bestanden of toegang tot accounts.

AIDE² vergelijkt een voorstel met de bestaande versie. Voor een nieuwe autonome vaardigheid zijn minstens twee verschillende fictieve invoeren met een exact verwacht antwoord nodig. Eva controleert vervolgens de uitvoering op de actuele invoer en leest de opgeslagen versie terug. Een bekende tegenproef blijft meetellen bij een reparatie. De volgende opdracht gebruikt nieuwe gegevens. Voor toegang tot diensten blijven de bestaande connectoren en hun rechten gelden.

De [praktijkproeven met fictieve gegevens](development/tests/application/test_skill_lifecycle.py) laten zien hoe een verkeerde berekening wordt gecorrigeerd en hoe Eva dezelfde tool na een herstart combineert met een bijgewerkte openbare bron. De proeven sturen de modelkeuzes aan. Ze testen de uitvoering en de controles, en geven geen slaagpercentage voor vrije gesprekken.

## Hoe Eva verbeteringen test

Met [AIDE²](src/eva/operations/aide2_engine.py) kan Eva een incident koppelen aan een hypothese, verschillende oplossingen bijhouden en de uitslagen van proeven vergelijken. In de zoekboom legt Eva per kandidaat de hypothese, de voorgaande poging en de gemeten score vast. Zo kun je nagaan waarom een volgende versie is geprobeerd.

Voor een [voorstel om de kerncode te wijzigen](src/eva/operations/aide2_pr_proposal.py) gebruikt Eva een aparte Git-werkmap. Daar controleert ze onder meer de geraakte bestanden, Python-syntaxis, gevoelige gegevens en tests. Het resultaat kan lokaal ter beoordeling worden opgeslagen of als concept-PR worden aangeboden.

**De volgende stap is aantonen wat daarvan in het dagelijks gebruik terechtkomt.** [Ontwikkelversie #356](https://github.com/jaapfrank/eva/pull/356) bevat onder andere het opnieuw beoordelen van eerdere uitkomsten, onderhoud van vaardigheden en verdergaan na een gecontroleerde leesactie. De [open taken](https://github.com/jaapfrank/eva/issues?q=is%3Aissue%20is%3Aopen) houden bij wat nog in de praktijk moet worden bewezen.

## Installeren

Kies één route. Voor gesprekken heb je naast de installatie een werkende modelverbinding en geheugenservice nodig. De [modelinstellingen](src/eva/operations/model_provider_settings.py) bevatten opties voor lokale modellen via Ollama en externe aanbieders zoals OpenAI en Google Gemini. Ondersteuning verschilt per functie. Bij gebruik van een externe dienst kunnen gegevens de eigen server verlaten en kunnen kosten gelden.

| Omgeving | Eerste stap |
| --- | --- |
| Windows 11 met WSL2 | Gebruik de volledige projectmap van `main` en start [Installeer-Eva-Op-Nieuwe-Laptop.cmd](Installeer-Eva-Op-Nieuwe-Laptop.cmd). Als Windows om een herstart vraagt, voer het script daarna opnieuw uit. |
| Ubuntu 24.04 LTS met systemd | Bekijk het [installatiescript](deploy/appliance/firstboot-install-eva.sh) en voer in de hoofdmap van een nieuwe installatie `sudo bash deploy/appliance/firstboot-install-eva.sh` uit. Het script richt systeemdiensten in. |
| Docker Compose v2 | Volg de [Compose-handleiding](deploy/appliance/README.md#docker-compose-naast-windowswsl-en-linux-100). Zorg voor een bereikbare Hindsight-service en afzonderlijke modeltoegang. |

Open de koppelpagina die de installer toont. Op de lokale Windows-host is dat doorgaans `http://127.0.0.1:8765/pair`. Via `/beheer` stel je Eva in. Via `/wand` open je het gezinsbord. Test eerst een gesprek en daarna een leesopdracht bij een aangesloten dienst.

<details>
<summary>Docker Compose · modeltoegang, proefupdate en herstel</summary>

### De bestaande modelprovider aan Docker koppelen

Zonder provider blijft het installatiescherm beschikbaar, maar meldt Core terecht
dat het nog niet gereed is. Stel voor Hindsight `EVA_COMPOSE_HINDSIGHT_URL` in
op het adres dat vanuit de container bereikbaar is. Daar verwijst `127.0.0.1` naar de container zelf. Gebruik voor Core de bestaande, door Eva gepubliceerde Codex-modellease.

De hieronder gekozen **aparte map** bevat alleen de actuele
`EvaModelAccessLease/v1`-projectie `auth.json`. Koppel niet de hele
`.codex`-map of een loginbestand met een vernieuwingstoken. De map moet de
Core-leesgroep (GID 65532) toegang geven. Het leasebestand moet binnen
de container UID 1000, GID 65532 en rechten `0640` hebben. De bestaande
lease-uitgever blijft verantwoordelijk voor geldigheid en rotatie.

```bash
export EVA_COMPOSE_HINDSIGHT_URL='http://<bereikbare-hindsight-host>:8888'
export EVA_COMPOSE_MODEL_LEASE_DIR='/absoluut/pad/naar/eva-model-lease'
docker compose -f compose.yaml -f compose.model.yaml up -d
```

Alleen Core krijgt een leesbare koppeling naar deze map. De Wizard krijgt het
modeltoken niet. Een mapkoppeling laat Core de vernieuwde lease na een atomaire
vervanging zien. De optie koopt geen abonnement of API-credits. De gereedheidscontrole toetst de database, Hindsight en de geldigheid van de lease. Probeer daarna een echt gesprek.

### Een Docker-update oefenen vóór installatie

Gebruik op een Docker-host met Compose v2 twee vertrouwde, lokaal beschikbare Eva-images. Stel `HUIDIG_IMAGE_ID` en `NIEUW_IMAGE_ID` in op hun volledige `sha256`-ID’s.

```bash
python3 development/tools/rehearse_compose_update.py "$HUIDIG_IMAGE_ID" "$NIEUW_IMAGE_ID"
```

De proef maakt een apart tijdelijk project zonder hostpoorten, productiedata of providerkoppelingen.
Het start de referentie, beproeft de kandidaat met dezelfde proefdatabase en
herstelt bij een fout de exacte referentie. Bij een gewijzigde schema- of
inrichtingscode weigert deze runtimeproef. Exitcode 0 betekent geslaagde
proef. Code 1 betekent geweigerde kandidaat met gecontroleerd herstel en 2 betekent
geblokkeerde of niet-verifieerbare proef. De proef laat de productie-installatie ongemoeid. Ook een geslaagde proef bewijst niets over echte providers.

### Een bestaande Docker-installatie bijwerken met terugval

Gebruik deze stap alleen op een gezonde lokale installatie met de standaard `compose.yaml` zonder overrides. Stel `PROJECTNAAM` in op het bestaande Compose-project en gebruik de twee lokale image-ID’s uit de proef.

```bash
python3 development/tools/update_compose_runtime.py --apply "$PROJECTNAAM" "$HUIDIG_IMAGE_ID" "$NIEUW_IMAGE_ID"
```

Kies een onderhoudsmoment. Core en daarna Wizard worden zo nodig kort herstart.
Het hulpprogramma weigert een gewijzigde database- of opslaginrichting, een
afwijkende configuratie of een onbetrouwbare uitgangssituatie. Het vervangt geen
database, volumes of installatieservices. Bij een mislukte start of uitblijvende
bevestiging van de imagewissel controleert het waar mogelijk de echte toestand en
herstelt het vorige image. Exitcode `1` betekent dat het herstel is gecontroleerd.
Code `2` betekent dat de wijziging is geblokkeerd of herstel niet bevestigd is.
Voer tegelijk geen andere Compose-commando's uit. Een harde stop van de computer
of een uitgevallen Docker-daemon is hiermee niet afgedekt. Dit is geen
schema-upgrade, back-up of Windows/WSL-terugval.

</details>

## Privacy en beveiliging

Ook als Eva thuis draait, kan een extern taalmodel je vraag, relevante herinneringen en resultaten van tools ontvangen. In de [privacygids](PRIVACY.md) lees je welke gegevens tools kunnen inzien, welke bewaartermijnen gelden en hoe je toegang intrekt of een gespreksbeurt wist.

**De drie historische `.env`-meldingen van M8ven** gaan over scripts in `development/`. Twee installatiescripts lazen `runtime.env` om de versie van de spraakcontainer te wijzigen of te herstellen. Eén gearchiveerde proef las instellingen uit `candidate.env`. De [standaard Docker-build](Dockerfile) neemt deze scripts niet mee. [SECURITY.md](SECURITY.md#wat-de-broncodescan-vond) vermeldt de gescande versie en de drie bronbestanden.

## MCP en eigen vaardigheden

De [toolcatalogus](src/eva/operations/mcp_plugins/catalog.py) beschrijft voor elke ingebouwde tool of die alleen leest, gegevens kan vervangen of verwijderen, veilig te herhalen is en met externe systemen werkt. De hints gelden voor de hele tool. Een tool die zowel een lijst kan tonen als items kan verwijderen, krijgt dus een waarschuwing voor wijzigingen. Toestemming en toegangscontrole blijven afzonderlijke stappen.

De [M8ven-scan van 23 december](https://m8ven.ai/mcp/jaapfrank/eva) telde 28 namen bij revisie `a80c734`. De gateway biedt 20 tools aan. De overige acht zijn vijf functies in een [archiefproef](development/archive/history/eva2/experiments/pydantic-mcp-discovery-v1/candidate.py), twee interne functies voor onderzoek en opzoeken en de LiveKit-functie `eva_turn`. De laatste drie hebben lokale metadata. Alleen het antwoord op `tools/list` van de gekozen server vertelt welke tools een MCP-client kan gebruiken.

Eigen vaardigheden, apparaatproeven, cameravoorstellen en toolprogramma’s gebruiken een [beperkte set Python-bewerkingen](src/eva/application/restricted_steps.py). Denk aan JSON-gegevens, berekeningen, voorwaarden en begrensde lussen. Gebruik voor diensten de callbacks van de betreffende functie, zoals `ctx.http_json`, `channel.request_json` of `eva_tools.call`. Test bestaande uitbreidingen vóór een update. Vrije imports, toegang tot interne Python-objecten en dynamische code vallen buiten deze set. De afzonderlijke beheertool voor systeemopdrachten en programmeerwerk vereist nog steeds een vertrouwde omgeving.

Externe gezondheidscontroles zijn standaard uitgeschakeld. Voor een controle zonder argumenten legt de beheerder per bronpad de naam van het toegestane programma vast in `runtime.behavior_checks`. Herstelproeven accepteren één aanroep van een functie in het doelbestand met letterlijke JSON-argumenten.

### Historische installatieproeven

Normale installatie en MCP-gebruik vereisen de oude proefbestanden niet. De twee installatiescripts van 22 september 2026 in `development/evidence/product` gebruikten een privéconfiguratie voor de mediaversie en terugval. Geef voor een reproductie zelf een absoluut pad naar een afgeschermde testconfiguratie via `--media-env`. Bij uitvoering van de proef voor ontvangen invoer moet `media_env` ook in het beoordelingsbestand staan. De gearchiveerde proef `managed-b-clean-graph-v1` gebruikt `EVA_PROBE_ROUTE_ENV_FILE` om de identiteit en Home Assistant-rechten van de testinstallatie over te nemen. Geen van deze proeven kiest zelf een systeembestand.

## Verder kijken
[![M8ven Verified](https://m8ven.ai/badge/mcp/jaapfrank-eva-7kywzd?variant=verified&v=f47750b2345b5fe6cffe394fbb038250)](https://m8ven.ai/mcp/jaapfrank-eva-7kywzd?s=readme)

- [Technische architectuur](development/docs/ARCHITECTUUR.md) en [installatiebeheer](deploy/appliance/README.md)
- [Geheugentests](development/tests/projection/test_hindsight.py), [CI-configuratie](.github/workflows/ci.yml) en [meetprogramma voor het wekwoord](src/tools/measure_wake_resources.py)
- [Een kwetsbaarheid privé melden](SECURITY.md). Daar lees je ook wie de lokale MCP-gateway kan gebruiken en hoe Eva tools controleert.
- [Bijdragen](.github/CONTRIBUTING.md) en [een bug melden](https://github.com/jaapfrank/eva/issues/new/choose). Gebruik fictieve voorbeelden en laat persoonsgegevens, gespreksinhoud en toegangssleutels weg.
