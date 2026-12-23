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
- **ONNX** maakt [lokale gezichtsvergelijking op de CPU](src/eva/operations/local_arcface_onnx.py) mogelijk bij een ingestelde camera en passende modellen. Herkenning blijft afhankelijk van onder meer beeldkwaliteit en beschikbare profielen.
- **Lean 4** bevat [formele bewijzen voor afzonderlijke beleidsregels](native/eva-policy-lean/EvaPolicy.lean), bijvoorbeeld over gasttoegang, gescheiden privégeheugen, achtergrondbudget en de overstap naar een betaalde aanbieder. Voor de aansluiting van die regels op de draaiende software zijn ook integratietests nodig.

### Een nieuwe dienst of vaardigheid aansluiten

Met het **Model Context Protocol (MCP)** kan Eva de functies van een [geregistreerde dienst](src/eva/providers/mcp_registration.py) opvragen. Je kunt toegang pauzeren of intrekken. Voor specifieke diensten bestaan ook eigen koppelingen, zoals [AgentMail](src/eva/providers/agentmail.py) en [Home Assistant](src/eva/providers/home_assistant.py). Voor aanmeldgegevens is er een [met AES-256-GCM versleutelde kluis](src/eva/application/home_proprioception.py). Gebruik de daarvoor bestemde invoer buiten het gesprek.

Een [`SKILL.md`-pakket](src/eva/application/skill_packages.py) beschrijft een herbruikbare werkwijze. Eva controleert het pakket en geeft het door aan de [bestaande uitvoerder](src/eva/application/skill_package_execution.py). De rechten van de opdracht blijven gelden.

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
- [Bijdragen](.github/CONTRIBUTING.md) en [een probleem melden](https://github.com/jaapfrank/eva/issues/new/choose). Gebruik fictieve voorbeelden en laat persoonsgegevens, gespreksinhoud en toegangssleutels weg.
