# -*- coding: utf-8 -*-
"""T-1724 验收：清理 seed_audit 在 Windows 报 abs_path warning 的两处历史绝对路径。"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PS1 = ROOT / "scripts" / "join-agent.ps1"
OUT = ROOT / "test_output.txt"


def test_no_home_absolute_path_in_fixtures():
    home = str(Path.home())
    for p in (PS1, OUT):
        raw = p.read_bytes()
        text = raw.decode("utf-8-sig")
        assert home not in text, f"{p.name} 仍含本机 home 绝对路径"
        assert "C:\\Users\\skywalk" not in text, f"{p.name} 仍含历史维护者绝对路径"


def test_placeholders_preserve_usage_examples():
    ps1 = PS1.read_bytes().decode("utf-8-sig")
    assert "%USERPROFILE%" in ps1
    assert "-Launch" in ps1 and "Trae.exe" in ps1
    out = OUT.read_bytes().decode("utf-8-sig")
    assert "C:\\Users\\<user>" in out
    assert "rootdir:" in out
