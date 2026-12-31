"""The selected credential is verified under one settings lock per health check."""
import pytest
from tests.model.test_optional_model_providers import configured


def test_health_checks_one_current_selection_and_observes_withdrawal(tmp_path, monkeypatch):
    _, control, key = configured(tmp_path, "openai_compatible", lambda _: pytest.fail("provider dispatched"))
    settings = control.settings
    settings.record_check(key, ready=True, usage=None)
    settings.select(key)
    reads = []
    load = settings._load

    def snapshot():
        reads.append(1)
        return load()

    monkeypatch.setattr(settings, "_load", snapshot)
    status = control.selected_private_text_credentials()
    assert status is not None and status.ready
    assert len(reads) == 1

    def withdrawn(_):
        raise RuntimeError("withdrawn")

    monkeypatch.setattr(settings, "_secrets", withdrawn)
    status = control.selected_private_text_credentials()
    assert status is not None and not status.ready and status.state == "unavailable"
    assert len(reads) == 2
