"""Exercise the actual Wizard speech route with a local synthesis fixture."""

import sys
from types import SimpleNamespace

from tests.api.test_appliance_wizard import _paired_client, _service


def test_living_speech_preserves_order_and_chunk_boundaries(tmp_path, monkeypatch):
    calls: list[tuple[str, str, str]] = []

    class LocalSpeech:
        def __init__(self, text: str, *, voice: str, rate: str):
            calls.append((text, voice, rate))
            self.payload = text.encode("utf-8").ljust(300, b" ")

        async def stream(self):
            yield {"type": "audio", "data": self.payload}

    monkeypatch.setitem(sys.modules, "edge_tts", SimpleNamespace(Communicate=LocalSpeech))
    with _paired_client(_service(tmp_path)) as client:
        route = "/internal/v1/appliance/living/speech"
        no_spaces = "b" * 703
        many_words = " ".join(["midden"] * 110) + "."
        clause = " ".join(["woorden"] * 62) + ","
        suffix = " ".join(["verder"] * 34) + "."
        cases = [
            ("✅ **Korte uitleg.** Daarna klaar.", ["Korte uitleg. Daarna klaar."]),
            (no_spaces + ".", ["b" * 650, "b" * 53 + "."]),
            ("Begin. " + no_spaces + ". Klaar.", ["Begin.", "b" * 650, "b" * 53 + ". Klaar."]),
            (many_words, [" ".join(["midden"] * 92), " ".join(["midden"] * 18) + "."]),
            (clause + " " + suffix, [clause, suffix]),
        ]
        for message, expected in cases:
            calls.clear()
            response = client.post(route, json={"text": message})
            assert response.status_code == 200
            assert response.headers["content-type"] == "audio/mpeg"
            assert response.headers["cache-control"] == "no-store"
            assert [text for text, _, _ in calls] == expected
            assert len({voice for _, voice, _ in calls}) == 1
            assert {rate for _, _, rate in calls} == {"+4%"}
            assert response.content == b"".join(text.encode("utf-8").ljust(300, b" ") for text in expected)
            print("speech chunk lengths:", [len(text) for text in expected])

        calls.clear()
        assert client.post(route, json={"text": ""}).status_code == 204
        client.cookies.clear()
        assert client.post(route, json={"text": "Test."}).status_code == 401
        assert calls == []
