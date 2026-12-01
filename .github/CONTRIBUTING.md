# Samenwerken aan Eva2 met GitHub Issues, Branches & CI

Deze werkafspraak zorgt ervoor dat **meerdere chats / laptops** veilig tegelijk problemen kunnen oplossen zonder dubbel werk of elkaars wijzigingen te overschrijven. Ze sluit direct aan op [AGENTS.md](../AGENTS.md).

## 1. Eén bron voor open taken en ideeën
- **Issues:** https://github.com/jaapfrank/eva/issues
- **Milestones:** https://github.com/jaapfrank/eva/milestones
- **Kanban-bord (`Eva2 · Werkbord`):** https://github.com/users/jaapfrank/projects/1

## 2. Spelregels vóór je code aanpast
1. **Haal eerst de laatste stand op:** `git fetch origin` en bekijk open issues + open PR's (`gh issue list`, `gh pr list`).
2. **Claim een issue vóór je begint:**
   - Voeg het label `in-progress` + jouw chatlabel (`agent-laptop-jaap` of `agent-dev-chat`) toe aan het issue **én** zet de kolom op het Kanban-bord (`Eva2 · Werkbord`, Project `#1`) direct op **`In Progress`** (en na merge/sluiten op **`Done`**, of bij heropenen terug naar **`Todo`**/`In Progress`).
   - Plaats een korte comment met welke bestanden je verwacht te raken.
   - Pak nooit een issue op dat al `in-progress` heeft of waarvan de bestanden overlappen met een andere actieve PR.
3. **Werk altijd op een eigen branch** vanaf `origin/main`, bijv.:
   - `fix/issue-6-will-shadow-burn`
   - `feat/issue-4-wyoming-stt`
4. **Open een Pull Request naar `main`:**
   - Zet `Fixes #<nummer>` in de PR-beschrijving zodat GitHub het issue automatisch sluit na merge.
   - Vervang het label `in-progress` door `klaar-voor-review` zodra de PR staat.
   - Wacht tot **Eva2 CI** groen is (syntax, kritieke Ruff-check op gewijzigde bestanden, secret-guard en snelle unit/API-tests).
5. **Live installeren op WSL (`/opt/eva2`) — één tegelijk:**
   - Pas ná merge naar `main` (en na controle dat er geen actieve beoordeling/taak loopt) wordt de live installatie bijgewerkt en geverifieerd.

## 3. Privacy (altijd verplicht)
Nooit geheimen, API-keys, wachtwoorden, privégesprekken, familienamen, Telegram-ID's of privé-LAN-IP's plaatsen in issues, PR's, commits of documentatie.
