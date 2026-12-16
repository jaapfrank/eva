# Bedrijfsbeheer via Eva

Een eigenaar kan in een privégesprek via Telegram of het dashboard meerdere bedrijven beheren. Per bedrijf bewaart Eva het doel, de bedrijfsfase, knelpunten, experimenten, de laatste controle en maximaal 24 wijzigingen. Een profiel geeft geen toegang tot een map, Codex-gesprek, rekening, website of sociaal account.

## Bediening

Gebruik een eigen naam in plaats van Studio Noord. Noem bij een wijziging het bedrijf in het bericht zelf. Eenmalige opdrachten worden op de oorspronkelijke tekst getoetst. Tekst uit een export, citaat of modelantwoord mag geen profiel wijzigen.

| Voorbeeld | Resultaat |
| --- | --- |
| Voeg bedrijf Studio Noord toe met als doel Herhaalbestellingen verhogen | Nieuw profiel in voorbereiding |
| Mijn bedrijven | Eigen bedrijven en doelen |
| Bedrijfsupdate Studio Noord | Directe controle en belangrijkste volgende stap |
| Wat vraagt vandaag aandacht bij Studio Noord? | Vrij gesprek met gecontroleerde bedrijfsinformatie |
| Zet het doel van Studio Noord op Minder uitval bij afrekenen | Vervangt ook het bijbehorende bedrag en de termijn |
| Bijdragedoel Studio Noord 350 euro voor 2027-04-01 | Bedrag voor de lopende meetperiode, deadline aan het begin van de genoemde dag in Nederland |
| Knelpunt Studio Noord toevoegen Ontbrekende kostprijs | Neemt het punt mee in de prioriteiten |
| Knelpunt Studio Noord verwijderen Ontbrekende kostprijs | Verwijdert het genoemde punt op instructie van de eigenaar |
| Experiment Studio Noord toevoegen winter | Vergelijkingsplan met twee stabiele meetcodes |
| Experiment Studio Noord verwijderen winter | Beëindigt de beoordeling van die proef |
| Start een bedrijfsanalyse voor Studio Noord | Eva kiest op grond van het werk één of twee onafhankelijke analyses in de bestaande werkrij |
| Zet de bedrijfsfase van Studio Noord op live | Beoordeelt werkelijke registraties. De verkoopinstelling op de website verandert niet |
| Pauzeer bedrijfsbeheer voor Studio Noord | Stopt lokale controles. Gebruik de bestaande stopfunctie voor lopende taken |
| Hervat bedrijfsbeheer voor Studio Noord | Hervat de controles |

De bestaande werkrij controleert met geldig mandaat om beurten één bedrijf. De lokale beoordeling loopt ook tijdens gesprekken en andere opdrachten door. Eén bedrijf komt ongeveer elke twee minuten aan de beurt. Bij veel bedrijven of een bezette bron kan dit langer duren. Er is geen extra modelaanroep per controle. Voor de eerste stand geldt stilte. Veranderde gegevens over achterstallige verzoeken, kosten, verliezen of retouren kunnen aanleiding geven tot een privévoorstel. Eva gebruikt daarvoor haar bestaande afweging, terughoudendheid en regels voor gastgebruik. Een verversing zonder inhoudelijke wijziging geeft geen extra voorstel. Een wijziging kan ook betekenen dat een termijn verstreek.

Analyses hebben geen uitvoergereedschap. Eva controleert de status op het oorspronkelijke taaknummer, bedrijf en bewijs. Een gefaalde, onderbroken of verouderde analyse bewijst geen uitvoering. Bij een nieuwe zakelijke stand is het advies van een eerdere analyse historisch. De bestaande werkrij beheert resultaten en bewaartermijnen. Een profielwijziging of een afgeronde analyse geldt nooit als verkoop.

## Gegevens van een website of administratie

De bron levert een **volledige stand** per bedrijf voor dezelfde afgesproken meetperiode. Gebruik een vertrouwde lokale adapter die na authenticatie van de eigenaar diens bestaande `CompanyOffice` gebruikt. De applicatie leest uitsluitend de gevalideerde zakelijke velden. De eigenaarbinding en het doelbedrijf komen uit de lokale configuratie van de adapter. Een agent mag ze niet zelf uit een extern bericht afleiden.

```python
# Het geconfigureerde bedrijf moet al bestaan. De callback controleert de huidige bevoegdheid.
changed = office.publish(company_id, snapshot, now_utc, authorize)
```

Stuur naar de adapter bijvoorbeeld deze synthetische teststand.

```json
{
  "company_id": "studio-noord",
  "as_of": "2026-12-16T08:30:00Z",
  "requests": [
    {"id": "vraag1", "channel": "partner", "test": true, "status": "open", "due_at": "2026-12-17T10:00:00Z"}
  ],
  "orders": [
    {"id": "order1", "request_id": "vraag1", "channel": "partner", "test": true, "paid_cents": 8400, "refunded_cents": 2000, "direct_cost_cents": 5000}
  ],
  "channel_costs": {}
}
```

- Gebruik betekenisloze, stabiele identificaties. Lever nooit contactgegevens, betaalgegevens, inloggegevens of klantteksten aan. Elke aanvraag en order heeft een expliciete testvlag. Alleen echte kanaalkosten horen in `channel_costs`.
- Een open aanvraag heeft een reactietermijn met tijdzone. Een gesloten aanvraag heeft status `closed`. Een werkelijk betaalde gekoppelde order haalt de aanvraag uit de opvolging. Een volledige retour maakt de verkoop ongedaan, met behoud van gemaakte kosten.
- Alle bedragen zijn eurocenten exclusief btw. Bijdrage is ontvangen omzet na retouren min directe kosten en kanaalkosten. Een ontbrekend kostenveld is onbekend. Bevestig nul expliciet. De bijdrage omvat geen overige bedrijfskosten.
- De tijd van een stand mag niet teruglopen. Een herhaling met dezelfde gegevens is onschadelijk. Gebruik bij een correctie een nieuwe tijd. Ouderdom vanaf 48 uur, een foutieve bron, een ontbrekende bron of uitsluitend testdata verhindert een actuele conclusie.
- Voor een proef worden de door Eva opgestelde meetcodes als aparte kanalen aangeleverd. Eva vergelijkt bijdrage per aanvraag na afhandeling van beide groepen. Ontbrekende orderkoppelingen, kosten of open aanvragen houden de vergelijking open. Een verschil alleen bewijst geen oorzakelijk verband.
- De lokale invoergrens is 4 MB per volledige stand en 512 kanalen. Leg de meetperiode vooraf vast. Een nieuw tijdvak vraagt een bijpassend doel en eigen uitgangspunt. De bron blijft verantwoordelijk voor volledigheid en juiste kosten.

Zonder expliciet geconfigureerde aanlevering blijven verkoopcijfers onbekend. De software publiceert geen advertenties, doet geen uitgaven en benadert geen klanten. Test op een afgeschermde omgeving met de bedrijfsproeven in `development/tests/application/test_company_*.py` en de tijdelijke PostgreSQL-proef in `development/tests/postgres/test_company_management.py`.
