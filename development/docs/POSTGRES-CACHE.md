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
python3 -I -S src/tools/reclaim_postgres_cache.py
```

Standaard toont het programma uitsluitend de huidige omvang, het swapgebruik en de mogelijke aanvraag. Het ondersteunt de lokale Docker-installatie met systemd, cgroup v2 en de optie `swappiness` voor [memory.reclaim](https://docs.kernel.org/admin-guide/cgroup-v2.html#memory-interface-files). De omvang van de hele geheugengroep is een andere meting dan het containerverbruik in de rustcontrole.

Tijdens een rustig venster kan de beheerder dezelfde opdracht als root met `--apply` uitvoeren. Het programma controleert de containeridentiteit, gezondheid, lokale procesgroep, databaseactiviteit en actieve Eva-opdrachten. Het weigert bij swapgebruik en laat ruimte voor gedeelde, gekoppelde en nog te schrijven pagina’s plus 128 MiB. Bij ten minste 64 MiB speelruimte vraagt het één keer maximaal 320 MiB terug met `swappiness=0`. Het werkelijke bedrag kan afwijken. Een gedeeltelijke vrijgave wordt niet herhaald. De controle is een momentopname. Er komt geen timer, vaste geheugenlimiet of systeemwijde ingreep bij. Controleer daarna de responstijd, het swapgebruik en de rustmeting.

Op een tijdelijke PostgreSQL 16.13 met 307 MB proefgegevens, 64 MB gedeelde buffers en vier clients bedroeg de gemiddelde leestijd vóór de aanvraag 0,074 en 0,082 ms. Na een aanvraag van 200 MiB was dit 0,087 en 0,093 ms zonder swap. Een afzonderlijke proef met `memory.high` op 256 MiB gaf 0,222 en 0,221 ms en gebruikte swap. Alle zes reeksen van 40.000 transacties verliepen zonder fouten. Die vaste drempel is niet overgenomen.
