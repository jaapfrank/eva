# Live runtime-bevindingen Eva2 appliance (30 november 2026)

Overzicht van alles wat Eva uitvoerde en waar zij op vastliep tijdens twee live sessies op 30 november 2026:
- **Deel 1 (19:26–19:46 CET op `900f786b`):** dashboardsessie direct na schone update/herstart, getoetst tegen `origin/main` (`588ed93f`).
- **Deel 2 (20:19–20:58 CET op `588ed93f`):** vervolgsessie voor HA-zijbalkthema & Samba-koppeling (kluis-deadlock, dubbele/drievoudige parallelle spraakdelegaties, afgebroken spraaktranscripties, ongevraagde gastmodus-wissel, verzonnen actiebeloftes door de Realtime-spraakmotor en heropenen/resetten van het koppelvak).

> Technische fout- en overdrachtslijst voor reparatie/verificatie (alleen analyse; geen broncodewijzigingen in deze commit). Taakstatus blijft uitsluitend in `development/design/product/execution-workboard-v1.json`. Bevat bewust geen privégesprekken, persoonsnamen, geheimen, tokens of persoonlijke netwerkadressen.

---

## Sessie-overzicht (19:26–19:46 CET, op `900f786b`)

Alle 6 hoofdservices (`eva2-local-core`, `eva2-local-worker`, `eva2-local-gateway`, `eva2-local-owner`, `eva2-local-telegram`, `eva2-appliance-wizard`) bleven gedurende de hele sessie `active (running)` met `NRestarts=0`. Het vastlopen was deze keer **geen service-crash**, maar een keten van fouten rond visuele browser-verificatie, de worker-afrondingspoort (`incomplete_work`), de stage-UI, Live Spraak en de 1-klik update.

