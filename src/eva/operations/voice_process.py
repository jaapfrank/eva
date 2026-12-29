"""Shared shutdown for local speech workers and voice sessions."""

import os
import signal
import subprocess
from typing import Any


def terminate_process_tree(proc: subprocess.Popen[Any] | None, *, timeout_s: float = 1.8) -> None:
    """Terminate a voice worker and its POSIX process group, escalating after timeout."""
    if proc is None:
        return
    try:
        if proc.poll() is None:
            if os.name != "nt":
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except OSError:
                    proc.terminate()
            else:
                proc.terminate()
            try:
                proc.wait(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                if os.name != "nt":
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    except OSError:
                        proc.kill()
                else:
                    proc.kill()
    except Exception:
        pass
