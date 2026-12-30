"""Extract inline `<script>` blocks from Eva HTML modules and validate them with `node --check`.

Uses Python AST string-constant inspection plus `html.parser` so it runs cleanly in <2s
without importing FastAPI or triggering platform-specific asset hash checks.
"""

from __future__ import annotations

import ast
from html.parser import HTMLParser
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

DEFAULT_HTML_MODULES: tuple[str, ...] = (
    "src/eva/adapters/api/immersive_stage_html.py",
    "src/eva/adapters/api/member_welcome_html.py",
    "src/eva/adapters/api/wall_dashboard_html.py",
    "src/eva/adapters/api/dashboard_holostage.py",
    "src/eva/adapters/api/appliance_wizard.py",
    "src/eva/adapters/api/dashboard_cortex.py",
    "src/eva/adapters/api/cortex_static/cortex.html",
    "src/eva/adapters/api/dashboard_conversation.py",
    "src/eva/adapters/api/dashboard_packages.py",
    "src/eva/adapters/api/installer_wizard.py",
)

_NON_JS_SCRIPT_TYPES = frozenset({"importmap", "application/json", "application/ld+json"})


class _ScriptExtractor(HTMLParser):
    """Collect inline JavaScript blocks with their script type and source line offset."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.blocks: list[tuple[int, bool, str]] = []
        self._in_script = False
        self._is_module = False
        self._skip_current = False
        self._start_line = 1
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "script":
            return
        attr_map = {k.lower(): (v or "").strip().lower() for k, v in attrs}
        script_type = attr_map.get("type", "")
        has_src = "src" in attr_map and bool(attr_map["src"])
        self._in_script = True
        self._is_module = script_type == "module"
        self._skip_current = has_src or script_type in _NON_JS_SCRIPT_TYPES
        self._start_line = self.getpos()[0]
        self._chunks = []

    def handle_data(self, data: str) -> None:
        if self._in_script and not self._skip_current:
            self._chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() != "script" or not self._in_script:
            return
        body = "".join(self._chunks)
        if not self._skip_current and body.strip():
            self.blocks.append((self._start_line, self._is_module, body))
        self._in_script = False
        self._chunks = []


def _extract_html_string_literals(py_path: Path) -> list[tuple[int, str]]:
    """Return `(lineno, value)` for top-level/nested plain string constants containing `<script`."""
    tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            val = node.value
            if "<script" in val.lower() and "</script>" in val.lower():
                found.append((int(getattr(node, "lineno", 1)), val))
    return found


def check_inline_js_files(repo_root: Path, relative_paths: tuple[str, ...] = DEFAULT_HTML_MODULES) -> tuple[int, list[str]]:
    """Validate all inline `<script>` blocks across `relative_paths` using `node --check`.

    Returns `(checked_blocks_count, error_messages)`.
    """
    node_bin = shutil.which("node")
    if not node_bin:
        return 0, ["`node` executable not found in PATH; required for inline JS syntax checks."]

    checked = 0
    errors: list[str] = []

    for rel in relative_paths:
        py_path = repo_root / rel
        if not py_path.is_file():
            continue
        html_blobs = (
            [(1, py_path.read_text(encoding="utf-8"))]
            if py_path.suffix.lower() in {".html", ".htm"}
            else _extract_html_string_literals(py_path)
        )
        for str_lineno, html_blob in html_blobs:
            parser = _ScriptExtractor()
            parser.feed(html_blob)
            parser.close()
            for block_idx, (rel_line, is_module, js_code) in enumerate(parser.blocks, start=1):
                suffix = ".mjs" if is_module else ".js"
                with tempfile.NamedTemporaryFile(
                    "w", suffix=suffix, delete=False, encoding="utf-8"
                ) as tf:
                    tf.write(js_code)
                    tmp_path = Path(tf.name)
                try:
                    proc = subprocess.run(
                        [node_bin, "--check", str(tmp_path)],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    checked += 1
                    if proc.returncode != 0:
                        approx_line = str_lineno + rel_line - 1
                        detail = (proc.stderr or proc.stdout).strip()
                        errors.append(f"{rel} (around line {approx_line}, script #{block_idx}):\n{detail}")
                finally:
                    tmp_path.unlink(missing_ok=True)

    return checked, errors


def main(argv: list[str] | None = None) -> int:
    repo_root = Path(__file__).resolve().parents[2]
    targets = tuple(argv) if argv else DEFAULT_HTML_MODULES
    checked, errors = check_inline_js_files(repo_root, targets)
    if errors:
        print(f"ERROR: Inline JS syntax check failed ({len(errors)} error(s)):", file=sys.stderr)
        for err in errors:
            print(f"\n--- {err}", file=sys.stderr)
        return 1
    if checked == 0:
        print("ERROR: No inline <script> blocks were found to validate.", file=sys.stderr)
        return 1
    print(f"Inline JS syntax check passed ({checked} script block(s) across {len(targets)} module(s)).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
