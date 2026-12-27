"""Compare Eva's actual Rust calls with their Python fallbacks on synthetic inputs."""
from __future__ import annotations

import math
from statistics import median
import struct
from timeit import repeat
from unittest.mock import patch

from eva.application.biometric_presence import extract_pcm16_voiceprint
from eva.domain import lean_policy_gate as policy
from eva.operations import native_rust_bridge as bridge


def measure() -> None:
    if not bridge.has_native_policy_abi() or bridge.native_pitch_correlations_512(bytes(1024)) is None:
        raise RuntimeError("Build eva-native-rs in release mode and set EVA_NATIVE_RS_LIB")
    samples = [round(8500 * math.sin(i * 2 * math.pi * 167 / 16000)
                     + 1700 * math.sin(i * 2 * math.pi * 334 / 16000)) for i in range(16000)]
    pcm = struct.pack("<16000h", *samples)
    ctx = policy.AccessContext("family", 7, False, False)
    resource = policy.ResourceTarget("person_memory", 7)
    cfg = policy.BudgetConfig(1024, 3, 10)
    state = policy.BudgetState(128, 1)
    request = policy.BudgetRequest(256, 12, False)
    cases = (
        ("core/access", lambda: policy.decide_access(ctx, resource), 20_000),
        ("background/budget", lambda: policy.decide_background_budget(cfg, state, request), 20_000),
        ("home/domain", lambda: policy.classify_ha_domain("light.test_171"), 20_000),
        ("voice/features", lambda: extract_pcm16_voiceprint(pcm), 1),
    )
    for name, run, count in cases:
        with patch.object(bridge, "_NATIVE_LIB", None):
            reference = run()
            fallback = median(repeat(run, number=count, repeat=5))
        result = run()
        native = median(repeat(run, number=count, repeat=5))
        if isinstance(result, tuple) and isinstance(reference, tuple):
            if result[1] != reference[1] or math.dist(result[0], reference[0]) > 1e-8:
                raise RuntimeError("voice features differ")
        elif result != reference:
            raise RuntimeError(f"{name} differs")
        print(f"{name}: Python {fallback * 1e6 / count:.3f} us, "
              f"Rust via ctypes {native * 1e6 / count:.3f} us")


if __name__ == "__main__":
    measure()
