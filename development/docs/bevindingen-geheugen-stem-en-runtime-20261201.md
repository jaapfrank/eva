# Live runtime-bevindingen Eva2 appliance: geheugen, stemherkenning & restpunten (1 december 2026)

Volledige audit van de live WSL-installatie na de update naar commit `5027539e` (geïnstalleerd op 1 december 2026 om 08:26 CET; alle 6 hoofdservices `active (running)`, `NRestarts=0`; SMB-leestoegang via de kluis werkt nu aantoonbaar en `/etc/sudoers.d/eva2-appliance` staat goed).

> Technische fout- en overdrachtslijst voor reparatie/verificatie (alleen analyse; geen broncodewijzigingen in deze commit). Taakstatus blijft uitsluitend in `development/design/product/execution-workboard-v1.json`. Bevat bewust geen privégesprekken, persoonsnamen, geheimen, tokens of persoonlijke netwerkadressen.

---

## Overzicht van gevonden tekortkomingen op `5027539e`

| # | Domein | Bevinding (gemeten in live runtime) | Ernst | Code-locatie |
| --- | --- | --- | --- | --- |
| 1 | **Geheugen (opslag)** | `later-useful-knowledge-v2` gooit 75% van technische vervolgbeurten weg (`MEMORY_RETAIN_NOT_SELECTED`) omdat alleen de losse gebruikerszin zonder Eva's antwoord wordt aangeboden → de link *Samba ↔ HA-zijbalk/thema* staat **0×** in Hindsight | **Hoog** | `src/eva/adapters/postgres/memory_outbox.py` + `src/eva/adapters/projection/hindsight.py:1325-1357` |
| 2 | **Geheugen (recall & reflect)** | Recall met `prefer_observations: True` haalt alleen `observation`-facts terug (`world=0`); Core kan niet terugzoeken in de eigen PostgreSQL-gespreksgeschiedenis buiten de laatste 12 beurten; `eva-style-mirror-v1` brandt 22k tokens voor `"Geen onderbouwde communicatievoorkeuren bekend"` | **Hoog** | `src/eva/adapters/projection/hindsight.py:746-747` + `src/eva/application/conversation.py:1191` |
| 3 | **Stemherkenning (koppeling)** | Browser toont `"Stem herkend (99%)"` in de UI, maar stuurt de herkende spreker **niet** mee met spraakopdrachten naar `eva2-local-core`; periodieke check (1×/12s, pas na 2,25s spraak) raakt uit sync bij sprekerswissel in de keuken | **Hoog** | `src/eva/adapters/api/immersive_stage_html.py:3342-3398` + `src/eva/operations/appliance_setup.py:7380-7410` |
| 4 | **Stemherkenning (bug & model)** | `dashboard_holostage.py:3752` vergelijkt `member_id` met korte voornamen i.p.v. de werkelijke `member_id`-vorm (`owner-*` / `family-*`) → match is altijd `False`; `dsp64` (pure-Python MFCC, `min_cos=0.72`) is kwetsbaar voor microfoon-/kamerwissel; `#hud-speaker-pill` verborgen op `<= 760px` | **Hoog** | `src/eva/adapters/api/dashboard_holostage.py:3750-3755` + `src/eva/application/biometric_presence.py:573` + `immersive_stage_html.py:561` |
| 5 | **Schaduw-tokenverbranding (`WILL`)** | `WILL_DECIDED` draaide in 16 uur tijd **169×** in `shadow_mode: true` (**1.387.382 input-tokens** op `gpt-6.2-astra`, **169/169 `silence`**, **85× `WILL_EVALUATION_RECLAIMED`**) | **Hoog** | `eva_core.operational_events` (`WILL_DECIDED` / `WILL_EVALUATION_RECLAIMED`) |
| 6 | **AIDE² voorgrond-blokkade & open incidenten** | Live Spraak-beurten blijven **99s–172,7s** hangen omdat Core op de voorgrond 11–16 AIDE²-broncodestappen doet (met alleen sandboxtest, niet toegepast); 3 oude eenmalige scriptfouten blijven eindeloos `open` in `aide2-state.json` en sturen elke 4 uur een zinloze herhaling op voorbeeld-skills | **Middel/Hoog** | `src/eva/operations/aide2_engine.py` + `aide2-state.json` |
| 7 | **Eva's Hub apparatenlijst & wandscherm-koppeling** | De lijst met gekoppelde apparaten + knop `Intrekken` (`renderDeviceGrants`) bestaat wél op `/pair` (`appliance_wizard.py:987, 1054`), maar **ontbreekt** in de Hub-drawer op de hoofdpagina (`immersive_stage_html.py`); voor camera-loze wandschermen is een QR-code niet scanbaar en de koppellink te lang om in te typen | **Middel** | `src/eva/adapters/api/immersive_stage_html.py` vs `src/eva/adapters/api/appliance_wizard.py:987, 1054` |
| 8 | **Kluis-migratie & `verified`-status** | Oud `rest_api`-record met `smb://`-URL blijft als spookrecord staan naast het nieuwe `smb`-record; zelfs na een geslaagde `smb · list`-actie blijft `"verified": false` en `"last_summary": ""` in `vault-services.json` | **Middel** | `src/eva/operations/appliance_mcp_gateway.py` (`save_service_connection` / `execute_service`) |
| 9 | **Core prompt-caching & Telegram-retries** | `eva2-local-core` blijft steken op `cached_input_tokens: 0` of `4992` bij `16k–24,5k` input-tokens (~20–25% hitrate); `eva2-local-telegram` logt 4× `Telegram ingress retry after RuntimeError` zonder foutdetails | **Middel** | `eva2-local-core` promptopbouw + Telegram-polling logger |

