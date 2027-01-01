# Eva Hoofdscherm APK v2 voor Ubiquiti UniFi Connect Display (`UC-Display21`)

## Uitspraak van opdrachtresultaten op de schermserver

Bij een live gesprek met Eva Spraak blijft de microfoon verbonden met Realtime. Op een Linux-schermserver kan de gecontroleerde uitspraak van een kernantwoord buiten de Android WebView draaien. Zo hoeft het scherm tijdens het gesprek geen tweede WebRTC-verbinding te openen. Dezelfde Realtime-stem blijft beschikbaar.

Maak hiervoor een aparte Python 3.12-omgeving met de versies in [requirements-codex.lock](../voice-session/requirements-codex.lock). Koppel de gecontroleerde audiobibliotheek eenmalig na installatie of bij een bestaande losse kopie met `bash deploy/appliance/install-native-runtime.sh "$HOME/.venvs/eva/bin/python" --reader /absoluut/pad/naar/venv/bin/python`. De geïsoleerde lezer krijgt een symbolische koppeling naar alleen de PCM-module in de vaste Eva-omgeving. Bij een update of herstel gebruikt de volgende voorlezer dezelfde versie als de kern. Voer de opdracht opnieuw uit als het installatiepad verandert. Stel `EVA_DISPLAY_READER_PYTHON` voor de schermdienst in op het absolute pad van de Python-interpreter in die omgeving. De schermdienst moet de bijbehorende `src/eva/voice_service/display_reader.py` kunnen lezen. Zonder deze configuratie blijft de bestaande voorlezer in de browser beschikbaar.

De nieuwe versie van het gezinsbord en de server bevestigen beide `display_audio` tijdens het verbinden. De server accepteert de exacte tekst één keer voor de actieve, gekoppelde beurt. Het afgeschermde hulpproces heeft geen microfoon of eigen aanmelding. Na controle van de uitspraak speelt het scherm een tijdelijk WAV-fragment af. Een mislukte uitspraak laat de tekst staan en herhaalt geen opdracht.

Test met meerdere vervolgvragen, een onderbreking en een nieuw gesprek. Vergelijk bij normale afsluiting de tellers `submitted`, `core_replies` en `played_replies`. Een geslaagde browsertest bewijst nog geen stabiliteit op het fysieke scherm.

## Eva Spraak 2.6.2 voor UniFi Connect

Bij pauzeren en aan het einde controleert de videospeler of de video en de gemelde toestand overeenkomen. Een vertraagd eindbericht van een andere video mag het scherm niet sluiten.

Werk **Eva Spraak** bij met dezelfde pakketnaam `nl.jaapfrank.eva.display.voice` en dezelfde ondertekeningssleutel. De versiecode gaat van 10 naar 11. Laat de app en de appgegevens staan om de bestaande koppeling te behouden. Eva Hoofdscherm heeft een andere pakketnaam.

Bij tijdelijk verbindingsverlies, een serverfout of een ontbrekend spraakscript probeert de app de opgeslagen bestemming opnieuw. Een Android-foutpagina annuleert deze poging niet meer. Installeren via UniFi Connect blijft nodig voor dit herstel. De server bepaalt wanneer een extra voorlezer nodig is.

Op de gekoppelde pagina `/wand` gebruikt Eva sinds versie 2.4.0 Android AudioRecord en een lokale Java-implementatie van de Rust-herkenner met dezelfde modelgewichten. Na de eerste ontvangen audio verschijnt **“Hé Eva” luistert via Android**. In rust verlaat geen audio de microfoondraad. Na activering levert Android de aanloop en de rest van de zin via één berichtpoort aan de gekoppelde pagina. Daar krijgt het gesprek één uitgaande audiotrack. De bestaande stemcontrole beoordeelt iedere uitspraak apart. Bij pauze, instellingen of navigatie sluit de app de microfoon.

Vanaf versie 2.5.0 bevat de APK ook de vaste HTML, CSS en JavaScript voor het gezinsbord. De server controleert bij elk bezoek aan `/wand` eerst de koppeling. De app meldt in de useragent `EvaWall/<sha256>` met de vingerafdruk van de vaste HTML en beide scripts voor het bord. Bij gelijke versies laadt de WebView de drie bestanden uit de APK. De app beantwoordt uitsluitend de bijbehorende GET-verzoeken op de ingestelde HTTPS-host en poort. Bij versieverschil levert de server het volledige bord. Via `/wand?web=1` kun je de serverversie rechtstreeks openen.

