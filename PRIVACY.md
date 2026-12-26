# Privacybeleid voor Eva en de MCP-gateway

Als beheerder kies je welke diensten je aansluit en wie toegang krijgt. Controleer vóór het eerste gesprek welke modellen en kanalen actief zijn en waar de geheugenservice Hindsight draait. Bespreek met huisgenoten wat op een gedeeld scherm mag verschijnen en waar camera’s en microfoons actief zijn.

## Wat kan Eva lezen en delen?

- **Gesprekken.** PostgreSQL bewaart gespreksinhoud, opdrachten en uitkomsten. [Hindsight](src/eva/adapters/projection/hindsight.py) verwerkt herinneringen. Het gekozen taalmodel kan je vraag, eerdere berichten, relevante herinneringen en resultaten van tools ontvangen. Gebruik je Telegram, dan lopen de berichten en bijlagen ook via Telegram.
- **Gekoppelde diensten.** Met de juiste toegang kan Eva bijvoorbeeld [sensorstanden](src/eva/adapters/connectors/home_assistant.py), [afzenders, onderwerpen en berichttekst](src/eva/adapters/connectors/agentmail.py) of tekst op een [website achter een login](src/eva/operations/website_browser.py) lezen. Het aparte browserprofiel kan aangemeld blijven.
- **MCP en bestanden.** Een MCP-dienst ontvangt de invoer van de aangeroepen tool. Via [SMB of SSH](src/eva/operations/mcp_plugins/vault_transports.py) kan Eva met de rechten van het gekoppelde account bestanden lezen of wijzigen. Via SSH kan ze ook opdrachten uitvoeren. Geef een account alleen de toegang die het nodig heeft.
- **Spraak en beeld.** De ingestelde spraakdienst kan audio ontvangen. Voor herkenning kan Eva [camerabeelden lokaal vergelijken](src/eva/operations/local_arcface_onnx.py) met opgeslagen gezichtsprofielen.

Bij een MCP-aanroep ontvangt de aangesloten client het resultaat. Toolnamen, argumenten, tijdstippen, foutmeldingen en ontvangstbewijzen kunnen in de taakgeschiedenis terechtkomen. Een webverzoek geeft de bezochte server onder meer het netwerkadres van de aanvrager en de opgevraagde URL. Voor verwerking en bewaring bij andere diensten gelden hun eigen afspraken.

## Hoe lang blijven gegevens bewaard?

Deze termijnen gelden per soort gegeven. Na afloop kunnen bijvoorbeeld de gespreksgeschiedenis, logboeken en back-ups nog gegevens bevatten.

| Gegevens | Termijn die Eva instelt |
| --- | --- |
| [Nieuwe privéopdracht op de achtergrond](src/eva/bootstrap/delegated_work_owner_service.py) | 7 dagen vanaf aanmaak. Een vervolg kan een nieuwe termijn krijgen. |
| [Geheugendocument](src/eva/application/appliance_setup.py) | Standaard 365 dagen vanaf [opname in het geheugen](src/eva/adapters/postgres/runtime_resource_usage.py). |
| [Persoonskoppeling van een gezinslid met Telegram](src/eva/bootstrap/person_directory_bridge.py) | 3.650 dagen vanaf registratie. Een statuswijziging kan de termijn opnieuw laten ingaan. Dit zegt niets over de bewaartijd van berichten. |

## Wat kun je zelf doen?

- Kies in het eigenaarsdashboard **Vergeet deze beurt** bij een antwoord. Dat vraagt om [verwijdering van die vraag, het antwoord en het bijbehorende geheugendocument](src/eva/application/memory_background.py). **Wis klaar** op het [gedeelde scherm](deploy/appliance/README.md#opdrachten-op-het-scherm-en-in-de-eigenaarcockpit) ruimt alleen afgeronde schermopdrachten op.
- Kies in de [beheerwizard](src/eva/adapters/api/appliance_wizard.py) **Intrekken** bij een apparaat of **Ontkoppel** bij een Telegram-contact. Als eigenaar kun je Eva vragen [alle geregistreerde MCP-koppelingen te pauzeren](src/eva/providers/mcp_registration.py). Lopende aanroepen kunnen nog afronden.
- Trek zo nodig ook de toegang bij de dienst zelf in. Beheer externe kopieën en back-ups apart. Beperk toegang tot de server, database en back-ups tot vertrouwde beheerders. Gebruik voor sleutels het koppelvak buiten het gesprek.

Neem voor inzage, correctie, verwijdering of het intrekken van toegang privé contact op met de beheerder van jouw installatie. Vermeld het kanaal en de datum van de betreffende opdracht. Deel geen geheimen in een openbaar issue.
