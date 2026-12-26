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
