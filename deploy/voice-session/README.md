# LiveKit-spraaksessie voor Eva

## Actuele lokale toegang en kanaalgrens — 22 september 2026

Op deze lokale installatie: open http://localhost:44716, ververs een eerder
geopende pagina en kies **Begin gesprek**. Geen dashboardtoken kopiëren.
De microfoon opent pas na die klik en browsertoestemming.
`local_browser_access: true` is alleen voor directe loopbacktoegang met passende
Host/Origin; de bestaande servercredentials, grant en intrekking blijven gelden.
Proxy-/HA-toegang krijgt hiermee geen nieuwe rechten. De oudere tokeninstructie
hieronder geldt alleen voor toegang zonder deze lokale instelling.

Voice PE gebruikt momenteel de gewone HA-gespreksroute, die op het volledige
antwoord wacht. De LiveKit-ontvangstzin SP-06 is daar niet opgeleverd. Het HA-paneel
*Praten met Eva* gebruikt wel LiveKit, maar is geen Voice PE-apparaatproef.
Gelijk gedrag via alle kanalen is een expliciete open eigenaarseis; daarvoor
wordt de bestaande gezamenlijke kern gebruikt, geen extra kanaalscriptjes.

Deze optionele dienst verzorgt uitsluitend audio en beurtwisseling. Iedere inhoudelijke beurt gaat naar dezelfde geauthenticeerde Eva-kern; geheugen, tools en eigenaarmandaat blijven daar. Home Assistant Cloud verzorgt de bestaande Nederlandse STT/TTS. Er is geen tweede taalmodel.

## Bouw en herkomst

Voer vanuit eva2 `python deploy/voice-session/fetch_vendor.py` uit. Het script controleert de gepinde LiveKit-serverbron en browserclient met vastgelegde checksums. De serverbron blijft v1.13.6; livekit-source/go.mod en go.sum pinnen de beveiligingsupdates x/crypto 0.55.0, x/mod 0.40.0 en gRPC 1.83.2 plus hun opgeloste afhankelijkheden. De server wordt met Go 1.26.8 gebouwd. De oorspronkelijke releasebinary had vijf HIGH/CRITICAL-meldingen en wordt niet gebruikt voor de blijvende dienst. Bouw vervolgens met `docker build -f deploy/voice-session/Dockerfile .` en `docker build -f deploy/voice-session/Dockerfile.livekit .`. De Pythondependencies staan exact vast in requirements.lock. Bewaar de image-ID, broncommit en scanuitkomst bij de oplevering. Een succesvolle bouw is geen schone kwetsbaarheidsscan.

LiveKit Agents, de server en de browserclient worden hergebruikt onder hun upstreamlicenties; Silero VAD wordt via de officiële LiveKit-plugin geladen. fetch_vendor.py bevat de exacte release-URL’s en integriteitswaarden. Distribueer upstreamlicenties en notices mee wanneer deze lokale installatie als pakket wordt verspreid.

Alle drie de media-images bouwen de Rust-bibliotheek voor de tekstverdeling uit de vastgelegde bronversies. De basis controleert de gewone spraakroute. Bouw de optionele lagen in volgorde van de basis via `Dockerfile.speaker` naar `Dockerfile.codex`. Geef elke laag de onveranderlijke image-ID van de voorgaande laag als `EVA_VOICE_MEDIA_BASE`. De laatste laag verwacht de Linux-wheels uit `requirements-codex.lock` in `wheels/` onder de projectmap. Alleen deze laag heeft de extra WebRTC-afhankelijkheden nodig. De bouw controleert de geladen bibliotheek en beide manieren om tekst te verdelen. Gebruik voor een offline bouw dezelfde vooraf gevulde Docker-cache voor de Rust-laag.

## Configuratie

compose.yaml verwacht EVA_LIVEKIT_IMAGE en EVA_VOICE_MEDIA_IMAGE als onveranderlijke lokale image-ID, EVA_VOICE_STATE als private permanente map, en EVA_VOICE_CORE_SLOT_DIRECTORY als de actieve beheerde kernslotmap. Geheimen horen niet in git of commandoregeluitvoer. De permanente map bevat media-config.json, livekit-secret, livekit.yaml en policy/current.json. Gebruik eigenaar UID 65532, maprechten 0700 en bestandsrechten 0600.

