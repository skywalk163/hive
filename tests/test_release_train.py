# -*- coding: utf-8 -*-
"""T-1792 验收：scripts/release_train.py（发布列车 + 月度记录）。"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "release_train.py"


def _run(*args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), *args],
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout)


def _fixture(ok=True, with_skipped=True):
    checks = [
        {"key": "hive_version", "ok": True, "detail": "VERSION=0.17.01"},
        {"key": "pyproject_version", "ok": True, "detail": "pyproject=0.17.01 / hive.py=0.17.01"},
        {"key": "fde_strict", "ok": True, "detail": "fde_check --strict exit=0"},
    ]
    if with_skipped:
        checks.append({"key": "seed_build", "ok": True, "detail": "跳过（--skip-seed）"})
        checks.append({"key": "remotes", "ok": True, "detail": "跳过（--skip-remotes）"})
    if not ok:
        checks.append({"key": "expected_version", "ok": False, "detail": "期望 0.17.00，实际 0.17.01"})
    return {"schema": "hive.release.check/v1", "ok": ok, "version": "0.17.01", "checks": checks}


def _write_fixture(tmp_path: Path, data: dict) -> Path:
    p = tmp_path / "check.json"
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return p


def test_ok_true_generates_record_exit0(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    fx = _write_fixture(tmp_path, _fixture(ok=True))
    out = tmp_path / "out"
    p = _run("--dir", str(repo), "--check-json", str(fx), "--date", "2027-01-01",
             "--out", str(out), "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    summary = json.loads(p.stdout)
    assert summary["schema"] == "hive.release.train/v1"
    assert summary["ok"] is True and summary["date"] == "2027-01-01"
    rec = out / "2027-01-01.md"
    assert rec.is_file() and summary["record"] == str(rec)
    text = rec.read_text(encoding="utf-8")
    assert text.startswith("# 发布列车 · 2027-01-01")
    assert "0.17.01" in text and "**ok**" in text
    assert "hive_version" in text and "fde_strict" in text
    assert "| `seed_build` | skipped |" in text
    assert "| `remotes` | skipped |" in text
    assert "跳过（--skip-seed）" in text
    assert "```sh" in text  # 复现命令原文
    # 默认四仓版本表口径
    for v in ("0.17.01", "0.8.1", "0.7.1-rc1", "0.2.1", "v2.4.1"):
        assert v in text, v
    assert "其余三仓实仓版本与四仓远端对齐" in text


def test_ok_false_exit1_and_record_not_ok(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    fx = _write_fixture(tmp_path, _fixture(ok=False))
    out = tmp_path / "out"
    p = _run("--dir", str(repo), "--check-json", str(fx), "--date", "2027-01-01",
             "--out", str(out), "--json")
    assert p.returncode == 1, p.stdout + p.stderr
    summary = json.loads(p.stdout)
    assert summary["ok"] is False and summary["exit_code"] == 1
    text = (out / "2027-01-01.md").read_text(encoding="utf-8")
    assert "**不 ok**" in text
    assert "| `expected_version` | 失败 | 否 |" in text


def test_skipped_checks_marked_skipped_not_passed(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    fx = _write_fixture(tmp_path, _fixture(ok=True, with_skipped=True))
    out = tmp_path / "out"
    p = _run("--dir", str(repo), "--check-json", str(fx), "--date", "2027-03-01", "--out", str(out))
    assert p.returncode == 0, p.stdout + p.stderr
    text = (out / "2027-03-01.md").read_text(encoding="utf-8")
    for key in ("seed_build", "remotes"):
        line = [ln for ln in text.splitlines() if f"`{key}`" in ln and ln.startswith("|")][0]
        assert "skipped" in line and "| 通过 |" not in line
    assert "skipped 2 项" in text


def test_date_filename_and_month_rule(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    fx = _write_fixture(tmp_path, _fixture(ok=True))
    out = tmp_path / "out"
    p = _run("--dir", str(repo), "--check-json", str(fx), "--date", "2027-02-03", "--out", str(out))
    assert p.returncode == 0
    assert (out / "2027-02-03.md").is_file()
    # --month 与 --date 不一致 → 参数错误 exit 2
    p2 = _run("--dir", str(repo), "--check-json", str(fx), "--date", "2027-02-03",
              "--month", "2027-03", "--out", str(out))
    assert p2.returncode == 2


def test_bad_check_json_exit2(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    bad = tmp_path / "bad.json"
    bad.write_text('{"schema": "wrong/v0"}', encoding="utf-8")
    p = _run("--dir", str(repo), "--check-json", str(bad), "--date", "2027-01-01", "--out", str(tmp_path / "out"))
    assert p.returncode == 2
    p2 = _run("--dir", str(repo), "--check-json", str(tmp_path / "nope.json"), "--date", "2027-01-01")
    assert p2.returncode == 2


def test_repo_passthrough_table_and_no_version_files_modified(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    # 放置版本文件哨兵，确认脚本不改它们
    hive_py = repo / "hive.py"
    pyproject = repo / "pyproject.toml"
    changelog = repo / "CHANGELOG.md"
    hive_py.write_text('VERSION = "0.17.01"\n', encoding="utf-8")
    pyproject.write_text('[project]\nversion = "0.17.01"\n', encoding="utf-8")
    changelog.write_text("# Changelog\n\n## 0.17.01\n", encoding="utf-8")
    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (hive_py, pyproject, changelog)}
    fx = _write_fixture(tmp_path, _fixture(ok=True, with_skipped=False))
    out = tmp_path / "out"
    p = _run("--dir", str(repo), "--check-json", str(fx), "--date", "2027-01-01",
             "--repo", "hive=.:0.17.01", "--repo", "lightharness=../lh:0.7.1rc1", "--out", str(out))
    assert p.returncode == 0, p.stdout + p.stderr
    text = (out / "2027-01-01.md").read_text(encoding="utf-8")
    assert "| `hive` | `.` | `0.17.01` |" in text
    assert "| `lightharness` | `../lh` | `0.7.1rc1` |" in text
    after = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (hive_py, pyproject, changelog)}
    assert before == after
    # 未出现 git 命令调用（只读总检 + 写文档）
    src = SCRIPT.read_text(encoding="utf-8")
    assert '["git"' not in src and "'git'" not in src and '"push"' not in src and '"tag"' not in src


def test_real_first_record_exists_and_generated_consistently():
    rec = ROOT / "docs" / "releases" / "2027-01-01.md"
    assert rec.is_file(), "docs/releases/2027-01-01.md 缺失"
    text = rec.read_text(encoding="utf-8")
    assert "# 发布列车 · 2027-01-01" in text
    assert "0.17.01" in text and "hiveteam" in text and "lightharness" in text and "lightmem" in text
    assert "| `seed_build` | skipped |" in text and "| `remotes` | skipped |" in text
    assert "python scripts/release_check.py --dir . --json --skip-seed --skip-remotes" in text
    assert "其余三仓实仓版本与四仓远端对齐" in text
    assert "**ok**" in text
