"""Agreement of the core and local audio microphone policies."""
from itertools import product
from math import inf, nan, nextafter

import pytest

from eva.application.task_runtime import engine
from eva.operations.native_rust_bridge import get_native_rust_lib


def test_core_and_audio_library_have_the_same_transitions():
    import ctypes

    lib = get_native_rust_lib()
    if lib is None or not getattr(lib, "eva_voice_publication_v1", None):
        pytest.skip("native microphone gate unavailable")
    lib.eva_voice_publication_v1.argtypes = [ctypes.c_double] * 6 + [ctypes.c_uint8] * 4
    lib.eva_voice_publication_v1.restype = ctypes.c_int32
    outcomes = ("ignore", "cancel", "publish", "confirm", "hold", "quiet")
    seen = set()
    for started, probe, confirmed, kind in product(
        (4., 5., 6., nan), (4., 7.), (-1., 0., 1., 2., 37., inf), range(4),
    ):
        for flags in product((False, True), repeat=3):
            args = (started, 5., probe, 36., confirmed, 35., kind, *flags)
            code = lib.eva_voice_publication_v1(*args)
            assert 0 <= code < len(outcomes)
            assert engine().publication(*args) == outcomes[code]
            seen.add(outcomes[code])
    assert seen == set(outcomes)


def test_inclusive_deadline_does_not_depend_on_machine_uptime():
    confirmed = 111.11
    deadline = confirmed + 35.0

    def decide(now):
        return engine().publication(now, 0., 0., now, confirmed, 35., 2, True, True, False)

    assert decide(deadline) == "hold"
    assert decide(nextafter(deadline, inf)) == "publish"
