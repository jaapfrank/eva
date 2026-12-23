# Beveiliging van Eva

## Een kwetsbaarheid privé melden

Open [Security op GitHub](https://github.com/jaapfrank/eva/security). Zie je **Report a vulnerability**, gebruik dan dat privéformulier. Ontbreekt de knop, [vraag de beheerder om een privékanaal](https://github.com/jaapfrank/eva/issues/new) zonder details over het lek te delen. Geef pas privé de versie, impact en stappen met fictieve gegevens. Laat sleutels, gesprekken en configuratiebestanden weg.

## Toegang tot MCP

De [ingebouwde gateway](src/eva/bootstrap/appliance_mcp_gateway_cli.py) luistert standaard lokaal op poort 44712. De instelling `EVA_EMBEDDED_GATEWAY_ENABLED=force` kan die beperking opheffen. Houd de poort intern. Voor [`/mcp` en `/rpc`](src/eva/operations/appliance_mcp_gateway.py) is het gatewaytoken vereist. Het aparte registratietoken geeft toegang tot `/gateways` en `/tools`.

Voor een opdracht via de [MCP-provider](src/eva/providers/mcp_gateway.py) moet de afzender op de toegestane lijst staan en in een eigen privégesprek zitten. De [adapter](src/eva/adapters/connectors/mcp_gateway.py) vergelijkt de hash van de toolbeschrijving met de vastgelegde waarde en controleert de invoer aan de hand van het schema.

De netwerkpoort begrenst pieken per toegangssoort. Per seconde zijn maximaal 64 verzoeken met het gatewaytoken en 16 met het registratietoken toegestaan. Bij overschrijding geeft Eva HTTP 429 met een wachttijd van één seconde. Mislukte pogingen en gezondheidscontroles verbruiken geen ruimte voor geldige opdrachten.

## Wat de broncodescan vond

[M8ven](https://m8ven.ai/mcp/jaapfrank/eva) bekeek op 6 december 2026 [commit `cb3dc1a`](https://github.com/jaapfrank/eva/commit/cb3dc1a1388ac1bbbddf2435d46ed01385c63a82). De scan omvat ook archiefcode en bewijsstukken. De [standaard Docker-build](Dockerfile) laat de map `development/` buiten de installatie.

- De installatiescripts voor [ontvangen invoer](development/evidence/product/received-input-installation-20260922.py) en [privéterugmeldingen](development/evidence/product/private-result-return-installation-20260922.py) lazen `/var/lib/eva2/voice-session/runtime.env` om de versie van de spraakcontainer te wijzigen en bij fouten te herstellen.
- Een [gearchiveerde proef](development/archive/history/eva2/experiments/managed-b-clean-graph-v1/probe.py) las instellingen uit `/var/lib/eva2/managed-b-slot4/candidate.env` na controle van eigenaar en bestandsrechten.
- De losse [Telegram-fotobrug](deploy/telegram-bridge/src/integrations/eva2photo_provider.mjs) kon toen automatisch `OPENAI_API_KEY` uit de omgeving gebruiken. Nu gebruikt ze OAuth of een expliciet meegegeven `apiKey`. De [achtergrondwerker](src/eva/bootstrap/delegated_work_service.py) weigert die omgevingsvariabele.
