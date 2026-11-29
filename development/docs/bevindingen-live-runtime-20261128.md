# Live runtime-bevindingen Eva2 appliance (28–29 november 2026)

Overzicht van concrete fouten en observaties uit de live WSL-appliance-installatie op 28 november (`3b8ab819`, uit PostgreSQL `eva_core.operational_events`, `eva_core.delegated_work_runs`, Hindsight en systemd-logs), bijgewerkt op 29 november tegen `origin/main` (`407aed6b`).

> Technische fout- en overdrachtslijst voor reparatie/verificatie. Taakstatus blijft uitsluitend in `development/design/product/execution-workboard-v1.json`. Bevat bewust geen privégesprekken, geheimen, tokens of persoonlijke netwerkgegevens.

---

## Statusoverzicht op `main`

| # | Bevinding van 28 nov (`3b8ab819`) | Status in code op `main` |
| --- | --- | --- |
| 1a | `home_assistant_request(GET /api/camera_proxy/...)` in Living Core faalt met `local_vision_not_configured` | **Opgelost in code** (`src/eva/providers/home_assistant.py`: automatische stateless `HoloStageVisionBridge`-fallback wanneer `EVA_LOCAL_VISION_URL` leeg is) — live verifiëren na update |
| 1b | Gesplitste camera-/gespreksgeschiedenis tussen 3D-stage/fast-path en Living Core | **Aangepakt** in `0132c64f` / `a7da38b5` — live verifiëren |
| 2 | Home Assistant `Hey Eva` (`eva2_voice`) onbereikbaar vanuit HA-speakers | **Code aanwezig** in `a20b8ce4` (`/internal/v1/ha-voice/*` proxy + `mods["voice"]`) — live module activeren & HA `eva2_voice` koppeling verifiëren |
| 3 | Appliance-module `voice` niet bedraad in `apply_installation()` / onzichtbaar voor Eva | **Aangepakt** in `a20b8ce4` / `a7da38b5` — live activeren en hertoetsen |
| 4 | Sterk vertraagde teruglevering van `private-work-return` (15–30 min na afronden worker) | **Opgelost in code** (`src/eva/adapters/api/immersive_stage_html.py`: pollt ook bij achtergrondtab, batch-drain tot 3 resultaten, `visibilitychange`/`online` trigger en eerlijke fouttitel) |
| 5a | `eva2-local-worker` heeft `cached_input_tokens: 0` op elke stap (~512k input tokens voor 3 korte taken) | **Opgelost in code** (`src/eva/bootstrap/delegated_digital_runner.py`: dynamische `budget`/`availability` verplaatst ná het >1024-token statische instructieprefix zodat OpenAI Prompt Caching actief blijft) |
| 5b | 45× `invalid authentication` in HA `system_log` vanaf lokale `Python/3.12 websockets/17.4` client | **Opgelost in code** (`src/eva/adapters/connectors/home_assistant_events.py`: herlaadt gewijzigd `EVA_HOME_ASSISTANT_TOKEN_FILE` of wacht 15 min i.p.v. elke 30s herverbinden) |

---

## 1. Beeldanalyse in Living Core (`local_vision_not_configured`) & gespreksconsistentie

### Waargenomen op 28 nov
- Via de 3D-stage kon Eva één camera (deurbel) beschrijven via `HoloStageVisionBridge` (Codex-lease), maar bij een vervolgvraag in de tekstchat over een andere camera (tuincamera) haalde `eva2-local-core` wel een JPEG op via Home Assistant (`GET /api/camera_proxy/camera.*`, HTTP 200), maar gaf `home_assistant_api.py` `{"error": "local_vision_not_configured"}` terug.
- Vervolgvragen over het eerdere 3D-stage camera-overzicht kon Living Core niet terugvinden in `eva_core.operational_events`.

### Wat nog openstaat op `407aed6b`
- In `src/eva/adapters/connectors/home_assistant_api.py:219-226` blijft `self.vision is None` wanneer `EVA_LOCAL_VISION_URL`, `EVA_LOCAL_VISION_MODEL` en `EVA_LOCAL_VISION_REVISION` niet in `runtime.env` staan (`src/eva/providers/home_assistant.py:193-198`). `apply_installation()` schrijft deze variabelen niet weg.
- **Actiepunt:** Zorg dat camerabeeldanalyse vanuit Living Core óf via de geautoriseerde vision-route (`camera_photo_runtime` / `HoloStageVisionBridge`) loopt, óf dat het model niet eerst naar `/api/camera_proxy/...` met gegarandeerde `local_vision_not_configured`-fout stuurt wanneer die lokale vision-server niet geconfigureerd is.
- **Verificatiepunt:** Controleer live of multi-camera- en cross-channel-context uit `0132c64f` en `a7da38b5` nu ook zichtbaar is bij vervolgvragen in de gewone chat.

