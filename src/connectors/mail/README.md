# E-mail via AgentMail

De [AgentMail-provider](../../eva/providers/agentmail.py) gebruikt de ingestelde mailbox van Eva. Voor een nieuw bericht kiest de eigenaar in de Cockpit één ontvanger en controleert daar de tekst en eventuele tekstbijlagen voor verzending. Bij een antwoord controleert Eva de oorspronkelijke afzender opnieuw. Een antwoord gaat alleen naar die afzender. De Cockpit ondersteunt maximaal vijf UTF-8-bestanden van het type `.txt` of `.md`, samen maximaal 4 MiB.

## Een taakresultaat naar jezelf sturen

Deze optie staat standaard uit. De beheerder kan `EVA_OWNER_RESULT_MAIL_FILE` bij de kern instellen op het absolute pad van een lokaal JSON-bestand buiten de repository. Geef uitsluitend de gebruiker van het proces leesrechten, bijvoorbeeld met modus 0600. Gebruik onderstaande velden en vervang de voorbeeldwaarden.

```json
{
  "contract": "OwnerResultMail/v1",
  "enabled": true,
  "mandate_id": "<nieuwe UUID voor deze toestemming>",
  "tenant_id": "<EVA_RUNTIME_TENANT_ID>",
  "installation_id": "<EVA_RUNTIME_INSTALLATION_ID>",
  "principal_id": "<EVA_RUNTIME_PRINCIPAL_ID>",
  "principal_binding_id": "<EVA_DASHBOARD_PRINCIPAL_BINDING_ID>",
  "sender": "<EVA_AGENTMAIL_INBOX_ID>",
  "recipient": "eigenaar@example.invalid"
}
```

Vraag in een privégesprek bijvoorbeeld “Vergelijk deze opties en mail mij je bevindingen.” De [bezorging](../../eva/adapters/postgres/owner_result_mail.py) wordt bij het aannemen van die digitale taak vastgelegd. Alleen een succesvol afgeronde opdracht komt in aanmerking. Bij een expliciet gevraagde bijlage of een tekst van meer dan 16.000 UTF-8-bytes levert Eva het resultaat als tekstbestand. Een model kan het vaste ontvangstadres niet wijzigen.

Zet `enabled` op `false` om de toestemming in te trekken. Gebruik voor nieuwe toestemming een nieuwe `mandate_id`. Eva controleert de oorspronkelijke opdracht, de eigenaar en de instelling opnieuw voor verzending. Eerdere opdrachten krijgen achteraf geen verzendopdracht. Een al aangeboden e-mail kan niet worden teruggeroepen.

| Taakveld `owner_mail` | Betekenis |
| --- | --- |
| ontbreekt | Er is geen automatische bezorging vastgelegd. |
| `pending` | De aanvraag wacht op het resultaat of de verzendronde. |
| `submitting` | Eén proces heeft de verzending opgepakt. |
| `accepted` | AgentMail heeft het bericht aangenomen. Ontvangst in de inbox is daarmee nog niet bewezen. |
| `blocked` | De voorwaarden voor verzending waren niet vervuld. |
| `recipient_suppressed` | AgentMail blokkeert het ontvangstadres. Laat de blokkade door AgentMail beoordelen. |
| `rejected` | AgentMail heeft het bericht geweigerd. Je kunt het resultaat in Eva opvragen. |
| `uncertain` | De verzenduitkomst is onzeker. Controleer de verzonden berichten voordat je iets opnieuw verstuurt. |
