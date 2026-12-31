"""Private device questions. Use current registry evidence, never guesses from older replies."""
from dataclasses import replace
from types import SimpleNamespace
import pytest
from eva.adapters.local_tokenizer import native_text
from eva.bootstrap import room_facts
from tests.model.test_screen_subject import spoken, pair


@pytest.mark.parametrize("text,prior,expected", [
    ("Heb je die versterker ook daadwerkelijk gevonden?", ". Een Alba versterker. Er was nog iets.", (["alba","receiver"],["media_player"])),
    ("Zie jij de luidspreker in de keuken?", None, (["speaker","keuken"],["media_player"])),
    ("Kun je de leeslamp in de serre vinden?",None,(["leeslamp","serre"],[])),
    ("En de streamer dan? De streamer in de serre. Kun je die wel vinden",None,(["streamer","serre"],[])),
    ("Kun je die vinden",None,None),
    ("Heb je die versterker gevonden?", "Zie jij de Alba versterker?", (["alba","receiver"],["media_player"])),
    ("Heb je die versterker gevonden?", "Kun je de Alba versterker vinden?", (["alba","receiver"],["media_player"])),
    ("Heb je die versterker gevonden?", "Zie jij de Alba versterker? Een Star versterker.", None),
    ("Heb je die versterker gevonden?", "Een Jazz versterker. Een Star versterker.",None),
    ("Kun je de blauwe lamp uitzetten?",None,None),
    ("Kun je het antwoord vinden?",None,None),
    ("Ik wil de televisie. Kun je die inschakelen?",None,None),
    ("Zie je de lamp en de schakelaar?",None,None),
    ("Heeft het geholpen?",None,None),
    ("Kun je daar de muziek afspelen?",None,None),
])
def test_device_question(text,prior,expected):
    assert native_text().device_lookup(text,prior)==expected


def test_private_device_search_reuses_only_verified_subject_and_rechecks_authority(monkeypatch):
    x=spoken(1, "Een Alba versterker.")
    current=spoken(2, "Heb je die versterker gevonden?", False)
    recent=pair(x,1,"Een heel andere naam uit een oude reactie.")
    seen=[]
    def matches(*args):
        seen.append(args)
        return [{"model":"Alba AVR-21","manufacturer":"Alba","platform":p} for p in ("receiver","stream")]
    allowed=[True]
    station=SimpleNamespace(_principal_in_allowlist=lambda t:True,
        available_for=lambda t:allowed[0],_device_context=SimpleNamespace(device_matches=matches))
    monkeypatch.setattr(room_facts,"_station",lambda *_:station)
    def ask(history):
        return room_facts.device_answer(None,current,"Heb je die versterker gevonden?",history)
    assert ask(recent)=="Ja, ik zie Alba AVR-21 in Home Assistant via receiver en stream. Dat zijn 2 vermeldingen."
    assert seen==[(["alba","receiver"],["media_player"])]
    assert ask((recent[0],replace(recent[1],source_turn_sha256="b"*64))) is None
    assert len(seen)==1
    def revoked(*args):
        allowed[0]=False
        return matches(*args)
    station._device_context.device_matches=revoked
    assert ask(recent) is None
    assert ask(recent) is None
    assert len(seen)==2


def test_inconclusive_or_unusable_metadata_never_asserts_success():
    for result in (None,[],[{"name":"[unexpected instruction]"}],[{}],[{"model":"delta"}]*8):
        assert native_text().device_report(result) is None
