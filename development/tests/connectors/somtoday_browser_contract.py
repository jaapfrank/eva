"""Optional browser contract test. Intercept every request, including the first navigation."""
import tempfile
from pathlib import Path
from eva.adapters.connectors.somtoday import read_portal
from importlib import import_module

sync_playwright = import_module("playwright.sync_api").sync_playwright


def run_contract():
    tables = {
        "Rooster": (("Datum", "Tijd", "Vak", "Lokaal"), ("14 december", "09:30", "Duits", "B")),
        "Schoolwerk": (("Vak", "Voor", "Soort", "Opdracht"), ("Frans", "16 december", "Toets", "Unit 1")),
        "Resultaten": (("Vak", "Cijfer", "Weging", "Gemiddelde"), ("Rekenen", "7,3", "2", "7,9")),
    }
    def serve(route):
        label = route.request.url.split("/")[-1] or "Rooster"
        if label not in tables:
            return route.abort()
        heads, values = tables[label]
        html = ('<header><button aria-label="Geselecteerde leerling">Alex</button></header>'
                '<nav>' + ''.join(f'<a href="/{k}">{k}</a>' for k in tables) + '</nav>'
                f'<main><h1>{label}</h1><table><thead><tr>' + ''.join(f'<th>{v}</th>' for v in heads)
                + '</tr></thead><tbody><tr>' + ''.join(f'<td>{v}</td>' for v in values)
                + '</tr></tbody></table></main>')
        route.fulfill(status=200, body=html, content_type="text/html")
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(Path(tmp), channel="chromium", headless=True,
                                                    chromium_sandbox=True, service_workers="block")
        try:
            ctx.route("**/*", serve)
            assert read_portal(ctx, {"student": "Else"}) == {}
            out = read_portal(ctx, {"student": "Alex"})
            assert out["sections"] == ["lessons", "work", "grades"], out
            assert out["grades"][0]["weight"] == "2"
            assert out["lessons"][0]["when"] == "14 december 09:30"
            assert out["work"][0]["kind"] == "Toets"
            print("Isolated browser: three sections and wrong profile passed")
        finally:
            ctx.close()


