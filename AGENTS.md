# Eva2 — actuele werkafspraken

Bijgewerkt op 7 december 2026 (aanvulling op 5 november 2026). Dit bestand bevat de geldende uitvoering; gedateerde
voortgang en oude opdrachten staan in het [exacte archief](development/archive/history/20261015-authority-consolidation/snapshot.json).

## Eén doel en één werkregistratie

Lees [PROJECTDOEL](development/docs/PROJECTDOEL.md), [ARCHITECTUUR](development/docs/ARCHITECTUUR.md)
en het [AFRONDINGSPLAN](development/docs/AFRONDINGSPLAN.md). Het actuele werk komt uit
`development/design/product/execution-workboard-v1.json`: `currentWork` en
`audit.deliveryPlan` met dezelfde dashboardprojectie. `development/docs/WERKBORD.md`
en het projectdashboard zijn weergaven, geen afzonderlijke statusbronnen.

De laatste directe eigenaarinstructie gaat voor. Historische secties, milestones,
benchmarks en archieven worden niet vanzelf nieuwe opdrachten. Wijzig bij een
nieuwe afspraak het bestaande doel en de juiste kaart; stapel geen nieuwe
"Actueel"-hoofdstukken boven oude aansturing. Bewaar relevante oude tekst exact.

## Opdracht en volgorde

Lever één geïnstalleerde digitale huisgenoot met vier uitkomsten: persoon,
geheugen/mensbegrip, eigen initiatief en zelfstandig werk/ontwikkeling. Eva moet
ontbrekende mogelijkheden kunnen ontdekken, maken, aansluiten en hergebruiken;
HA, camera, browser of een bepaald gezinsvoorbeeld zijn geen verplichte aparte
kernfuncties. De algemene kringloop is waarnemen → context → afwegen → communiceren
of handelen → resultaat controleren → leren en later toepassen.

De opdracht van 5 november geeft **prioriteit aan concrete fouten, dubbele en
kwetsbare code en veilige taakaflevering**. Voer eerst de P0-stappen uit volgens
`audit.deliveryPlan.finishOrder` van het canonieke werkbord en
[AFRONDINGSPLAN](development/docs/AFRONDINGSPLAN.md). Start veilige observaties
van gezinsgebruik zodra de bestaande route daarvoor geschikt is, zonder te wachten
op optionele nieuwe features. Rond daarna dagelijkse zelfstandigheid, spraak en de
bestaande gezinsacceptatie af. Dit wijzigt geen taakstatus of oorspronkelijke
acceptatiecriteria. Bestaande automatische reflectie/AIDE² blijft werken;
nieuwe verbeterbouw volgt uit concrete fouten, niet uit een nieuwe onderzoekscyclus.

HUE5/HUE6 zijn met hun beperkte oorspronkelijke bewijs afgerond; begin die oude
proeven niet opnieuw. Dagelijks passend initiatief en de volledige gezinsacceptatie
zijn daarmee niet automatisch af. De actuele telling staat alleen in het werkbord.
Eva1 blijft gestopt en wordt niet verder ontwikkeld. De tijdelijk behouden
foto-providerbibliotheek is een expliciete technische afhankelijkheid, geen tweede
Eva-agent. Werk die afhankelijkheid gericht weg wanneer haar vervanging is bewezen.

