# Eva Pocket Mobiele App (Android `.apk` & ongetekende iOS `.ipa`)

Lichte Capacitor-schil rond **Eva Pocket** (`/?pocket=1`) zonder hardcoded IP-adressen en zonder eigen Mac nodig om te bouwen.

## Vereisten voor de app

Capacitor 9 vereist in deze build Android 8 (API 26) of iOS 16 en hoger.
Voor een lokale build gebruik je Node.js 24 en `npm ci --ignore-scripts`.
De Android-build gebruikt Java 21 en Android SDK 37.
De webversie blijft onafhankelijk van deze app-build beschikbaar.

## Automatisch bouwen via GitHub Actions
Open in GitHub **Actions → `Build Eva Pocket Mobile (.apk & unsigned .ipa)` → Run workflow**.
Na ~3–5 minuten staan er twee kant-en-klare artifacts klaar:
- **`eva-pocket-android-apk`** → `eva-pocket-android.apk` (direct te installeren op Android).
- **`eva-pocket-ios-unsigned-ipa`** → `eva-pocket-ios-unsigned.ipa` (schone ongetekende `.ipa`, direct geschikt voor externe online signing-diensten of Sideloadly/AltStore).

## Directe PWA + Web Push (zonder app-installatie)
Eva Pocket ondersteunt nu ook een ingebouwde **Service Worker (`/sw.js`) + RFC 8291/8292 VAPID Web Push**:
- **iPhone (iOS 16.4+):** open jouw Eva HTTPS-adres in Safari → **Deel → Zet op beginscherm** → open Eva Pocket vanaf je beginscherm → tik op **`🎛️ Regie → 🔔 Meldingen`**.
- **Android Chrome:** open jouw Eva HTTPS-adres → tik op **`🎛️ Regie → 🔔 Meldingen`**.
