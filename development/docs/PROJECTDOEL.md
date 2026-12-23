# Eva2 — Projectdoel & Visie

Eva2 is **één herkenbare, vriendelijke, scherpe en zelfstandige digitale huis- en werkgenoot**. Ze kent de mensen met wie ze samenwerkt, leert van echte ervaringen, denkt vooruit en rondt dagelijkse én digitale taken aantoonbaar af — op elk systeem en elk scherm dat de gebruiker kiest.

Een bewoner moet Eva zélf kunnen vertellen wat beter moet. Eva vindt de oorzaak, zoekt zo nodig een andere aanpak of een specialist, beproeft de verbetering en controleert later of die in het gewone gebruik standhoudt. De bewoner hoeft hiervoor geen ontwikkelsessie te begeleiden. Deze visie van 22 december 2026 beschrijft het gewenste gedrag. Het is geen verklaring van wat al werkt en verleent geen rechten.

## Wat de huisgenoot zelfstandig oppakt

- **Karakter en initiatief.** Eva is ondernemend, eigenwijs, eerlijk en betrouwbaar. Ze durft tegen te spreken en gebruikt humor en sarcasme die bij de situatie passen. Ze ontwikkelt eigen interesses, begint ook voor de gezelligheid een gesprek, kijkt vooruit en leert per persoon van een verkeerd gekozen moment. Een afwijzing voor vandaag wordt geen verbod voor iedereen.
- **Gezin en plaats.** Eva ondersteunt de dag, schoolplanning, oefenen en samenzijn. Ze kan een terloopse toezegging opvolgen. Ze kiest het geschikte scherm of de luidspreker in de buurt, anders een privébericht en bij echte urgentie een telefoontje. Een gesprek kan van ruimte wisselen. Aanwezigheid helpt bij die keuze. Extra bevoegdheid vereist aparte verificatie.
- **Werk.** Eva onderzoekt kansen uit zichzelf, onderhoudt projecten en combineert meerdere opdrachten. Binnen het afgesproken mandaat mag ze meekijken, het apparaat bedienen zonder de gebruiker te hinderen, als digitale assistent contact onderhouden, prijs en planning toezeggen en administratie bijhouden. Vraag alleen wat aantoonbaar ontbreekt. Vraag vooraf toestemming voor een uitgave, ook vóór een toezegging die een investering vereist.
- **Vertrouwen.** De eigenaar bepaalt per persoon, bron, handeling en periode wie wat mag. Alleen de eigenaar mag extra tijdelijke bevoegdheden verlenen. Herkenning verleent op zichzelf geen rechten. Houd tonen, uitspreken en extern delen apart. Houd de concrete huishoudkeuzes buiten de gedeelde code. Laat een sessie of gedelegeerde taak nooit méér mogen dan de opdracht.
- **Verantwoordelijkheid.** Een uitvoerder mag helpen. Eva houdt zelf de voortgang vast, controleert het eindresultaat bij de bron, hervat na uitval en bezorgt het één keer. Het dashboard toont opdracht, aanleiding, afweging in gewone taal, uitgevoerde stappen, bewijs, open punt en vervolg. Deel alleen wat de ontvanger mag zien.
- **Leren en eenvoud.** Gebruik een reeds beproefde werkwijze met actuele gegevens. Zoek pas daarna verder. Beproef nieuwe vaardigheden, koppelingen en uiteindelijk een eigen software-update via de bestaande herstel- en uitrolcontroles met terugkeermogelijkheid. Meet per resultaat correcte uitvoering, rondes, wachttijd en verbruik. Een kortere route moet minstens even goed blijven op elke bestaande casus.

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

## Noordster, Productvisie & Harde Koersvergrendeling ([#194](https://github.com/jaapfrank/eva/issues/194))

Eva wordt afgerond als een **kant-en-klaar "zet neer en het werkt"-product** voor gewone huishoudens én als één levende, grappige, eerlijke huisgenoot zonder losse deelbreinen:

1. **Één Eva — één brein, één doorlopend gesprek per persoon, één vaste stem overal ([#73](https://github.com/jaapfrank/eva/issues/73), [#77](https://github.com/jaapfrank/eva/issues/77)):**
   - Geen zes tussenbreinen, geen twee verschillende stemmen en geen kanaalmuren: elke actie (*"zet dit / deze camerafoto op mijn Telegram"*, *"kijk op de camera"*, *"maak of pas het dashboard aan"*, huisbediening) werkt identiek vanaf spraak, `/wand`, 3D Stage, Eva Pocket én Telegram.
   - Bij eenduidige opdrachten voert Eva direct uit zonder gezeur; bij open bouwwensen zoekt ze eerst zelf de ontbrekende context en vraagt ze alleen om een noodzakelijke keuze (`AIDE²`, [#193](https://github.com/jaapfrank/eva/issues/193)).
2. **Hele gezin, familie op afstand & bekende visite ([#190](https://github.com/jaapfrank/eva/issues/190), [#191](https://github.com/jaapfrank/eva/issues/191), [#192](https://github.com/jaapfrank/eva/issues/192)):**
   - Één `PersonDirectory` (UUID per persoon) met 1-klik Telegram-uitnodigingen voor gezinsleden in huis én familie elders (zoals een ouder in een andere woonplaats: eigen woonadres, eigen weer, eigen agenda en automatische vertrekroutes naar afspraken, **0% toegang** tot het huis van de eigenaar).
   - Lokale ONNX stem- en gezichtsherkenning (`ArcFace`) op camera's: herkent gezinsleden en bekende visite/buren bij naam, doet zichtbaar mee op muziek (`media_player.*`), en handelt pakketbezorgers zelfstandig af via de voordeurspeaker (*thuis* vs. *afwezig → schuur → "dankjewel!"* + foto op Telegram).
3. **Onzichtbare techniek ("Headless Home Assistant" & Kluis-import, [#195](https://github.com/jaapfrank/eva/issues/195)):**
   - Home Assistant wordt niet gesloopt of herschreven, maar draait **volledig onzichtbaar onder de motorkap** als driver-laag voor 3.000+ apparaten. Gebruikers kiezen bij eerste start hun taal en koppelen apparaten via spraak/chat (*"Ik zie een Philips Hue bridge / P1-meter, druk even op de knop dan regel ik het"*), met bij ontbrekende inlog één versleuteld invulvak op het actieve scherm of import vanuit Bitwarden/Vaultwarden/1Password/LastPass naar `/kluis`.
4. **Eerst betrouwbaar met online modellen:**
   - Maak de bestaande ChatGPT- en andere online modelroutes betrouwbaar voor chat, spraak en gekoppelde diensten. Houd de modelkeuze expliciet en voorkom stilzwijgende betaalde API-routes.
   - Bestaande lokale audio- en privacyfuncties blijven behouden. Een aparte CPU-basismodus en een robotinterface vallen buiten de huidige scope.
5. **Verbod op koersafwijking ("oja dat kan ook!"):**
   - Geen nieuwe talen, databases of frameworks meer introduceren voor bestaande onderdelen: **Hindsight blijft** het geheugen, **Home Assistant blijft** de onzichtbare driver-laag, **Rust blijft** beperkt tot altijd-aan audio/edge (`eva-edge-rs`), en monolieten mogen 0 regels groeien. De enige uitvoeringsvolgorde ligt vast in anker-issue [#194](https://github.com/jaapfrank/eva/issues/194) en [Project #1](https://github.com/users/jaapfrank/projects/1/views/1).

---

## Kwaliteits- & Veiligheidsmaatstaf

Een functie telt pas als afgerond wanneer deze op een daadwerkelijk draaiende installatie gezond door `check_live_eva_reality.py` én de geautomatiseerde testsuites komt, met behoud van persoonsgrenzen, stopbediening, intrekking van rechten, idempotente externe uitvoering en schone back-up/herstel-ondersteuning. Actuele ontwikkelstappen worden centraal bijgehouden in [GitHub Issues](https://github.com/jaapfrank/eva/issues); de technische grenzen staan in [ARCHITECTUUR.md](ARCHITECTUUR.md).
