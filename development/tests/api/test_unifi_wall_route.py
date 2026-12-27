"""Keep a paired UniFi display on the wall across WebView restarts."""

from tests.api.test_appliance_wizard import _paired_client, _service

DISPLAY = {"user-agent": "Android WebView EvaUnifiDisplay/2.3.1"}
WALL = 'id="btn-open-3d-stage"'
STAGE = 'id="btn-wall-dashboard"'


def test_paired_display_recovers_wall_even_from_saved_3d_url(tmp_path):
    with _paired_client(_service(tmp_path)) as client:
        for path in ("/?kiosk=1", "/?kiosk=1&stage=1", "/pair?kiosk=1"):
            page = client.get(path, headers=DISPLAY)
            assert page.url.raw_path == b"/wand?kiosk=1"
            assert page.status_code == 200 and WALL in page.text
            assert page.history[-1].status_code == 303
        page = client.get("/?kiosk=1&stage=1&bord=keuken&_r=99", headers=DISPLAY)
        assert page.url.raw_path == b"/wand?kiosk=1&bord=keuken" and WALL in page.text
        client.cookies.clear()
        assert client.get("/?kiosk=1", headers=DISPLAY).status_code == 401


def test_embedded_stage_pocket_browser_and_explicit_stage_default(tmp_path, monkeypatch):
    service = _service(tmp_path)
    with _paired_client(service) as client:
        for path in ("/?kiosk=1&stage=1&embedded=1", "/?pocket=1", "/?pocket=1&kiosk=1"):
            page = client.get(path, headers=DISPLAY, follow_redirects=False)
            assert page.status_code == 200 and STAGE in page.text
        assert WALL in client.get("/?kiosk=1", follow_redirects=False).text
        assert STAGE in client.get("/?kiosk=1&stage=1", follow_redirects=False).text
        monkeypatch.setattr(type(service), "wall_as_default_kiosk", lambda _: False)
        assert STAGE in client.get("/?kiosk=1", headers=DISPLAY, follow_redirects=False).text