De bundel bevat geen gezinsgegevens. Agenda, camera, bevoegdheden, schoolinformatie en spraak blijven via de bestaande serverroutes lopen. Het scherm heeft een actieve verbinding met Eva nodig. De schoolmodule wordt alleen aangevraagd als de server het scherm daarvoor heeft aangewezen.

Werk eerst de schermserver bij. Oudere APK's blijven het volledige bord laden. Controleer bij een upgrade het certificaat van de vorige installatie en test op het echte scherm ook een vervolgvraag, een andere spreker en terugkeer uit de achtergrond.

Bouw de aparte variant met JDK 17, Android SDK 33, Python 3.8 of hoger en Gradle 8.5 vanuit deze map.

```bash
gradle --no-daemon -PevaSideBySide testDebugUnitTest assembleRelease
bash ci/check-wall-assets.sh app/build/outputs/apk/release/app-release.apk
```

Standaard leest de bouwstap de vaste bronnen uit deze repository. Bij een lokale installatie met een afwijkende sjabloon kun je voor beide opdrachten `EVA_WALL_HTML_FILE` instellen op het absolute pad naar de ongewijzigde UTF-8-waarde van de constante `WALL_DASHBOARD_HTML`. Gebruik hiervoor uitsluitend een gecontroleerde statische bron. Een gedownloade of ingevulde pagina kan privégegevens bevatten. De twee scripts komen altijd uit de repository.

De Gradle-uitvoer is een testbuild. Onderteken voor gebruik het bestand in `app/build/outputs/apk/release/` met een eigen stabiele sleutel en controleer pakket, versie, certificaat en rechten. Bewaar de sleutel buiten de bronmap. Test op het scherm een zin zonder pauze, een tik met direct gesproken woorden, een correctie, een lange opdracht en terugkeer uit de achtergrond. De scripts hieronder ondersteunen beide pakketten en weigeren een wisseling tussen de twee bij een update.

---

## Waarom standaard Website Mode niet werkt voor microfoon

Op een `UC-Display21` gelden drie beperkingen in UniFi Connect en Android WebView:

1. **UniFi Connect *Website Mode* blokkeert de microfoon:** `getUserMedia` krijgt in Website Mode geen toegang tot de ingebouwde microfoon.
2. **Strikte APK-permissiefilter in *Android App Mode*:** Ubiquiti weigert sideloaded APK's zodra die verboden Android-permissies (`CAMERA`, `STORAGE`, `LOCATION`, `CONTACTS`, `PHONE`, `SMS`, `SENSORS`) of *Google Mobile Services (GMS)* bevatten. **`RECORD_AUDIO` (Microfoon) is in *Android App Mode* wél toegestaan.**
3. **HTTPS-eis voor WebRTC/microfoon op LAN:** Android WebView schakelt `navigator.mediaDevices` uit op onversleutelde `http://`-adressen.

---

## Wat APK v2 automatisch regelt

1. **Zero-config automatische Eva-ontdekking (voor elk huis & subnet):**
   - Zoekt bij de eerste start direct naar Eva op je thuisnetwerk via **Android `NsdManager` (mDNS)**, **`eva.local`** én een snelle parallelle **`/24` LAN-scan over zowel PoE++ Ethernet (`eth0`) als Wi-Fi (`wlan0`)** op Eva's HTTPS-poort (`:8766/internal/v1/appliance/ping`).
   - Tik op de gevonden Eva-server om direct te verbinden — daarna hoef je alleen nog de korte 6-tekens schermcode (of 1-jaar `EVA-DISP-...` koppel-URL) in te voeren.
   - **Automatische her-ontdekking:** als Eva ooit een ander LAN-IP krijgt (DHCP-wissel of verhuizing naar een andere server), zoekt de app Eva na korte herpogingen automatisch weer op en herstelt de verbinding.
   - **Handmatig adres altijd mogelijk:** tik **5× linksboven** op het scherm (of gebruik de instelknop via `window.EvaDisplayNative.openSetup()`) om handmatig een IP-adres, `eva.local` of volledige koppel-URL in te voeren.