media-config.json bevat cloud_relay: true, core_url, ha_url, pipeline_id, language, stt_engine, tts_engine, tts_language, livekit_url, public_livekit_url, livekit_api_key, origin, client_js, owner_token_file, ha_token_file, livekit_secret_file, authority_file, authority_sha256, identity_file en identity_sha256. Gebruik de exacte veldnamen uit server.py bij het genereren; configuratie en SHA256-waarden moeten overeenkomen met de daadwerkelijk gemounte bestanden. Het beleid is dezelfde bestaande DashboardVoice-grant die de kern controleert. Activeer daarvoor de optionele dashboard-voice.compose.yml-overlay via de beheerde cutoverprocedure. Alleen de eerste overgang van ongeconfigureerd naar een geldige actuele eigenaargrant gebruikt expliciet --activate-dashboard-voice bij zowel preflight als execute. Bestaande grants, intrekkingen en householdkanalen blijven ongewijzigd. De operator controleert de nieuwe geauthenticeerde voice-readiness na activering maar vóór het heropenen van de gebruikersingang en rolt bij falen met gegevensbehoud terug.

De mediaserver luistert uitsluitend op 127.0.0.1:44716. LiveKit gebruikt het aparte Compose-bridgenetwerk en publiceert alleen 127.0.0.1:7880 voor signaling. In livekit.yaml luistert de server binnen dat netwerk op 0.0.0.0, zonder vaste node_ip; ICE/TCP 7881 en ICE/UDP 7882 worden niet op de host gepubliceerd. Laptop, telefoon en media-agent gebruiken de bestaande Home Assistant Cloud-relay. Cloud-ICEgegevens worden per aangemelde sessie opgehaald en blijven tijdelijk in het geheugen. Zonder deze relayconfiguratie hoort de bridge-Compose niet geactiveerd te worden. Laptoptoegang gebruikt http://localhost:44716, zodat de browser microfoontoegang op localhost toestaat. Telefoontoegang is sinds 12 september als eigenaarspaneel in de bestaande Home Assistant-app/HTTPS-route geïnstalleerd. De echte browserroute met HA-aanmelding, relay, tekst en audio is bewezen; fysieke telefoonmicrofoon, echo en eigenaaracceptatie blijven apart. Zie ../home-assistant/owner-phone.md.

## Gebruik en beheer

Open de lokale pagina, plak het bestaande eigenaar-dashboardtoken in het aanmeldveld en kies Aanmelden en kies Begin gesprek. Sta microfoontoegang toe. Eindig met Einde gesprek. Deze knop sluit de mediaruimte; reeds toegelaten Eva-taken kunnen doorlopen. Vraag Eva expliciet om een taak te stoppen als ook het werk moet stoppen.

Bij een kernslotwissel: sluit de audiosessie, pas core_url en EVA_VOICE_CORE_SLOT_DIRECTORY aan, controleer de identiteit- en beleidshashes en herstart de mediadienst. Laat geen afzonderlijke proefkern met schrijfrechten aan dezelfde databases draaien. De kern-readinesscontrole moet slagen voordat een sessie opent.

Intrekken van policy/current.json sluit de audiosessie via de lopende autorisatiecontrole; de kern controleert de grant opnieuw bij het afleveren van resultaten. Verwijder de beleidsmap zelf niet zolang de core-overlay haar mount verwacht. Identiteit en beleid gebruiken directorymounts en volgen daardoor atomische vervanging. De twee bestaande secret-bestanden zijn bewust afzonderlijk gemount: na atomische tokenrotatie moet de mediadienst worden gerecreëerd zodat zij de nieuwe bestanden leest. Na herstart is opnieuw aanmelden en Begin gesprek nodig. Zonder eigenaar wordt een lege ruimte na 30 seconden opgeruimd; een sessie verloopt uiterlijk na 30 minuten.

## Acceptatie

Technische proeven gebruiken synthetische Nederlandse audio zonder ruwe audio-opslag. Werkelijke microfoon, luidspreker/echo, huisgebruik en eigenaaracceptatie moeten afzonderlijk worden vastgelegd. Een transcript bewijst geen hoorbare kwaliteit; gemeten audio-energie en de gebruikersproef horen bij de controle.

## Lifecyclecorrectie 12 september 2026

