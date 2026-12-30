"""T-1706：hive 版本号 patch +0.0.1（0.17.00 → 0.17.01）一致性守卫。

锁住四处真源：hive.py VERSION、`hive --version` 输出、pyproject.toml、
CHANGELOG.md 顶部正式版本段；并确认历史 0.17.00 段未被改写。
"""
from __future__ import annotations

import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import hive  # noqa: E402

EXPECTED = "0.17.01"


def test_hive_version_constant():
    assert hive.VERSION == EXPECTED
    assert re.fullmatch(r"\d+\.\d+\.\d{2}", hive.VERSION), "保持两位 PATCH 格式"
    assert hive.parse_version(hive.VERSION) == (0, 17, 1)


def test_pyproject_version_matches():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert data["project"]["version"] == EXPECTED


def test_cli_version_output():
    proc = subprocess.run(
        [sys.executable, str(ROOT / "hive.py"), "--version"],
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert EXPECTED in proc.stdout, proc.stdout


def test_changelog_top_section():
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    m = re.search(r"^##\s+(\d+\.\d+\.\d+)\s+—\s+(\d{4}-\d{2}-\d{2})（([^）]+)）",
                  text, re.MULTILINE)
    assert m, "找不到 CHANGELOG 顶部正式版本标题"
    assert m.group(1) == EXPECTED
    assert m.group(2) == "2026-12-30"
    assert "R238" in m.group(3) and "FDE v0.8" in m.group(3)
    latest_body = text[m.start():].split("\n## ", 1)[0]
    for section in ("### Added", "### Changed", "### Docs"):
        assert section in latest_body, f"0.17.01 段缺少分组 {section}"


def test_history_section_preserved():
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "## 0.17.00 — 2026-12-21（T-0817、T-0890、T-1060 ~ T-1068）" in text
    assert text.count("## 0.17.00 — 2026-12-21") == 1
