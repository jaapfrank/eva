"""No transport, lease, or real request is needed to exercise a cold model phase."""
from eva.adapters.local_tokenizer import native_text
from eva.adapters.model import openai_codex_provider as provider
from eva.contracts.canonical_json import canonical_json_bytes


def test_voice_warmup_does_not_construct_client_or_open_lease(monkeypatch):
    import openai

    def unexpected(*args, **kwargs):
        raise AssertionError("warmup must not construct clients or read the lease")

    monkeypatch.setattr(provider, "_load_credentials", unexpected)
    monkeypatch.setattr(openai.AsyncOpenAI, "__init__", unexpected)
    monkeypatch.setattr(provider.httpx2.AsyncClient, "__init__", unexpected)
    provider.warm_codex_dependencies()


def test_diagnostics_reuse_only_identical_admitted_envelope_and_cannot_seed_admission():
    counter = native_text().PromptCount()
    measured = []
    body = {"instructions": "één 👋", "input": [{"content": "vraag"}], "tools": [
        {"type": "tool_search"}, {"description": "Licht", "parameters": {"type": "object"}}]}
    raw = canonical_json_bytes(body)

    def count(encoder, text):
        measured.append(text)
        return len(text.encode())

    assert counter.tokens(raw, object, count) == len(raw)
    totals = counter.sizes({"history": "privé", "secret": "hidden"}, body, object(), count)
    assert totals["envelope"] == {"chars": len(raw.decode()), "local_tokens": len(raw)}
    assert totals["history"] == {"chars": 5, "local_tokens": 6}
    assert "secret" not in totals and "privé" not in str(totals)
    assert totals["schemas"]["chars"] == len('[{},{"type":"object"}]')
    assert measured.count(raw.decode()) == 1

    changed = body.copy()
    changed["instructions"] = "ander"
    updated = canonical_json_bytes(changed)
    assert counter.sizes({}, changed, object(), count)["envelope"]["local_tokens"] == len(updated)
    assert counter.tokens(raw, object, count) == len(raw)
    assert measured.count(raw.decode()) == 1
    assert counter.tokens(updated, object, count) == len(updated)
    assert measured.count(updated.decode()) == 2


def test_phase_timing_reports_only_first_sdk_startup_and_no_direct_metadata(monkeypatch, capsys):
    import json

    from eva.application import request_measurement as metrics

    clock = [4.0]
    monkeypatch.setattr(metrics, "monotonic", lambda: clock[0])
    with metrics.request_phase():
        clock[0] = 4.7
        metrics.first_sdk_admission(4.1, 4.12, 4.6)
        metrics.RequestMeasurement({"instructions": "private"}, route="sdk")
        clock[0] = 5.2
        metrics.first_sdk_admission(4.1, 5.0, 5.1)
        metrics.RequestMeasurement({}, route="sdk")
    with metrics.request_phase():
        metrics.RequestMeasurement({}, route="direct")
    first, direct = map(json.loads, capsys.readouterr().out.splitlines())
    expected = {"phase_checks_ms": 100, "attempt_setup_ms": 20,
                "provider_open_ms": 480, "journal_admission_ms": 100}
    assert first["duration_ms"] == 1200 and first["requests"] == 2
    assert {name: first[name] for name in expected} == expected
    assert "private" not in repr(first)
    assert direct.keys().isdisjoint(expected)


def test_metrics_on_older_text_engine_do_not_recount_or_stop_dispatch(monkeypatch):
    from eva.adapters.model import pydantic_conversation as adapter

    def unexpected():
        raise AssertionError("an older counter cannot accept optional measurements")

    monkeypatch.setattr(adapter, "_input_tokenizer", unexpected)
    token = adapter._PROMPT_COUNT.set(object())
    try:
        adapter._report_prompt_sizes({}, {})
    finally:
        adapter._PROMPT_COUNT.reset(token)
