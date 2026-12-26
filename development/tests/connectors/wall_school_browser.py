"""Offline Chromium check for both real school entry points. Run with PYTHONPATH=src."""
from __future__ import annotations

from importlib import import_module
from tempfile import TemporaryDirectory
from threading import RLock
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from fastapi import HTTPException
from fastapi.testclient import TestClient

from eva.adapters.api.appliance_wizard import create_appliance_wizard_app

sync_playwright = import_module("playwright.sync_api").sync_playwright

API = "/internal/v1/appliance/wall-dashboard/school"
JS = API + ".js"
FIXTURE = {
    "available": True, "student": "Proefleerling", "checked_at": "2026-03-16T08:30:00+01:00",
    "sections": ["lessons", "work", "grades"],
    "lessons": [
        {"subject": "Nederlands", "when": "2026-03-16 08:30", "room": "A1.03"},
        {"subject": "Aardrijkskunde", "when": "2026-03-16 09:20", "room": "B2.04"},
        {"subject": "Beeldende vorming", "when": "2026-03-17 10:30"},
    ],
    "work": [{"subject": "Geschiedenis", "when": "2026-03-17", "kind": "Toets",
              "detail": "<img src=x onerror=alert()> " + "Lees hoofdstuk 3. " * 60}],
    "grades": [
        {"subject": "Nederlands", "result": "8,4", "average": "7,3", "weight": "2x", "when": "12 mrt", "new": True},
        {"subject": "Nederlands", "result": "6,8", "average": "7,3", "weight": "1x", "when": "4 mrt"},
        {"subject": "Nederlands", "average": "7,3"},
        {"subject": "Wiskunde", "average": "7,9"},
        {"subject": "Biologie", "result": "V", "when": "3 mrt"},
    ],
}


