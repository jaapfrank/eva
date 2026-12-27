# Eén PostgreSQL 18-server voor de WSL-installatie

Dit is de eenmalige overstap van de twee bestaande lokale volumes naar een nieuw volume. De installatie van Hindsight zelf blijft het officiële image. Het configuratiescherm herkent een voltooide migratie aan de combinatie van het statusbestand en de afgeschermde verbindings-URL. De oude indeling blijft alleen beschikbaar voor installaties die nog geen overstap hebben gemaakt.

## Voorbereiden

- Bouw op de WSL-host met `docker build --network none -t eva-postgres:18.7-vector0.8.5 - <deploy/appliance/postgres18/Dockerfile`. Dit gebruikt de vastgelegde PostgreSQL 18.7 en de pgvector-extensie 0.8.5 van de bestaande Hindsight-database. Beide bronimages moeten op de host beschikbaar zijn.
- Bewaar de vorige configuratie, de lokale modelcache en de twee originele volumes. Controleer vrije ruimte voor de kopieën en de nieuwe server. Deze conversie gaat uit van de specifieke lokale images, de standaardrolnamen en het ingebouwde pg0-pad van versie 18.1.0.
- Controleer bij rust de lopende gesprekken, beoordelingen, taakclaims en achtergrondbewerkingen van Hindsight. Blokkeer nieuwe opnames en automatische herstarts tijdens het onderhoud. Stop de clients en beide containers gecontroleerd. Behoud de gestopte containers voor de eerste controle van het script.
- Draai `prepare.sh` met absoluut pad als root in een lege map met modus 0700 buiten de repository. Het script maakt twee tijdelijke kopieën in RAM zonder netwerk, twee logische dumps en het afzonderlijke volume `eva2-local-pg18`. Bij een bestaande doelnaam stopt het. Vergelijking gebeurt per tabel, met behoud van dubbele rijen en de standen van tellers. Alleen een geslaagde controle levert het bestand `shared-postgres-18` op. De controles omvatten de rolkenmerken, herstelblokkade, indexen en open geheugenbewerkingen.
- Houd de dumps en verbindingsbestanden privé. Plaats `hs.url` alleen als `secrets/hindsight-database-url` in de bestaande runtime-map en het statusbestand direct in die map, beide met modus 0600. De eigenaar is de lokale servicegebruiker met dezelfde UID als de Hindsight-container. De URL komt via een alleen-lezen bestand beschikbaar. Het wachtwoord hoort nergens in versiebeheer, argumenten of uitvoer.

## Vrijgave en herstel

Laat de installatieconfiguratie opnieuw genereren. Controleer vooraf of PostgreSQL het externe volume op `/var/lib/postgresql` en Hindsight alleen de eigen verbinding krijgt. Start de databaseservice, daarna Hindsight met de bewaarde modelcache. Controleer de databaserollen, dat er geen ingebouwde server draait, de aanwezige geheugenbanken en een lokale zoekopdracht. Controleer vervolgens de actieve Eva-versie, de gereedheid, de taakprofielen en de herstelservice.

Vóór vrijgave kan de vorige configuratie met de twee oorspronkelijke volumes terug. Verwijder dan de twee activeringsbestanden uit de runtime-map. Zodra nieuwe gegevens zijn geschreven is dit geen volledige terugkeer meer. Stel dan eerst de nieuwe gegevens veilig en herstel vanaf de actuele server. Maak na overstap afzonderlijke back-ups van `eva2` en `hindsight` plus de rollen, configuratie en geheimen. Het oude pg0-volume bevat alleen de situatie vóór de overgang.
