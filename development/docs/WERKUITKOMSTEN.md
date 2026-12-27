# Uitvoering en bezorging afzonderlijk controleren

Gebruik [work_outcomes.sql](../tools/work_outcomes.sql) op één installatie met bevoegde leestoegang. Voer het bestand uit in psql met de werkmap op de projectwortel. Het tijdstip bevat een expliciete tijdzone. Het venster is halfopen en omvat 168 uur. Controleer vooraf of de retentie en het leesbereik beide volledige tijdvakken dekken. Een leeg resultaat bewijst geen afwezigheid van werk.

```sql
BEGIN READ ONLY;
SET LOCAL statement_timeout = '5s';
SET LOCAL eva.audit_start = '2026-12-05 23:00Z';
\i development/tools/work_outcomes.sql
ROLLBACK;
```

Herhaal met een ander begintijdstip. Elke rij telt pogingen per categorie. Eén opdracht kan meerdere generaties hebben. `resumed` telt generaties boven één. Een gebruiksregistratie kan onbekend verbruik bevatten. Een gereserveerde overdracht is nog geen ontvangst. Een bestandsoverdracht telt niet als terugmelding van de samenvatting. Een bevestiging buiten het venster telt ook niet bij een volgende week. Het overzicht gebruikt geregistreerde gebeurtenissen en is geen integriteitscontrole van individuele berichten.

## Eerste meting voor #342

Twee volledige weken van elk 168 uur, 6 t/m 12 en 17 t/m 23 december 2026 in Nederland. Het eerste tijdvak reproduceert de gepubliceerde nulmeting exact qua aantallen. De oorspronkelijke tijdgrenzen zijn niet vermeld. Geaggregeerd uit de bestaande installatie, zonder berichten, identificatoren of namen.

|Laatste aantoonbare stap van digitale pogingen|Eerste week|Daarvan met ontvangstbewijs|Tweede week|Daarvan met ontvangstbewijs|
|---|---:|---:|---:|---:|
|Resultaat opgeslagen|5|2|4|3|
|Onvolledig, deelrapport opgeslagen|6|3|1|1|
|Deadline verstreken vóór start|2|1|0|0|
|Interne fout na start, uitkomst onzeker|1|0|3|2|
|Bewust gestopt|2|0|0|0|

Zonder stops steeg het aandeel met resultaat van 5/14 naar 4/8 en met een ontvangstbewijs voor enige uitkomst van 6/14 naar 6/8. Voor een opgeslagen resultaat én een ontvangstbewijs samen was het 2/14 en 3/8. De tweede week bevat daarnaast tien geslaagde initiatieven zonder aangetoond ontvangstbewijs in deze routes. Die vallen buiten beide noemers. Het aantal interne fouten steeg van één naar drie. De gegevens bewijzen geen oorzakelijk verband, menselijk lezen of succesvolle uitvoering buiten de werkopslag.

Core koppelt opdracht en brongesprek. De echte werker laadt dat gesprek opnieuw uit een afzonderlijk opslagbereik. Bij een nagebootste interne modelfout levert `DelegatedDigitalRunner` de fout terug en schrijft `DelegatedWorkWorker` een onzekere uitkomst met gebruiksregistratie zonder resultaat. Bij onvolledig werk is het deelrapport aan oproep, opdracht en foutcode gebonden. Bij een verlopen deadline ontbreekt een gestarte oproep. Het dashboardaanbod en een transportbewijs tellen apart. Een onzekere of verlopen overdracht geldt nooit als ontvangst.

De telling betreft pogingen, inclusief hervattingen. Alleen overdrachten in dezelfde meetweek tellen mee. De oorspronkelijke poging en een reddende alternatieve route zijn niet voor alle historische gegevens herleidbaar. Het bredere vergelijkingspunt blijft daarom open.

De regressieproef staat in [test_work_outcome_audit.py](../tests/postgres/test_work_outcome_audit.py). De afzonderlijke [uitkomstproef](../tests/postgres/test_work_outcome_return.py) controleert de gevallen met tijdslimieten, deelrapporten, stoppen en concurrerende lezers op een lege testdatabase.

## Oorspronkelijke digitale opdrachten

Tel voor de privétaken de volgende kolommen op over alle categorieën van `digital`. De categorie van de **eerste** poging bepaalt in welke rij de opdracht meetelt. Ook een later geslaagde hervatting kan dus in een foutrij staan. De meting controleert bij opgeslagen resultaten de koppeling met de oproep, de specificatie en de inhoudshash.

| Kolom | Betekenis |
| --- | --- |
| `goals` | Opdrachten waarvan de eerste generatie binnen het venster begon, met een eenduidige keten |
| `goals_with_stop` | Daarvan met minstens één bewuste stop, ook als iemand daarna hervatte |
| `unlinked_attempts` | Pogingen zonder aantoonbare keten in dit venster, bijvoorbeeld bij een eerdere start |
| `conflicting_goals` | Opdrachten met meerdere gekoppelde pogingen in één generatie, buiten de noemer |