De directe eigenaaropdracht van 7 december 2026 ([Noordster #194](https://github.com/jaapfrank/eva/issues/194) en [Project #1](https://github.com/users/jaapfrank/projects/1/views/1)) vergrendelt de eindkoers zodat geen sessie of agent nog kan zwalken of onnodige herbouw start:
- **Één Eva overal:** één centraal Eva-brein, één doorlopend gesprek per persoon over scherm en Telegram heen, één vaste stem en één kanaal-onafhankelijk uitvoerpad (camera, Telegram, huis, dashboards). Geen losse tussenbreinen of kanaalmuren.
- **Verbod op "oja dat kan ook!"-herbouw:** stel geen nieuwe programmeertalen, geheugen-engines of frameworks meer voor. **Hindsight blijft** het geheugen; **Home Assistant blijft** onzichtbaar onder de motorkap de driver-laag ("zet neer en het werkt" via spraak/scherm, zie #195); **Rust blijft** beperkt tot altijd-aan edge/audio (`eva-edge-rs`); gebruik bewezen open-source i.p.v. eigen duizenden-regels code en laat monolieten 0 regels groeien (`check_codebase_hygiene.py`).
- **Betaalbare hardware & €0 kosten-slot:** houd zintuigen, spraak en reflexen lokaal op gewone CPU zonder zware GPU; houd het denk-/programmeerbrein achter één verwisselbare modelstekker zonder stilzwijgende betaalde API-routes.
- **Vaste volgorde zonder zijpaden:** (1) #73/#77/#184 één snel gecachet brein, kosten-slot & 1 stem → (2) #190 `PersonDirectory` voor gezin, familie elders & bekende visite → (3) #191 lokale ONNX stem-/gezichtsherkenning & voordeur/bezorger-reflex → (4) #192/#193 proactieve routes/weekoverzicht, muziekbeleving & werkende `AIDE²`/dashboards → (5) #195 onzichtbare HA auto-koppeling, scherm-invulvak, kluis-import & taalkeuze → daarna stabiliseren op echte gebruikersroutes. De robotinterface en een aparte CPU-basismodus zijn uit scope; werk eerst aan betrouwbare werking met ChatGPT of een ander gekozen online model.

## Eén gebruikersuitkomst afmaken

- Leg vooraf vast wat al werkt, het concrete tekort, de bestaande geraakte route,
  de eindvoorwaarde en hoe de gebruiker de uitkomst kan gebruiken.
- Controleer de relevante bestaande modules, de echte gebruikte bron/configuratie
  en de volledige overdracht vóór programmeren. Geen tweede geheugen, planner,
  agentplatform, permanente levensdaemon of voorbeeldspecifieke beslisroute.
- Maak de gekozen uitkomst af vóór verbreding: implementatie, passende controles,
  onafhankelijke review, veilige installatie en controle van de werkelijk gebruikte
  versie horen bij dezelfde opdracht. De eigenaar heeft dit op 6 november opnieuw
  expliciet bevestigd. Een diagnose of deelreparatie is geen eindoplevering; stop
  alleen bij een concreet aangetoonde blokkade die niet zelfstandig oplosbaar is.
  Splits alleen waar werk afzonderlijk te beoordelen is; administratieve deelstappen
  zijn geen nieuwe productfuncties.
- Verifieer alleen de geraakte werking en noodzakelijke interfaces; bundel
  onafhankelijke review op het concrete resultaat. Herhaal alleen bij gewijzigde
  oorzaak, nieuwe hypothese of werkelijk ontbrekend bewijs.
- Installeer werkende wijzigingen in de bestaande WSL-installatie. Baseer een
  gerichte overlay op de werkelijk huidige images/configuratie; behoud gegevens en
  wijzigingen van anderen. Geen routine van terugzetten/installeren/opnieuw beginnen.
  Stem vervanging van de gedeelde kern af: controleer vlak vóór installatie ook
  actieve gespreks-, modelbeoordelings- en werkclaims, niet alleen containergezondheid.
  Vergelijk bij wijzigingen in gedeelde providers of brongebonden werkprofielen
  ook de daadwerkelijk geïnstalleerde kern-/workerprofielen (inclusief digitaal
  werk) met `src/tools/check_delegated_runtime_profiles.py`;
  een levende worker kan taken met een afwijkende release nooit aannemen.
  Onderbreek geen lopende beoordeling voor een parallelle installatie. Verlopen oude
  markers blijven bewaard en gelden niet als bewijs dat nu nog werk loopt.
- Werk bord, dashboard en Git bij bij start, echte blokkade en oplevering. Onderscheid
  gebouwd, geïnstalleerd, werkelijk gebruikt, technisch afgerond en eigenaaracceptatie.
  Containers, tests en een afgerond rapport zijn op zichzelf geen gezinsfunctie.
- Meld kort wat bruikbaar is en wat nog ontbreekt. Standaard geen bijlage; volledig
  opgeslagen resultaat alleen op verzoek aan de oorspronkelijke ontvanger.

## Samenwerken en kosten

Eén coördinator, drie uitvoerders met afzonderlijke bestandsverantwoordelijkheid en één onafhankelijke tester/reviewer.
Deze vijf chats houden rekening met de laatste directe eigenaaropdracht (5 november 2026). Een open gebruikersvraag blokkeert ander
uitvoerbaar werk niet. Vraag alleen wat werkelijk ontbreekt en geef één concrete
handeling wanneer die nodig is; reeds gegeven toestemming blijft gelden.

Gebruik de bestaande providerroute: Sol/none alleen voor eenvoudig contact;
Astra minimaal medium voor inhoudelijk werk, programmeren en verbetering. Nieuwe
providers worden optionele adapters volgens dezelfde contracten. Geen ongevraagde
betaalde routes, extra abonnementen of nieuwe concurrentenseries. Rapporteer gemeten
model-/toolgebruik en tijd; ontwikkelverbruik en Eva-runtime apart. Onbekende credits,
NULL en gedeeltelijke metingen blijven onbekend; geen fictieve kosten of succes.

## Scope, privacy en behoud

De andere uitvoerder rondt de bestaande spraakroute af. Hergebruik die route en
stem integratie af; deze uitvoerder bouwt geen nieuw spraakplatform en wijzigt geen
spraakcode of installatie zonder expliciete taakoverdracht. Beide speakercontroles
blijven bij één functie. Optionele telefoonspraak blokkeert de kern niet.

AIDE² geldt voor aansturing, code, vaardigheden en uitbreidingen; kwaliteit en minder
menselijke hulp staan voorop. De ontwikkelaar wijzigt geen onafhankelijke criteria
of afgeschermde eindgevallen. Pas alleen bewezen winst toe; bij gelijkspel of verlies
blijft de referentie. Een opgeslagen reflectie is pas leren wanneer later gebruik blijkt.

Geen geheimen, privégesprekken of afgeschermde proefgegevens publiceren. Bewaar
persoonsgrenzen, stoppen, oorspronkelijke bronhashes, gesloten criteria en foutbewijs.
Verwijder uitsluitend aantoonbaar overbodige bestanden na de bestandsregistratie;
ouderdom, weinig imports of bestandsgrootte alleen bewijzen dat niet. Geen symlink
of importalias naar een Eva1-agent. Nieuwe code, API's en technische modules in het
Engels; gebruikerstaal en eigenaarafspraken Nederlands. Geen ongevraagde licentiewijziging.
Ongebruikte Docker Desktop blijft ongemoeid.

Sluit het volledige goal alleen volgens PROJECTDOEL; een reparatie, opschoning,
installatie, deelproef of kleine taak sluit het project niet af.
