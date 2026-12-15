# Samenwerken aan Eva

Begin bij [het ontwikkelplan](https://github.com/jaapfrank/eva/issues/194) en de [open issues](https://github.com/jaapfrank/eva/issues?q=is%3Aissue%20is%3Aopen). Deelnemers met toegang gebruiken ook [Project 1](https://github.com/users/jaapfrank/projects/1). Houd de afspraken in [AGENTS.md](../AGENTS.md) aan. Het [productwerkbord](../development/design/product/execution-workboard-v1.json) bewaart de oorspronkelijke doelen en acceptatiecriteria.

## Een taak oppakken

1. Zoek de gebruikersvraag in open issues en PR’s. Vul een bestaande taak aan als dezelfde uitkomst al is beschreven.
2. Beschrijf één waarneembare uitkomst per issue. Kies één prioriteit en vermeld de relevante koppeling of functie. Een fout krijgt `bug`, een uitbreiding `enhancement`.
3. Stem de geraakte bestanden af en werk vanaf de actuele `main` op een eigen branch. Zet een actieve taak op `In Progress` en gebruik `in-progress` met het passende teamlabel (`agent-laptop-jaap` of `agent-dev-chat`). Laat een taak zonder actieve uitvoering op `Todo`.
4. Open een concept-PR en verwijs met `#nummer` naar het issue. Gebruik `Fixes #nummer` alleen als alle criteria zijn gehaald en samenvoegen het werk werkelijk afrondt. Houd openstaande praktijkproeven zichtbaar.
5. Voeg verwacht en werkelijk resultaat toe, inclusief een foutgeval. Controleer de [CI](workflows/ci.yml) en gebruik `klaar-voor-review` zodra de wijziging beoordeeld kan worden. Sluit een taak met het bewijs en zet de kaart op `Done`.

## Publiceren en installeren

Gebruik fictieve invoer. Houd sleutels, koppelcodes, beelden van personen, privégesprekken, namen en netwerkadressen buiten GitHub.

Een geslaagde test, installatie en beoordeling door de gebruiker zijn aparte stappen. Volg bij installatie de afspraken voor de gedeelde kern in [AGENTS.md](../AGENTS.md). Controleer eerst of er nog gesprekken, beoordelingen of taken lopen.