---

## 2. Home Assistant `Hey Eva` (`eva2_voice`) & module `voice`

### Waargenomen op 28 nov
- In Home Assistant staan twee Assist-satellites op wake-word `Hey Eva` met primaire assistent `Eva2` (`conversation.eva2` van `eva2_voice`) en secundaire `Eva` (`conversation.home_assistant`, tevens HA-voorkeurspipeline).
- Tests via HA gaven:
  - zonder speaker-context: *"Deze speaker is niet aan Eva gekoppeld."*
  - met speaker-context (`device_id` + `satellite_id`): *"Ik kan Eva momenteel niet bereiken."*
  - via `eva2_voice.ask`: HTTP 500 (REST) / *"Eva kon deze aanvraag niet bevestigen."* (WebSocket).
- Op `3b8ab819` draaide geen LAN-bereikbare `/internal/v1/ha-voice/turns`-route en negeerde `apply_installation()` de `voice`-module.

### Status op `407aed6b` & open actiepunten
- Commit `a20b8ce4` heeft de `voice`-module in `apply_installation()` bedraad (`EVA_HOUSEHOLD_VOICE_POLICY_FILE`, `EVA_HOUSEHOLD_VOICE_TOKEN_FILE`, `EVA_HOUSEHOLD_VOICE_SESSION_ENABLED`) en een LAN-to-Core proxy `/internal/v1/ha-voice/*` toegevoegd in `src/eva/operations/appliance_setup.py:5361-5381`.
- **Nog te verifiëren / afronden:**
  1. Op de live installatie staat `modules.voice.enabled` nog `false` in `appliance-state.json` (niet automatisch omgezet na `update-eva.sh`). Na aanzetten en toepassen in de Wizard controleren of `eva2_voice` in Home Assistant naar de juiste LAN-URL/poort (`:8765` / `:8766`) en het actuele token wijst.
  2. Live end-to-end testen op beide Assist-satellites (en `eva2_voice.ask`) zonder *"Ik kan Eva momenteel niet bereiken"* of HTTP 500.

---

## 3. Vertraagde teruglevering van achtergrondtaken (`private-work-return`)

### Waargenomen op 28 nov
- Alle 3 uitgevoerde `delegated_work_runs` eindigden met `state = failed`, `error_code = incomplete_work` en een opgeslagen `WORK_FAILURE_REPORT_SAVED`:
  - Run 1 werd binnen 1 seconde opgehaald (`PRIVATE_WORK_RETURN_ACKNOWLEDGED`).
  - Run 2 bleef **30 minuten** onopgehaald liggen tot een herstart van `eva2-appliance-wizard.service`.
  - Run 3 bleef **15 minuten** onopgehaald liggen tot dezelfde herstart.

### Actiepunt
- Controleer op `407aed6b` of de stage-/dashboard-UI continu blijft pollen op `private-work-return` (`src/eva/adapters/postgres/private_work_return.py:121-152`) ná een eerste afgeronde of geblokkeerde achtergrondtaak, zodat volgende `WORK_FAILURE_REPORT_SAVED`- of resultaatberichten direct in de chat verschijnen zonder serviceherstart.

---

## 4. Bijkomende technische observaties

1. **Prompt-caching op `eva2-local-worker` (`cached_input_tokens: 0`):**
   - In `eva2-local-core` is prompt-caching actief (`cached_input_tokens: 4480–4736`), maar op `eva2-local-worker` was `cached_input_tokens: 0` bij elke modelstap (3 korte diagnosetaken verbruikten samen ~512k input-tokens: 175k + 194k + 141k).
   - Controleer of `prompt_cache_key`, `session_id` en prefix-stabiliteit in `openai_codex_provider.py` en `pydantic_conversation.py` correct doorwerken voor de worker.
2. **Ongeldige authenticatie-aanvragen in Home Assistant `system_log`:**
   - 45 herhaalde `WARNING`-meldingen voor ongeldige authenticatie op `/api/websocket` en `/api/states` vanaf een lokale client met `Python/3.12 websockets/17.4`. Controleer of een oud proces of achtergebleven service nog met een ongeldig/verlopen HA-token pollt.
