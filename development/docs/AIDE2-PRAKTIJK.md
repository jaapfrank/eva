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

Op het **lokale eigenaarsdashboard** toont **Gesprekken en uitvoering** de laatste 30 geschikte privébeurten.
De inhoud wordt pas opgevraagd na openklappen via `POST /internal/v1/dashboard/work/traces`.
De lokale eigenaarstoets bindt methode, pad en afzender. De gedeelde schermkoppeling geeft geen toegang.
De gedeelde tijdlijn van PostgreSQL blijft de bron. Van maximaal 64 recente kandidaten uit 14 dagen
verschijnt alleen tekst met een geldige, bewaarde privébron. Bij uitval vóór het vastleggen van
een antwoord en geheugenbron toont Eva alleen de processtappen van de eigen dashboard- of Telegram-beurt. Verwijderde, gedeelde en
projectgebonden inhoud, geciteerde berichten en media blijven buiten deze weergave.
Een beurt die uitsluitend op het toestel bestaat is niet terug te halen uit de kern.
De weergave kort beide teksten af op 500 tekens en schermt bij een vermoeden van een geheim
beide kanten af. Er komt geen kopie in AIDE² of de systeemlog.

De tijdlijn toont maximaal 256 recente voorgrondstappen per beurt, plus gekoppelde digitale
achtergrondpogingen uit de laatste 64 taken. Een bevestiging door Telegram bewijst dat het kanaal
het bericht aannam. Een tool kan nog een conflict melden of op bewijs wachten. Controleer bij een
onzekere bezorging eerst de bestemming. Controleer bij een conflict eerst de werkelijke toestand.
De tijdlijn voert niets opnieuw uit.

Het praktijkoverzicht telt per behouden incident de laatste 32 unieke adviesmomenten.
Herlezing na een correctie telt alleen bij dezelfde bronbeurten en hetzelfde eenduidige object.
Verdwijnt die bron, dan vervalt de onderbouwing voor escalatie. Doorlooptijd van een modelbeurt
en verstreken tijd tot een incident zijn verschillende metingen. De tijdstippen in het log
hebben een resolutie van één seconde.

## Naslag en actueel nieuws

De lokale catalogus bij `discover_tools` is optioneel. Een zoekterm levert hoogstens vier verwijzingen.
`skill:pocock-tdd` en `skill:vanhorn-last30days` openen de eerste tekstpagina. Volg `next_query` voor het vervolg.
De brede index bevat uitsluitend metadata en bronlinks. De twee andere collecties bevatten ook
de oorspronkelijke instructies en Markdown-bijlagen. De lezer controleert de inhoud per bestand.
Referentietekst verleent geen bevoegdheden. Er worden geen meegeleverde programma's geïnstalleerd.
Gebruik voor uitvoerbare versies de normale pakketcontrole en de bestaande uitvoerder.

De beheerder kan de index als de lokale Eva-gebruiker reproduceren vanuit de vastgezette versies.
Voer dit uit vanuit de projectmap in Bash. De doelmap moet nieuw zijn.
Controleer de inhoud en de licenties voordat de map als `skill-library` in de besloten
`work/model-providers`-map beschikbaar wordt gemaakt.

```bash
umask 077
inputs=$(mktemp -d)
gh api 'repos/sickn33/agentic-awesome-skills/contents/skills_index.json?ref=72acc7330fc34dfbb871d0cce2c20f55ba12e00c' -H 'Accept: application/vnd.github.raw+json' > "$inputs/0"
gh api repos/mattpocock/skills/zipball/6634aff3416b6cd9cc6ac825ab68349096ff35eb > "$inputs/1"
gh api repos/mvanhorn/last30days-skill/zipball/827d1080b3dfde26158dc8705176d3dfbef8061c > "$inputs/2"
python src/tools/build_reference_library.py "$inputs" "$inputs/skill-library"
```

Voor algemene Nederlandse nieuwsvragen probeert de bestaande openbare zoekactie eerst
recente NOS-koppen met bronlinks. Bij onvoldoende actuele koppen en voor specifieke
onderzoeksvragen blijft de gewone zoekroute beschikbaar. Deze actualiteitscontrole is
onafhankelijk van de methode voor onderzoek over dertig dagen.