def exercise(browser, client, path, width, height):
    page = browser.new_page(viewport={"width": width, "height": height}, has_touch=True, service_workers="block")
    page.clock.install()
    errors, calls = [], []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    status, payload = 200, FIXTURE

    def read_school(service, config):
        if status != 200:
            raise HTTPException(status)
        return payload

    def serve(route):
        request = route.request
        url = urlsplit(request.url)
        if url.netloc != "eva.invalid":
            route.abort()
        elif request.is_navigation_request() and request.frame == page.main_frame:
            # Exercise the shipped HTML/CSS and deferred asset without the live mic,
            # 3D renderer, external resources or any other dashboard traffic.
            html = client.get(path)
            assert html.status_code == 200 and "Proefleerling" not in html.text
            route.fulfill(content_type="text/html", body=html.text, headers={
                "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; connect-src 'self'"
            })
        elif url.path == JS:
            response = client.get(JS)
            assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
            route.fulfill(content_type="text/javascript", body=response.content)
        elif url.path == API:
            calls.append((request.method, url.query, request.post_data))
            with patch("eva.adapters.api.wall_school._read", read_school):
                response = client.get(API)
            if status == 200:
                assert "no-store" in response.headers["cache-control"]
            route.fulfill(status=response.status_code, json=response.json())
        else:
            route.abort()

    page.route("**/*", serve)
    page.add_init_script("""
        const getData = window.fetch;
        window.requests = [];
        window.fetch = async (url, opts) => {
          requests.push([opts.credentials, opts.cache, opts.referrerPolicy]);
          const res = await getData(url, opts);
          if (window.hold) await new Promise(resolve => window.release = resolve);
          return res;
        };
    """)
    page.goto("https://eva.invalid" + path)
    assert page.locator('script[src="' + JS + '"][defer]').count() == 1
    trigger = page.get_by_role("button", name="School", exact=True)
    dialog = page.locator("#eva-school")
    panel = dialog.get_by_role("tabpanel")
    close = page.get_by_role("button", name="Sluiten", exact=True)
    refresh = page.get_by_role("button", name="Verversen", exact=True)

    def verify_clear():
        assert not dialog.is_visible()
        assert "Proefleerling" not in dialog.text_content()
        assert not dialog.locator("#eva-school-panel").text_content()

    def fits():
        assert dialog.evaluate("d => d.scrollWidth <= d.clientWidth && d.scrollHeight <= d.clientHeight")
        assert panel.evaluate("p => p.scrollWidth <= p.clientWidth")

    def start():
        trigger.tap()
        panel.get_by_text("Nederlands").wait_for(timeout=3000)

    assert not calls
    assert trigger.evaluate("b => b.getBoundingClientRect().right <= innerWidth && b.getBoundingClientRect().height >= 44")
    start()
    assert "08:30" in panel.inner_text() and "A1.03" in panel.inner_text()
    fits()
    page.keyboard.press("ArrowRight")
    assert "Toets" in panel.inner_text() and "<img" in panel.inner_text()
    assert not panel.locator("img").count()
    fits()
    dialog.get_by_role("tab", name="Cijfers").tap()
    text = panel.inner_text()
    assert all(t in text for t in ("8,4", "Weging 2x", "12 mrt", "Wiskunde", "7,9"))
    assert text.count("7,3") == text.count("Nieuw") == 1
    assert "7,6" not in text and len(calls) == 1
    fits()
    close.tap()
    verify_clear()
    assert trigger.evaluate("b => b === document.activeElement")
    start()
    page.keyboard.press("Escape")
    verify_clear()
    start()
    page.evaluate("document.body.classList.add('guest-mode')")
    verify_clear()
    page.evaluate("document.body.classList.remove('guest-mode')")
    for event in ("offline", "school:locked", "pagehide"):
        start()
        page.evaluate("event => window.dispatchEvent(new Event(event))", event)
        verify_clear()
    start()
    page.evaluate("""Object.defineProperty(document,'hidden',{value:true, configurable:true});
                     document.dispatchEvent(new Event('visibilitychange')); delete document.hidden;""")
    verify_clear()
    if path == "/wand":
        start()
        page.evaluate("document.querySelector('#screensaver').classList.add('open')")
        verify_clear()
        page.evaluate("document.querySelector('#screensaver').classList.remove('open')")
    start()
    page.clock.fast_forward(90_100)
    verify_clear()
    start()
    payload = {"available": False, "reason": "profile_locked"}
    refresh.tap()
    panel.get_by_text("Somtoday wacht op de aparte browser", exact=False).wait_for(timeout=3000)
    assert "Proefleerling" not in dialog.text_content()
    assert "7,3" not in panel.inner_text()
    payload = {"available": False}
    refresh.tap()
    panel.get_by_text("Geen actuele schoolgegevens", exact=False).wait_for(timeout=3000)
    assert "Proefleerling" not in dialog.text_content()
    payload = dict(FIXTURE, sections=["lessons"], lessons=[], grades=[], work=[])
    refresh.tap()
    panel.get_by_text("Geen lessen in dit rooster.").wait_for(timeout=3000)
    dialog.get_by_role("tab", name="Cijfers").tap()
    assert "niet beschikbaar" in panel.inner_text()
    payload = FIXTURE
    refresh.tap()
    panel.get_by_text("8,4").wait_for(timeout=3000)
    status = 403
    page.clock.fast_forward(5_100)
    dialog.wait_for(state="hidden", timeout=3000)
    verify_clear()
    status, payload = 200, FIXTURE
    page.evaluate("window.hold=true")
    trigger.tap()
    page.wait_for_function("() => !!window.release", timeout=3000)
    close.tap()
    page.evaluate("async () => { window.release(); await new Promise(requestAnimationFrame); }")
    verify_clear()
    assert all(call == ("GET", "", None) for call in calls)
    assert page.evaluate("requests.every(([c, k, r]) => c==='same-origin' && k==='no-store' && r==='no-referrer')")
    assert page.evaluate("localStorage.length + sessionStorage.length") == 0
    assert not errors, errors
    print(path, width, height, len(calls), "synthetic requests OK")
    page.close()


def main():
    with TemporaryDirectory() as root:
        run(root)


def run(root):
    service = Mock(
        runtime_root=root,
        client_permitted=lambda host: True,
        is_paired_session=lambda token: token == "synthetic",
        wall_as_default_kiosk=lambda: False,
        _lock=RLock(), _session_key_sha256=lambda token: "fake-key",
        _paired_devices={"fake-key": SimpleNamespace(form_factor="main_display", grant_id="grant")},
    )
    app = create_appliance_wizard_app(service)
    with (patch("eva.bootstrap.school_day.school_config", return_value={"wall": True, "display_grants": ["grant"]}),
          TestClient(app, base_url="https://eva.invalid") as client,
          sync_playwright() as pw, pw.chromium.launch(args=["--disable-background-networking"]) as browser):
        client.cookies.set("eva_appliance_session", "synthetic")
        for route in ("/wand", "/?kiosk=1"):
            for viewport in ((390, 844), (1920, 1080)):
                exercise(browser, client, route, *viewport)


if __name__ == "__main__":
    main()
