# Lokale werkdienst

De Rust-dienst vervangt de altijd actieve Python-werker op WSL. De bestaande
uitvoerder verwerkt opdrachten nog steeds in Python. Eén generatie voert alle
ingestelde taken uit. Na vijftien seconden zonder actieve of nieuwe claim stopt
de uitvoerder. Een volgende opdracht heeft daardoor extra opstarttijd.

Bouw en controleer vanuit de bronmap van Eva in de ontwikkelomgeving.

```sh
cargo test --locked --release --manifest-path native/eva-worker-rs/Cargo.toml
cargo build --locked --release --manifest-path native/eva-worker-rs/Cargo.toml
python native/eva-worker-rs/verify_local.py "${CARGO_TARGET_DIR:-native/eva-worker-rs/target}/release/eva-worker-rs"
```

De proef gebruikt Docker met een lokaal aanwezig testimage. De tijdelijke
database luistert uitsluitend via loopback. De proef simuleert uitvoering,
controleert de echte opdrachtregel met een lege wachtrij en test een
profielwisseling waarbij de opdracht eerder aankomt dan de nieuwe catalogus.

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
nog overeenkomen. Na iedere uitvoering en bij nieuwe onbekende kandidaten
volgt hercontrole. Voor blijvend onbekende kandidaten loopt de tijd tussen
hercontroles op van 5 tot maximaal 120 seconden.

Behoud in systemd `KillMode=control-group`, `TimeoutStopSec=25s` en
`SendSIGKILL=yes`. SIGTERM bereikt de uitvoerder direct. Rust wacht tot
23 seconden op afronding en geeft een vastgelopen proces na SIGKILL nog
één seconde. De dienst start tijdens het afsluiten geen nieuwe generatie.
