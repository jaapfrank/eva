# School in het eigen gesprek

De gekoppelde leerling kan in de privéchat van de ingebouwde Telegram-ontvanger
`/school`, `/rooster`, `/huiswerk` en `/cijfers` gebruiken. De laatste controle staat
bovenaan. Een niet gelezen onderdeel blijft als zodanig herkenbaar. Een regel
selecteren bij Beantwoorden geeft de opdracht mee aan het gesprek. Het overzicht
met resultaten blijft buiten de automatische gesprekscontext. Een open chat op
een ander account heeft geen toegang. De leerling kan zelf een oefenmoment vragen.

Met `/cijfers` staan de zichtbare resultaten per vak bij elkaar. Vraag bijvoorbeeld
‘Wat zijn mijn cijfers voor wiskunde?’ of gebruik `/cijfers Wiskunde`. Bij een
lange lijst staat het vervolgcommando onderaan. Iedere pagina controleert de
persoon en de actualiteit opnieuw. De volgorde binnen een vak, weging en eventuele
gemiddelden komen uit het portaal. Eva rekent geen eigen rapportcijfer uit.
Het bericht blijft in de privéchat van de leerling bij Telegram staan.

Een losse foto met als bijschrift `schoolwerk` of `Somtoday` werkt ook zonder
ouderprofiel. Stuur alleen de relevante uitsnede. Eva leest de foto met Pillow
en Tesseract (nld en eng) en geeft de herkende tekst in dezelfde privéchat terug.
Controleer datum en nummers. Alleen door op de tekst te antwoorden wordt die
tekst als citaat aan Eva's gesprek aangeboden. De foto blijft wel bij Telegram.

## Lokale ouderkoppeling

Het gezinshoofd kiest de leerling. Gebruik voor de lokale installatie een
afzonderlijke map met modus 0700, standaard `~/.local/share/eva-school`, met
een eigen `env` met Playwright voor Python en bijpassende Chromium, en een
privémap `profile`. De geteste combinatie gebruikt Playwright 1.65.2. Open
`src/tools/eva-school-login.sh` of de geïnstalleerde ingang **Eva - Somtoday**.
Log zelf in, kies de leerling en sluit het venster. Plak geen cookies, codes,
persoonlijke agendakoppelingen of wachtwoorden in de chat.

Alleen het lokale beheerbestand `EVA_FAMILY_LIFE_FILE` van de kern bevat
`school` met de velden `enabled`, `sync`, `directory`, `principal`, `binding`
en `student`. De laatste drie komen uit dezelfde actieve persoonskoppeling.
Gebruik indien nodig `portal_name` voor de volledige zichtbare leerlingnaam.
Bij uitschakelen van `sync` vervalt ook de leesroute. De laatste gecontroleerde
momentopname staat in `school.json` met modus 0600 buiten Git. Bij een mislukte
lezing vervangt een onbeschikbaarheidsmelding de gegevens.

De bestaande heartbeat controleert overdag tussen 06.00 en 22.00 uur in Nederland
eens per 45 minuten. De lokale login maakt de vorige weergave meteen ongeldig.
Sluit na het inloggen het aparte venster. Een open venster verbruikt geen
verversbeurt. De eerstvolgende huiscontrole na het sluiten kan overdag
opnieuw lezen. De toegang tot de school bepaalt hoelang de sessie geldig blijft.

Het korte overzicht geeft komende lessen en werk voorrang. Een komende toets
blijft waar mogelijk zichtbaar, ook bij een lange lijst opdrachten. Een vraagteken
achter een datum betekent dat Eva die niet kon plaatsen. De volgorde in
`/rooster` en `/huiswerk` blijft die van de bron. Een verstreken datum zegt niets
over de voltooiing van een opdracht.

Een open profiel, gastenmodus, ontbrekende identiteit,
verlopen momentopname of onduidelijke leerlingselectie blokkeert de weergave.
Eva controleert de exacte leerlingnaam vóór en na elke weergave.
Het ouderportaal toont de huidige week. Eva koppelt roosterblokken aan de
zichtbare dagkolommen, opent taken die nog niet zijn afgevinkt en vergelijkt
de datum en het vak in het detailvenster met de gekozen taak. Deze lezer
wijzigt geen taakstatus. De compacte weergave toont maximaal 220 tekens per
opdracht, `/huiswerk` maximaal 1200. Een weglating wordt met … aangegeven.
Langere lijsten kunnen via het vervolgcommando worden doorgebladerd.

`/cijfers` combineert de zichtbare laatste cijfers en de afzonderlijke
vakgemiddelden. Een vak met alleen een gemiddelde telt niet mee als extra
resultaat. Historische rapporten en latere roosterweken vallen buiten deze
weergave. Bij andere portaalversies ondersteunt de lezer ook gelabelde tabellen.
De afgeschermde browserproef in
`development/tests/connectors/somtoday_browser_contract.py` controleert beide
varianten, wisseling van leerling, verborgen resultaten en een onjuiste week.
Verifieer daarnaast de werkelijke ouderpagina en de ontvanger zonder privétekst te loggen.

De [standaard agendakoppeling](https://somtoday-servicedesk.zendesk.com/hc/nl/articles/6925153339025-iCalendar-token-kopi%C3%ABren-vanuit-Somtoday)
levert alleen roosterafspraken.
