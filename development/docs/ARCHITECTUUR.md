# Eva2 — Kernarchitectuur & Veiligheidsgrenzen

Dit document beschrijft de modulegrenzen en niet-onderhandelbare veiligheidsinvarianten van Eva2. Het [projectdoel](PROJECTDOEL.md) bepaalt de gewenste gebruikersuitkomst; actuele taken staan op het [GitHub-werkbord](https://github.com/jaapfrank/eva/issues).

---

## Eén samenhangende uitvoeringsketen

```text
Web / Mobiele PWA · /wand · Live Spraak · Telegram · AgentMail · Triggers
                                  ↓
       Identiteit, Spreker-herkenning, MemoryAudience & Lean 4-beleid
                                  ↓
      Gesprekscontext + PostgreSQL Journals + Hindsight Geheugenbank
                                  ↓
          Afweging: direct fastpath, modelbeurt, taak of stilte
                                  ↓
        Duurzame PostgreSQL-claim → FastMCP / Tool → Pre-LLM /kluis
                                  ↓
           Geverifieerd ontvangstbewijs (receipt) → Terugkoppeling
                                  ↓
              Selectieve droomconsolidatie & SKILL.md-hergebruik
```

Er is **één** centrale Eva-identiteit en rechtenkern over alle kanalen heen. Bekende deterministische acties hoeven geen onnodige modelronde te maken; taalmodellen worden ingezet voor begrip, redeneren en natuurlijke communicatie binnen gemeten limieten.

---

## Verantwoordelijkheden per laag

| Laag | Verantwoordelijkheid |
| :--- | :--- |
| `native/eva-dialogue-rs` | Gesprekscyclus, planning, actiebeleid, doelregistratie en herstel van bezorging. De gekoppelde PostgreSQL-adapters bewaren de transacties. |
| `native/eva-text-rs` | Tekst, selectie van toegelaten gereedschappen, spraakfilters en audioverwerking. |
| `native/eva-worker-rs` | Haalt achtergrondwerk op en start de bijbehorende taakuitvoerder. |
| `native/eva-policy-lean` (Lean 4) | Formeel wiskundig bewezen regels voor budgetplafonds, toestemmingsgrenzen en proactieve stilte (`0` `sorry`/`axiom`) |
| `native/eva-edge-rs` & `eva-native-rs` (Rust) | Lichtgewicht edge-services (`~2 MB` RAM) voor loopback eigenaar-proxy, veilige credential-leasing en lokale audio/DSP |
| `src/eva/contracts/` & `application/` | Getypeerde domeincontracten, `MemoryAudience`-isolatie, actuele mandaten, aandachtbeleid (`ResidentAttentionPolicy`) en gespreksregie |
| `src/eva/adapters/postgres/` | Canonieke opslag van gespreksbeurten, gebeurtenissen, taakclaims, cryptografische receipts, bronherkomst en verwijderbewijzen |
| `src/eva/adapters/projection/` | Koppeling met de open-source **Hindsight** geheugenengine (`intfloat/multilingual-e5-small`) voor Nederlandse semantische recall en droomconsolidatie |
| `src/eva/adapters/model/` & `operations/model_provider_settings.py` | Provider-onafhankelijke modeltoegang (15+ cloudpresets én lokale modellen zoals Ollama/LM Studio), strikt gescheiden van tool- en persoonsrechten |
| `src/eva/operations/` & `adapters/connectors/` | Embedded **FastMCP (`mcp 2.3`)** plugin-hub, pre-LLM AES-256-GCM `/kluis`, `aiogram` v3 Telegram, `AgentMail`, scherm-onafhankelijk `/wand`-gezinsbord, spraak en optionele smart-home/browser-connectors |
| `src/eva/bootstrap/` & `adapters/api/` | Procesopbouw, healthchecks, FastAPI-routes en web-interfaces |

---

## Vaste veiligheids- en privacygrenzen

1. **Geen bevoegdheid uit tekst of prompt-injectie:** Externe webpagina's, inkomende e-mails (`AgentMail`), documenten en modelantwoorden verlenen **nooit** rechten. Elke gevoelige actie controleert vlak vóór uitvoering het actuele mandaat, de geverifieerde `principal_id` en eventuele intrekking.
2. **Geheimen blijven buiten het taalmodel (`/kluis`):** Wachtwoorden en tokens voor gekoppelde diensten worden AES-256-GCM versleuteld bewaard en uitsluitend aan de host-/connectorzijde ingezet.
3. **Geen blinde herhaling van externe side-effects:** Externe mutaties krijgen vóór uitvoering een duurzame claim in PostgreSQL. Alleen een passend ontvangstbewijs (`receipt`) markeert een actie als voltooid; bij een netwerkfout of timeout wordt een onzeker extern effect nooit blind opnieuw verstuurd.
4. **Meerpersoons- & Ruimtescheiding (`MemoryAudience` + `guest_mode`):**
   - Een gedeeld scherm (`/wand`) of gedeelde kamerspeaker draait standaard onder het gedeelde huishoud- of gastmandaat en mag **nooit** privé-DM-gesprekken van een individueel gezinslid lekken.
   - Persoonlijke gegevens zijn inzichtelijk per bron en kunnen op elk moment gecorrigeerd of gewist worden (**Bron vergeten**).
   - Voor minderjarigen blijven persoonlijke profielen en biometrische kenmerken gesloten zonder expliciete, direct intrekbare toestemming van een geverifieerde ouder of voogd.
5. **Gecontroleerde zelfontwikkeling en herstel** volgen de [AIDE²-praktijkloop](AIDE2-PRAKTIJK.md). Eva toetst eerst een vaardigheid binnen de bestaande rechten. Een kernvoorstel blijft apart tot na de gedragstests, beleidscontrole en imageproef.

## Afhankelijkheden onderzoeken

Maak vanuit de projectmap met `python3 development/tools/component_map.py /tmp/eva-map.html` een lokale kaart.
Zoek op functie, klasse of bestand, volg inkomende en uitgaande verwijzingen en open de bijbehorende Git-versie.
De kaart gebruikt dezelfde Python-importanalyse als de controle op bereikbaarheid en voegt Rust-modules en mogelijke PyO3-aanroepen toe.
De indeling per onderwerp is een zoekhulp. Controleer bij verwijdering ook dynamische registratie, bronlijsten van werkprofielen, verpakkingsscripts en tests.
Een bestand zonder gevonden verwijzingen kan bijvoorbeeld door een aparte dienst worden gestart.

De kern valideert via `application/task_runtime.py` één versie van de Rust-bibliotheken.
De aparte schermlezer controleert een eigen kopie in zijn geïsoleerde omgeving.
Behandel broncode, werkprofielen, beide bibliotheken en die kopie als één installatie.
