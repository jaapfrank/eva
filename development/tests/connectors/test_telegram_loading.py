"""Measure imports in fresh processes, independently of test order."""
import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("module", ["eva.bootstrap.runtime", "eva.operations.appliance_setup"])
def test_idle_role_defers_telegram_types_until_first_use(module):
    result = subprocess.run([sys.executable, "-c", """
from importlib import import_module
import sys
import_module(sys.argv[1])
from eva.adapters.connectors.telegram import TelegramBotApiAdapter, TelegramBotReadOnlyProbe
TelegramBotReadOnlyProbe()
adapter = TelegramBotApiAdapter(bot_token="123456:example")
assert adapter.bot_id == "123456"
assert "aiogram" not in sys.modules
from concurrent.futures import ThreadPoolExecutor
with ThreadPoolExecutor(max_workers=4) as pool:
    dispatchers = list(pool.map(lambda _: adapter.dispatcher, range(8)))
from aiogram import Dispatcher
assert isinstance(dispatchers[0], Dispatcher)
assert all(item is dispatchers[0] for item in dispatchers)
assert TelegramBotApiAdapter(bot_token="654321:example").dispatcher is not dispatchers[0]
""", module], env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[3] / "src")},
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
