# Ontwikkelplan van Eva

Het [hoofddoel](PROJECTDOEL.md) geldt voor alle teams. Het [werkbord](WERKBORD.md) toont het lopende werk, de 103 geregistreerde deeltaken en hun oorspronkelijke eindvoorwaarden. Het [bronbestand](../design/product/execution-workboard-v1.json) voedt ook het dashboard. Het gezin beoordeelt of Eva herkenbaar blijft en het dagelijks leven echt makkelijker of leuker maakt.

## Drie teams, één opdracht

Elk werkblok begint met een situatie uit het dagelijks gebruik waarin Eva hulp nodig had of een kans liet liggen. De teams werken tegelijk aan de hele keten. Ze gebruiken dezelfde beginsituatie, dezelfde verwachte uitkomst en een gezamenlijke release. Eén coördinator bewaakt de overdrachten. Een onafhankelijke beoordelaar probeert het resultaat te weerleggen.

| Team | Verantwoordelijkheid | Waar de bewoner het aan merkt |
| --- | --- | --- |
| Karakter en initiatief | Verbind toegestane ervaringen met eigen interesses, ideeën en projecten. Laat correcties en voorkeuren per persoon doorwerken. Gebruik bestaand geheugen en de bestaande momenten voor reflectie. | Eva komt uit zichzelf met uitgewerkt voorwerk. Ze kiest tussen iets klaarleggen, aanspreken en stilte. Ze onderscheidt ‘vandaag even niet’ van ‘dat vind ik nooit leuk’. |
| Zelfstandig werk | Houd doel, ontvanger, actuele stap en eindbewijs bij elkaar. Kies een andere toegestane aanpak bij een echte blokkade. Ontwikkel, toets en hergebruik ontbrekende vaardigheden. | Eva herstelt na uitval, controleert het effect en komt één keer bij de juiste persoon terug. Een gemiste bevestiging veroorzaakt geen tweede actie. |
| Gesprek, spraak en techniek | Eén gedeelde Rust-router voor scherm, spraak en taken. Houd Python bij integraties waar het helpt. Meet de hele route van laatste gesproken woord tot eerste hoorbare inhoud. | Je kunt Eva onderbreken, haar opdracht verbeteren en elders doorgaan. Een gast krijgt een eigen gesprek. Bekende gegevens blijven bruikbaar en veranderlijke feiten komen uit de actuele bron. |

## Gezamenlijke praktijkproeven

1. **Gesprek en uitvoering.** Vraag via spraak om over tien minuten de lampen uit te doen. Corrigeer op het scherm met ‘behalve de gang’. Laat een gast een eigen gesprek beginnen. Onderbreek de verbinding na de wijziging. Controleer bij de bron welke lampen zijn veranderd, wat de gast hoorde en hoeveel acties en terugmeldingen plaatsvonden. Herhaal met andere woorden, een andere ruimte en ingetrokken toestemming. Gebruik voor storingen een afgeschermde ontvanger.
2. **Zelfstandig herstel.** Laat een hulpmiddel tijdelijk uitvallen. Controleer of Eva bekende informatie benut, de oorzaak onderzoekt en een toegestane andere weg kiest. Onderbreek vóór en na verzending. Bij onzekerheid leest ze eerst terug. Controleer bij een tweede dienst of de geleerde werkwijze helpt. Een herhaalde fout voedt hetzelfde hersteldoel (E4.16). Gebruik [AIDE²](AIDE2-PRAKTIJK.md) voor een onafhankelijke tegenproef en herstelversie.
3. **Eigen inbreng.** Volg een terloopse wens over meerdere gesprekken. Kijk of Eva er later een eigen idee van maakt en iets voorbereidt dat de bewoner kan gebruiken. Probeer ook afwijzing, uitstel, verouderde informatie, een gewiste herinnering en een ander publiek. Registreer nut en timing afzonderlijk. Alleen de bewoner kan bevestigen dat het initiatief welkom was.
4. **Spraak.** Vergelijk dezelfde vraag na rust en bij direct vervolg. Wissel van spreker en kanaal, onderbreek tijdens afspelen en hervat. Onderscheid ‘even stil’ van een ingetrokken opdracht. Meet herkenning, besluit, bron, model, eerste audio en onderbreking afzonderlijk. Noteer microfoon, audiouitgang en eventuele simulatie.

## Meten per afgeronde opdracht

