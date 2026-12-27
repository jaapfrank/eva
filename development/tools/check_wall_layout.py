"""Offline responsive check. Run with PYTHONPATH=src and Playwright Chromium and WebKit."""
from importlib import import_module
from pathlib import Path
from urllib.parse import urlsplit

from eva.adapters.api.wall_dashboard_html import WALL_DASHBOARD_HTML

VIEWPORTS = ((320, 640), (390, 844), (568, 320), (640, 320), (721, 360), (844, 390), (768, 1024), (1024, 768),
             (820, 1180), (1180, 820), (1280, 800), (1401, 900), (1920, 1080))
TYPES = ("calendar", "notes", "tasks", "groceries", "weather_clock", "timers", "home_status")
VIEW_JS = Path(__file__).resolve().parents[2] / "src/eva/adapters/api/dashboard_static/eva-wall-view.js"
OVERFLOW = """selectors => [...document.querySelectorAll(selectors)]
    .filter(e => e.clientWidth > 0 && e.scrollWidth > e.clientWidth + 1)
    .map(e => [e.id || e.className, e.scrollWidth - e.clientWidth])"""


def check(browser, layout):
    errors = []
    page = browser.new_page(has_touch=True, service_workers="block")
    page.set_default_timeout(3000)
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    snapshot = {
        "language": "nl-NL", "today": "2026-03-16",
        "config": {"title": "Familieoverzicht met veel extra agendaonderdelen", "wake_word_enabled": False, "layout": layout,
                   "widgets": [{"type": t, "title": t, "size": "large" if t == "calendar" else "normal",
                                "enabled": True} for t in TYPES],
                   "members": [{"name": "Familie", "id": "gezin", "color": "#fefefe"}]},
        "events": [{"title": "Voorjaarsbijeenkomst met de buurtvereniging",
                    "date": "2026-03-16", "start_time": "13:15"}],
    }

    def serve(route):
        url = urlsplit(route.request.url)
        if url.netloc != "eva.invalid":
            return route.abort()
        if url.path == "/wand":
            return route.fulfill(content_type="text/html", body=WALL_DASHBOARD_HTML)
        if url.path.endswith("/snapshot"):
            return route.fulfill(json=snapshot)
        if url.path.endswith(".js"):
            # No device, audio or external services in a browser layout test.
            script = VIEW_JS.read_text(encoding="utf-8") if url.path.endswith("/eva-wall-view.js") else ""
            return route.fulfill(body=script, content_type="text/javascript")
        return route.fulfill(json={})

    page.route("**/*", serve)
    page.goto("https://eva.invalid/wand")
    page.wait_for_selector(".cal-day")
    assert page.locator(".cal-day").count() == 7 and page.locator(".widget-card").count() == len(TYPES)
    page.evaluate("""() => {
        document.querySelector('#wall-engine').textContent = 'ChatGPT Mini ▾';
        const pill = document.querySelector('#eva-speaker-pill');
        pill.hidden = false;
        pill.textContent = 'Proefpersoon met lange naam';
    }""")
    for width, height in VIEWPORTS:
        page.set_viewport_size({"width": width, "height": height})
        scope = (browser.browser_type.name, layout, width, height)
        bad = page.evaluate(OVERFLOW, ".wall-shell,.topbar,.eva-dock,.top-actions,.column-stack,"
                            ".widget-card,.cal-day,.inline-form,.cal-grid,.cal-day-head,.cal-event")
        assert not bad, (scope, bad)
        assert page.locator("#eva-quick-input").evaluate("el => el.clientWidth") >= 140, scope
        assert page.locator("#eva-quick-input").evaluate("el => el.clientHeight") >= 32, scope
        assert page.locator("#board-main").evaluate("el => el.clientHeight") > 100, scope
        page.locator("#btn-customize").tap()
        assert page.locator("#drawer-backdrop").is_visible()
        assert not page.locator("#native-apk-section").is_visible()
        bad = page.evaluate(OVERFLOW, ".drawer-panel,.drawer-section,.widget-cfg-row,.inline-form")
        assert not bad, (scope, bad)
        page.locator("#drawer-close").tap()
        assert not page.locator("#drawer-backdrop").is_visible()
        page.locator(".widget-head button", has_text="+ Afspraak").tap()
        assert page.locator("#event-modal").is_visible()
        bad = page.evaluate(OVERFLOW, "#event-modal .modal-card, #event-modal .inline-form")
        assert not bad, (scope, bad)
        page.locator("#event-modal-close" if width == 640 else "#event-modal-cancel").tap()
        assert not page.locator("#event-modal").is_visible()
        assert not errors, (scope, errors)
    page.close()
    print(browser.browser_type.name, layout, len(VIEWPORTS), "passed", flush=True)


if __name__ == "__main__":
    with import_module("playwright.sync_api").sync_playwright() as pw:
        for engine in (pw.chromium, pw.webkit):
            with engine.launch() as browser:
                for layout in ("agenda-focus", "burrow-grid", "compact-portrait"):
                    check(browser, layout)
