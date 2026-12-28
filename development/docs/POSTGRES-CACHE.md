# Lokaal de PostgreSQL-buffer verkleinen

Gebruik deze optie bij een te hoog rustverbruik in de lokale appliance. De normale hardwareprofielen blijven 128, 256 en 512 MB gebruiken. De optie verkleint alleen de gedeelde PostgreSQL-buffer. Het besturingssysteem houdt daarnaast een bestandscache bij. Dit is geen limiet op het totale procesgeheugen.

Maak als beheerder van de installatie een leeg regulier bestand `postgres-cache-64mb` in de private runtime-map naast `docker-compose.appliance.yml`. De wizard met deze wijziging toont en genereert dan 64 MB voor elk profiel. Verwijder het bestand om bij de volgende configuratie terug te gaan naar de profielwaarde. Mappen en symbolische koppelingen gelden niet.

## Bestaande installatie

1. Controleer de rustmeting met `python src/tools/check_live_eva_reality.py`. Bewaar een private kopie van het Compose-bestand. Controleer het bestaande project, het image met digest, het gegevensvolume en de clusteridentiteit.
2. Wacht tot gesprekken, beoordelingen, werkclaims en databasetransacties afgerond zijn. Pauzeer kern en worker samen. Pas in de bestaande Compose-configuratie alleen de waarde van `shared_buffers` onder de opdracht van de dienst `postgres` aan. Controleer dat de rest ongewijzigd is. Een oudere wizard kan dit bij volledige herconfiguratie overschrijven.
3. Voer in de runtime-map voor project `eva2-local` de opdracht `docker compose -p eva2-local -f docker-compose.appliance.yml up -d --no-deps --no-build --pull never --wait postgres` uit. Behoud alle volumes. Hindsight hoeft hiervoor niet opnieuw te starten.
4. Controleer hetzelfde cluster en volume, `SHOW shared_buffers` en `SHOW plan_cache_mode`. Start de kern en worker weer samen en controleer gereedheid, profielen en herhaalde rustmetingen. Herstel bij problemen het eerdere bestand en de eerdere vlagstatus en herhaal de gerichte start en controles.

## Proef van 23 december 2026

Met PostgreSQL 16.13 en pgbench-schaal 20 op een tijdelijke database gaven 512, 96 en 64 MB elk nul fouten bij twee series van 40.000 leestransacties met vier clients. De gemiddelde responstijd per serie lag tussen 0,092 en 0,101 ms. Deze synthetische proef zegt niets over langlopende schrijfbelasting.

De lokale controle mat vóór de aanpassing 2.814–2.817 MB. Tijdens de herstart was dat 2.823 MB en in rust daarna 2.434–2.447 MB. De bestaande grens is 2.600 MB. Dit zijn korte metingen na een herstart. Herhaal de controle na langdurig gebruik.

## Aanvullende meting van de schermservice op 26 december

Na twee dagen stond PostgreSQL nog op 64 MB en gebruikte Eva samen 2.919 MB. Hiervan zat 708 MB in de schermservice. De threads die onder meer de gegevens voor de wand verwerken, kunnen ieder een eigen geheugenpool van glibc vasthouden. De optionele instelling in `deploy/appliance/wizard-memory.conf` beperkt het aantal van die pools tot twee. De hoeveelheid geheugen per pool blijft variabel. De instelling verandert geen threadlimiet, datavolume of meetgrens.

Vergelijk onder Linux met glibc vanuit de repository in de Eva-omgeving. De proef gebruikt zestien threads en synthetische huisgegevens onder de bestaande grens van 2 MiB. Ze controleert 160 antwoorden en meet met de threads nog in leven.

```sh
env -u MALLOC_ARENA_MAX PYTHONPATH=src python development/tools/measure_wall_memory.py
MALLOC_ARENA_MAX=2 PYTHONPATH=src python development/tools/measure_wall_memory.py
```

Pas het profiel alleen toe als de meting dat rechtvaardigt. Controleer eerst bestaande instellingen en actieve gebruikers. Maak als beheerder de map `/etc/systemd/system/eva2-appliance-wizard.service.d` zo nodig aan en plaats het bestand daar als `80-wizard-memory.conf` zonder een bestaande instelling te overschrijven. Voer `systemctl daemon-reload` uit en herstart alleen `eva2-appliance-wizard.service` in een rustig venster. Een gekoppeld scherm kan kort opnieuw verbinden. Controleer de procesomgeving, de poorten van de installatie, de toegang tot de wand en de totale rustmeting. Bij achteruitgang verwijder je alleen het toegevoegde bestand en herhaal je de herlaad- en startstappen. Meet opnieuw na langdurig gebruik.

