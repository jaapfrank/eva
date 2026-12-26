"""Opt-in local text, approved private sender, normal receipt, explicit follow-up."""
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock

import pytest

from eva.adapters.connectors import printed_photo as pp
from eva.adapters.connectors.telegram import TelegramBotApiAdapter
from eva.application.telegram_ingress import (
    TelegramIngressJob, TelegramIngressWorker, TelegramPrincipalBinding, TelegramPrincipalBindings,
)


def update(sender=101, **changes):
    return {"update_id": sender, "message": {
        "from": {"id": sender, "is_bot": False}, "chat": {"id": sender, "type": "private"},
        "message_id": 11, "date": 1765492082, "caption": "Somtoday",
        "photo": [{"file_id": "small", "width": 320, "height": 240, "file_size": 80},
                  {"file_id": "larger", "width": 1280, "height": 720, "file_size": 8642}],
        **changes}}


@pytest.mark.parametrize("changes", [{"chat": {"id": -4, "type": "group"}}, {"via_bot": {"id": 5}},
    {"caption": "feest"}, {"caption": None}, {"chat": {"id": 333, "type": "private"}},
    {"forward_origin": {"type": "user"}}, {"from": {"id": 101, "is_bot": True}}])
def test_unrequested_print(changes):
    msg, = TelegramBotApiAdapter._parse_updates([update(**changes)])
    assert msg.print_photo is msg.text is None


def test_private_print_and_follow_up():
    messages = TelegramBotApiAdapter._parse_updates([update(), update(202), update(303)])
    assert messages[0].print_photo == ("larger", 8642)
    assert "larger" not in repr(messages[0])
    provider, core, store = Mock(), Mock(), Mock()
    provider.poll.return_value = messages
    provider.read_print.return_value = "Ik lees op je foto dat je toets over optica gaat."
    provider.send_reply.return_value = "telegram:101:12"
    store.admit.side_effect = lambda msg, *, principal_id, private_grant=None: (
        TelegramIngressJob(msg, principal_id, "ingress_admitted", 1) if msg.sender_id == 101 else None)
    store.prepare_reply.side_effect = lambda job, reply, now: TelegramIngressJob(
        job.message, job.principal_id, "reply_prepared", 2, reply)
    store.claim_delivery.side_effect = lambda job, now: job
    bindings = TelegramPrincipalBindings(tuple(TelegramPrincipalBinding(
        n, f"person:member{n}", (str(n),)) for n in (101, 202)))
    assert TelegramIngressWorker(provider, core, store, bindings).run_once() == "processed"
    provider.read_print.assert_called_once_with(messages[0])
    store.reject.assert_called_once_with(messages[2], reason="sender_or_chat_not_authorized")
    provider.send_reply.assert_called_once_with(messages[0], provider.read_print.return_value)
    assert "optica" not in repr(store.prepare_reply.call_args.args[1].text)
    assert store.acknowledge_delivery.call_count == 1 and not core.mock_calls
    follow, = TelegramBotApiAdapter._parse_updates([update(
        text="Overhoor me", message_id=13, photo=None, caption=None, reply_to_message={
            "message_id": 12, "from": {"id": 777, "is_bot": True}, "date": 1765492082,
            "chat": {"id": 101, "type": "private"}, "text": provider.read_print.return_value})], bot_id="777")
    assert follow.reply_context is not None
    assert follow.print_photo is None and follow.reply_context.text == provider.read_print.return_value


@pytest.mark.parametrize("text", ["wachtwoord iets", "app https://test.nl", "school.nl/test", "Verificatiecode 123456", "x", "school\n" * 280])
def test_print_filter(monkeypatch, text):
    image = pytest.importorskip("PIL.Image")
    buf = BytesIO()
    image.new("L", (80, 60), 255).save(buf, format="JPEG")
    monkeypatch.setattr(pp.subprocess, "run", Mock(return_value=Mock(stdout=text.encode())))
    assert pp.printed_text(buf.getvalue()) == pp.RETRY


def test_print_bad_data():
    api = Mock()
    api._download_exact.return_value = b"not a jpeg"
    for photo in ([], [{"file_id": "huge", "width": 512, "height": 512, "file_size": 9_000_000}]):
        msg, = TelegramBotApiAdapter._parse_updates([update(photo=photo)])
        assert TelegramBotApiAdapter.read_print(api, msg) == pp.RETRY
    api._download_exact.assert_not_called()
    msg, = TelegramBotApiAdapter._parse_updates([update()])
    assert TelegramBotApiAdapter.read_print(api, msg) == pp.RETRY
    api._download_exact.assert_called_once_with("larger", 8642)


@pytest.mark.parametrize("dark", [True, False])
def test_print_real_dutch(dark):
    if not Path("/usr/bin/tesseract").exists():
        pytest.skip("optional local OCR")
    image = pytest.importorskip("PIL.Image")
    from PIL import ImageDraw, ImageFont
    font = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
    if not font.is_file():
        pytest.skip("missing sample font")
    sheet = image.new("RGB", (880, 230), "black" if dark else "white")
    ImageDraw.Draw(sheet).multiline_text((20, 20),
        "Dinsdag 15 december\nBiologie toets hoofdstuk 3\nMaak opdracht 12 en 14",
        font=ImageFont.truetype(str(font), 38), fill="white" if dark else "black", spacing=16)
    buf = BytesIO()
    sheet.save(buf, format="JPEG")
    answer = pp.printed_text(buf.getvalue())
    assert "Biologie toets hoofdstuk 3" in answer and "12 en 14" in answer
