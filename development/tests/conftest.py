from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
import tempfile
import os

import pytest

from .native_runtime import prepare_native_tests

# Never inherit the household endpoint from a developer shell. This also
# covers collection, session fixtures and subprocesses. HTTP integration tests
# explicitly point the adapter at their own disposable server.
os.environ["EVA_HINDSIGHT_URL"] = "disabled://test"
prepare_native_tests()


@pytest.fixture
def private_tmp_path() -> Iterator[Path]:
    """Use the native Linux filesystem so POSIX ownership/mode tests are real."""

    with tempfile.TemporaryDirectory(prefix="eva2-secret-", dir="/tmp") as directory:
        yield Path(directory)
