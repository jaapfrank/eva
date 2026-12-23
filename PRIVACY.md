# Privacyverklaring voor Eva

Eva draait op een server die jij of je beheerder beheert. Deze verklaring beschrijft de software en de MCP-gateway. De beheerder van jouw installatie kiest de modelaanbieder, de gekoppelde diensten en wie toegang krijgt. Vraag die beheerder welke opties bij jou actief zijn voordat je gevoelige gegevens deelt.

## Welke gegevens gebruikt Eva?

| Functie | Gegevens en doel |
| --- | --- |
| Gesprekken en geheugen | Eva gebruikt berichten, bijlagen, accountkoppelingen en eerdere gesprekken om je te herkennen, context op te halen en te antwoorden. |
| Opdrachten en MCP | Toolnamen, argumenten, resultaten, tijdstippen, foutmeldingen en ontvangstbewijzen kunnen in de taakgeschiedenis terechtkomen. Daarmee kan Eva werk hervatten en controleren wat er is gebeurd. |
| Huis en gedeelde schermen | Netwerkdetectie kan apparaatadressen en eigenschappen vastleggen. Gekoppelde apparaten leveren bijvoorbeeld sensorwaarden. Een gezinsbord kan notities, boodschappen en afspraken tonen aan iedereen die het scherm ziet. |
| Spraak, camera en herkenning | Als deze functies aanstaan, kan Eva audio, transcripties, beelden en kenmerken van stemmen of gezichten verwerken voor gesprekken, herkenning en meldingen. Informeer ook huisgenoten en bezoekers. |
| Koppelingen | Eva gebruikt ingestelde tokens en inloggegevens om diensten namens jou te benaderen. Vul geheimen in via de daarvoor bestemde kluis of het koppelvenster. Houd ze uit chatberichten en gewone toolargumenten. |

## Waar gaan gegevens heen?

De installatie gebruikt onder meer PostgreSQL, lokale bestanden en de ingestelde Hindsight-geheugendienst. Wie de server, database of back-ups beheert, kan toegang hebben tot opgeslagen gegevens. De keuze van persoon, kanaal en publiek bepaalt welke informatie Eva in een gesprek beschikbaar stelt.

Bij gebruik van een externe taal- of spraakdienst kunnen de vraag, relevante context, audio en toolresultaten naar die aanbieder gaan. Bij een MCP-aanroep ontvangt de aangesloten client het resultaat. Een koppeling met bijvoorbeeld Telegram, e-mail, agenda, Home Assistant of GitHub wisselt de gegevens uit die voor de opdracht nodig zijn. Een webverzoek geeft de bezochte server onder meer het netwerkadres van de aanvrager en de opgevraagde URL. Voor verwerking en bewaring bij andere diensten gelden hun eigen afspraken.

## Bewaren, corrigeren en verwijderen

De bewaartijd verschilt per gegevenssoort, installatie en dienst. Gesprekken, herinneringen, taakbewijzen en bestanden kunnen na het gesprek beschikbaar blijven. De beheerder kan de ingestelde bewaartermijnen, opgeslagen gegevens en back-ups controleren.

Neem voor inzage, correctie, verwijdering of het intrekken van toegang privé contact op met de beheerder van jouw installatie. Vermeld het kanaal en de datum van de betreffende opdracht. Wie zelf beheert, kan ongebruikte koppelingen uitschakelen, sleutels bij de aanbieder intrekken en ook de gekoppelde diensten en back-ups controleren. Ontkoppelen wist eerder verzonden gegevens niet automatisch.

Meld algemene softwareproblemen via de [projectpagina](https://github.com/jaapfrank/eva). Deel in openbare meldingen uitsluitend fictieve gegevens.