2. **Microfoon, `"Hey Eva"` & Hardware AEC (0 GMS, 0 verboden permissies):**
   - Vraagt uitsluitend de door UniFi Connect toegestane rechten aan: `INTERNET`, `ACCESS_NETWORK_STATE`, `ACCESS_WIFI_STATE`, `RECORD_AUDIO`, `MODIFY_AUDIO_SETTINGS`, `WAKE_LOCK`.
   - Activeert `AudioManager.MODE_IN_COMMUNICATION` (hardware echo-onderdrukking) en verleent WebView-audiotoegang automatisch via `PermissionRequest.grant()`.
   - Vertrouwt Eva's lokale HTTPS-certificaat (`:8766`) **uitsluitend** op privé LAN-adressen (RFC1918), Tailscale (`100.64.0.0/10`) en `.local`-hostnamen; publiek internet blijft strikt TLS-gecontroleerd.
   - Ondersteunt zowel **horizontale als verticale** wandmontage (`fullSensor`).

---

## APK verkrijgen & installeren in 3 stappen

### Stap 1 · Download de APK via GitHub Actions (of bouw lokaal)
- **GitHub-testbuild:** onder **Actions → `Build UniFi Display APK`** staat `eva-unifi-connect-display-apk-test` voor een lege testopstelling. GitHub ondertekent deze met een tijdelijke debug-sleutel. Gebruik dit artifact niet als update van een gekoppeld scherm.
- **Lokaal bouwen (optioneel):** dubbelklik in de hoofdmap op `Bouw-Eva-UniFi-Display-APK.cmd` of draai `./build-apk.sh` in WSL2/Linux met Docker.

### Stap 2 · Upload in UniFi Connect
Open **UniFi Connect** op je UniFi Console → kies je **`UC-Display21`** → **Display Mode: Android App** → **Upload APK** → selecteer `eva-unifi-connect-display.apk`.

### Stap 3 · Koppel éénmalig met Eva
1. De app start op de `UC-Display21` en zoekt Eva automatisch op je netwerk.
2. Tik op jouw Eva-server (of kies **Handmatig adres / URL**).
3. Voer de koppelcode of 1-jaar Hoofdscherm-URL (`🖥️ Hoofdscherm` in Eva) éénmalig in — de sessie blijft 365 dagen bewaard.

### Bestaande koppeling behouden bij een APK-update

1. Bewaar de APK die werkelijk bij de bestaande installatie hoort. Bouw de kandidaat met dezelfde bewaarde ondertekeningssleutel. Een nieuw debugcertificaat is niet geschikt, ook niet als de pakketnaam en de versie kloppen.
2. Vergelijk beide bestanden met `bash verify-apk-upgrade.sh oude.apk nieuwe.apk` (Android build-tools 34.0.0). De controle valideert de twee handtekeningen voor Android 9, de pakketnaam en een oplopende versie, zonder een apparaat aan te raken.
3. Pas na een geslaagde vergelijking: gebruik de normale UniFi-update zonder eerst de app te verwijderen. De Android 9-emulatortest gebruikt dezelfde tijdelijke ondertekening voor beide versies en controleert de behouden bestemming, HTTPS-aanmelding en microfoontoestemming.

Bij verschillende certificaten: **niet verwijderen** om de update te forceren. Gebruik zo mogelijk de oorspronkelijke sleutel voor een nieuwe kandidaat. Als die niet meer bestaat, is een afzonderlijk migratiemoment met opnieuw koppelen nodig. Bewaar eerst de vorige APK en controleer de herstelroute. De publieke GitHub-versie 2 en de vroege GitHub-kandidaat voor versie 3 zijn onder verschillende sleutels uitgegeven.


### Zelf een stabiel ondertekende APK voorbereiden

Bewaar een privésleutel buiten de repo. Gebruik voor een update de **oorspronkelijke**
sleutel en de APK van de bestaande installatie. Laat het hulpmiddel naar het wachtwoord
vragen; zet het niet in de opdracht, repo of chat.

```bash
bash prepare-signed-apk.sh testbuild.apk eva-uniFi-signed.apk /veilig/pad/keystore.p12 alias --upgrade-from bestaande.apk
```

Het hulpmiddel schrijft alleen een nieuw APK-bestand nadat ondertekening én de
Android 9-upgradecontrole slagen. Het installeert niets en overschrijft geen bestand.
Voor een leeg of bewust opnieuw gekoppeld scherm kun je met een bewaarde nieuwe
sleutel `--fresh-install` kiezen. Dat is geen upgrade van een bestaande installatie.
Is de oorspronkelijke sleutel verloren, dan kan geen nieuwe handtekening een bestaande
Android-installatie ongemerkt vervangen. Plan in dat geval een aparte, goedgekeurde
migratie; verwijder niets zolang behoud of herstel van de koppeling niet geregeld is.
