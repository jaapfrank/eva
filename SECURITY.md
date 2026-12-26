# Beveiliging van Eva

## Een kwetsbaarheid privé melden

Open [Security op GitHub](https://github.com/jaapfrank/eva/security). Zie je **Report a vulnerability**, gebruik dan dat privéformulier. Ontbreekt de knop, [vraag de beheerder om een privékanaal](https://github.com/jaapfrank/eva/issues/new) zonder details over het lek te delen. Geef pas privé de versie, impact en stappen met fictieve gegevens. Laat sleutels, gesprekken en configuratiebestanden weg.

## Toegang tot MCP

De [ingebouwde gateway](src/eva/bootstrap/appliance_mcp_gateway_cli.py) luistert standaard lokaal op poort 44712. De instelling `EVA_EMBEDDED_GATEWAY_ENABLED=force` kan die beperking opheffen. Houd de poort intern. Voor [`/mcp` en `/rpc`](src/eva/operations/appliance_mcp_gateway.py) is het gatewaytoken vereist. Het aparte registratietoken geeft toegang tot `/gateways` en `/tools`.

Voor een opdracht via de [MCP-provider](src/eva/providers/mcp_gateway.py) moet de afzender op de toegestane lijst staan en in een eigen privégesprek zitten. De [adapter](src/eva/adapters/connectors/mcp_gateway.py) vergelijkt de hash van de toolbeschrijving met de vastgelegde waarde en controleert de invoer aan de hand van het schema.

De netwerkpoort begrenst pieken per toegangssoort. Per seconde zijn maximaal 64 verzoeken met het gatewaytoken en 16 met het registratietoken toegestaan. Bij overschrijding geeft Eva HTTP 429 met een wachttijd van één seconde. Mislukte pogingen en gezondheidscontroles verbruiken geen ruimte voor geldige opdrachten.

## Welke tools zijn beschikbaar?

De [catalogus](src/eva/operations/mcp_plugins/catalog.py) van de ingebouwde gateway bevat 20 tools. De [gateway](src/eva/operations/appliance_mcp_gateway.py) levert voor elk daarvan vier booleaanse [MCP-kenmerken](https://modelcontextprotocol.io/specification/2025-11-25/schema#toolannotations). Een tool met meerdere acties krijgt de kenmerken van de ruimste mogelijkheid. Die aanwijzingen verlenen geen toegang.

De [koppelingstest](development/tests/operations/test_fastmcp_gateway.py) bevat de lijst van 20 namen met de bijbehorende functies. Ze vergelijkt de resultaten van een MCP-client, `/tools` en `/rpc`. Een afzonderlijke proef controleert de routering met vervangende functies zonder echte neveneffecten. Deze proef beoordeelt de interne werking van die functies niet.

De 26 namen uit het oude rapport omvatten ook vijf functies van een [archiefexperiment](development/archive/history/eva2/experiments/pydantic-mcp-discovery-v1/candidate.py) en drie interne functies voor onderzoek, opzoeken en spraak. De scan telde toen 18 namen uit de ingebouwde catalogus. Gebruik bij een geïnstalleerde versie het antwoord op `tools/list` om te zien wat die gateway aanbiedt.

## Wat de broncodescan vond

[M8ven](https://m8ven.ai/mcp/jaapfrank/eva) bekeek op 6 december 2026 [commit `cb3dc1a`](https://github.com/jaapfrank/eva/commit/cb3dc1a1388ac1bbbddf2435d46ed01385c63a82). De meting van 23 december betrof [a80c734](https://github.com/jaapfrank/eva/commit/a80c734935bf4e2140f154668c3634d4ea44213c). De drie historische proeven vereisen nu expliciete [testconfiguratie](README.md#historische-installatieproeven). De scan omvat ook archiefcode en bewijsstukken. De [standaard Docker-build](Dockerfile) laat de map `development/` buiten de installatie.

- De installatiescripts voor [ontvangen invoer](development/evidence/product/received-input-installation-20260922.py) en [privéterugmeldingen](development/evidence/product/private-result-return-installation-20260922.py) lazen `/var/lib/eva2/voice-session/runtime.env` om de versie van de spraakcontainer te wijzigen en bij fouten te herstellen.
- Een [gearchiveerde proef](development/archive/history/eva2/experiments/managed-b-clean-graph-v1/probe.py) las instellingen uit `/var/lib/eva2/managed-b-slot4/candidate.env` na controle van eigenaar en bestandsrechten.
- De losse [Telegram-fotobrug](deploy/telegram-bridge/src/integrations/eva2photo_provider.mjs) kon toen automatisch `OPENAI_API_KEY` uit de omgeving gebruiken. Nu gebruikt ze OAuth of een expliciet meegegeven `apiKey`. De [achtergrondwerker](src/eva/bootstrap/delegated_work_service.py) weigert die omgevingsvariabele.
