from __future__ import annotations

from pathlib import Path

from tools import check_codebase_hygiene as mod


def test_monolith_ratchet_blocks_growth(tmp_path: Path) -> None:
    target = tmp_path / "src" / "eva" / "adapters" / "api" / "wall_dashboard_html.py"
    target.parent.mkdir(parents=True)
    limit = mod.MONOLITH_LINE_CEILINGS["src/eva/adapters/api/wall_dashboard_html.py"]
    target.write_text("# line\n" * (limit + 5), encoding="utf-8")
    errors = mod.check_hygiene(tmp_path)
    assert any("Monolith bloat blocked" in e for e in errors)

    target.write_text("# line\n" * (limit - 1), encoding="utf-8")
    assert mod.check_hygiene(tmp_path) == []
