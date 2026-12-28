"""Agreement of the microphone publication policy with older appliances."""
from itertools import product
from math import inf, nan

import pytest

from eva.operations import voice_gate


def test_native_and_compatible_publication_have_the_same_transitions(monkeypatch):
    lib = voice_gate.get_native_rust_lib()
    if not getattr(lib, "eva_voice_publication_v1", None):
        pytest.skip("native microphone gate unavailable")

    def scenarios():
        for started, probe, confirmed, kind in product(
            (4., 5., 6., nan), (4., 7.), (-1., 0., 1., 2., 37., inf), range(4),
        ):
            for flags in product((False, True), repeat=3):
                yield voice_gate.publication(started, 5., probe, 36., confirmed, 35., kind, *flags)

    native = list(scenarios())
    assert set(native) == {"publish", "confirm", "hold", "quiet", "ignore", "cancel"}
    monkeypatch.setattr(voice_gate, "get_native_rust_lib", lambda: None)
    assert native == list(scenarios())