Het paneel en de laptopclient stoppen eigen microfoontracks bij verbergen,
offline gaan, verbindingsherstel en afsluiten. Terugkeren opent de microfoon niet:
kies opnieuw **Begin gesprek**. Een verwijderde pagina wist de aanmelding.
Vertraagde verbindingen en microfoontoestemming ruimen alleen hun eigen room op.
Alleen audio wordt beëindigd; reeds toegelaten werk blijft bij de kern.
Bij tijdelijk mislukte afsluiting blijft de exacte room voor herstel bewaard;
de bestaande backend bewaakt daarnaast verlopen en lege rooms.

[Lifecyclebewijs](../../evidence/product/voice-client-lifecycle-2026-09-12.json)
onderscheidt de deterministische tests, browserproeven en live assetcontrole.
Fysieke telefoonmicrofoon, echo, schermvergrendeling, procesbeëindiging en
het luisteroordeel zijn hiermee niet geaccepteerd of bewezen.

Probeer: open een gesprek, verberg het paneel en keer terug. De microfoon hoort
uit te blijven totdat je opnieuw Begin gesprek kiest. Bij verwijderen van het
paneel moet opnieuw aanmelden nodig zijn. Werk dat al gestart was is geen
stopopdracht gegeven; controleer het resultaat via het bestaande dashboard.

## Architectuurgrens van de mediaservice

`eva.voice_service` is een buitenste transportpakket. CoreClient spreekt met de kern via HTTP; de service importeert geen bootstrap, applicatielogica, modeladapter of PostgreSQL-opslag. De enige lokale uitzondering is de bestaande `eva.adapters.connectors.home_assistant_voice` voor STT/TTS-transport. Extern zijn aiohttp, FastAPI, HTTPX en LiveKit toegestaan; exacte bestaande pins staan in requirements.lock. De packagechecker staat LiveKit als bibliotheek toe en controleert geen afzonderlijke pluginkeuze binnen dat pakket.

De bestaande packagepolicy en componentcatalogus registreren deze grens. Negatieve fixtures controleren directe, relatieve en dynamische imports die de kern of opslag proberen te bereiken, plus directe model-/databasebibliotheken. Dit is bronbeleid, geen nieuwe runtimefunctie, onderhoudsscan of bewijs van hoorbare kwaliteit.

## Begrensde ontvangstcorrectie 22 september 2026

De bestaande ontvangstzin ondersteunt nu ook expliciete opdrachten zoals
“Zou je willen uitzoeken…” en “Zou je voor mij even kunnen onderzoeken…”.
Zij volgt pas na geauthenticeerde HTTP-acceptatie. Gewone kennisvragen en
stopverzoeken krijgen geen standaard ontvangstzin; “niet doen” onderdrukt die
ook. Dit is beperkte formuleringherkenning, geen algemene intentieherkenner.

De stemdienst is bijgewerkt; kern en LiveKit bleven draaien. Bronreview, gerichte
regressies, kandidaatimage en live bron/readiness zijn gecontroleerd. Hoorbare
ervaring via de eigen microfoon blijft een menselijke proef.

Probeer via de bestaande laptoproute of *Praten met Eva*: “Zou je willen uitzoeken
wat Home Assistant Cloud doet voor spraak?” Verwacht eerst “Ik kijk er even voor
je naar”, daarna het gewone onderzoeksantwoord. De ontvangstzin claimt geen
voltooide taak. Bestaande onderbreek- en stopfuncties blijven dezelfde.

[Versieherkomst, controle en terugweg](../../evidence/product/voice-polite-work-receipt-2026-09-22.json).
De vorige stemimage en de private runtime.env.before-receipt-20260922 zijn bewaard.
Herstel die configuratie en recreëer uitsluitend de Compose-service media met
project eva2-owner-voice; controleer daarna de geauthenticeerde /session/ready.
Er is geen productieterugrol uitgelokt om een testvink te verkrijgen.

### Lokale Rust-audio

Gebruik op een Linux-host met de bijbehorende Eva-bibliotheek beide Compose-bestanden
via `docker compose -f deploy/voice-session/compose.yaml -f deploy/voice-session/compose.native.yaml`.
De extra koppeling geeft de mediadienst alleen leestoegang tot de geïnstalleerde DSP-bibliotheek.
Maak de mediadienst na vervanging van de bibliotheek opnieuw aan om de nieuwe inode te laden.
De standaardconfiguratie blijft werken op systemen zonder native bibliotheek.