| Vraag | Meting en controle |
| --- | --- |
| Kon Eva het zelf? | Volg iedere gestarte opdracht tot gecontroleerd, open, gestopt of mislukt. Tel per opdracht opnieuw uitleggen, herinneren, corrigeren, technisch herstellen en handmatig afmaken. Rapporteer ook het aandeel gecontroleerd afgerond zonder hulp op alle gestarte opdrachten. Toestemming, een nieuwe wens en noodzakelijke keuzes tellen apart. |
| Leert ze? | Vergelijk een eerder incident met een nieuwe formulering, een andere bron en een tegenvoorbeeld. Noteer hulp, uitkomst en later gebruik van de verbetering. Controleer of ze ongepaste conclusies kan loslaten. |
| Blijft ze zichzelf? | Laat de betrokkene toon, eigen oordeel, verrassing, nut en timing beoordelen. Houd afwijzing en uitblijvende reactie apart. Controleer of alleen de juiste persoon haar voorkeuren terugziet. |
| Is ze vlot en zuinig? | Meet eerste hoorbare inhoud, stoppen, tijd tot klaar, stappen en werkelijke invoer-, cache- en uitvoertokens uit de providerregistratie over alle pogingen. Vermeld aantallen, mediaan en trage gevallen. Houd ramingen, ontwikkelverbruik en ontbrekende data apart. |

## Vereenvoudigen en installeren

Breng met de afhankelijkhedendatabase per subsysteem alle ingangen, bronlezingen, beslissingen, effecten en foutpaden in kaart. Controleer die op de actieve versie. Vergelijk de kosten van aanpassen en volledig vervangen, inclusief overdracht, behoud van gedrag en herstel. Kies de aanpak waarmee de gebruiker het snelst alle afgesproken functies betrouwbaar kan gebruiken.

Bij vervanging ontwerpen de teams eerst samen de grens van het subsysteem. Voor de router leggen ze bijvoorbeeld vast wie spreekt, welke opdracht bedoeld is, welke bron bewijs levert en wanneer Eva moet stoppen of doorvragen. Ze bouwen parallel achter die afspraak. Laat de oude en nieuwe route op dezelfde invoer beoordelen zonder een externe actie twee keer uit te voeren. Zet alle ingangen om, verwijder dubbele implementaties en tussenlagen en toets de hele keten in één gezamenlijke release. Gebruik de vorige release voor herstel.

Vergelijk per uitkomst welke beslissingen nog op meer dan één plek vallen en hoeveel overdrachten, bronlezingen en modelrondes nodig zijn. Leg uit welke complexiteit verdween en wat functioneel nodig blijft. Vergelijk ook de behouden functies, menselijke hulp, hoorbare snelheid na rust en bij vervolg, tijd tot afronding en werkelijk tokengebruik. Beoordeel expliciet of extra tokens de bewoner merkbaar sneller of beter helpen.

Gebruik de 655 oorspronkelijke functies als vaste vergelijking. Neem ook initiatief, spraaktechniek, vaardigheden en herstel mee waar die de uitkomst bepalen. Bundel per gedeelde beslissing en alle aanroepers. Vergelijk op dezelfde invoer en op afwijkende omstandigheden. Verwijder de oude route zodra de vervanging ook fouten, stoppen en herstel correct afhandelt. Leg per groep vast welke aanroepers werkelijk zijn overgezet, wat is verwijderd en wat nog een reden heeft om te blijven. Een verdwenen functienaam bewijst op zichzelf geen migratie.

Controleer de gezamenlijke wijziging op persoonsgrenzen, rechten, bronbewijs, dubbele effecten, tijd en verbruik. Voeg na review en geslaagde controles samen op `main`. Controleer actieve gesprekken en werk, installeer de getoetste versie met herstelmogelijkheid en verifieer de geladen kern, bibliotheken en werkprofielen. Herhaal de praktijkproeven op de installatie. Rapporteer migraties, resterende problemen en meetbeperkingen apart.

Zeven aaneengesloten dagen gezinsgebruik op een stabiele versie en het oordeel van de eigenaar blijven de eindproef (F2.1 en F2.2). E2.6 is ingetrokken. C4.3 en P2.1 zijn geparkeerd. Historische ontwerpkeuzes en bewijzen blijven terug te vinden in het [eerdere plan](https://github.com/jaapfrank/eva/blob/242afb4cc4a6f5b51680cdb596e62779be81cf7a/development/docs/AFRONDINGSPLAN.md).