## Geheugen van de kern bij gelijktijdige huisvragen

De kern verwerkt ook huisgegevens buiten de schermservice om. Vergelijk op Linux met glibc vanuit de repository in de Eva-omgeving met dezelfde versie van de kern.

```sh
env -u MALLOC_ARENA_MAX PYTHONPATH=src python development/tools/measure_core_memory.py
MALLOC_ARENA_MAX=2 PYTHONPATH=src python development/tools/measure_core_memory.py
```

Op 26 december verwerkten twaalf threads per proces zestig synthetische inventarisvragen over 2.400 entiteiten. Alle zes processen leverden dezelfde controlewaarde voor het tijdonafhankelijke antwoord. Na het lezen bleef met de standaardinstelling 131,3–135,8 MiB in het proces aanwezig. Met twee glibc-geheugenpools was dat 94,8–101,8 MiB. De drie reeksen duurden respectievelijk 0,67–0,68 en 0,63–0,71 seconden. Deze proef meet de inventariscode en telt de overige onderdelen van een draaiende installatie niet mee.

De optionele instelling staat in `deploy/appliance/core-memory.conf`. Controleer dat de kern geen eigen waarde gebruikt. Plaats de instelling als beheerder in `/etc/systemd/system/eva2-local-core.service.d/80-core-memory.conf` zonder een bestaand bestand te vervangen. Herlaad systemd en herstart de kern zodra gesprekken, beoordelingen, werkclaims en actieve geheugenverwerking klaar zijn. Laat de worker, spraak en databases ongemoeid bij een losse geheugenaanpassing. Controleer de procesomgeving en volg de totale meting ook na langdurig gebruik. Verwijder bij achteruitgang alleen deze toevoeging en herhaal de herlaad- en startstappen.

## Eenmalig bestandscache vrijmaken

Bij een meting na langdurig gebruik stond PostgreSQL nog op 64 MB gedeelde buffers en bevatte de Linux-geheugengroep van die container ruim 400 MiB actieve bestandscache. Voor deze situatie is er een handmatige optie. Gebruik die alleen bij hoge geheugendruk. Na nieuwe leesvragen kan de cache weer groeien.

```sh
/usr/local/bin/eva-edge-rs cache-check
```

