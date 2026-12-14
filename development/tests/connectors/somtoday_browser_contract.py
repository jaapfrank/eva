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


if __name__ == "__main__":
    run_contract()