def parent_contract(pw):
    """Simulated parent tabs including adjacent weeks, without any real traffic."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo("Europe/Amsterdam")).date()
    monday = today - timedelta(days=today.weekday())
    case = {"wrong_week": False, "switch": False}
    unexpected = []

    def serve(route):
        if route.request.url != "https://leerling.somtoday.nl/":
            unexpected.append(route.request.resource_type)
            return route.abort()
        week = monday.isocalendar().week + int(case["wrong_week"])
        days = "".join(f'<div class="dag"><span class="nummer">{(monday + timedelta(days=n)).day}</span>' +
            ('''<sl-rooster-huiswerk-stack><div class="card dagitems" onclick="tasks()">
              <p class="text">1/2 taken</p></div></sl-rooster-huiswerk-stack>''' if not n else "")
            + "</div>" for n in range(5))
        calendar = "".join(f"""<sl-rooster-week style="position:absolute;left:{x}px">
            <sl-rooster-dag><sl-rooster-item class="les"><div class="bovenregel">
            <span class="titel">{'Frans' if not x else 'Other week'}</span><hmy-pill>1e 9:05</hmy-pill></div>
            <div class="onderregel"><span class="locatie">C</span></div></sl-rooster-item></sl-rooster-dag>
            {'<sl-rooster-dag></sl-rooster-dag>' * 4}</sl-rooster-week>""" for x in (-800, 0, 800))
        html = """<meta charset="utf-8"><style>body{margin:0}.dagen,sl-rooster-week{display:flex}
        .dag,sl-rooster-dag{width:160px} sl-popup,sl-sidebar{display:block;position:fixed;top:200px}
        sl-laatste-resultaat-item,sl-vakgemiddelde-item{display:block}</style>
        <sl-header class="verzorger"><div class="menu-avatar"><div class="avatar shown">
        <div class="naam"><span id="student">Alex</span></div></div></div>
        <sl-tab-bar class="show"><sl-tab-item onclick="showTab('rooster')"><span>Rooster</span></sl-tab-item>
        <sl-tab-item onclick="showTab('cijfers')"><span>Cijfers</span></sl-tab-item></sl-tab-bar></sl-header>
        <main></main><div id="overlay"></div>
        <template id="rooster"><sl-rooster-week-header>
        <div class="weeknummer">Week WEEK_NO</div><div class="dagen">DAYS</div></sl-rooster-week-header>
        WEEKS</template>
        <template id="cijfers"><sl-cijfers>
        <hmy-tab onclick="averages()"><span>Vakgemiddelden</span></hmy-tab>
        <sl-laatsteresultaten>
        <sl-laatste-resultaat-item style="display:none"><div class="details"><span class="titel">Hidden</span></div>
        <div class="wegingcijfer"><span class="cijfer">9,0</span></div></sl-laatste-resultaat-item>
        <sl-laatste-resultaat-item>
        <div class="details"><span class="titel">Frans</span>
        <p class="subtitel">3 september • Titel</p></div>
        <div class="wegingcijfer"><span class="cijfer">6,5</span><div class="weging">2x</div></div>
        </sl-laatste-resultaat-item></sl-laatsteresultaten></sl-cijfers></template>
        <script>
        const main = document.querySelector('main'), panel = document.querySelector('#overlay');
        function showTab(tab) {
          history.pushState(null, '', '/'+tab);
          main.replaceChildren(document.getElementById(tab).content.cloneNode(true));
          if (tab==='cijfers' && SWITCH) document.querySelector('#student').innerText='Different';
        }
        function tasks() {
          panel.innerHTML=`<sl-popup><sl-rooster-huiswerk-dropdown-items>
          <sl-studiewijzer-item class="afgevinkt"><div class="info"><span class="titel">Done</span></div></sl-studiewijzer-item>
          <sl-studiewijzer-item><div class="info"><span class="titel" onclick="detail()">Frans</span></div>
          </sl-studiewijzer-item></sl-rooster-huiswerk-dropdown-items></sl-popup>`;
        }
        function detail(){
          panel.innerHTML=`<sl-sidebar><sl-studiewijzer-item-detail>
          <div class="header"><span class="titel">Frans</span><i class="sluiten" onclick="panel.replaceChildren()">x</i></div>
          <div class="onderwerp"><p>Unit 2</p></div>
          <section class="informatie"><div class="row datum"><span>DAY_LABEL</span></div>
          <div class="row type"><span class="omschrijving">Toets</span></div></section>
          <section class="inhoud"><div class="omschrijving"><sl-html-content>
          Kleuren https://example.invalid/link </sl-html-content></div></section>
          </sl-studiewijzer-item-detail></sl-sidebar>`;
        }
        function averages(){
          main.innerHTML='<sl-vakgemiddelden>'+['Frans','Engels'].map(v=>
          '<sl-vakgemiddelde-item><div class="vak"><span>'+v+'</span></div><div class="gemiddelde"><span class="cijfer">7,1</span></div></sl-vakgemiddelde-item>'
          ).join('')+'</sl-vakgemiddelden>';
        }
        </script>"""
        months = "januari februari maart april mei juni juli augustus september oktober november december".split()
        html = (html.replace("WEEK_NO", str(week)).replace("DAYS", days).replace("WEEKS", calendar)
                .replace("DAY_LABEL", f"maandag {monday.day} {months[monday.month-1]}")
                .replace("SWITCH", "true" if case["switch"] else "false"))
        route.fulfill(status=200, body=html, content_type="text/html")

    with tempfile.TemporaryDirectory() as tmp:
        ctx = pw.chromium.launch_persistent_context(Path(tmp), channel="chromium", headless=True,
                                                    chromium_sandbox=True, service_workers="block")
        try:
            ctx.route("**/*", serve)
            result = read_portal(ctx, {"student": "Alex"})
            assert result["lessons"] == [{"when": monday.isoformat()+" 09:05", "subject": "Frans", "room": "C"}], result
            assert len(result["work"]) == 1 and result["work"][0]["kind"] == "Toets"
            assert "Kleuren" in result["work"][0]["detail"] and "https" not in repr(result)
            assert result["grades"] == [dict(subject="Frans", result="6,5", average="7,1", weight="2x",
                                              when="3 september"), dict(subject="Engels", average="7,1")], result
            case["wrong_week"] = True
            assert read_portal(ctx, {"student": "Alex"})["sections"] == ["grades"]
            case.update(wrong_week=False, switch=True)
            assert read_portal(ctx, {"student": "Alex"}) == {}
            assert not unexpected, unexpected
            print("Isolated browser: parent calendar, tasks, results, wrong week and switched student passed")
        finally:
            ctx.close()


if __name__ == "__main__":
    run_contract()
    with sync_playwright() as pw:
        parent_contract(pw)
