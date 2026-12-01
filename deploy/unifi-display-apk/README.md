# Eva Hoofdscherm APK v2 voor Ubiquiti UniFi Connect Display (`UC-Display21`)

Dit pakket ontgrendelt elke **Ubiquiti UniFi Connect Display (`UC-Display21` / `UC-Display-SE-21`, 21,5" Full HD, Android 9 `arm64-v8a`)** als centraal **Gezins-Hoofdscherm** van Eva — met werkende **ingebouwde microfoon, stereo speakers, hardware echo-onderdrukking (AEC), altijd-aan `"Hey Eva"` en automatische netwerk-ontdekking** in elk huishouden (zonder hardcoded IP-adressen).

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
- **Aanbevolen (geen lokale buildtools nodig):** open op GitHub het tabblad **Actions → `Build UniFi Display APK`** → open de laatste groene run → download het artifact **`eva-unifi-connect-display-apk`**.
- **Lokaal bouwen (optioneel):** dubbelklik in de hoofdmap op `Bouw-Eva-UniFi-Display-APK.cmd` of draai `./build-apk.sh` in WSL2/Linux met Docker.

### Stap 2 · Upload in UniFi Connect
Open **UniFi Connect** op je UniFi Console → kies je **`UC-Display21`** → **Display Mode: Android App** → **Upload APK** → selecteer `eva-unifi-connect-display.apk`.

### Stap 3 · Koppel éénmalig met Eva
1. De app start op de `UC-Display21` en zoekt Eva automatisch op je netwerk.
2. Tik op jouw Eva-server (of kies **Handmatig adres / URL**).
3. Voer de koppelcode of 1-jaar Hoofdscherm-URL (`🖥️ Hoofdscherm` in Eva) éénmalig in — de sessie blijft 365 dagen bewaard.
