# Living Core B deployment

Deze map gebruikt uitsluitend expliciete configuratie en file-secrets. Neem
nooit environmentvariabelen over uit een draaiende container en gebruik geen
`docker inspect`-dump als invoer voor een nieuwe B-core.

## Home Assistant-secretgrens

Voeg `home-assistant.compose.yml` alleen toe als Home Assistant voor deze
installatie is ingeschakeld. De overlay zet in de container uitsluitend
`EVA_HOME_ASSISTANT_TOKEN_FILE=/run/secrets/home_assistant_token`; de inline
variabele `EVA_HOME_ASSISTANT_TOKEN` hoort niet in een env-bestand.

De runtime stopt vóór connectoropbouw wanneer het tokenbestand niet aan **alle**
voorwaarden voldoet:

- absoluut pad;
- regulier bestand en geen symlink;
- maximaal 64 KiB en na UTF-8-decoding niet leeg;
- exact eigendom van de effectieve runtime-UID (`65532` in de core-container);
- geen enkele group- of other-permissie, bijvoorbeeld mode `0600` of `0400`.

Provision het bestand buiten de repository en image via de gebruikte secret
manager. Controleer alleen metadata; print of log nooit de inhoud. De hostroute
staat expliciet in het B-env-bestand als
`EVA_HOME_ASSISTANT_TOKEN_FILE_HOST=/run/eva2/secrets/home-assistant-token`.
Een inline token én file-route tegelijk wordt eveneens fail-closed geweigerd.

## Alleen-lezen B-preflight; nog geen recreate

De huidige B-container is niet aantoonbaar uit deze Composebestanden beheerd.
Bovendien bevatten `stack.compose.yml` plus `home-assistant.compose.yml` niet de
volledige actuele capabilityconfiguratie van durable goals en fan-out. Daarom
bestaat hier bewust **geen** toepasbare recreate-opdracht: die zou stilzwijgend
functionaliteit kunnen verliezen.

`preflight-core-b.sh` maakt één immutable byte-snapshot van één expliciet,
absoluut B-env-bestand. Het bestand zelf moet regulier, niet-symlink, maximaal
64 KiB, niet leeg, owner-readable, exact van de uitvoerende operator en geheel
gesloten voor group/other zijn. De wrapper wist de shellomgeving met `env -i`,
bewaart ook `HOME` niet en accepteert geen `--apply`.

De snapshot eist exact `/usr/bin/docker`: regulier, geen symlink, root-owned,
owner-executable en niet schrijfbaar voor group/other. Configdirectory, context
en daemonendpoint zijn eveneens expliciet gepind. Na de eenmalige contextread
gebruikt iedere containerread het geverifieerde endpoint via `--host`; een
gewijzigde contextconfig kan daardoor niet opnieuw autoriteit kiezen. De
preflight gebruikt alleen read-only context- en labelreads,
controleert vervolgens dat het huidige B exact door een later gereviewd
`eva2-explicit-b-manifest-v1` is beheerd en weigert de huidige unmanaged B dus
fail-closed. De secretinhoud wordt daarbij niet gelezen.

Vóór B als beheerd systeem bestaat kan de operator eerst uitsluitend de
hostvoorwaarde controleren. Deze variant leest geen Dockercontext, container,
volume, secretinhoud of live Eva. Zij controleert de private
configuratiesnapshot, metadata van `/usr/bin/docker`, de private
Docker-configmap, zeven secretbestanden en drie authoritydirectories. De
JSON-uitvoer bevat alleen vaste statusvelden, aantallen en de
configuratiehash—geen paden, configuratiewaarden of secrets.

```bash
./deploy/living-core/preflight-core-b.sh --host-only /absolute/path/to/eva2-b-runtime.env
```

Pas na expliciete toestemming voor de beheerde omgeving gebruikt de gewone
variant ook de read-only Docker- en labelcontrole:

```bash
./deploy/living-core/preflight-core-b.sh /absolute/path/to/eva2-b-runtime.env
```

Een volledige actuele manifestset en afzonderlijk gecontroleerde adoptie zijn
eerst vereist. Tot die tijd betekent een geslaagde bestands-/Dockerpreflight
niet dat deployment of recreate is toegestaan.

De losse secretreaders en de precieze nonclaims van deze vertical staan in
[`SECRET_BOUNDARY_INVENTORY.md`](SECRET_BOUNDARY_INVENTORY.md).

## PostgreSQL-bootstrapcomponent

`postgres-bootstrap.compose.yml` is de afzonderlijk getoetste PostgreSQL-basis
voor de latere managed manifestset. Hij bindt alleen een vooraf bestaand,
root-owned `0600` wachtwoordbestand op
`/run/eva2/postgres-password`, zet hostauthenticatie bij een nieuwe database op
SCRAM en gebruikt een gepind volume. Hij is geen toestemming om de huidige B
te vervangen of te herstarten.


## Optional provider enablement

`EVA_EXTERNAL_PROVIDERS_DISABLED` is a comma-separated list of registered provider
IDs. For example, setting it to `home_assistant` in the existing installed Compose
service environment disables that provider after a coordinated core/worker update.
Use the same value for both roles. Remove the ID to enable the retained configuration
again; credentials remain in their existing private files. This does not delete any
stored conversation, memory, task or receipt, and does not replay old effects.

A disabled provider contributes no tools, guidance, event stream or provider service.
Other providers and ordinary chat remain available. Reading an immutable historical
receipt can still use its installed pure policy; absence of that policy keeps the
original literal receipt instead of a compact presentation. A missing dependency
inside an installed module is an error, not an excuse to silently drop it.

An update must retain the actual current service configuration and data mounts,
check active conversations/model and work claims immediately before replacement,
and verify that core and worker have the same execution source pins. The existing
Home Assistant delivery/voice adapters remain owned by their current executor; this
setting does not replace the speaker firmware or build another voice service.

### Boodschappenlijst op het gezinsbord

Met een toegepaste Home Assistant-koppeling gebruikt Eva de standaardlijst
`todo.shopping_list`. Heeft jullie boodschappenlijst een andere entiteits-ID?
Zet dan `EVA_HOME_ASSISTANT_GROCERY_ENTITY=todo.jullie_lijst` in Eva's runtime-instellingen.
Als de standaardlijst aantoonbaar niet bestaat blijft Eva's lokale lijst actief.
Kies expliciet `local` om de lokale lijst te gebruiken. Bij verbindingverlies valt
Eva niet stilzwijgend op een andere lijst terug. Zet 'lezen en bedienen' aan voor
toevoegen, afvinken en verwijderen. Bij omschakelen blijft de oude Eva-lijst
bewaard; de inhoud wordt niet automatisch gekopieerd of samengevoegd.
