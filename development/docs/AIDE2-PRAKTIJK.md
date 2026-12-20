# AIDE² in de praktijk

De bestaande heartbeat voert `bootstrap/outcome_replay.run` normaal elke vijf minuten uit.
Dezelfde privéselectie als bij de herbeoordeling van een gesprek bepaalt welke gegevens meetellen.
De huidige eigenaarstoegang, persoonlijke doelgroep, Hindsight-retentie, bronhash en opdracht moeten overeenkomen.
De meting gebruikt maximaal 192 recente toelatingen uit 14 dagen en bewaart de laatste 64 signalen.
Een nieuwe geldige momentopname verwijdert vervallen signalen. Na 30 minuten zonder geldige
controle stopt het advies. Een gast, ander persoon, project of gedeelde doelgroep krijgt het niet.

Het bestaande AIDE²-log bewaart per incident de afdrukken van bron en bereik, signaal, stapuitkomst,
opdrachtstatus, aantal stappen en verstreken milliseconden tot dat meetpunt. Geen tekst of argumenten.
Een vastgelegd antwoord (`reply_committed`) zegt alleen dat de antwoordfase is bereikt.
Bij ontbrekend bewijs blijft de uitkomst onbekend. `resumed` betekent dat een voorbereide stap
rechtstreeks is gecontroleerd zonder nieuwe aanroep. Het bewijst geen procesherstart.
Vertraagd bewijs telt vanaf twee tijdstikken na de aanroep of bij een verificatietime-out.
Een herhaalde, gelijke cataloguslezing met gelijk resultaat kan een omweg zijn.

## Van incident naar voorstel

1. De bestaande geïsoleerde uitvoerder vergelijkt twee versies van het lokale pakket
   `evidence-review` met dezelfde fictieve situaties. Het pakket kiest een hersteladvies.
   Alleen de gesloten, teruggelezen routetabel kan in de huidige beurt worden gebruikt.
   De uitvoerder krijgt geen privégegevens en kan geen dienst aanroepen.
2. De bestaande zoekboom bewaart hypothese, vorige poging, pakket- en proefafdruk,
   voor- en nametingen en score. Geen enkele situatie mag achteruitgaan in correctheid,
   conflicten of stappen. Er moet ten minste één fout, conflict of stap verdwijnen.
   Alleen tijdwinst, ontbrekende meetgegevens en gelijkspel leveren geen winnaar op.
   De vaste situaties meten routekeuze. De aparte integratietests controleren de adapters.
3. De gesprekskern controleert opnieuw de toegang. Alleen de werkelijk gekozen eerstvolgende
   stap met passend resultaat telt mee. Voor escalatie moet een gecontroleerde lezing
   daadwerkelijk negatief zijn, bij een bekende bron met dezelfde doelidentificatie.
   De volgende passende privébeurt kan het incident-ID voor lokaal kernonderzoek krijgen.
   Een recente succesvolle hercontrole trekt die mogelijkheid in.
   De MCP-planner bindt de precieze aanvraag kort en eenmalig aan die privécontext.
   Zelfstandig toepassen, terugzetten of publiceren via dit pad is geblokkeerd.
4. `stel_kern_pr_voor` maakt in een aparte Git-werkmap een lokaal voorstel met hypothese
   en bestaande pytest-doeltest. Bestandsgrenzen, eerder en nieuw gedrag in de syntaxboom,
   gevoelige gegevens, imports en de werkmapdiff worden gecontroleerd. Schema, opslag, rechten,
   geheimen, Lean-beleid en de evaluatie zelf zijn uitgesloten.

## Controle van de images

Een lokaal voorstel is nog niet vrijgegeven. Geef bij de gecontroleerde herbeoordeling van
dezelfde patch aan `Aide2CorePrProposalEngine.propose_core_change` de volledige, verschillende
lokale `baseline_image` en `candidate_image` mee. De verplichte gedragstest en de integratieproeven
voor herbeoordeling, voorkeuren en de Lean 4-gouden vectoren met echte Rust-ABI moeten zonder
overgeslagen gevallen slagen. De bronmanifesten van beide images moeten overeenkomen.
Daarna voert de controle deze opdracht uit met de twee onveranderlijke image-ID's.

```sh
python -I development/tools/rehearse_compose_update.py "$BASELINE" "$CANDIDATE"
```

Pas bij exitcode 0 én bevestigde staging van beide diensten geldt
`image_rehearsal_passed=true` met de bewijsafdrukken. De proef gebruikt tijdelijke volumes.
De echte uitrol is een aparte beheerhandeling. Zowel de proef als
`development/tools/update_compose_runtime.py` weigert afwijkende migratie- of opslagmanifesten.
Een voorstel verandert de draaiende installatie nooit zelf.

## Dagelijkse controle

Controleer in het besloten eigenaarrapport de vensters voor geadviseerde en gewijzigde keuzes,
de bewezen volgende stappen en de werkelijk gemeten modeltijd, toolaanroepen en tokens.
Een nul zonder gemeten beurten is geen kostenmeting. Vergelijk alleen vergelijkbare opdrachten.
Houd mislukte, onvolledige en onbewezen taken apart en controleer bij herhaling ook op dubbele effecten.
Vergelijk pas kosten met bekende tarieven. De meetgegevens zijn geen bewijs dat een advies de oorzaak was.
