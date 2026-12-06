from __future__ import annotations

import contextlib
import io
from pathlib import Path
import subprocess
import tempfile
import unittest

from tools import check_codebase_hygiene as mod


class HygieneTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name)
        self.git("init", "--quiet")
        self.git("config", "user.name", "Hygiene fixture")
        self.git("config", "user.email", "hygiene@example.invalid")
        self.write("src/eva/bootstrap/runtime.py", "from . import helper\nfrom eva import platform\n")
        self.write("src/eva/bootstrap/helper.py", "VALUE = 1\n")
        self.write("src/eva/operations/appliance_setup.py", "OLD = 1\n")
        self.write("src/eva/platform.py", "HA = '/api/states'\n")
        self.base = self.commit()

    def git(self, *args: str) -> str:
        return subprocess.check_output(["git", "-C", str(self.repo), *args], text=True).strip()

    def write(self, name: str, contents: str) -> None:
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding="utf-8")

    def commit(self) -> str:
        self.git("add", ".")
        self.git("commit", "--quiet", "-m", "fixture")
        return self.git("rev-parse", "HEAD")

    def test_unchanged_or_shrunk_monolith_and_moved_connector_pass(self) -> None:
        self.write("src/eva/operations/appliance_setup.py", "")
        self.write("src/eva/platform.py", "import eva.connector\n")
        self.write("src/eva/connector.py", "HA = '/api/services'\n")
        self.write("ignored.py", "TG = 'https://api.telegram.org'\n")
        head = self.commit()
        self.write("src/eva/operations/appliance_setup.py", "LOCAL_ONLY = 1\n\n")
        self.assertEqual(mod.check(self.repo, self.base, head), ([], []))

    def test_increase_is_blocked_against_exact_base_not_historical_constant(self) -> None:
        self.write("src/eva/operations/appliance_setup.py", "OLD = 1\nNEW = 2")
        self.write("src/eva/bootstrap/helper.py", "HA = '/api/services'\n")
        errors, warnings = mod.check(self.repo, self.base, self.commit())
        self.assertEqual(warnings, [])
        self.assertTrue(any("monolith grew by 1" in e for e in errors))
        self.assertTrue(any("Home Assistant endpoint references increased" in e for e in errors))

    def test_reachable_relative_and_literal_dynamic_import_but_unregistered_file_warns(self) -> None:
        self.write("src/eva/platform.py", "import importlib\nimportlib.import_module('eva.dynamic')\n")
        self.write("src/eva/bootstrap/helper.py", "from . import provider\n")
        self.write("src/eva/bootstrap/provider.py", "PROVIDER = None\n")
        self.write("src/eva/dynamic.py", "DYNAMIC = True\n")
        self.write("src/eva/unregistered.py", "UNREGISTERED = True\n")
        errors, warnings = mod.check(self.repo, self.base, self.commit())
        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("src/eva/unregistered.py", warnings[0])

    def test_new_large_module_blocks_even_if_imported(self) -> None:
        self.write("src/eva/platform.py", "from eva import huge\n")
        self.write("src/eva/huge.py", "# one line\n" * 501)
        errors, warnings = mod.check(self.repo, self.base, self.commit())
        self.assertEqual(warnings, [])
        self.assertTrue(any("501 lines" in e for e in errors))

    def test_missing_baseline_never_reports_success(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            rc = mod.main(["--repo", str(self.repo), "--base", "missing"])
        self.assertEqual(rc, 2)
        self.assertIn("could not run", stderr.getvalue())

    def test_annotation_escapes_git_filename_newlines(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()) as output:
            mod._annotation("warning", "100%\nrecheck\rfile")
        self.assertEqual(output.getvalue(), "::warning::100%25%0Arecheck%0Dfile\n")
