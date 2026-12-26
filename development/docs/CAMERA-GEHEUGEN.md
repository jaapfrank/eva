# Geheugen van de lokale beeldcontrole

De detector zoekt eerst naar bruikbare gezichten. Voor tellen en voor een beeld zonder bruikbare herkenningspunten wordt het zwaardere herkenningsmodel niet geopend. De controlesommen van de lokale modellen, de drempels en de beeldbewerking zijn ongewijzigd. Bij het openen van de herkenningssessie controleert Eva de inhoud opnieuw. Een onbeschikbaar model geeft bij de beeldanalyse een melding van onbeschikbaarheid.

De herkenningssessie blijft na de laatste berekening nog vijf seconden beschikbaar. Een tweede berekening binnen die tijd gebruikt dezelfde sessie. Vrijgave en berekening gebruiken hetzelfde slot. De detector houdt zijn bestaande rusttermijn. Na een reeks beelden vraagt Eva de lokale geheugenbeheerder ongebruikte ruimte terug te geven. Het besturingssysteem bepaalt het resultaat.

## Proef op Linux

Gebruik de normale ontwikkelomgeving met de bestaande, gecontroleerde CPU-modellen. De meting leest geen camera of personenregister en maakt geen netwerkverbinding. De proef gebruikt een effen beeld. Voor de tweede fase worden synthetische herkenningspunten ingevoerd zodat de echte lokale berekening tweemaal kan draaien.

```sh
PYTHONPATH=src MALLOC_ARENA_MAX=2 python development/tools/measure_camera_memory.py
```

Drie paren met hetzelfde meetprogramma in een nieuw proces per meting op 26 december. De oude lokale versie gebruikte beide modellen vanaf de start. Het nieuwe pad laadt herkenning op verzoek.

| Maatstaf | Voor | Na |
| --- | ---: | ---: |
| Leeg beeld, inclusief opstart | 445–490 ms | 183–200 ms |
| Resident na leeg beeld | 352–399 MiB | 83 MiB |
| Eerste herkenning na het lege beeld | 93–137 ms | 423–432 ms |
| Tweede herkenning | 123–136 ms | 123–125 ms |
| Resident na 5,5 seconden rust | 354–401 MiB | 86 MiB |
| Hoogste gemeten procesgebruik | 409–447 MiB | 414–415 MiB |

De controlewaarde van de synthetische uitkomst was in alle zes processen gelijk. De eerste herkenning na vrijgave kost opnieuw laadtijd. De proef onderbouwt lager geheugen tussen gebeurtenissen. De piek tijdens herkenning kan hoog blijven. Voor herkenningskwaliteit op echte foto's en timing op het fysieke scherm zijn afzonderlijke proeven nodig.