---

## 1. Geheugen: waarom Eva de reden voor Samba niet kon terugvinden

### Gemeten feiten uit PostgreSQL & Hindsight (1 dec 13:23–13:32 CET)
- Hindsight (`eva2-local-hindsight`) is volledig gezond (`200 OK`, 252 feiten in de hoofd-bank, recall duurt 30–55 ms).
- **Toch faalde de recall compleet** toen de eigenaar op 1 december vroeg *"dan kun je nu doen waarvoor we Samba hebben ingesteld"*:
  1. **75% van de sessie van 30 november (19:18–20:05 UTC) werd weggefilterd als `MEMORY_RETAIN_NOT_SELECTED`:**
     - Wel opgeslagen (`MEMORY_RETAIN_SUCCEEDED`): de eerste twee losse dashboardwensen van `19:19:48Z` (*"menu dezelfde achtergrond- en tekstkleur als keukendashboard"*) en `19:21:27Z` (*"wit sluitkruisje rechtsboven in bewerkweergave"*).
     - Alle tussenliggende beurten die de oorzaak-gevolgketen vormden — verduidelijking vaste zijbalk (`19:24:17Z`), HA-documentatie over YAML-thema's (`19:25:13Z`), ontbrekende schrijftoegang tot `/config` (`19:26:09Z`), platformkeuze Raspberry Pi / Home Assistant OS (`19:27:37Z`–`19:28:16Z`) én **elke enkele Samba-beurt** (`19:30:53Z`–`19:46:54Z`) — werden afgewezen als `MEMORY_RETAIN_NOT_SELECTED`.
     - **Oorzaak:** De memory-outbox zet per beurt vrijwel uitsluitend de losse gebruikerszin (`Gebruiker (directe bron): <tekst>`) in de wachtrij, **zonder** het bijbehorende antwoord/besluit van Eva (bijv. *"we stellen Samba in om het HA-themabestand in `/config/themes/` aan te passen voor de zijbalk"*). Korte antwoorden als *"Op een Raspberry Pi"* of *"Home Assistant OS"* verliezen zonder Eva's context elke betekenis en worden door `later-useful-knowledge-v2` weggegooid.
  2. **Gevolg in Hindsight:** In alle 252 opgeslagen Hindsight-feiten komen de termen **`Samba`**, **`zijbalk`** en **`thema`** **0 keer** voor.
  3. **Te smalle recall (`prefer_observations: True`) & geen fallback op de eigen gesprekslog:**
     - Bij de twee geheugenbeurten op 1 december (`13:23:59` en `13:24:26`) vuurde Core queries op `"Samba"` met `prefer_observations: True` (`src/eva/adapters/projection/hindsight.py:746-747`). Hindsight gaf uitsluitend `observation`-feiten terug (`observation=82`, `world=0`), waarvan Core maar 4 resp. 2 feiten als bewijs ontving — hoofdzakelijk ongerelateerde zaken (USB/Voice PE, HTTPS-eis, niet herhalen) plus los het witte sluitkruisje, zonder enige link met Samba.
     - Zodra een gesprek buiten de laatste ~12 beurten van `stage-recent-turns.json` valt, heeft Eva geen tool/route om in haar eigen volledige PostgreSQL-gesprekshistorie (`eva_core.operational_events`) van gisteren of eerder terug te lezen.
  4. **Stijlspiegel-reflectie (`eva-style-mirror-v1`):**
     - Op `13:30:03` verbruikte een `refresh_mental_model`-reflectie 21.922 input-tokens (3 iteraties, 22,1s) en gaf als uitkomst `"Geen onderbouwde communicatievoorkeuren bekend."`, terwijl er in dezelfde bank aantoonbaar meerdere expliciete communicatievoorkeuren van de eigenaar zijn opgeslagen.

