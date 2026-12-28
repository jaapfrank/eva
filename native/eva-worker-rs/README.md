# Lokale werkdienst

Op WSL controleert Rust de wachtrij, ook terwijl andere taken lopen. Eén
alleen-lezen query bepaalt voor welke van de maximaal vier geïnstalleerde
profielen een taak klaarstaat. Bij een lege wachtrij roept Rust geen
Python-werkplek aan. Bij meerdere kandidaten wisselt Rust per werkplek de
startvolgorde na elke bevestigde claim. Is een taak al vergrendeld, verlopen of
ingetrokken, dan kan de volgende kandidaat in dezelfde ronde aan de beurt komen.

Python stelt bij het starten de geïnstalleerde profielen samen. Rust controleert
hun structuur en bewaart de volgorde voor die generatie. De uitvoerder
controleert alle profielen opnieuw vóór de eerste claim. Alleen de bestaande
opslagtransactie mag een taak claimen en controleert daarbij opnieuw de
volledige vrijgave en bevoegdheden. Alle werkplekken delen één Python-proces
voor deze transacties, de modelaanroepen en de aflevering.

Zodra alle claims zijn afgerond en de wachtrij leeg blijkt, houdt Rust het
uitvoerproces nog twee seconden beschikbaar. Een nieuwe claim zet de teller
terug. Na een laatste lege controle stopt het proces. Een latere opdracht
heeft daardoor extra opstarttijd. Een oude combinatie van uitvoerder en
toezichthouder behoudt de oorspronkelijke wachttijd van vijftien seconden.

Bouw en controleer vanuit de bronmap van Eva in de ontwikkelomgeving.

```sh
cargo test --locked --release --manifest-path native/eva-worker-rs/Cargo.toml
cargo build --locked --release --manifest-path native/eva-worker-rs/Cargo.toml
python native/eva-worker-rs/verify_local.py "${CARGO_TARGET_DIR:-native/eva-worker-rs/target}/release/eva-worker-rs"
```

De proef gebruikt Docker met een lokaal aanwezig testimage. De tijdelijke
database luistert uitsluitend via loopback. De proef simuleert zes gelijktijdige
opdrachten, telt lege Python-aanroepen na afloop en meet de terugkeer naar
rust. Ook test de proef beide socketversies op de echte uitvoerder met een
lege wachtrij en een profielwisseling waarbij de opdracht eerder aankomt dan
de nieuwe catalogus. De verwachte uitvoer van `eva-worker-rs --version` is
`eva-worker-rs dispatch/2`.

Gebruik dezelfde gebruiker, werkmap en omgevingsbestanden als voor de bestaande
dienst. Start `eva-worker-rs --python /absoluut/pad/naar/python`. Met
`--check` controleert dit programma de compositie en de leesbare wachtrij
zonder een taak te claimen. De bestaande Python-controle voor modeltoegang
blijft afzonderlijk beschikbaar. Alleen een lokale PostgreSQL-URL met expliciet
loopback-IP zonder queryparameters en een gezondheidsadres op 127.0.0.1 worden
ondersteund.

De Rust-werkplekken delen één alleen-lezen verbinding. De dienst geeft
`X-Eva-Worker-Phase: standby` terug zolang die werkplekken de wachtrij
controleren. Bij uitvoering telt de actieve Python-gebeurtenislus haar eigen
werkplekken. Tijdens overdracht of uitblijvende signalen meldt de dienst
tijdelijk 503. Alleen de bestaande uitvoerder mag claims schrijven. Hij
controleert vóór de eerste claim per werkplek of de geïnstalleerde profielen
nog overeenkomen. Zolang er na uitvoering geen kandidaten meer zijn, slaat
Rust het opnieuw starten van Python voor de profielcontrole over. Bij een
nieuwe onbekende kandidaat of profielafwijking volgt hercontrole. Voor blijvend
onbekende kandidaten loopt de tijd tussen hercontroles op van 5 tot maximaal
120 seconden.

De eigen Unix-socket over stdin vervoert uitsluitend werkplek- en profielnummers,
de overgangen tussen zoeken, uitvoeren en afronden en het aantal levende
werkplekken. Beide kanten moeten versie 2 ondersteunen. Bij een oudere versie
blijft de bestaande profielrotatie van de uitvoerder actief.
Rust geeft telkens één werkplek toestemming om te zoeken.
Zodra de opslag een claim heeft bevestigd, mag de volgende vrije werkplek
zoeken. Een actieve claim blijft bezet tot de uitvoerder is teruggekeerd.

Bij verlies van de alleen-lezen verbinding tijdens de uitvoering geeft de
dienst HTTP 503 en start hij geen nieuwe claims. Lopende opdrachten mogen
afronden. Daarna opent Rust de verbinding opnieuw en controleert de
herstelstatus en de tenant en installatie vóór de volgende opdracht.
Een afgewezen bevoegdheid of een herstelblokkade stopt de uitvoering direct.

Behoud in systemd `KillMode=control-group`, `TimeoutStopSec=25s` en
`SendSIGKILL=yes`. SIGTERM bereikt de uitvoerder direct. Rust wacht tot
23 seconden op afronding en geeft een vastgelopen proces na SIGKILL nog
één seconde. De dienst start tijdens het afsluiten geen nieuwe generatie.
