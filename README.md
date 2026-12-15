# Eva2 — Belichaamde, Privacy-Eerste Open-Source AI voor Thuis, Gezin & Dagelijks Werk

**Eva2** is een zelfgehost, meerpersoons AI-platform dat verder gaat dan een losse chat- of CLI-agent. Waar klassieke open-source agents ontworpen zijn als één tekstbot voor één individuele gebruiker, combineert Eva2 **echte tweerichtingsspraak, een interactieve 3D Stage, een scherm-onafhankelijk Gezins- & Wandbord (`/wand`), Telegram (`aiogram` v3) en een eigen live e-mailinbox (`AgentMail`)** met **strikte meerpersoons-privacy, een pre-LLM AES-256-GCM kluis (`/kluis`), ultrasnelle Rust edge-bewakers (`2 MB` RAM) en een formeel in Lean 4 bewezen beleidskern**.

Eva2 draait op eigen beheer (Windows 10/11 via een 1-klik WSL2-installer, Linux of Docker), werkt met **elk type scherm** (telefoon, laptop, willekeurige tablet/monitor of helemaal zonder scherm), laat je in de Instellingen vrij kiezen uit **15+ cloud- én lokale AI-providers (waaronder Ollama)**, en koppelt modulair met externe systemen via het **Model Context Protocol (FastMCP)**.

---

## Waarin onderscheidt Eva2 zich? (Vergelijking met Hermes Agent & OpenClaw)

Open-source agent-frameworks zoals **Hermes Agent (`NousResearch/hermes-agent`)** en **OpenClaw** zijn sterke single-user CLI- en chat-agents. Eva2 deelt dezelfde open-source filosofie (zelfgehost, model-onafhankelijk, MCP-tools en zelflerende `SKILL.md`-vaardigheden), maar lost zes fundamentele beperkingen van tekst-only single-user agents op:

| Dimensie | Hermes Agent (`NousResearch`) | OpenClaw | **Eva2** |
| :--- | :--- | :--- | :--- |
| **Meerpersoons & Gezinsprivacy** | ❌ 1 gebruiker, 1 plat geheugen (`MEMORY.md`) | ❌ 1 gebruiker per agent-instantie | ✅ **Gescheiden rollen & `MemoryAudience`** (`eigenaar`, `gezinslid`, `huishouden`, `gast`), 1-scan cryptografische QR-uitnodiging (`/welkom/{token}`), bronherkomst + 1-klik **vergeet/corrigeer-recht** en actief **visite-schild (`guest_mode`)** |
| **Eigen Beeld, Wandscherm & Live Spraak** | ❌ Geen eigen scherm of realtime spraak-UI (leunt op externe chat-apps) | ⚠️ Web-control UI + externe chat-apps, geen wandscherm/avatar | ✅ **Eva Pocket PWA (`/`), 3D Stage, aanpasbaar Gezinsbord (`/wand`) voor élk tablet/scherm**, wake-word (`"Hey Eva"`), full-duplex WebRTC-spraak & lokale Wyoming/satelliet-speakers |
| **Geheimen & Wachtwoordbeveiliging** | ⚠️ API-keys in `.env` / `~/.hermes/config.yaml` | ⚠️ Lokale config / host-credentials | ✅ **Pre-LLM AES-256-GCM Kluis (`/kluis`)** — wachtwoorden voor gekoppelde diensten (SSH, SMB, IMAP/SMTP, API's) blijven versleuteld **buiten het taalmodel om** |
| **Formele Veiligheids- & Kostengrenzen** | ❌ Python runtime-checks & prompt-instructies | ❌ Runtime-checks zonder formeel bewijs | ✅ **Wiskundig bewezen Lean 4-beleidskern** (`eva-policy-lean`, `0` `sorry`/`axiom`) + **native Rust edge-daemons** (`eva-edge-rs`, `~2 MB` RSS) voor eigenaar-toegang en token-leasing |
| **Idempotente Acties (Geen Dubbele Effecten)** | ⚠️ Tool-retries bij timeout kunnen acties dubbel uitvoeren | ⚠️ Standaard retry-gedrag | ✅ **Cryptografische PostgreSQL Claims & Receipts** — een externe actie wordt vóór uitvoering geclaimd en bij onzekere netwerkstatus nooit blind herhaald |
| **Geheugen & Taalbegrip** | Platte Markdown + FTS sessie-zoekfunctie | Sessie-geheugen + workspace-bestanden | ✅ **PostgreSQL event-journals + open-source Hindsight geheugenbank** op meertalige Nederlandse embeddings (`intfloat/multilingual-e5-small`), droomconsolidatie & `SKILL.md`-procedures |
| **Kanalen Zonder Telefoonnummer-Gedoe** | 20+ chat-connectors (nodig als UI) | WhatsApp / Discord / Slack / Telegram | ✅ **Eigen Web/Mobiele PWA, `/wand`-kiosk, Telegram (`aiogram` v3) én eigen live e-mailadres via `AgentMail`** — direct klaar zonder extra SIM-kaart |
| **Model- & Systeemvrijheid** | ✅ OpenRouter, Claude, OpenAI, lokaal | ✅ Claude, Gemini, OpenAI, Ollama | ✅ **15+ providers in Instellingen** (Claude, Gemini, OpenAI, OpenRouter, Mistral, DeepSeek, Groq én sleutelvrij lokaal via **Ollama / LM Studio**); smart home en schermen zijn **100% optioneel** |

> **Transparante ontwikkelstatus:** Alle bovenstaande onderdelen zitten daadwerkelijk in deze repository en worden bij elke wijziging getoetst door GitHub Actions CI (`pyright`, `ruff`, `pytest`, Rust `cargo test` en Lean 4 `lake build`). Actieve vervolgstappen — zoals 1-klik import van externe community `mcp.json`-servers en `agentskills.io`-pakketten (`#106`), het doorvoeren van de modelkeuze uit Instellingen naar alle achtergrondtaken (`#105`), verdere consolidatie van het setup- en kernvlak (`#100`) en de geünificeerde proactieve `EvaHeartbeat` (`#101`–`#102`) — worden live bijgehouden in **[GitHub Issues](https://github.com/jaapfrank/eva/issues)**.

---

## Kernmogelijkheden van Eva2

1. **Out-of-the-Box Kennismaking in 3 Stappen**
   Na installatie open je Eva in de browser en stel je zonder handmatig configureren van YAML-bestanden of gebruikers-ID's haar **stem en persoonlijkheid**, je **gewenste AI-model** (cloud of lokaal) en optionele koppelingen (zoals Telegram, `AgentMail` of een smart-home-systeem) in.
2. **Meerpersoons Huishouden, Stemherkenning & Visite-Schild**
   Elk gezins- of teamlid krijgt via een eenmalige, tijdgebonden QR-/uitnodigingslink een eigen afgeschermde identiteit. Eva herkent sprekers lokaal aan hun stemprofiel, houdt privégesprekken (`private_person`) strikt gescheiden van gedeelde kamerschermen (`household`), en schermt bij gasten of `guest_mode` automatisch persoonlijke informatie af.
3. **Één Eva op Elk Scherm (óf Zonder Scherm)**
   - **Eva Pocket & 3D Stage (`/`):** Installeerbare mobiele en desktop Progressive Web App voor handsfree praten, chatten en beheer.
   - **Aanpasbaar Gezinsbord (`/wand`):** Responsieve kiosk-weergave (agenda, taken, boodschappen, notities, timers, weer en optionele huisbediening) voor élke iPad, Android-tablet, touchscreen-monitor of wanddisplay — live aanpasbaar via aanraking én met je stem (*"Eva, zet de boodschappenlijst links"*).
   - **Telegram & `AgentMail`:** Volledig asynchroon bereikbaar onderweg via `aiogram` v3 (met strikte allowlist/koppelcode; vreemden kosten `0` tokens) en een eigen `@agentmail.to`-inbox.
4. **Veilige Automatisering, MCP-Plugins & Gecontroleerde Zelfverbetering (`AIDE²`)**
   Eva beschikt over een ingebouwde **FastMCP (`mcp 2.3.0`)** integratiehub voor o.a. web-onderzoek, headless browser-acties, documentverwerking, gezinsbordbeheer en versleutelde `/kluis`-protocollen. Nieuwe of verbeterde code-onderdelen mogen nooit zichzelf ongecontroleerd rechten geven: `AIDE²` vereist geïsoleerde kandidaat-toetsing en automatische healthcheck-verificatie.

---

### Hoe Eva een ontbrekende vaardigheid leert

In een privégesprek en tijdens toegestaan achtergrondwerk kan Eva een terugkerende berekening of gegevensbewerking zelf als tool maken. Ze zoekt eerst op doel en invoervelden. Als een passende tool ontbreekt, schrijft het model een kleine functie. De lokale uitvoerder draait die zonder netwerk, bestanden of toegang tot accounts.

AIDE² vergelijkt een voorstel met de bestaande versie. Voor een nieuwe autonome vaardigheid zijn minstens twee verschillende fictieve invoeren met een exact verwacht antwoord nodig. Eva controleert vervolgens de uitvoering op de actuele invoer en leest de opgeslagen versie terug. Een bekende tegenproef blijft meetellen bij een reparatie. De volgende opdracht gebruikt nieuwe gegevens. Voor toegang tot diensten blijven de bestaande connectoren en hun rechten gelden.

De [praktijkproeven met fictieve gegevens](development/tests/application/test_skill_lifecycle.py) laten zien hoe een verkeerde berekening wordt gecorrigeerd en hoe Eva dezelfde tool na een herstart combineert met een bijgewerkte openbare bron. De proeven sturen de modelkeuzes aan. Ze testen de uitvoering en de controles, en geven geen slaagpercentage voor vrije gesprekken.

## Snelstart & Installatie

### Windows 10 / Windows 11 (1-Klik Installer)
Dubbelklik in de hoofdmap op **`Installeer-Eva-Op-Nieuwe-Laptop.cmd`**. Het script (`deploy/appliance/install-eva-wsl.ps1`) regelt automatisch:
- Inrichten van **WSL2 + Ubuntu 24.04** met `vmIdleTimeout=-1` en `mirrored` thuisnetwerk-bereikbaarheid,
- Installeren van Docker, PostgreSQL, de Hindsight geheugenservice (`multilingual-e5-small`), Python 3.12 en de native Rust edge-services,
- Openen van de lokale onboarding in je browser.

Handige hulpcommando's in de hoofdmap:
- `Update-Eva.cmd` — haalt de nieuwste versie op en draait de live gezondheidscontrole (`check_live_eva_reality.py`),
- `Zoek-Eva.cmd` — vindt direct het actuele adres van Eva op het lokale netwerk,
- `Stop-Eva.cmd` — stopt de achtergrondomgeving netjes.

### Linux (Ubuntu / Debian)
```bash
sudo bash deploy/appliance/firstboot-install-eva.sh
```

---

## De bestaande modelprovider aan Docker koppelen

Zonder provider blijft het installatiescherm beschikbaar, maar meldt Core terecht
dat het nog niet gereed is. Stel voor Hindsight `EVA_COMPOSE_HINDSIGHT_URL` in
op het adres dat vanuit de container bereikbaar is (`127.0.0.1` is de container
zelf). Gebruik voor Core de bestaande, door Eva gepubliceerde Codex-modellease.

De hieronder gekozen **aparte map** bevat alleen de actuele
`EvaModelAccessLease/v1`-projectie `auth.json`. Koppel niet de hele
`.codex`-map of een loginbestand met een refresh token. De map moet de
Core-leesgroep (GID 65532) toegang geven; het leasebestand moet binnen
de container UID 1000, GID 65532 en rechten `0640` hebben. De bestaande
lease-uitgever blijft verantwoordelijk voor geldigheid en rotatie.

```bash
export EVA_COMPOSE_HINDSIGHT_URL='http://<bereikbare-hindsight-host>:8888'
export EVA_COMPOSE_MODEL_LEASE_DIR='/absoluut/pad/naar/eva-model-lease'
docker compose -f compose.yaml -f compose.model.yaml up -d
```

Alleen Core krijgt een leesbare koppeling naar deze map; de Wizard krijgt het
modeltoken niet. Een mapkoppeling laat Core de vernieuwde lease na een atomaire
vervanging zien. De optie koopt geen abonnement of API-credits. Controleer
gereedheid én probeer een echt gesprek: gereedheid controleert de database,
Hindsight en de geldigheid van de lease, niet of het model een antwoord levert.

## Een Docker-update oefenen vóór installatie

Op een Docker-host met Compose v2 en twee vertrouwde, lokaal beschikbare Eva-images:

```bash
python3 development/tools/rehearse_compose_update.py sha256:<huidig-image-id> sha256:<kandidaat-id>
```

Gebruik de volledige image-ID's uit `docker image inspect`. De proef maakt een
apart tijdelijk project zonder hostpoorten, productiedata of providerkoppelingen.
Het start de referentie, beproeft de kandidaat met dezelfde proefdatabase en
herstelt bij een fout de exacte referentie. Bij een gewijzigde schema- of
inrichtingscode weigert deze runtimeproef. Exitcode 0 betekent geslaagde
proef, 1 betekent geweigerde kandidaat met gecontroleerd herstel, 2 betekent
geblokkeerde of niet-verifieerbare proef. Dit voert **geen live update of
productierollback** uit. Ook een geslaagde proef bewijst niets over echte providers.

## Een bestaande Docker-installatie bijwerken met terugval

Voor een gezonde lokale installatie die draait met de standaard `compose.yaml`
(zonder overrides), en twee vertrouwde, al lokaal beschikbare Eva-images:

```bash
python3 development/tools/update_compose_runtime.py --apply <projectnaam> sha256:<huidig-id> sha256:<kandidaat-id>
```

Kies een onderhoudsmoment: Core en daarna Wizard worden zo nodig kort herstart.
Het hulpprogramma weigert een gewijzigde database- of opslaginrichting, een
afwijkende configuratie of een onbetrouwbare uitgangssituatie. Het vervangt geen
database, volumes of installatieservices. Bij een mislukte start of uitblijvende
bevestiging van de imagewissel controleert het waar mogelijk de echte toestand en
herstelt het vorige image. Exitcode `1` betekent dat het herstel is gecontroleerd;
`2` betekent dat de wijziging is geblokkeerd of herstel niet bevestigd is.
Voer tegelijk geen andere Compose-commando's uit. Een harde stop van de computer
of een uitgevallen Docker-daemon is hiermee niet afgedekt. Dit is geen
schema-upgrade, back-up of Windows/WSL-terugval.

## Architectuur in één oogopslag

```mermaid
flowchart TB
    subgraph Kanalen["Gebruikerskanalen (Modulair & Scherm-Onafhankelijk)"]
        PWA["Eva Pocket & 3D Stage (/)<br/>Mobiel & Desktop PWA"]
        Wand["Gezinsbord (/wand)<br/>Elke Tablet / Monitor / Kiosk"]
        Voice["Live Spraak<br/>WebRTC · Wake-Word · Wyoming Satellieten"]
        Remote["Onderweg & Asynchroon<br/>Telegram (aiogram v3) · AgentMail"]
    end

    subgraph Veiligheid["Edge, Identiteit & Formeel Beleid"]
        EdgeRs["eva-edge-rs (Rust · ~2 MB RAM)<br/>Owner Proxy · Credential Lease · Lokale Audio"]
        Lean["eva-policy-lean (Lean 4 Proofs)<br/>Bewezen Budget-, Stilte- & Toestemmingsregels"]
        Vault["Pre-LLM Kluis (/kluis)<br/>AES-256-GCM Credentials buiten het LLM"]
    end

    subgraph Kern["Eva2 Living Core (Python 3.12 · FastAPI · PydanticAI)"]
        Auth["Identiteit, Spreker-herkenning & MemoryAudience<br/>(eigenaar · gezinslid · huishouden · visite-schild)"]
        Conv["Gespreksregie, Duurzame Taken & Aandacht-Beleid"]
        MCP["Embedded FastMCP Hub & Optionele Connectors<br/>(Browser · Agenda · AgentMail · Home Assistant · Meer)"]
        Models["15+ Configureerbare AI-Providers<br/>Claude · Gemini · OpenAI · OpenRouter · Mistral · Groq · Lokaal Ollama"]
    end

    subgraph Opslag["Duurzame Geheugen- & Bewijslaag"]
        PG[("PostgreSQL (SQLAlchemy + Alembic)<br/>Journals · Claims · Cryptografische Receipts · Bronherkomst")]
        Mem[("Hindsight OSS Geheugenengine<br/>NL multilingual-e5-small · Droomconsolidatie")]
    end

    PWA & Wand & Voice & Remote --> Auth
    EdgeRs & Lean --> Auth
    Auth --> Conv
    Conv <--> Models
    Conv <--> MCP
    MCP <--> Vault
    Conv <--> PG
    Conv <--> Mem
```

---

## Technische Stack

| Laag | Technologie |
| :--- | :--- |
| **Core & API** | Python `3.12`, FastAPI `0.162`, Uvicorn `0.54`, Pydantic `2.14`, PydanticAI (`pydantic-ai-slim 2.66`) |
| **Modellen** | Vrij instelbaar: Anthropic Claude, Google Gemini, OpenAI, OpenRouter, xAI Grok, DeepSeek, Mistral, Groq, Cerebras, Together, Perplexity én lokaal **Ollama / LM Studio** |
| **Geheugen & Opslag** | PostgreSQL (`psycopg 3.3`, SQLAlchemy `2.1`, Alembic `1.20`) + open-source **Hindsight** semantische geheugenbank (`intfloat/multilingual-e5-small`) |
| **Tools & Integraties** | Model Context Protocol (`mcp 2.3` FastMCP), `aiogram 3.34` (Telegram), `AgentMail`, Playwright browser-automatisering, optioneel Home Assistant / camera's / lokale netwerkdiensten |
| **Spraak & DSP** | Browser WebRTC (`AudioWorklet` + wake-word), Wyoming-protocol voor satelliet-speakers, lokale stembiometrie & native Rust DSP (`native/eva-native-rs`) |
| **Veiligheid & Formele Kern** | Native Rust edge-services (`native/eva-edge-rs`), formeel geverifieerde **Lean 4**-theorema's (`native/eva-policy-lean`), `cryptography` AES-256-GCM & `PyNaCl` Ed25519-handtekeningen |
| **Kwaliteitsborging (CI)** | GitHub Actions: `ruff`, diff-aware `pyright`, `pytest`, secret- & privacy-scan, `cargo test` (Rust) en `lake build` (Lean 4) |

---

## Documentatie & Ontwikkeling

- **[Architectuur & Veiligheidsgrenzen](development/docs/ARCHITECTUUR.md)** — gelaagdheid, rechten, claims/receipts en gezinsprivacy.
- **[Projectdoel & Visie](development/docs/PROJECTDOEL.md)** — de vier kernuitkomsten en de gebruikerservaring.
- **[Actuele Taken & Roadmap (GitHub Issues)](https://github.com/jaapfrank/eva/issues)** — live ontwikkelbord en prioriteiten.
- **[Bijdragen & Privacyregels](.github/CONTRIBUTING.md)** — richtlijnen voor branches, tests en strikte dataminimalisatie (nul persoonsgegevens of geheimen in Git).
- **[Richtlijnen voor AI- & Code-Agents](AGENTS.md)** — architectuurcontracten en verificatiestappen.
