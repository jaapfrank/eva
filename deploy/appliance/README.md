# Eva 1-Klik Karakter-, Contact- & Appliance Installer

Deze map bevat de complete out-of-the-box installatie-, kluis- en 3D-contactomgeving voor Eva:
1. **Immersieve 3D "Eerste Ontwaking" & 6-Staps Kennismakings-Wizard (`GET /` op `:8765`)**:
   - **Automatische Lokale Koppeling:** open je `http://127.0.0.1:8765/pair` rechtstreeks op de laptop zelf, dan herkent Eva de lokale pc automatisch zonder dat je een koppelcode hoeft over te typen (apparaten op wifi gebruiken wel de veilige `EVA-XXXX`-koppelcode of QR-scan).
   - **6-Staps Begeleide Wizard + Fullscreen 3D `eva.glb`:** loop stap voor stap door **1. AI-Brein** (1-klik ChatGPT/Codex of 14 andere modellen), **2. Jij & Gezin** (`Jaap` & `Lola`), **3. Lokale 64-D Stemherkenning** (met live stemtest!), **4. Karakter & Huisafspraken** (met directe `[↩ Ongedaan maken]`-knop), **5. Koppelingen, AES-256 Kluis & Lola QR** (Home Assistant, UniFi Netwerk + UniFi Protect in 1 klik, Agenda, E-mail en eigen API's) en **6. Klaar voor Levend Contact**.
   - **Zelfbouwende Vaardigheden (`build_and_run_capability`):** vraag je Eva iets waar nog geen standaardkoppeling voor bestaat, dan zoekt ze zelf documentatie op en schrijft, controleert (AST + sandbox) en bewaart ze een nieuwe Python-vaardigheid.
   - **Persoonlijke 1-Scan Welkomstkaart voor Lola & Gasten (`GET /welkom/{token}`):** genereer een eigen QR-code voor Lola (`gezin`) of bezoek (`gast`). Op haar telefoon begroet 3D Eva haar bij naam, leert haar stem & wensen kennen en opent haar eigen `Eva Pocket`.
2. **Volledige 6-Tab Systeemconfigurator onder `GET /beheer` ("⚙ Motorkap")**:
   - Voor geavanceerd beheer: Telegram `@BotFather` 1-scan koppeling zonder gebruikers-ID's, maandplafond en geheimvrije `.json`-profielexport/-import.

---

## A. Maandag: Installeren & Onboarden op je Nieuwe Laptop

### Optie 1 — Nieuwe laptop draait Windows 11 (aanbevolen 1-klik)
1. Zet deze `eva`-map op je nieuwe laptop (via `git clone -b main https://github.com/jaapfrank/eva.git` of door de map te kopiëren).
2. Dubbelklik op **[`Installeer-Eva-Op-Nieuwe-Laptop.cmd`](../../Installeer-Eva-Op-Nieuwe-Laptop.cmd)**.
   - Staat WSL2 + Ubuntu 24.04 nog niet aan op de nieuwe laptop? Dan zet het script dit automatisch aan (herstart eenmalig als Windows daarom vraagt en dubbelklik nog één keer).
   - Op Windows 11 activeert het script automatisch `networkingMode=mirrored` zodat Lola's welkomst-QR en Eva Pocket direct vanaf je telefoon op jullie thuis-wifi werken.
   - De eerste installatie gebruikt de gecommitte lokale Git-branch `main` (of de inhoud van de uitgepakte export). De Windows-bronmap blijft onaangeroerd. Staat Eva al in `/opt/eva2`, gebruik dan de gewone updater of lokaal herstel: de nieuwe installatie overschrijft die map niet. Zijn de Ubuntu-pakketbronnen niet bereikbaar, dan maakt de installer de Eva-map nog niet aan en kun je opnieuw beginnen zodra het netwerk werkt.
   - Zodra de installatie klaar is, springt je browser vanzelf open in de **3D Kennismakings-Wizard** (`http://127.0.0.1:8765/pair` → `/`)!
   - Is de eerste installatie vanuit Git onderbroken nadat de Eva-map is klaargezet? Na herstel kun je `deploy/appliance/install-eva-wsl.ps1 -Resume` gebruiken. Dat werkt alleen voor dezelfde ongewijzigde, nog niet actieve installatie die de installer zelf heeft vastgelegd, zolang de bestanden nog niet zijn overgedragen aan de Eva-gebruiker. Bij een al draaiende Wizard gebruik je de normale start- of herstelroute.
3. Dagelijks openen na installatie: dubbelklik op **[`Start-Eva-Installer.cmd`](../../Start-Eva-Installer.cmd)**.

### Optie 2 — Nieuwe laptop of mini-pc draait rechtstreeks Ubuntu 24.04 LTS
Voer in de terminal één commando uit:
```bash
curl -fsSL https://raw.githubusercontent.com/jaapfrank/eva/feat/immersive-eva-onboarding/deploy/appliance/firstboot-install-eva.sh | sudo bash
```
Open daarna `http://127.0.0.1:8765/pair` in je browser.

### Optioneel: Je huidige karakter & gezinsinstellingen meenemen (`.json`)
- Open op deze laptop `http://127.0.0.1:8765/beheer` → tabblad **5. Activeren** → klik op **Exporteer profiel (.json)** en klik op de nieuwe laptop op **Importeer profiel (.json)** (of doorloop op maandag lekker vers de 6-staps 3D Wizard!).

---

## B. Headless USB / Hybride ISO voor een losse HP Pro Mini 400 G9
Genereer de hybride UEFI+GPT autoinstall-ISO (let op: deze optie wist de doel-pc volledig voor gebruik als dedicated mini-server):
```powershell
powershell -ExecutionPolicy Bypass -File .\deploy\appliance\build-eva-usb.ps1 -DownloadUbuntuIso
```
Schrijf `deploy\appliance\eva-usb-output\eva2-hp-mini-autoinstall.iso` met **Rufus** naar een USB-stick en gebruik **[`Zoek-Eva.cmd`](../../Zoek-Eva.cmd)** om het kastje op je thuisnetwerk automatisch te vinden.

---

## C. Actieve poorten & één uniforme architectuur (Appliance)

| Service | Poort | Rol |
| :--- | :--- | :--- |
| `eva2-appliance-wizard.service` | `:8765` (HTTP LAN) / `:8766` (HTTPS Kiosk) | Enig actief 3D Hoofdscherm (`/`), `Eva Pocket` (`/?pocket=1`), 6-staps Wizard, `/beheer` en 1-klik updater |
| `eva2-local-core.service` | `:44710` (loopback) | Eva Living Core (gesprekken, geheugen, tools, `"Hey Eva"` spraak) |
| `eva2-local-gateway.service` | `:44712` (loopback) | Universele MCP- & Kluis-gateway (`discover_network_and_vault`, `use_vault_service`, `build_and_run_capability`, `beheer_gezins_kennisbank`) |
| `eva2-local-hindsight` (Docker) | `:44672` (loopback) | Langetermijngeheugen (Hindsight) |

*Oudere Managed-B/LiveKit-modules (`start-installer.py`, `installer_wizard.py`, `eva.voice_service`, `deploy/dashboard/holostage-lan.mjs`) blijven alleen staan voor historische release-bewijzen en worden door de appliance-services niet gestart.*

## Privé Eva Pocket met Telegram

Deze opt-in is voor een beheerde Linux/WSL-appliance met de ingebouwde Telegram-poller,
een geverifieerde Telegram-eigenaarschat en het HTTPS-Pocket-scherm. Zet in de bestaande
`runtime.env` de expliciete instelling `EVA_PRIVATE_POCKET_WIZARD_WORKSPACE` op exact
dezelfde absolute privé-map als de `--workspace` van de Wizard. Gebruik niet een
geraden standaardpad voor een bestaande installatie. Laat voor de beperkte Pocket-modus
`EVA_TELEGRAM_CONTACTS_ENABLED` ongezet; een expliciete `false` blijft gerespecteerd.
Er is geen reden de algemene Telegram-contactmodus in te schakelen.

Core behandelt de privébevestiging via zijn bestaande databaseverbinding.
De Wizard gebruikt daarvoor een lokale Unix-socket in die privé-map; laat de
map lees- en schrijfbaar alleen voor dezelfde systeemgebruiker die beide
Eva-services draait. Als Core stopt of later opstart, blijven koppelen en
lokaal herstel bereikbaar. Privébevestigen kan pas als Core weer draait.

Pas na de gebruikelijke, geplande herstart van Core en Wizard: open Eva Pocket
via HTTPS, ga in Regie naar **Privé op deze telefoon**, vraag de eenmalige code aan
en plak de opdracht alleen in je eigen privéchat met Eva in Telegram. Controleer
de status na terugkeer, en start daarna een nieuw Live Gesprek op diezelfde telefoon.
Dit maakt een bestaand gekoppeld toestel nooit automatisch privé. De kortste
geldigheid van koppeling en privébevestiging geldt; intrekken blokkeert ook een
nog niet uitgevoerde actie in een bestaand gesprek. Een bestaande algemene Telegram-
of schermkoppeling geeft geen toegang tot deze route.

Een bevestigde aflevering betekent dat Telegram het bericht heeft geaccepteerd;
dat zegt niet dat de ontvanger het heeft gelezen. Stuur bij een onzekere uitkomst
niet automatisch opnieuw.


### Opdrachten op het scherm en in de eigenaarcockpit

Het gedeelde scherm toont zijn lokale opdrachtweergave en geen losse
werkstappen uit de achtergrondwerker. Open op de Eva-pc zelf
`http://localhost:44711/` en kies **Opdrachten** voor je privé-achtergrondwerk.
**Wis klaar** op het scherm wist alleen afgeronde zichtbare schermopdrachten.

### Geïsoleerde runtimegegevens

Zonder extra instelling blijven de bestaande Linux- en WSL-mappen
`/var/lib/eva2-local` en `/var/lib/eva2-appliance` ongewijzigd.
Voor een **nieuwe geïsoleerde Python-runtime** kan `EVA_DATA_DIR` naar een
absolute map wijzen. De Wizard gebruikt daar standaard de submap `wizard/`
en modelinstellingen staan onder `work/model-providers/`. Een bestaande
`--runtime-root`, `--workspace` of expliciete providerinstelling heeft voor
het betreffende proces voorrang. Geef eventuele afwijkende mappen in alle
betrokken processen expliciet en consistent door.

Deze instelling is geen verhuizing en stuurt de bestaande hostinstaller niet
om. Gegevens en geheimen worden niet overgenomen uit een andere installatie.
Een Docker Compose-installatie wordt afzonderlijk geconfigureerd en getest.

### Voorcontrole bij een update

Eva werkt een Git-werkmap alleen bij vanaf een schone `main` en alleen als de
nieuwe commit daar rechtstreeks op voortbouwt. Lokale of afwijkende bestanden
worden niet geforceerd overschreven. Oude archiefinstallaties zonder Git-geschiedenis
worden niet automatisch omgezet; bewaar de bestaande installatie bij migratie.

De Git-voorcontrole draait desgewenst zonder de werkmap of services te wijzigen:
`bash deploy/appliance/update-eva.sh --check-source-only /pad/naar/eva`.
De equivalent op Windows is `update-eva-wsl.ps1 -CheckSourceOnly`.
Zonder opties controleert de Linux-updater na een update of Core en de lokale
koppelpagina allebei reageren. Een fout betekent niet dat Eva automatisch is
teruggezet.


Voor een nieuwe versie vereist de updater ook een groene officiële GitHub-test
voor precies die Git-SHA: een push naar `main` van de Eva CI-workflow. Een test
die ontbreekt, nog loopt of fout ging, laat de werkmap en services ongemoeid.
Gebruik zo nodig `bash deploy/appliance/update-eva.sh --check-release-only <sha>`
of `update-eva-wsl.ps1 -CheckReleaseSha <sha>`. Deze controle vereist geen
GitHub-account of token. Ook een al uitgecheckte werkmap wordt vóór activering
door de updater gecontroleerd; bij offline GitHub blijft de actieve versie
ongemoeid. De lokale herstelpagina blijft afzonderlijk bereikbaar.

De beheerde updater serialiseert updates en beheert de runtimeconfiguratie en
Core-herstart. De Wizard verandert die niet nog eens zelf en installeert bij
opstarten geen nieuwe bronversie. Na een geslaagde volledige herstart en twee
bereikbare ingangen noteert de updater de laatst lokaal bevestigde commit. Bij
een uitgestelde Wizard-herstart wordt alleen synchronisatie gemarkeerd. Deze
gegevens zijn geen back-up van configuratie of database en herstellen niets
automatisch.

## Docker Compose naast Windows/WSL en Linux (#100)

Op een eigen Docker-host met Compose v2 start je vanuit de repository:

```sh
docker compose up -d --build
docker compose ps
docker compose exec -T wizard python -c 'from pathlib import Path; print(Path("/var/lib/eva-wizard/wizard/pairing-link.private.txt").read_text())'
```

Open op de Docker-host `http://localhost:8765/pair`. De koppelcode is privé.
PostgreSQL en Core worden niet op het thuisnetwerk gepubliceerd. De eerste start
maakt unieke installatiegegevens in Docker-volumes; gebruik bij herstart
`docker compose restart`, en verwijder de volumes niet voor een update.
`EVA_COMPOSE_HTTP_PORT` kan een conflicterende lokale poort vervangen.

De Wizard blijft lokaal bereikbaar zodra Core of PostgreSQL uitstaat. De dashboard-
en gesprekspagina tonen lokaal herstel als PostgreSQL uitvalt terwijl Core nog
draait. Zodra PostgreSQL terug is, kun je dezelfde gekoppelde sessie blijven gebruiken.
`/healthz` op Core zegt alleen dat de kern draait. Zonder modeltoegang en een
eigen bereikbare Hindsight-service betekent `/readyz` nog niet gebruiksklaar.
De Linux/WSL-updater markeert een versie pas als geverifieerd als Core en de
koppelpagina HTTP 200 geven en de draaiende bronversies kloppen.

### Beperkte native update met gecontroleerde terugval

Nadat de gewone updater deze optie heeft geïnstalleerd, kan een beheerder op
een gezonde standaard Linux-/WSL-installatie in `/opt/eva2` met `sudo /usr/local/bin/update-eva --guarded-assets-only` een geteste release
uitproberen als alleen bestaande dashboardbestanden `index.html`, `eva-voice.js`
of `vad-worklet.js` verschillen. De modus weigert alle andere wijzigingen,
gewijzigde lokale werkbestanden en afwijkende Core- of Wizard-services.

Bij bijwerken vanuit de native Wizard controleert Eva eerst of Core nog een opdracht uitvoert of in de wachtrij heeft staan.
Een lopend gesprek of een recente oudere Stage-opdracht telt ook mee. De Wizard krijgt alleen een statusbit, geen taakgegevens
en geen databasetoegang. Als Core niet kan antwoorden, blijft de bestaande herstelroute beschikbaar. Deze controle verandert
de expliciete keuze voor geforceerd bijwerken of het handmatig starten van de updater niet.

Plan een kort onderhoudsmoment en gebruik intussen geen andere Git- of
installatiecommando's. Core gaat eerst; bij een mislukte start gaat het systeem
terug naar de vorige exacte commit zonder Wizard onnodig te herstarten.
Exitcode `0` betekent dat de kandidaat draait of al actief was; `1` dat de
kandidaat is afgewezen en de vorige versie opnieuw is gecontroleerd; `2` dat
de overgang is geweigerd of herstel niet kon worden bevestigd. Deze modus
installeert geen afhankelijkheden en schrijft geen installatie- of databasestaat.
Het afbreken van het script of een harde stop is niet afgedekt. Algemene
native updates blijven apart.

Kies desgewenst expliciet `EVA_COMPOSE_HINDSIGHT_URL` met een voor Core
bereikbare service. Configuratie en modellease worden niet uit je WSL-installatie
of hostprofiel gehaald. De containers voeren geen hostinstallatie, host-update
of hostherstart uit. Deze lokale basis activeert geen Pocket-spraakacties of
Telegram en is geen vervanging van de bestaande 1-klik hostinstaller.

Bij Docker-installaties leest alleen de schema-service de beheerdersverbinding.
Core draait met de bestaande begrensde databaserol en krijgt het
beheerderswachtwoord niet mee. Bij een update van de eerdere Compose-basis
wordt alleen een aantoonbaar bijpassende oude verbinding vervangen, nadat de
nieuwe login is gecontroleerd. Stop bij deze overgang eerst Core met
`docker compose stop core` en start opnieuw met `docker compose up -d --build`.
De database, koppelingen en installatie-ID blijven staan. Herstel bij een mismatch de volumes van dezelfde installatie;
verwijder geen volumes om de controle te omzeilen.

## CPU en RAM van de lokale wekker meten

De snelle live-check toont een procesgemiddelde sinds de start. Gebruik voor
[#72](https://github.com/jaapfrank/eva/issues/72) een apart meetvenster nadat de
wekker en de browser zijn opgewarmd. Kies de PID van de lokale wake-decoder en
desgewenst ook die van de aanroepende Eva-service en de browser. Meet stilte en
Nederlandse achtergrondspraak afzonderlijk.

```bash
python src/tools/measure_wake_resources.py --phase quiet --seconds 30 \
  --decoder-pid "$DECODER_PID" --caller-pid "$CALLER_PID"
```

Voeg zo nodig `--browser-pid "$BROWSER_PID"` toe of kies
`--phase background`. Het script start geen opname of services. CPU is het
percentage van één logische CPU tijdens het venster; RAM is de hoogste
bemonsterde RSS. De 5%- en 60-MiB-grens betreft alleen de opgegeven
decoderprocessen. Een ontbrekend of herstart proces geeft geen groene uitslag.
Deze meting zegt niets over herkenningsfouten of de hoorbare reactietijd.
