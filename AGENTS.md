# Eva2 — actuele werkafspraken

Het hoofddoel en de werkverdeling volgen de eigenaaropdracht van 1 januari 2027. [Eerdere werkafspraken](https://github.com/jaapfrank/eva/blob/242afb4cc4a6f5b51680cdb596e62779be81cf7a/AGENTS.md) blijven raadpleegbaar.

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

Bouw één herkenbare, creatieve en ondernemende digitale huis- en werkgenoot.
Eva pakt eigen ideeën op, voert opdrachten tot gecontroleerd resultaat uit en
past lessen uit fouten, successen en correcties later toe. Meet per resultaat
hoe vaak een mens moet bijspringen, de hoorbare snelheid en het werkelijke
verbruik. Toets karakter, timing en nut bij de betrokken bewoner.

Werk tegelijk aan karakter en initiatief, zelfstandige uitvoering en herstel,
en de gedeelde gespreksroute met spraak. Gebruik één praktijkgeval en één
release. De actuele prioriteit is audit.deliveryPlan.finishOrder. Bundel de
655 oorspronkelijke kandidaten per beslissing en betrek ook initiatief,
spraak en leren. Gebruik de bestaande Rust-kern voor gedeelde beslissingen
en Python waar dat beter past bij de integratie. Schrap oude implementaties
zodra alle aanroepers en het foutgedrag gecontroleerd zijn.
Behoud Hindsight, Home Assistant als optionele koppeling, de bestaande
modelkeuze, persoonsgrenzen, kostenafspraken en stopbediening. Eva1 blijft
gestopt. De robotinterface en een aparte CPU-basismodus blijven buiten scope.

## Eén gebruikersuitkomst afmaken

- Kies per volledig subsysteem de efficiëntste weg naar alle afgesproken functies.
  Vergelijk gericht aanpassen met opnieuw bouwen. Als losse uitzonderingen en
  tussenlagen het werk blijven herhalen, ontwerp dan de vervanging als geheel.
  Verdeel het werk parallel op basis van één afspraak over invoer, uitkomst en
  fouten. Zet alle aanroepers over en verwijder de vervangen implementaties.
  Bundel integratietest, review en installatie. Beoordeel de uitkomst volgens
  PROJECTDOEL. Codeomvang en taalpercentages zijn geen opleverdoel.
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

Eén coördinator, drie parallelle teams met eigen bestanden en één onafhankelijke
beoordelaar. Stem lopend spraakwerk en elke installatie met de uitvoerder af.
Vraag alleen de keuze die na eigen onderzoek nog ontbreekt.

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
