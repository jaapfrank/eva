"""Public news only. No live sources, account or local household context required."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from eva.application.conversation import ConversationActionCall
from eva.bootstrap import news_digest as news
from eva.bootstrap.public_lookup import JournaledLookup, PublicLookupTool, public_arguments
from tests.application.test_contact_model import turn


AT = '2026-12-20T13:00:00Z'


@pytest.fixture(autouse=True)
def cache(monkeypatch):
    monkeypatch.setattr(news, '_CACHE', {})


@pytest.mark.parametrize('question', [
    'Nieuws uit Duitsland', 'Alleen economisch nieuws', 'Nieuws van gisteren',
    'Nieuws op 20 december 2025', 'Nieuws 21 december 2026', 'Het nieuws over Nederland en Spanje',
    'Wie presenteert het nieuws?', 'Eredivisie vandaag', 'Laatste nieuws uit Groningen', 'Hoofdpunten',
])
def test_specific_question_stays_on_search(monkeypatch, question):
    monkeypatch.setattr(news, '_read', lambda _: pytest.fail('should not fetch'))
    assert news.news_digest(question, 'Public lookup', AT) is None


def test_news_is_fresh_deduplicated_and_cached(monkeypatch):
    when = datetime.fromisoformat(AT)
    calls = []

    async def read(keys):
        calls.append(keys)
        return [[(when - timedelta(minutes=m), f'Voorbeeld kopnummer {m}', f'https://nos.nl/l/{9000+m}')
                 for m in (-1, 1500, 5, 6, 8, 10, 11)]] * len(keys)

    monkeypatch.setattr(news, '_read', read)
    for q in ['Belangrijkste nieuws 20 december 2026', 'Nieuws binnen- en buitenland',
              'Het laatste nieuws in Nederland vandaag', 'Internationaal nieuws']:
        digest = news.news_digest(q, 'Titel', AT)
        assert digest and len(digest.sources) == 4 and digest.usage.model_attempts == 0
        assert '20-12-2026 13:55' in digest.sources[0].title
        assert [x.url[-2:] for x in digest.sources] == ['05', '06', '08', '10']
    assert len(calls) == 1
    assert news.news_digest('Nieuws vandaag', 'Titel', '2026-12-21T00:01:00Z') is None


def test_rss_bounds_and_source_host():
    raw = b'<rss><channel><item><title>Testbericht</title><link>https://nos.nl/l/12345</link>' \
          b'<pubDate>Sun, 20 Dec 2026 12:15:00 +0100</pubDate></item></channel></rss>'
    assert len(news._parse(raw)) == 1
    assert not news._parse(raw.replace(b'nos.nl', b'nos.nl.example'))
    assert not news._parse(raw.replace(b'+0100', b''))
    assert not news._parse(b'<!DOCTYPE foo>' + raw)


def test_native_tool_receipt_and_model_fallback(monkeypatch):
    client, journal, check, t = Mock(), Mock(), Mock(), turn()
    client.native_research_timeout_seconds.return_value = 40
    client.research_configuration_sha256.return_value = 'a' * 64
    client.research_request_payload.return_value = {'prompt': 'Nieuws'}
    lookup = JournaledLookup(client, t, journal, check)
    tool = PublicLookupTool(lookup, public_arguments)
    action = ConversationActionCall('test', 'search_public_info',
        dict(question='Actueel nieuws', public_review='public_unlinked', answer_directly=True))

    async def read(keys):
        now = datetime.now(timezone.utc) - timedelta(minutes=5)
        return [[(now, f'Verhaal {i}', f'https://nos.nl/l/{i}') for i in range(1000, 1005)]] * len(keys)

    monkeypatch.setattr(news, '_read', read)
    prep = asyncio.run(tool.prepare(t, action))
    request = SimpleNamespace(operation_id='op', **{k: getattr(prep, k) for k in (
        'tool_name','observation_tool_name','arguments','observation_arguments','expected_proof',
        'tool_configuration_sha256')})
    receipt = asyncio.run(tool.execute(request))
    result = asyncio.run(tool.observe(request, receipt))
    assert result.disposition == 'verified'
    observed = result.evidence['observation']
    assert isinstance(observed, dict) and observed['provider'] == 'nos-rss'
    journal.begin_model_request.assert_not_called()
    client.research_current_options.assert_not_called()
    assert check.call_count == 2

    async def empty(keys):
        return [()] * len(keys)

    news._CACHE.clear()
    monkeypatch.setattr(news, '_read', empty)
    assert lookup.research_current_options(**prep.arguments, researched_at=AT) is client.research_current_options.return_value
    client.research_current_options.assert_called_once()
    journal.complete_model_request.assert_called_once()


def test_original_scope_survives_unsolicited_time_and_specific_requests_use_search(monkeypatch):
    async def read(keys):
        assert tuple(keys) == ("binnenland",)
        return [[(datetime.fromisoformat(AT), f"Voorbeeld {i}", f"https://nos.nl/l/{9000+i}") for i in range(4)]]

    monkeypatch.setattr(news, "_read", read)
    projected = "Nederlandse nieuwskoppen rond het middaguur"
    digest = news.news_digest(projected, "Public lookup", AT, local_query="Wat zijn de laatste Nederlandse nieuwskoppen?")
    assert digest and digest.question == projected and len(digest.sources) == 4
    assert news.news_digest("Laatste nieuws", "Public lookup", AT,
                            local_query="Kun je me het Nederlandse nieuws vertellen?") == news.news_digest(
                                "Laatste nieuws", "Public lookup", AT, local_query="Nederlands nieuws")
    for original in ("Nieuws over bomen", "Nieuws van gisteren", "Nieuws om drie uur", "Nieuws uit Groningen"):
        assert news.news_digest("Laatste nieuws", "Public lookup", AT, local_query=original) is None