### Fix-richting
1. **Bewaar uitwisselingen met compacte taak-/besluitcontext** (gebruikersvraag + korte samenvatting van Eva's concrete conclusie/openstaand doel, duidelijk gelabeld op bron/trust), zodat afgesproken vervolgdoelen (*"Samba instellen → HA zijbalk-thema in `/config/themes/` aanpassen"*) niet door `MEMORY_RETAIN_NOT_SELECTED` verdwijnen.
2. **Sla openstaande vervolgklussen/doelen expliciet op** wanneer een taak op een ontbrekende koppeling/stap blijft wachten (zodra de koppeling later slaagt, weet Eva direct waarvoor die was).
3. **Geef recall toegang tot zowel `world` als `observation` (en een begrensde zoekroute op recente eigen gesprekshistorie in PostgreSQL van de afgelopen dagen)** wanneer Hindsight geen directe hit oplevert.

---

## 2. Stemherkenning: UI toont `99% match`, maar Eva's brein weet niet wie er praat

### Gemeten feiten uit live sessie (`12:32–12:36 UTC`) & broncode
- In `biometric-voiceprints.json` is één profiel opgeslagen (`owner-*`, 2 samples, `dsp64`). Op het scherm verscheen tijdens het gesprek letterlijk `🎙️ Stem herkend: <naam> (99%)`. Toch meldde Eva terecht dat zij in het gesprek niet aan de stem kon horen wie sprak.
- **Vijf concrete fouten/beperkingen in `5027539e`:**
  1. **Spreker-match wordt niet doorgegeven aan `eva2-local-core` (`immersive_stage_html.py:3342-3398` + `appliance_setup.py:7380-7410`):**
     - De browser voert `/internal/v1/appliance/living/voice-check` uit en zet het label in `#hud-speaker-pill`, maar stuurt het resultaat alleen als los `commentary`-bericht naar WebRTC als `sess.protocol === 'codex_v3'` (`:3367`) — **niet** bij OpenAI/Gemini Live, en **nooit** als onderdeel van de spraakdelegatie (`_execute_codex_voice_delegation` → `handle_living_turn`) naar `eva2-local-core`.
  2. **Periodieke vensters (2,25s spraak, cooldown 12s) werken niet bij wisselende sprekers in de keuken (`immersive_stage_html.py:3342-3349`):**
     - De check wacht op `36000` samples (`2,25s`) boven `rms > 0.02` en staat daarna `12s` stil. Als twee gezinsleden elkaar in de keuken afwisselen of korte zinnen spreken, hoort de stemcheck niet bij de actuele uitspraak.
  3. **Harde `member_id`-mismatch in HoloStage (`src/eva/adapters/api/dashboard_holostage.py:3750-3755`):**
     - De code controleert `speaker_match.get("member_id") in ("<korte-voornaam-1>", "<korte-voornaam-2>")`, terwijl `biometric-voiceprints.json` en `household-head-state.json` de ID's `owner-*` en `family-*` gebruiken → deze voorwaarde is **altijd `False`** en gooit elke geldige match weg.
  4. **Geen robuust neuraal stemmodel & verborgen pil op smalle schermen:**
     - `biometric_presence.py:212-315, 573` gebruikt uitsluitend een puur-Python 64-D MFCC/pitch cosine (`min_cos = 0.72`), wat gevoelig is voor andere microfoons/afstanden/kamers (wandscherm vs laptop vs telefoon).
     - Op schermen `<= 760px` verbergt CSS `#hud-speaker-pill` met `display: none !important` (`immersive_stage_html.py:561`).
  5. **Home Assistant Voice PE (`Hey Eva`):** ontvangt via HA Assist alleen uitgeschreven tekst en geen ruwe audio, waardoor stemherkenning daar op dit moment niet beschikbaar is (communiceer dat helder in de UI waar stemherkenning wordt uitgelegd).

### Fix-richting
1. Koppel de stemherkenning **per uitspraak** (op de audio van de zojuist afgesloten spreekbeurt, zonder 12s-cooldown bij nieuwe spraak) en geef `speaker_match` (`member_id`, `display_name`, `similarity_pct`, `status`) expliciet mee in zowel de WebRTC-context (alle realtime-protocollen) als in `_execute_codex_voice_delegation()` / `handle_living_turn()` richting `eva2-local-core`.
2. Fix de `member_id`-check in `dashboard_holostage.py:3750-3755` zodat die matcht op de actieve `member_id`'s uit `household-head-state.json` (niet hardcoded korte voornamen).
3. Vervang/vul `dsp64` aan met een robuust lokaal neuraal speaker-embeddingmodel (bijv. ONNX ECAPA-TDNN / `ecapa192`, waar de opslagstructuur in `biometric_presence.py:544-546` al op voorbereid is) met multi-microfoon-enrollment (3–5 korte opnames per gezinslid).
4. **Stemherkenning op Home Assistant Voice PE-speakers (eigenaarwens 1 dec 2026 — bij voorkeur zónder custom firmware):**
   - **Aanbevolen route (Wyoming STT-eindpunt op Eva):** De Voice PE stuurt via ESPHome al ruwe 16 kHz PCM-audio naar Home Assistant Assist; alleen ná de STT-stap krijgt `eva2_voice` nu uitsluitend tekst. Door een klein **Wyoming STT-eindpunt** in Eva aan te bieden en die als STT-provider in de `Eva2` Assist-pipeline te koppelen:
     1. ontvangt Eva de ruwe 16 kHz audio van de Voice PE rechtstreeks via HA;
     2. draait Eva op exact diezelfde audio zowel spraak-naar-tekst als de lokale stemherkenner (`ecapa192` / `biometric-voiceprints`);
     3. bindt Eva de herkende spreker (met korte TTL, bijv. 5s, op transcript-hash/tijdvenster) aan de direct daaropvolgende `eva2_voice`-aanroep richting Core.
   - **Voordeel:** De stabiele Voice PE-firmware (inclusief `Hey Eva` wake-word, echo-cancellation, LED-ring en knoppen) blijft 100% ongemoeid; geen custom ESPHome-firmware nodig.
   - *(Alternatief voor later: directe audiostream vanuit custom ESPHome-firmware naar Eva kan alleen als extra optie voor lagere Realtime-latency, maar vereist alsnog host-side stemherkenning omdat de ESP32-S3 te klein is voor betrouwbare on-device speaker-embeddings.)*

---

## 3. Overige gemeten tekortkomingen op `5027539e`

### 3a. Massale achtergrond-tokenverbranding door `WILL_DECIDED` in shadow mode
- Tussen `2026-11-30 21:00Z` en `2026-12-01 12:41Z` (~16 uur) voerde `eva2-local-core` **169 `WILL_DECIDED`-evaluaties** uit op `gpt-6.2-astra` in `shadow_mode: true`:
  - **1.387.382 input-tokens** verbruikt (~85k/uur).
  - **169 van 169** eindigden op `disposition: "silence"`.
  - **85×** `WILL_EVALUATION_RECLAIMED` (herhaald herbeoordelen van sensor-/geschiedenisbatches).
- **Fix-richting:** Schakel onnodige shadow-LLM-herbeoordelingen van historische/herhaalde bewegingssignalen uit of begrens ze streng met een debounce/deduplicatie-poort op `(entity_id, state_digest, recency)` vóórdat er een modelcall wordt gestart.

### 3b. AIDE²: 99s–173s voorgrond-blokkade in Live Spraak & permanente oude incidenten
- Tijdens twee spraakbeurten vandaag (`12:33:32Z` en `12:36:21Z`) voerde `eva2-local-core` **16** resp. **11** AIDE²-broncodeacties direct op de voorgrond uit, waardoor de gebruiker **172,7 seconden** (~3 min) en **99,0 seconden** op één gesproken antwoord moest wachten — en de geteste wijziging (`holostage_runtime.py`) werd uiteindelijk niet eens toegepast.
- In `aide2-state.json` blijven 3 oude eenmalige fouten uit losse engineering-scripts van 30 november (`inspect_targets.py`, `inspect_pi_ha_paths.py`, `inspect_samba_route.py`) permanent op `"status": "open"` staan. Elke 4 uur (`07:01`, `11:02`) triggert dit een autonome AIDE²-cyclus die die fouten nooit oplost, maar telkens nieuwe testrondes draait op bestaande voorbeeldfuncties (`verpakkingsplanner` / `portieverdeling`).
- **Fix-richting:**
  1. Delegeer diepe broncode-onderzoeken/AIDE²-patches (>2 stappen) direct naar de achtergrond-worker met een directe korte bevestiging aan de gebruiker, i.p.v. een Live Spraak-beurt 2–3 minuten te blokkeren.
  2. Laat eenmalige tijdelijke `engineering:*.py`-fouten niet permanent als open systeemincident in `aide2-state.json` hangen (of geef AIDE² een duidelijke `resolve`/`dismiss`-actie voor verouderde scriptfouten).

### 3c. Eva's Hub: apparatenlijst ontbreekt in de hoofdpagina-drawer & lange wandscherm-link
- In Eva's Hub op de hoofdpagina (`immersive_stage_html.py`) ontbreekt de apparatenlijst met `Intrekken`-knoppen volledig — `renderDeviceGrants()` bestaat alleen op `/pair` (`src/eva/adapters/api/appliance_wizard.py:987, 1054`) en in `dashboard_holostage.py:2609`.
- Voor wandschermen zonder camera (zoals UniFi Connect) is een QR-code niet scanbaar en is de volledige koppellink met token te lang om handmatig over te typen.
- **Fix-richting:**
  1. Toon de actieve `device_grants` (naam, type, laatst actief, `Intrekken`-knop) ook direct in de Eva's Hub-drawer op `/`.
  2. Voeg een korte, eenmalige, kortlevende **koppelcode** (bijv. 6 tekens op `/koppel`, 5 min geldig) toe voor wandschermen en TV's zonder camera.

### 3d. Kluis (`vault-services.json`): oud `rest_api`-spookrecord & `verified` blijft `false`
- In `vault-services.json` bleef het oude foutieve record (`ha_samba_share`, `service_kind: "rest_api"`, `base_url: "smb://..."`) staan naast het nieuwe `smb`-record (`service_kind: "smb"`).
- Ook nádat `use_vault_service("smb", "list")` aantoonbaar slaagde (`12:23:22Z`, `ok=True`), bleef `"verified": false` en `"last_summary": ""` staan op het `smb`-record in `vault-services.json`.
- **Fix-richting:** Werk `verified: true` en `last_summary` ook bij wanneer een `use_vault_service`-aanroep slaagt, en ondersteun opschonen/verwijderen of migreren van ongeldige oudere records.

### 3e. Core prompt-caching nog steeds ~20–25% & onduidelijke Telegram-retries
- In `eva2-local-core` blijft `cached_input_tokens` op `5027539e` vrijwel constant hangen op `0` of `4.992` bij `16.000–24.500` input-tokens (~75–80% ongecached op elke stap).
- `eva2-local-telegram` logde op 1 december 4× `Telegram ingress retry after RuntimeError` (`12:24:06`, `13:02:50`, `13:04:49`, `13:23:22`) zonder de onderliggende foutmelding of stack-oorzaak te loggen.
- **Fix-richting:** Log het korte fouttype/bericht bij Telegram-retries (zonder tokens) zodat de oorzaak zichtbaar is, en verplaats dynamische velden in Core's prompt na het stabiele instructie-/toolprefix voor hogere promptcache-hitrate.

### 3f. Middernacht-observatie (vóór `5027539e`-update)
- Om `00:00:20–00:00:28 UTC` (nog vóór de installatie van `5027539e` om `08:26 CET`) werd één uitspraak 5× parallel binnen 8s naar Core gestuurd. **Goed teken:** in alle 10+ spraakbeurten vandaag *ná* `08:26 CET` op `5027539e` is geen enkele dubbele/parallelle spraakdelegatie meer opgetreden — de spraak-deduplicatie uit `5027539e` lijkt dit probleem dus succesvol te hebben opgelost.