Voor de volgende maten is de noemer `goals - goals_with_stop`. Elke hervatting moet dezelfde eigenaar, koppeling, installatie, bron en uitvoeringsidentiteit houden en direct aansluiten op de vorige generatie.

| Kolom | Betekenis |
| --- | --- |
| `first_failed` | Eerste poging als mislukt vastgelegd |
| `first_unresolved` | Na de eerste poging was de uitkomst onzeker of was hulp nodig |
| `goals_saved` | Er is een resultaat opgeslagen |
| `goals_offered` | Een privékanaal bevestigde het aanbieden van minstens één terugmelding, ook bij een fout |
| `goals_receipted` | Er is een transportbewijs voor minstens één terugmelding, ook bij een fout |
| `saved_dashboard` | Deel van de opgeslagen resultaten waarvan het brongesprek exact bij de dashboardkoppeling van de eigenaar hoort |
| `saved_dashboard_unclaimed` | Deel daarvan zonder reservering voor overdracht. Deze opdrachten vallen ook onder `saved_unclaimed` |
| `saved_unclaimed` | Resultaat opgeslagen, zonder geregistreerde reservering voor de automatische overdracht in dit tijdvak |
| `saved_unconfirmed` | Een kanaal reserveerde het resultaat, maar er ontbreekt zowel aanbodbevestiging als transportbewijs |
| `saved_offered` | Een privékanaal bevestigde het aanbieden van het opgeslagen resultaat |
| `saved_receipted` | Het transportbewijs hoort bij de poging die het resultaat opleverde |
| `goals_ack` | Ten minste één terugmelding met kanaalbewijs, ook bij een fout |
| `goals_saved_ack` | Het kanaalbewijs hoort bij de poging die het resultaat opleverde |
| `saved_after_resume` | De opdracht kreeg pas bij een hervatting een resultaat |

Het brongesprek geeft aan waar de opdracht begon. De automatische terugmelding in het eigenaarsgesprek vereist een geopende, bevoegde pagina die resultaten opvraagt. Ontbreekt een reservering, dan is hiermee niet vastgesteld of de pagina open was, of iemand het resultaat elders heeft gelezen of waarom de overdracht uitbleef.

Tel aanbod en transportbewijs niet bij elkaar op. Eén opdracht kan beide hebben. Gebruik `goals_ack` en `goals_saved_ack` voor de unieke aantallen. De som van `saved_unclaimed`, `saved_unconfirmed` en `goals_saved_ack` is gelijk aan `goals_saved`. De telling bewijst geen menselijk lezen of horen. Handmatig openen via het overzicht valt buiten de automatische overdracht.

Een hervatting kan dezelfde aanpak gebruiken. Voor een aantoonbaar alternatief zijn afzonderlijke uitvoeringsbewijzen nodig. Een opgeslagen resultaat bewijst op zichzelf geen externe wijziging. De [herstelproef](../tests/postgres/test_work_goal_audit.py) houdt een vroege foutmelding en de latere terugmelding van het resultaat uit elkaar.

## Andere instrumenten na een onzekere of geweigerde stap

Gebruik vanuit de projectwortel de ontwikkelomgeving met PostgreSQL-leestoegang via libpq (bijvoorbeeld `PGSERVICE`). [work_routes.py](../tools/work_routes.py) koppelt broninstallaties via Eva's eigen sleutelafleiding binnen dezelfde alleen-lezen transactie. [De query](../tools/work_routes.sql) geeft uitsluitend aantallen opdrachten terug.

```sh
PYTHONPATH=src python development/tools/work_routes.py 2026-12-06T00:00:00+01:00
PYTHONPATH=src python development/tools/work_routes.py 2026-12-17T00:00:00+01:00
```

| Eerste digitale poging per privéopdracht | 6–12 december | 17–23 december |
|---|---:|---:|
| Gestart en afgesloten binnen het venster, zonder bekende stop | 12 | 8 |
| Herleidbare voorbereiding van een extern instrument | 11 | 7 |
| Geweigerd | 0 | 0 |
| Onzeker bij herstel | 0 | 2 |
| Daarna een ander instrument uitgevoerd en geaccepteerd | 0 | 1 |
| Daarvan dezelfde controle met overeenkomende waarneming | 0 | 0 |
| Daarvan ook een resultaat opgeslagen | 0 | 0 |

De noemer wijkt af van alle doelen doordat bijvoorbeeld een verlopen start geen uitvoering heeft. De meting omvat inventaris, huisaanvragen, onderzoek en afzonderlijke connectorinstrumenten. Catalogus, voortgang, programmastappen zonder eigen instrumentjournaal en hervattingen vallen erbuiten. Een herstelprobleem kan al vóór uitvoering optreden. Alleen een aantoonbaar later voorbereide stap telt. Gelijktijdige tijdstempels bewijzen geen volgorde.

Voor dezelfde controle moet het verwachte bewijs een gevuld object zijn en gelijk zijn aan de verwachting en waarneming bij de tweede stap. Ook dan bewijst de tijdsvolgorde geen oorzakelijk verband. De meting toont geen geredde opdracht aan en sluit een ander, niet gemeten herstel niet uit.
