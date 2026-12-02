# Eva2 — Projectdoel & Visie

Eva2 is **één herkenbare, vriendelijke, scherpe en zelfstandige digitale huis- en werkgenoot**. Ze kent de mensen met wie ze samenwerkt, leert van echte ervaringen, denkt vooruit en rondt dagelijkse én digitale taken aantoonbaar af — op elk systeem en elk scherm dat de gebruiker kiest.

---

## Vier zichtbare kernuitkomsten

1. **Herkenbare persoonlijkheid & natuurlijke interactie.** Vloeiend contact via spraak, beeld en tekst (Web/Mobiele PWA, elk gewenst wandscherm `/wand`, Telegram en `AgentMail`); eigen humor en oordeel, één consistente identiteit en nooit verzonnen acties of belevenissen.
2. **Meerpersoons geheugen & mensbegrip.** Relevante voorkeuren, afspraken, relaties en eerdere ervaringen per persoon onthouden en op het juiste moment toepassen. Elke gebruiker kan eigen bronnen inzien, corrigeren en direct laten vergeten, terwijl privézaken strikt afgeschermd blijven op gedeelde schermen of bij bezoek (`guest_mode`).
3. **Passend, kalm initiatief.** Veranderingen, binnenkomende berichten, afspraken of praktische aandachtspunten tijdig opmerken, nuttig voorwerk doen en bewust kiezen tussen stil klaarzetten op een scherm, een persoonlijke melding of kort aanspreken — en stil blijven wanneer niets nodig is.
4. **Duurzaam zelfstandig werk & veilige groei.** Meerdaagse of meerstaps-opdrachten betrouwbaar uitvoeren met controleerbare ontvangstbewijzen (`receipts`), ontbrekende koppelingen veilig voorstellen via `/kluis` en MCP, en geleerde werkwijzen (`SKILL.md`) duurzaam hergebruiken.

---

## Out-of-the-Box Ervaring (Zonder Systeem- of Hardware-Lock-in)

Een nieuwe gebruiker is na de 1-klik installatie (`Installeer-Eva-Op-Nieuwe-Laptop.cmd` op Windows, installatiescript op Linux of via containers) in **drie eenvoudige stappen** in de browser klaar:
1. **Eva een stem en karakter geven,**
2. **In de Instellingen één of meer AI-providers kiezen** (zoals Claude, Gemini, OpenAI, OpenRouter, Mistral, Groq of volledig lokaal en sleutelvrij via **Ollama / LM Studio**),
3. **Direct praten of chatten** via telefoon, computer of tablet — zonder handmatig configuratiebestanden, agents of gebruikers-ID's aan te maken.

Alle extra integraties zijn **100% modulair en optioneel**:
- **Elk scherm (of geen scherm):** Het Gezinsbord (`/wand`) en `Eva Pocket` (`/`) werken als standaard responsieve webapps op elke iPad, Android-tablet, monitor, wanddisplay of telefoon — maar Eva werkt net zo compleet zonder wandscherm.
- **Elk ecosysteem:** Telegram (met eenmalige cryptografische koppel-links zodat onbekenden `0` tokens verbruiken), `AgentMail`, agenda's, camera's, Home Assistant of andere MCP-servers worden alleen geactiveerd wanneer de eigenaar ze koppelt.
- **Lokale herkenning & pre-LLM `/kluis`:** Stemherkenning en wachtwoordopslag blijven lokaal onder beheer van de eigenaar; ruwe wachtwoorden komen nooit in de prompt van een taalmodel terecht.

---

## Kwaliteits- & Veiligheidsmaatstaf

Een functie telt pas als afgerond wanneer deze op een daadwerkelijk draaiende installatie gezond door `check_live_eva_reality.py` én de geautomatiseerde testsuites komt, met behoud van persoonsgrenzen, stopbediening, intrekking van rechten, idempotente externe uitvoering en schone back-up/herstel-ondersteuning. Actuele ontwikkelstappen worden centraal bijgehouden in [GitHub Issues](https://github.com/jaapfrank/eva/issues); de technische grenzen staan in [ARCHITECTUUR.md](ARCHITECTUUR.md).