Standaard toont het programma uitsluitend de huidige omvang, het swapgebruik en de mogelijke aanvraag. Het ondersteunt de lokale Docker-installatie met systemd, cgroup v2 en de optie `swappiness` voor [memory.reclaim](https://docs.kernel.org/admin-guide/cgroup-v2.html#memory-interface-files). De omvang van de hele geheugengroep is een andere meting dan het containerverbruik in de rustcontrole.

Tijdens een rustig venster kan de beheerder dezelfde opdracht als root met `--apply` uitvoeren. Het programma controleert de containeridentiteit, gezondheid, lokale procesgroep, databaseactiviteit en actieve Eva-opdrachten. Het weigert bij swapgebruik en laat ruimte voor gedeelde, gekoppelde en nog te schrijven pagina’s plus 128 MiB. Bij ten minste 64 MiB speelruimte vraagt het één keer maximaal 320 MiB terug met `swappiness=0`. Het werkelijke bedrag kan afwijken. Een gedeeltelijke vrijgave wordt niet herhaald. De controle is een momentopname. Er komt geen timer, vaste geheugenlimiet of systeemwijde ingreep bij. Controleer daarna de responstijd, het swapgebruik en de rustmeting.

Op een tijdelijke PostgreSQL 16.13 met 307 MB proefgegevens, 64 MB gedeelde buffers en vier clients bedroeg de gemiddelde leestijd vóór de aanvraag 0,074 en 0,082 ms. Na een aanvraag van 200 MiB was dit 0,087 en 0,093 ms zonder swap. Een afzonderlijke proef met `memory.high` op 256 MiB gaf 0,222 en 0,221 ms en gebruikte swap. Alle zes reeksen van 40.000 transacties verliepen zonder fouten. Die vaste drempel is niet overgenomen.

## Optionele controle bij terugkerende druk

De WSL-installatie liep na nieuw werk opnieuw op tot 2.663 MiB. Na de eenmalige cachevrijgave van 89 MiB bleef het swapgebruik van PostgreSQL nul. Voor installaties met dit patroon kan systemd iedere vijf minuten een korte controle uitvoeren. Er blijft geen extra proces draaien.

De automatische modus telt het resident geheugen van kern, worker, schermservice en Hindsight-API en het geheugen van de PostgreSQL-container zonder inactieve bestandscache. De kleinere randprocessen ontbreken in deze schatting. Gebruik de volledige rustcontrole voor het oordeel over de grens van 2.600 MiB. De eerste uitvoering gaf een schatting van 2.378 MiB bij een rustmeting van 2.401 MiB. Er werd niets vrijgegeven.

Bij minder dan 2.550 MiB blijft de cache ongemoeid. Daarboven gelden dezelfde rustcontroles als bij de losse opdracht. Geplande starts verder dan drie minuten in de toekomst mogen blijven staan. Werk dat al aan de beurt is, recente activiteit en lopende claims blokkeren de vrijgave. De controle meet de druk opnieuw en trekt voor de aanvraag ook de inactieve bestandscache af. De kernel bepaalt welke pagina’s werkelijk vrijkomen. Dit garandeert geen bovengrens bij een grote actieve werkset of tijdens uitvoering.

Controleer de meting eerst met `/usr/local/bin/eva-edge-rs cache-check --if-needed`. Installeer eerst de bijbehorende Rust-versie van eva-edge-rs. Beoordeel als beheerder de twee systemd-bestanden en controleer of de installatiepaden nog vrij zijn. De service draait als root voor toegang tot de lokale Docker-socket en de geheugengroep. Gebruik uitsluitend een vertrouwde lokale installatie en bescherm de bestanden tegen wijzigingen door andere gebruikers.

```sh
/usr/local/bin/eva-edge-rs cache-check --if-needed
install -o root -g root -m 0644 deploy/appliance/eva2-cache-check.service deploy/appliance/eva2-cache-check.timer /etc/systemd/system/
systemctl daemon-reload
systemctl start eva2-cache-check.service
journalctl -u eva2-cache-check.service -n 8
systemctl enable --now eva2-cache-check.timer
```

Controleer de volgende cyclus via het journaal en vergelijk de rustmeting na langdurig gebruik. Bij achteruitgang stopt `systemctl disable --now eva2-cache-check.timer` alle volgende controles. Een reeds gestarte controle mag uitlopen. De database en de overige services hoeven hiervoor niet te herstarten.

### Hulpproces van de schermdienst

De rustmeting telt ook de processen in de drie lokale systemd-groepen. Een hulpproces zonder Eva in de opdrachtregel ontbrak eerder, op deze installatie circa 130 MiB. Een proces dat al via zijn opdrachtregel meetelt, wordt één keer geteld.

De automatische cachecontrole verwacht één hoofdproces per dienst. Alleen de schermdienst mag daarnaast één rechtstreeks kind met procesnaam `codex` hebben. De controle telt het mee en slaat vrijgave over als een van zijn threads actief is. Een afwijkende procesboom of een wisseling tijdens de meting verhindert vrijgave. De twee drukmetingen en alle bestaande databasecontroles blijven gelden. Slapende threads zijn een momentopname.

## Geheugenpools van de achtergrondwerker

De achtergrondwerker is een apart proces. De instelling van de kern geldt daar niet. Controleer bij hoog rustverbruik na gelijktijdige taken of het proces glibc gebruikt en al een eigen waarde voor `MALLOC_ARENA_MAX` heeft. Het optionele profiel `deploy/appliance/worker-memory.conf` beperkt het aantal geheugenpools tot twee. Het aantal gelijktijdige taken blijft gelijk.

Bij een synthetische inventarisproef met zes threads en dertig antwoorden per proces bleef met de standaardinstelling 95,8 en 96,9 MiB in gebruik. Met twee pools was dat 85,8 en 80,4 MiB. Alle antwoorden hadden dezelfde controlewaarde. Deze proef meet alleen de inventariscode. Vergelijk ook het rustverbruik na vergelijkbaar achtergrondwerk op de installatie zelf.

Bewaar de oorspronkelijke configuratie. Plaats het profiel alleen bij een vrije bestandsnaam onder `/etc/systemd/system/eva2-local-worker.service.d/80-worker-memory.conf`. Herlaad systemd en wacht met herstarten tot lopend werk, gesprekken en modelbeoordelingen zijn afgerond. Controleer daarna de procesomgeving, de gezondheid en de gedeelde werkprofielen van kern en werker. Verwijder bij achteruitgang alleen het toegevoegde bestand en herhaal de controles na een herstart bij rust.

## Tijdelijke buffers op de schermserver

De Android-app toont het bord en bedient microfoon en luidspreker. De Linux-dienst bouwt het actuele overzicht op uit onder meer Home Assistant. De wand leest de inventaris rechtstreeks uit UTF-8-bytes. Zo hoeft één emoji geen brede tekstkopie van de hele inventaris te veroorzaken. De gegevens van het antwoord worden niet in een nieuwe tekstcache bewaard.

Vergelijk de geheugeninstelling in afzonderlijke processen op Linux met glibc. De proef start een tijdelijke lokale HTTP-server met 2.200 verzonnen lampen en controleert alle 160 schermantwoorden per proces. Dezelfde korte controlewaarde in alle runs betekent dat de resultaten gelijk zijn.

```sh
env -u MALLOC_MMAP_THRESHOLD_ MALLOC_ARENA_MAX=2 PYTHONPATH=src python -m development.tools.measure_wall_http_memory
MALLOC_MMAP_THRESHOLD_=262144 MALLOC_ARENA_MAX=2 PYTHONPATH=src python -m development.tools.measure_wall_http_memory
```

Op 27 december behield het eerdere schermproces in deze proef 84,5 tot 87,7 MiB bij een looptijd van 1,42 tot 1,48 seconden. Met de nieuwe verwerking en het profiel was dat 71,2 tot 71,5 MiB en 1,05 tot 1,10 seconden. De verwerking zonder extra instelling was sneller en behield 82,8 tot 83,7 MiB. Dit zijn drie reeksen per variant. De RSS-meting omvat ook de tijdelijke HTTP-server en zijn threads. Het resultaat zegt niets over het werkgeheugen op Android of over het volledige verbruik tijdens een spraakgesprek.

Het optionele schermprofiel zet de glibc-drempel voor grote toewijzingen op 256 KiB. Controleer bestaande instellingen vóór installatie en bewaar de vorige versie. Controleer na een herstart bij rust beide waarden in het proces en vergelijk het geheugen na langdurig gebruik. Herstel bij achteruitgang het eerdere profiel, herlaad systemd en herstart de schermdienst bij rust.

## Telegram in de kern

De eerste controle op berichten laadde ook alle aiogram-modellen. Na het sluiten van de verbinding bleven die in het geheugen. Voor gewone JSON-berichten gebruikt de bestaande adapter nu direct dezelfde HTTP-bibliotheek. Bestandsverkeer, de installatiecontrole en expliciet gebruik van de dispatcher laden aiogram wanneer nodig. Vanaf dat moment kunnen de modellen weer in het geheugen blijven.

Een afzonderlijk Linux-proces met de kernimports en een lokale HTTP-server doorliep vijftig lege controles. Het resident geheugen steeg eerst van 162 naar 288 MiB, met de wijziging van 162 naar 173 MiB. Dit is een proef van de berichtenroute. Het totaal van de draaiende installatie bevat ook andere diensten, achtergrondwerk en caches. Gebruik voor procesvergelijkingen op Linux de PSS-waarde uit `/proc/<pid>/smaps_rollup` om gedeelde pagina’s naar rato te tellen. De bestaande rustgrens en de berekening daarvan blijven ongewijzigd.

De tests gebruiken een lokale server voor onder meer gesplitste antwoorden, onderbreken, opnieuw verbinden, limieten en weigeren van doorverwijzingen. De offline cameracontrole controleert zowel dubbele waarnemingen als onafhankelijke bevestiging van een gesimuleerde bezoeker.

### Werkelijk procesgeheugen op de lokale Linux-installatie

Voer als beheerder `/usr/local/bin/eva-edge-rs memory` uit voor een alleen-lezen momentopname in KiB. Deze opdracht telt de PSS uit `smaps_rollup` voor de actieve Eva-services en beide gezonde Docker-containers. Ook tijdelijke hulpprocessen en de datumherkenner van Hindsight tellen mee. De opdracht stopt met een fout bij ontbrekende rechten of een wisseling van processen tijdens een groepsmeting. Herhaal de meting dan zodra de installatie stabiel is.

`total_pss_kib` verdeelt gedeelde pagina’s naar rato. `cgroup_kib` omvat ook kernelgeheugen en bestandscache. Tel de twee waarden niet bij elkaar op. De Windows-werkset van WSL omvat ook andere Linux-programma’s en ongebruikte VM-pagina’s. De bestaande automatische drempel blijft gebaseerd op de oorspronkelijke drukmeting.