| Run | Tijd (UTC) | Status | Tool-calls | Modelresponses | Tokens (input / totaal) | Korte uitkomst |
| --- | --- | --- | ---: | ---: | ---: | --- |
| Run 1 (`33d0d153`) | `18:29:19–18:32:47` | `succeeded` | 27 | 28 | 590.878 / 595.512 | Alle 7 HA storage-dashboards functioneel heringedeeld via `lovelace/config/save` en teruggelezen. |
| Run 2 (`4c6a4d95`) | `18:35:56–18:39:42` | `succeeded` | 28 | 29 | 639.261 / 644.584 | Alle 7 dashboards visueel herontworpen en teruggelezen; kon weergave op scherm/telefoon niet bekijken. |
| Run 3 (`4ea62d7e`) | `18:43:27–18:46:35` | **`failed` (`incomplete_work`)** | 17 | 19 | 429.169 / 432.974 | Keukenscherm opgeslagen en teruggelezen (donker thema, 4 kolommen, 8 badges met temperaturen, 2 camera's met `fit_mode: contain`), maar liep vast op geblokkeerde lokale browser-verificatie → hele run op `failed`. |
| **Totaal** | | | **72** | **76** | **1.659.308 / 1.673.070** | Alle 3 returns eindigden op `offered_not_proven_heard`. |

---

## Statusoverzicht tegen `origin/main` (`588ed93f`)

| # | Bevinding uit live sessie (`900f786b`) | Status op `main` (`588ed93f`) |
| --- | --- | --- |
| 1 | `bestuur_echte_browser` blokkeert gekoppelde lokale Home Assistant-URL → blokkeert visuele verificatie → Run 3 eindigt als `failed` (`incomplete_work`) | **Nog open** (`src/eva/operations/appliance_mcp_gateway.py:3553-3579, 3736, 3752-3765` en `src/eva/bootstrap/delegated_digital_runner.py:780-813, 841-843, 873`) |
| 2 | `apply_appliance_update()` crasht op `NameError: name 'sys' is not defined`; `update-eva.sh` herstart niet alle services | **Nog open** (`src/eva/operations/appliance_setup.py:5848` gebruikt `sys.executable` zonder `import sys`; `deploy/appliance/update-eva.sh:198-215` slaat `eva2-local-telegram.service` en lease-services over) |
| 3a | Stage toonde lopende worker (`admitted` / `call_started`) als *"Niet gelukt"* na ~2,9s | **Opgelost in `588ed93f`** (`src/eva/operations/appliance_setup.py:8508`) |
| 3b | `tsk_bg_*` achtergrondstappen bleven permanent op `"status": "running"` in `task-ledger.json` | **Deels opgelost in `588ed93f`** (`complete_task_step()` sluit nieuwe `tsk_bg_*`), maar 3 nieuwe/resterende fouten in `_fetch_delegated_worker_tasks_cached()` (`LIMIT 80 ASC`, geen `work_id`-filter, `model_attempts` i.p.v. `completed_model_responses`) + bestaande vastgelopen `tsk_bg_*`-entries |
| 4 | Dubbele opslag (`Live Spraak-actie` + `Live Spraak`) én afkapping op 300–320 tekens in `stage-recent-turns.json` | **Nog open** (`src/eva/operations/appliance_setup.py:7391-7397, 7458` + `src/eva/adapters/api/immersive_stage_html.py:1651-1664`) |
| 5 | Afgeronde `private-work-return`-resultaten (`offered_not_proven_heard`) bereiken de actieve Live Spraak-stage niet zichtbaar | **Nog open** (alle 3 runs moesten actief door de eigenaar worden nagevraagd) |
| 6 | Extra lege/overgeslagen modelronde in Core bij inname van Run 3 (25,2s, 3 pogingen, 50.435 input-tokens) | **Nog open** (`eva2-local-core` fase 1 met `requested_action: true` en 432 output-tokens zonder `conversation_action_completion`) |
| 7 | Hoog tokenverbruik (1,67M tokens), herhaalde worker-promptcache-resets naar `0`/`2560`/`3200`, en herhaalde `WILL_DECIDED`-schaduwevaluaties van oude bewegingssignalen | **Nog open** |

---

## 1. Kernoorzaak van het vastlopen in Run 3: browser-veiligheidspoort + `incomplete_work`

### Wat er precies gebeurde (`18:43:27–18:46:35 UTC`)
1. De eigenaar vroeg om een donkere, brede 1080p-indeling van het keukenscherm, herstel van compacte temperatuurknoppen bovenin, volledige weergave van beide camera's en onderzoek naar een `"entity not found"`-melding op één camerakaart.
2. De worker las alle relevante configs, thema's, camera's en temperatuursensoren via Home Assistant (WebSocket + `/api/template`), stelde vast dat beide gebruikte camera-entities in Home Assistant bestaan (`recording`), sloeg de nieuwe 4-koloms donkere configuratie op via `lovelace/config/save` (`18:45:16Z`) en verifieerde die via een aparte `lovelace/config`-lezing (`18:45:21Z`).
3. **Eerste kink (`18:45:45Z`, poging 1 fase 12):** De worker gaf een slotantwoord **zonder eerst `save_work_progress` bij te werken** (de stappen `design` en `check` stonden nog op `working`/`pending` sinds `18:44:40Z`).
4. `src/eva/bootstrap/delegated_digital_runner.py:780-813` weigerde dit slotantwoord en startte een **gedwongen 2e model-hervatting** (`18:45:50–18:46:35Z`, 6 extra fases, ~170k extra input-tokens) om de open stap `check` af te ronden.
5. **Blokkade (`18:46:17Z`):** In poging 2 haalde de worker `internal_url` op uit HA (`/api/config`), zag `bestuur_echte_browser` in de MCP-catalogus en probeerde het keukenscherm te openen (`actie="open_en_lees"`, lokale HA-URL over `http://<ha-local-host>:8123/...`). De MCP-gateway wees dit na 1 ms af:
   > `Browser-veiligheidspoort blokkeerde URL: Alleen publieke https:// URL's zonder inloggegevens zijn toegestaan`
6. De worker noteerde stap `check` eerlijk als `state="blocked"` (`18:46:29Z`). Daarop gooide `delegated_digital_runner.py:780-781` (`_BlockedWorkPlan`) / `841-843` (`_UnfinishedWorkPlan`) een fout die op regel `873` de **gehele opdracht** als `state="failed"`, `error_code="incomplete_work"` afsloot (`WORK_FAILURE_REPORT_SAVED`).
7. **Bijkomend gevolg in `task-ledger.json`:** De geblokkeerde `bestuur_echte_browser`-aanroep maakte `tsk_bg_1796064377292_0878` aan met `"status": "running"`, dat op `900f786b` nooit werd gesloten en als lopende achtergrond-actie bleef hangen.

### Relevante broncode op `588ed93f`
- `src/eva/operations/appliance_mcp_gateway.py:3553-3579` (`_assert_safe_public_https_url`) en `:3736` + `:3752-3765` (`handle_browser_tool` + `is_safe_url` in Playwright-child): blokkeren zonder uitzondering `http://`, `.local`, `.internal`, `.lan` en private LAN-IP's — ook voor de expliciet gekoppelde, door de eigenaar goedgekeurde Home Assistant-instantie.
- `src/eva/operations/appliance_setup.py:3586, 8859` en `src/eva/bootstrap/camera_photo_runtime.py:457`: instrueren het model wél om `bestuur_echte_browser` in te zetten, zonder te vermelden dat lokale HA-URL's geblokkeerd zijn.
- `src/eva/bootstrap/delegated_digital_runner.py:780-781, 841-843, 873`: elke stap met `state="blocked"` laat de volledige run falen met `incomplete_work`, ook als alle hoofdwijzigingen al zijn opgeslagen en geverifieerd en alleen een optionele visuele schermcontrole niet uitvoerbaar is.

### Fix-richting
1. **Browser-toegang of duidelijke contractgrens:** Óf sta in `bestuur_echte_browser` gecontroleerde, origin-gepinde toegang toe tot uitsluitend de geconfigureerde en geverifieerde Home Assistant-origin uit de kluis (met beveiligde HA-auth, zonder algemene LAN-SSRF te openen), óf vermeld hard in de tool-schema/instructies dat `bestuur_echte_browser` niet bruikbaar is voor lokale `http://`/`.local`-apparaten zodat de worker er niet op stukloopt.
2. **Worker-afronding bij geverifieerd kernresultaat:** Maak onderscheid tussen een geblokkeerd kernonderdeel en een niet-uitvoerbare aanvullende visuele controle (`"Test visueel als dat mogelijk is"`), zodat het model die stap als `done` (met eerlijke beperking) of `skipped` kan sluiten i.p.v. een voltooide opdracht op `failed / incomplete_work` te zetten.

---

## 2. Web-updateknop (`apply_appliance_update`) crasht nog steeds op `NameError: sys`

### Waargenomen & geverifieerd op `588ed93f`
- In `src/eva/operations/appliance_setup.py:5848` roept `apply_appliance_update()` `sys.executable` aan om de MCP-gateway-catalogus te regenereren, maar `import sys` **ontbreekt nog steeds** in het gehele bestand (`src/eva/operations/appliance_setup.py:1-60`).
- Hierdoor gooit de web-updateknop een `NameError: name 'sys' is not defined` vóórdat regel `5865` (`_ensure_runtime_contracts_synced()`), de service-herstarts (`5866–5872`) en de geplande herstart van `eva2-appliance-wizard.service` (`5884`) ooit worden bereikt.
- In `deploy/appliance/update-eva.sh:198-215` (en `appliance_setup.py:5866-5872`) worden `eva2-local-telegram.service` en eventuele lease-services (`eva2-local-*-lease.service`) nog niet mee-herstart.

### Fix-richting
1. Voeg `import sys` toe aan `src/eva/operations/appliance_setup.py` (en voeg een regressietest toe op het niet-`dry_run` pad rond `sys.executable`).
2. Herstart in `deploy/appliance/update-eva.sh` en `apply_appliance_update()` ook `eva2-local-telegram.service` (indien actief/enabled) en eventuele actieve lease-services.

---

## 3. Stage-takenoverzicht: opgeloste statusfout (`900f786b`) én 4 open bugs in `588ed93f`

### Wat er misging op `900f786b` (19:30 CET)
- Tijdens Run 1 zag de eigenaar in het overzicht een uitroepteken *"Niet gelukt"* na ~2,9 seconden terwijl Run 1 in werkelijkheid nog bezig was (`state="call_started"`). Oorzaak: `_fetch_delegated_worker_tasks_cached()` op `900f786b` herkende alleen `{"queued", "claimed", "running"}` als actief; `"admitted"` en `"call_started"` vielen terug op `"failed"`. **Dit is opgelost in `588ed93f` (`appliance_setup.py:8508`).**
- Losse `tsk_bg_*`-stappen in `task-ledger.json` werden op `900f786b` nooit afgesloten en bleven op `"status": "running"` staan tot ze >5 min later door een nieuwe taak op `"failed"` werden gezet. **`588ed93f` sluit nieuwe `tsk_bg_*`-entries direct in `complete_task_step()` (`appliance_mcp_gateway.py:1463-1469`).**

### Wat nog openstaat in `588ed93f`
1. **Query knipt recente worker-stappen af (`src/eva/operations/appliance_setup.py:8493-8502`):**
   ```sql
   WHERE occurred_at >= :min_t
   AND (event_type LIKE 'CONVERSATION_MODEL_%' OR event_type LIKE '%WORK%' OR event_type LIKE '%ACTION%')
   ORDER BY occurred_at ASC LIMIT 80
   ```
   `:min_t` is `min(created_at)` van de 8 laatste runs (kan uren terug liggen). Met `ORDER BY occurred_at ASC LIMIT 80` worden uitsluitend de 80 **oudste** events opgehaald; bij drukke runs (~60–90 events per run) ontbreken alle events van de actuele/nieuwste run volledig.
2. **Geen koppeling op `work_id` / `thread_id` (`appliance_setup.py:8555-8586`):** Events worden alleen op tijdvak (`c_at <= occ <= end_win`) gematcht, waardoor gelijktijdige `CONVERSATION_MODEL_*`-events van Core-chatbeurten onterecht als denkstappen op de worker-kaart belanden.
3. **Verkeerde veldnaam voor modelstappen (`appliance_setup.py:8533`):** Leest `usage_p.get("model_attempts")`, terwijl `DelegatedWorkUsage/v1` het veld `completed_model_responses` gebruikt → `model_att_cnt` blijft `0`.
4. **Oude vastgelopen `tsk_bg_*`-entries in `task-ledger.json`:** Een voorafgaand aan `588ed93f` achtergebleven `tsk_bg_*` zonder `updated_epoch_ms` blijft bij lezen nog maximaal 15 min op `"running"` staan (`appliance_mcp_gateway.py:1312-1318`).

### Fix-richting
- Haal in `_fetch_delegated_worker_tasks_cached()` events per `work_id` (of met `ORDER BY occurred_at DESC LIMIT ...` + filter op `thread_id`/`work_id`/`background-accounting`) op, en lees `completed_model_responses` (met fallback op `model_attempts`).

---

## 4. Live Spraak: dubbele beurtopslag en tekstafkapping in `stage-recent-turns.json`

### Waargenomen in `stage-recent-turns.json` (19:31–19:44 CET)
- Elke gedelegeerde spraakbeurt verscheen **twee keer** vlak na elkaar (10–17s ertussen):
  1. Eerst via `_execute_codex_voice_delegation()` (`src/eva/operations/appliance_setup.py:7391-7397`) onder `"channel": "Live Spraak-actie"` (`user_text[:300]`, `eva_reply[:420]`).
  2. Daarna via `syncSpokenTurnMemory()` in de browser (`src/eva/adapters/api/immersive_stage_html.py:1651-1664`) onder `"channel": "Live Spraak"` (`user_text[:320]`).
- De langere spraakopdracht voor Run 3 werd na 300 tekens (`Live Spraak-actie`) en 320 tekens (`Live Spraak`) midden in een zin afgekapt, waardoor het hele tweede deel (camera's, `"entity not found"`, temperatuurknoppen) ontbrak in `stage-recent-turns.json`.

### Fix-richting
- Dedupliceer `record_stage_recent_turn()` wanneer dezelfde genormaliseerde `user_text` binnen ~30s al onder `Live Spraak-actie` is opgeslagen (of werk de bestaande entry bij met de definitief uitgesproken tekst i.p.v. een tweede rij toe te voegen).
- Verruim de opslaglimiet voor `user_text` (bijv. 900–1200 tekens, gelijk aan de Core-invoer op regel `7387`), zodat vervolgbeurten geen halve opdrachten zien.

---

## 5. Teruglevering van afgerond achtergrondwerk (`offered_not_proven_heard`)

- Alle drie de runs schreven netjes `PRIVATE_WORK_RETURN_CLAIMED` → `PRIVATE_WORK_RETURN_ACKNOWLEDGED` met `disposition: "offered_not_proven_heard"` (`18:32:48Z`, `18:39:44Z`, `18:46:36Z`).
- Geen van deze drie eindmeldingen (inclusief het fout-/deelrapport van Run 3) verscheen terug in `stage-recent-turns.json` als door Eva uitgesproken/afgeleverde terugmelding; bij Run 1 moest de eigenaar zelf navragen of het gelukt was.
- **Actiepunt:** Controleer de koppeling tussen `private-work-return` en de actieve Live Spraak-sessie / stage-broadcast, zodat afgeronde (en mislukte) worker-opdrachten daadwerkelijk aan de gebruiker op de open stage worden gemeld en niet stil blijven hangen.

---

## 6. Extra modelronde zonder tool-afronding in `eva2-local-core` (Run 3-inname)

- Bij de gebruikersvraag voor Run 3 (`18:43:27–18:43:52Z`, totale duur 25,2s, 50.435 input-tokens) doorliep `eva2-local-core` (`gpt-6-sol`) 3 fases:
  - **Fase 0** (`18:43:34Z`, 6,6s, 15.815 input, 88 output): `get_delegated_work` → `status: verified`.
  - **Fase 1** (`18:43:45Z`, 11,4s, 17.052 input, 432 output, `requested_action: true`): **geen** `conversation_action_completion` gelogd; `receipt_count` bleef `1`.
  - **Fase 2** (`18:43:52Z`, 6,8s, 17.568 input, 257 output): `start_digital_work` → `status: verified`.
- **Actiepunt:** Log expliciet waarom een `requested_action: true`-uitvoer in Core wordt afgewezen of overgeslagen (bijv. ongeldige argumenten of geweigerde actie) en beperk onnodige 11s-herpogingen.

---

## 7. Tokenverbruik (1,67M), instabiele worker-promptcache en herhaalde `WILL_DECIDED`-schaduwevaluaties

### 7a. Promptcache valt midden in worker-runs terug naar `0` / `2560` / `3200`
- De 3 dashboardruns verbruikten samen **1.673.070 tokens** (1.659.308 input).
- Uit `eva_model_transport` van `eva2-local-worker` blijkt dat `cached_input_tokens` wel oploopt (tot 19.968–20.608 tokens), maar herhaaldelijk scherp terugvalt binnen dezelfde run:
  - Run 1: fase 3 (`0`), fase 4 (`0`), fase 12 (`0`), fase 27 (`3200` i.p.v. `19968`).
  - Run 2: fase 12 (`3200`, direct na `save_work_progress`), fase 18 (`0`), fase 28 (`3200`, direct na `save_work_progress`).
  - Run 3: fase 1 (`0`), fase 8 (`2560`, direct na `save_work_progress`), fase 9 (`0`), fase 12 (`2560`), poging 2 fase 5 (`2560`, direct na `save_work_progress`).
- **Vermoedelijke oorzaak & fix-richting:** Telkens na `save_work_progress` verandert een blok in het vroege promptprefix, waardoor de volledige OpenAI-promptcache daarachter invalideert. Plaats bijgewerkte voortgangsstatus achter het stabiele conversatie-/toolprefix (als nieuwste bericht i.p.v. mutatie in het systeem-/taakprefix).

### 7b. Herhaalde schaduw-evaluaties van oude bewegingssignalen (`WILL_DECIDED`)
- Tussen `18:21Z` en `19:12Z` draaiden 6 `WILL_DECIDED`-evaluaties op `gpt-6.2-astra` in `shadow_mode: true` (51.595 input-tokens totaal, alle 6 `disposition: "silence"`).
- Drie daarvan (`18:21:55Z`, `18:57:36Z`, `19:07:45Z`) volgden direct op `WILL_EVALUATION_RECLAIMED` en herbeoordeelden steeds opnieuw historische bewegings-/persoonsdetecties van **gisteravond** op een buitencamera.
- **Fix-richting:** Voorkom dat verouderde `home-assistant:history:*`-evaluaties na een reclaim/herstart telkens opnieuw `gpt-6.2-astra` aanroepen wanneer de gebeurtenissen al verlopen zijn.

---

## 8. Inhoudelijke noot: keukenscherm (`entity not found`)

- In Run 2 schreef de worker op de twee `picture-entity`-kaarten zowel `entity` als `camera_image` (beide bestaande camera-entities met status `recording` in HA) en `aspect_ratio: "16:9"`.
- In Run 3 verving de worker dit door `fit_mode: "contain"`, `grid_options: {"columns": 12, "rows": "auto"}`, 4 kolommen (`max_columns: 4`), een donker thema en 8 temperatuur-/aanwezigheidsbadges bovenin.
- Omdat `bestuur_echte_browser` geblokkeerd was op de lokale HA-URL (bevinding 1), kon Eva niet visueel verifiëren of een frontend-cache of kaartoptie op het fysieke keukenscherm de `"entity not found"`-melding veroorzaakte.

---

# Deel 2 — Live sessie 20:19–20:58 CET (op `588ed93f`): Samba/kluis-deadlock, parallelle spraakdelegaties & herhaalgedrag

In deze vervolgsessie op de bijgewerkte versie (`588ed93f`) vroeg de eigenaar Eva om ook de vaste zijbalk van Home Assistant dezelfde donkere stijl te geven als het keukenscherm. Omdat de zijbalk via het HA YAML-themabestand (`/config/themes/`) loopt, probeerde Eva via Samba toegang te krijgen tot `/config`. Alle services bleven stabiel draaien, maar **6 concrete fouten in `588ed93f`** zorgden ervoor dat Eva ~20 minuten lang vastliep in herhaald weigeren/drammen en **~2,08 miljoen tokens** verbruikte (1.830.609 input-tokens over 29 Core-beurten + 253.401 tokens over 2 worker-runs).

## Statusoverzicht Deel 2 (`588ed93f`)

| # | Bevinding uit vervolgsessie (`588ed93f`) | Locatie in code |
| --- | --- | --- |
| 9 | **Kluis/Samba-deadlock:** `request_owner_connection` laat een `smb://`-koppeling opslaan als `service_kind="rest_api"`, waarna `use_vault_service` die altijd afwijst op HTTP-validatie en engineering-scripts niet bij de opgeslagen inlog mogen | `src/eva/operations/appliance_mcp_gateway.py:1690-1755, 1810-1813, 2590-2629` + `src/eva/operations/appliance_setup.py:3575-3588` |
| 10 | **1 gesproken zin triggert 2× tot 3× parallelle Core-beurten & dubbele worker-runs** (race condition tussen WebRTC-delegatie, partiële transcript-updates en frontend-fallback) | `src/eva/adapters/api/immersive_stage_html.py:2069-2087, 2184-2198` + `src/eva/operations/appliance_setup.py:7380-7410` |
| 11 | **Afgebroken spraaktranscripties aan het begin van zinnen** bij doorgifte aan Core (`INGRESS_COMMITTED`) | WebRTC / Live Spraak delegatiepad (`immersive_stage_html.py` / `appliance_realtime_voice.py`) |
| 12 | **Ongevraagde schakeling van `Gastvrije Modus / Privémode`** midden in een technisch gesprek (`19:44:51Z`) | `src/eva/operations/appliance_realtime_voice.py:1780-1783` / `src/eva/application/living_onboarding.py:210-217` |
| 13 | **Herhaal-/dramgedrag door conflicterende systeemregels + dubbele spraaklaag** (17 Python-scripts in 25 min, 10+ herhaalde beurten op dezelfde blokkade, Realtime-spraak blijft ongevraagd *"Als je wilt kan ik..."* toevoegen) | `src/eva/operations/appliance_setup.py:3567-3588` + Realtime-spraakprompt |
| 14 | **Zwakke Core-promptcaching (`~20–25%` hitrate) en nieuw `incomplete_work` op dubbele worker-run** | `eva2-local-core` (`cached_input_tokens: 4736/4864` bij `18k–24k` input, soms `0` na `conversation_initial_memory_timing`) |

---

## 9. Kluis/Samba-deadlock (`ha_samba_share` opgeslagen als `rest_api` met `smb://`)

### Wat er precies gebeurde (`20:28–20:50 CET`)
1. Eva adviseerde de eigenaar om de Home Assistant Samba-share add-on aan te zetten en opende via `request_owner_connection` het beveiligde koppelvak (`Home Assistant Samba Share koppelen`).
2. Omdat `save_service_connection()` (`src/eva/operations/appliance_mcp_gateway.py:1690-1699`) **geen** `smb`/`samba` of `sftp`/`ssh` als `service_kind` kent (alleen `unifi_network`, `unifi_protect`, `calendar`, `email`, `rest_api`, `openai_realtime`, `gemini_live`), werd de Samba-inlog opgeslagen als `service_kind: "rest_api"` met `base_url: "smb://<ha-local-ip>"`.
3. Bij het opslaan faalde de verplichte probe (`appliance_mcp_gateway.py:1744-1747` → `_http_request()` op regel `1812`: `ValueError("Ongeldig HTTP/HTTPS-doeladres")`), maar het onbruikbare `rest_api`/`smb://`-record bleef wel met `verified: false` in `vault-services.json` staan.
4. Eva installeerde daarna zelfstandig `smbclient 4.19.5` lokaal in haar engineering-werkmap (`20:35`) en zag na HA-herstart de `config`-share (`20:43`, anonieme lijsttest werkte; openen van `config` gaf `NT_STATUS_ACCESS_DENIED` zonder inlog).
5. **De klem:**
   - `use_vault_service("ha_samba_share", "request")` weigert `smb://...` altijd op regel `1812` (`Ongeldig HTTP/HTTPS-doeladres`).
   - `voer_systeem_en_engineering_uit` (waar haar `smbclient` staat) heeft vanwege de kluisgrens geen toegang tot `credential-vault.enc.json`.
   - `build_and_run_capability` biedt alleen `ctx.http_json(...)` en geen `ctx.smb(...)` / `ctx.sftp(...)`.
6. Ondertussen belooft de systeemregel in `src/eva/operations/appliance_setup.py:3576-3578` letterlijk *"Voor UniFi Netwerk, UniFi Protect, agenda, e-mail **of elk ander systeem**: gebruik `use_vault_service` of open het beveiligde koppelvak met `request_owner_connection`"* en verbiedt regel `3585` *"Zeg NOOIT 'dat kan ik niet'"*.
7. Gevolg: tussen `20:43` en `20:58` draaide Eva bij **elke** vervolgopmerking van de eigenaar opnieuw zinloze controlescripts (`check_samba_now.py`, `verify_samba_config_access.py`, `check_samba_access_routes.py`, `locate_samba_vault_bridge.py`, `check_samba_credential_route.py`, `verify_samba_credential_boundary.py`, `verify_samba_access_final.py`, `inspect_samba_route.py`, `samba_html_discovery.py`, `inspect_samba_routes_safe.py`, `inspect_samba_routes.py`) en herhaalde 10+ keer dezelfde weigering over het niet kunnen kopiëren van gebruikersnaam/wachtwoord. Toen de eigenaar het koppelvak "een HTML-bestand" noemde, ging Eva om `20:50` zelfs in haar werkmap zoeken naar `.html`-bestanden (`samba_html_discovery.py`).
8. **Heropenen & leegschieten van het koppelvak (`19:56:11Z`–`19:57:59Z`):** Toen de eigenaar vroeg of Eva het formulier zelf kon openen, riep Eva `request_owner_connection` opnieuw aan voor exact dezelfde niet-ondersteunde `smb://`-koppeling, waardoor de eigenaar de inlog opnieuw invulde. Doordat de server-side probe op `smb://...` faalt (`Ongeldig HTTP/HTTPS-doeladres`) en stage-refreshes het koppelvak resetten, leek het formulier op het scherm de invoer weer weg te gooien.

### Fix-richting
1. **Voeg echte `smb` (en/of `sftp`) kluisoperaties toe in `appliance_mcp_gateway.py`**, zodat `use_vault_service` binnen de kluisgrens veilig `list`, `read_file` en `write_file` (bijv. via `smbclient` met tijdelijk auth-file op `0600` in een private temp-map of `smbprotocol`) kan uitvoeren met de kluis-inlog, **zonder** dat wachtwoorden de chat in hoeven.
2. **Valideer URL-schema tegen `service_kind` vóór opslaan** in `request_owner_connection` / `save_service_connection`: accepteer geen `smb://` onder `service_kind="rest_api"` als er geen werkende backend voor is, heropen geen koppelvak voor een bewezen niet-ondersteund protocol, en behoud gebruikersinvoer / toon een duidelijke foutmelding in het formulier zonder het stilzwijgend te wissen bij een `refreshStage()`.
3. **Verwijder tegenstrijdige absolute verboden** in `appliance_setup.py:3575-3588` wanneer een protocol echt niet in de gateway is gebouwd: bij een bewezen technische blokkade moet Eva één keer helder en kort melden wat ontbreekt en **niet** op elke vervolgreactie opnieuw 1–5 identieke scripts draaien.

---

## 10. 1 gesproken zin triggert 2× tot 3× parallelle Core-beurten & dubbele worker-runs

### Waargenomen in `eva_core.operational_events` en `eva_core.delegated_work_runs` (`588ed93f`)
Dit trad **drie keer** op binnen 31 minuten:
1. **`19:19:48Z` én `19:19:54Z` (6s ertussen):** exact dezelfde gebruikersuiting werd 2× als `INGRESS_COMMITTED` verwerkt (17.110 + 54.634 input-tokens) en startte **twee parallelle worker-runs** voor dezelfde vraag:
   - `work:eva-chat:6675d8ca-b242-5052-89ee-265db9b95446` (`19:19:48–19:21:15Z`, 166.798 tokens, 9 tools) → eindigde op **`failed` (`incomplete_work`)**.
   - `work:eva-chat:ca4d4886-8717-5141-9c1a-bc044c2d2b12` (`19:19:54–19:21:49Z`, 86.603 tokens, 5 tools) → eindigde op `succeeded`.
2. **`19:22:18Z` én `19:22:37Z` (19s ertussen):** exact dezelfde gebruikersvraag werd 2× door Core beantwoord (36.652 + 18.072 input-tokens).
3. **`19:50:13Z`, `19:50:16Z` én `19:50:18Z` (3s en 2s ertussen):** één gesproken zin triggerde **drie parallelle Core-aanroepen** (30.722 + 62.235 + 53.909 = **146.866 input-tokens** voor één uiting), waarbij de eerste het transcript zonder de laatste twee woorden kreeg en de 2e/3e mét die woorden, wat leidde tot 5 door elkaar lopende Python-scripts en 3 verschillende, tegenstrijdige antwoorden.
4. **`19:57:34Z` én `19:57:39Z` (5s ertussen):** opnieuw werd één uitspraak in twee overlappende delen tegelijk naar Core gestuurd (56.748 + 79.482 = 136.230 input-tokens), wat twee gelijktijdige `ha_samba_share`-tests en twee identieke controlescripts opleverde.

### Oorzaak & fix-richting
- In `src/eva/adapters/api/immersive_stage_html.py:2069-2087` (`delegationWatchdog`) en `:2184-2198` (`UNBACKED_PROMISE_RE`) stuurt de browser een eigen `POST /internal/v1/appliance/living/turn` terwijl de Realtime-spraakmotor zelf ook (soms meerdere keren op een bijgewerkte deeltranscriptie) `_execute_codex_voice_delegation()` aanroept (`appliance_setup.py:7380-7410`).
- **Fix:**
  1. Voeg een in-flight deduplicatie / idempotency-lock (per `conversation_id` + genormaliseerde prefix/overlap binnen bijv. 10–15s) toe in `handle_living_turn()` / `_execute_codex_voice_delegation()`, zodat dezelfde gesproken uiting nooit 2× of 3× parallel door Core of de worker wordt uitgevoerd.
  2. Zorg in `immersive_stage_html.py` dat `UNBACKED_PROMISE_RE` en `delegationWatchdog` geen extra `/living/turn` afvuren wanneer er al een actieve delegatie of recente Core-beurt (`< 15s`) loopt voor die uiting.

---

## 11. Afgebroken spraaktranscripties aan het begin van zinnen

### Waargenomen in `INGRESS_COMMITTED` (`588ed93f`)
Meerdere gesproken zinnen kwamen zonder het begin aan bij Core (terwijl de latere `Live Spraak`-opslag soms wel de volledige zin bevatte):
- `19:34:55Z`: begin van de zin weggevallen.
- `19:45:00Z`: volledige eerste zin (*"...privémode aan hoefde te zetten"*) midden in een woord afgesneden (`"aan hoefde te zetten. ..."`).
- `19:47:38Z`: eerste vraagwoord weggevallen (stond wél in de latere `Live Spraak`-transcriptie om `19:48:22Z`).

### Fix-richting
- Wacht vóór delegatie op het definitieve `input_audio_transcription.completed`-event (of combineer het volledige buffer-transcript van de huidige spreekbeurt) voordat de tekst naar `_execute_codex_voice_delegation()` wordt gestuurd.

---

## 12. Ongevraagde schakeling van `Gastvrije Modus / Privémode` (`19:44:51Z`)

- Midden in het Samba-gesprek (direct na een kort *"Dat hoeft niet"* van de eigenaar op `19:44:41Z`) registreerde `/var/lib/eva2-appliance/living-undo.json` om `19:44:51Z` plotseling:
  - `change_id: "chg_d84b39c3205e"`, `label: "Gastvrije Modus uitgeschakeld"`, `guest_mode_active: false`.
- De eigenaar had niet om privé-/gastmodus gevraagd, waardoor er direct verwarring ontstond in het gesprek.
- **Fix-richting:** Scherp de activatievoorwaarden voor `zet_visite_modus` (`src/eva/operations/appliance_realtime_voice.py:1780-1783`) en `guest_mode_on`/`guest_mode_off` (`src/eva/application/living_onboarding.py:210-217`) aan zodat dit uitsluitend triggert bij een expliciete verwijzing naar visite/gasten/privémodus.

---

## 13. Realtime-spraaklaag verzint eigen actiebeloftes en ongevraagde toestemmingsvragen achter Core-antwoorden

- **Ongevraagde toestemmingsvragen:** Zelfs wanneer `eva2-local-core` (`Live Spraak-actie`) een kort, feitelijk antwoord gaf zónder nieuwe vraag (bijv. `19:45:24Z` en `19:47:55Z`), voegde de Realtime-spraakmotor (`Live Spraak`, `19:45:41Z` en `19:48:22Z`) er zelf weer eigen aanbiedingen aan toe (*"Als je wilt, kan ik..."*).
- **Gehallucineerde actiebelofte die Core tegensprak (`19:51:01Z` & `19:55:03Z`):** Nadat Core op `19:50:38Z` eerlijk had gemeld dat de gegevens niet waren gekopieerd en niets opnieuw nodig was, plakte de Realtime-spraaklaag er zelfstandig achteraan dat zij *nu* het HTML-formulier zou openen, de velden naar de Samba-client zou kopiëren en de `config`-map zou openen — gevolgd door een losse melding om `19:55:03Z` dat ze dat formulier niet had gevonden (zonder bijbehorende gebruikersuiting of Core-taak).
- **Fix-richting:** Instrueer de Realtime-spraaklaag hard om bij het terugkoppelen van een `Live Spraak-actie`-resultaat uitsluitend de feitelijke Core-uitkomst beknopt over te brengen — **zonder** zelf nieuwe vervolgacties aan te kondigen, stappen te verzinnen of extra toestemmingsvragen toe te voegen die niet in het Core-antwoord staan.

---

## 14. Zwakke Core-promptcaching & hoog tokenverbruik (~2,08M tokens in 31 min)

- Over 29 Core-beurten (`19:19:48Z–19:50:18Z`) verstuurde `eva2-local-core` **1.830.609 input-tokens** (gemiddeld ~63k per beurt bij meerdere toolstappen, met uitschieters tot 217.946 input-tokens voor één beurt om `19:34:55Z`).
- In de `eva_model_transport`-logs van `eva2-local-core` bleef `cached_input_tokens` op vrijwel elke beurt hangen op slechts **4.736 of 4.864** tokens bij een totale invoer van **18.000–24.000** tokens (~20–25% cache-hitrate), en zakte op `20:47:55` zelfs naar **`0`** direct na een tussentijdse `conversation_initial_memory_timing`.
- **Fix-richting:** Controleer welk dynamisch blok rond token ~4.800 in het Core-promptprefix per beurt verandert (bijv. tijdstempels, recente stage-beurten of dynamische statusregels) en verplaats dat achter de stabiele systeem-/tooldefinities zodat promptcaching 70–90% van Core's input dekt.

---

## 15. Eigenaarinstructie (30 nov 2026): volledige shell- en omgevingscontrole + echte AIDE²-uitvoering

### Huidige beperking op `588ed93f`
- In `src/eva/operations/appliance_mcp_gateway.py:4747-4787` (`voer_systeem_en_engineering_uit`, `actie="draai_systeem_commando"`) zit een harde allowlist van slechts 26 programma's (`python3`, `pip`, `git`, `curl`, `esptool`, `esphome`, enz.). Programma's als `bash`, `sh`, `sudo`, `apt`, `smbclient`, `ssh`, `scp`, `rsync` en systeembeheercommando's worden direct geweigerd.
- Daardoor moest Eva in de sessie van 30 november omslachtige Python-omwegen bouwen (6 losse scripts om `smbclient` handmatig lokaal uit te pakken) en kon zij daarna alsnog geen geauthenticeerde Samba- of omgevingsacties uitvoeren.

### Expliciete eigenaarwens voor implementatie
De eigenaar heeft op 30 november 2026 expliciet aangegeven dat Eva **volledige controle moet hebben over de eigen draaiomgeving (WSL/appliance)**:
1. **Volledige shell-toegang inclusief `sudo` in haar eigen omgeving:** Eva moet een echte shell (`bash`) en `sudo`-opdrachten kunnen gebruiken om zelfstandig software/pakketten/CLI-tools te **installeren en verwijderen** (`apt`, `pip`, systeemtools), services/bestanden te beheren, te programmeren, te testen en lokale tools (`smbclient`, `ssh`, `rsync`, buildtools, enz.) uit te voeren. Houd daarbij rekening met passende sudoers-inrichting in de appliance-installer (`deploy/appliance/firstboot-install-eva.sh` / `update-eva.sh`).
2. **Werkende kluis-koppeling voor niet-HTTP-tools:** Door de eigenaar in de kluis opgeslagen inloggegevens (zoals Samba/SSH/lokale diensten) moeten daadwerkelijk bruikbaar zijn vanuit Eva's tools (bijv. via veilige injectie in `use_vault_service` / `smb`/`ssh`-operaties of gecontroleerde credential-bindings in de engineering-/shell-runner, zonder geheimen in Git of publieke logs te lekken).
3. **Echte AIDE²-doorvoering:** Zorg dat AIDE²-aanpassingen niet blijven steken op alleen lezen/analyseren, maar via Eva's eigen ontwikkel- en shellomgeving daadwerkelijk gebouwd, getest (met bestaande AST/pytest/rollback-vangnetten) en toegepast kunnen worden.
