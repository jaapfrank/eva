"""Exercise the actual shared wall in Chromium and WebKit with synthetic old data."""
from importlib import import_module
from urllib.parse import urlsplit

from eva.adapters.api.wall_dashboard_html import WALL_DASHBOARD_HTML


def check(browser):
    context = browser.new_context()
    page = context.new_page()
    page.set_default_timeout(3500)
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    mark = "FixturePrivate"
    snapshot = {
        "language": "nl-NL", "today": "2026-03-16", "guest_mode": False,
        "config": {"title": "Test", "wake_word_enabled": False, "widgets": [
            {"type": "tasks", "title": "Taken", "enabled": True}], "members": []},
        "events": [],
        "family_board": {"focus_items": [{"id": "test", "label": "FamilyTask", "for_whom": "FamilyRecipient"}]},
        "live_tasks": {"items": [
            {"task_id": "work_" + mark, "status": "running", "prompt": mark + "Delegated"},
            {"task_id": "tsk_1771152012345_123456", "status": "running", "prompt": mark + "Title",
             "current_activity": mark + "Action", "elapsed_s": mark + "Recipient", "outcome": mark + "Result",
             "steps": [{"label": mark + "Step", "detail": mark, "state": "running"}]},
        ]},
    }

    def serve(route):
        url = urlsplit(route.request.url)
        if url.netloc != "eva.invalid":
            return route.abort()
        if url.path == "/wand":
            return route.fulfill(content_type="text/html", body=WALL_DASHBOARD_HTML,
                                 headers={"Cache-Control": "no-store"})
        if url.path == "/away":
            return route.fulfill(content_type="text/html", body="<title>Andere pagina</title>")
        if url.path.endswith("/snapshot"):
            return route.fulfill(json=snapshot, headers={"Cache-Control": "no-store"})
        if url.path.endswith(".js"):
            return route.fulfill(body="", content_type="text/javascript")
        return route.fulfill(json={})

    context.route("**/*", serve)
    page.goto("https://eva.invalid/wand")
    page.wait_for_selector("#eva-live-work.show", state="attached")

    def private_data_absent():
        assert mark not in page.content()
        storage = page.evaluate("""async () => ({
            local: JSON.stringify(localStorage), session: JSON.stringify(sessionStorage),
            caches: await caches.keys(), db: indexedDB.databases ? await indexedDB.databases() : [],
            workers: navigator.serviceWorker ? (await navigator.serviceWorker.getRegistrations()).length : 0
        })""")
        assert mark not in str(storage) and not errors, (browser.browser_type.name, errors)
        assert not storage["caches"] and not storage["db"] and not storage["workers"]

    private_data_absent()
    assert "Opdracht" in page.locator("#eva-work-title").inner_text()
    assert "FamilyTask" in page.content() and "FamilyRecipient" in page.content()
    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted:true}))")
    assert not page.locator("#eva-live-work.show").count()
    assert "FamilyTask" not in page.content() and "FamilyRecipient" not in page.content()
    for part in ("title", "activity", "steps", "outcome", "elapsed"):
        assert not page.locator("#eva-work-" + part).text_content()
    snapshot["guest_mode"] = True
    snapshot["live_tasks"] = {"items": [{"status": "running", "task_id": "work_" + mark, "prompt": mark}]}
    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted:true}))")
    page.wait_for_function("window.evaWallPrivate === true")
    assert not page.locator("#eva-live-work.show").count()
    assert "FamilyTask" not in page.content() and "FamilyRecipient" not in page.content()
    private_data_absent()
    snapshot["live_tasks"] = {"items": []}
    page.reload()
    page.wait_for_function("window.evaWallPrivate === true")
    assert not page.locator("#eva-live-work.show").count()
    assert "FamilyTask" not in page.content() and "FamilyRecipient" not in page.content()
    private_data_absent()
    # Also navigate normally. Engines may restore from history or reload the document.
    snapshot["guest_mode"] = False
    page.reload()
    page.wait_for_selector("#board-main .check-label", state="attached")
    assert "FamilyRecipient" in page.content()
    page.goto("https://eva.invalid/away")
    snapshot["guest_mode"] = True
    page.go_back()
    page.wait_for_function("window.evaWallPrivate === true")
    assert "FamilyTask" not in page.content() and "FamilyRecipient" not in page.content()
    private_data_absent()
    context.close()
    print(browser.browser_type.name, "passed")


if __name__ == "__main__":
    with import_module("playwright.sync_api").sync_playwright() as pw:
        for engine in (pw.chromium, pw.webkit):
            with engine.launch() as browser:
                check(browser)
