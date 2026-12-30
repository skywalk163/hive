# -*- coding: utf-8 -*-
"""T-1713 验收：scripts/release_check.py（hive.release.check/v1）。

全部用临时目录 + 开关验证：通过 / 版本不符失败 / 额外仓核对 / 坏参数 /
seed 真实构建审计 / 远端不可用不误判；不依赖真实网络。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "release_check.py"


def _run(*args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout)


def _make_repo(base: Path, version: str = "0.17.01",
               pyproject_version: str | None = None,
               changelog_version: str | None = None) -> Path:
    base.mkdir(parents=True, exist_ok=True)
    (base / "hive.py").write_bytes(f'VERSION = "{version}"\n'.encode("utf-8"))
    pv = pyproject_version if pyproject_version is not None else version
    (base / "pyproject.toml").write_bytes(
        ("[project]\nname = \"hive\"\nversion = \"" + pv + "\"\n").encode("utf-8"))
    cv = changelog_version if changelog_version is not None else version
    (base / "CHANGELOG.md").write_bytes(
        ("# Changelog\n\n## " + cv + "\n\n### Added\n- test entry\n\n## 0.16.00\n- old\n").encode("utf-8"))
    (base / "README.md").write_bytes(b"# temp hive\n")
    return base


def _json(p: subprocess.CompletedProcess) -> dict:
    assert p.stdout.strip(), p.stdout + p.stderr
    return json.loads(p.stdout)


def _by_key(d: dict) -> dict:
    return {c["key"]: c for c in d["checks"]}


def test_pass_with_switches_schema_and_exit0(tmp_path: Path):
    repo = _make_repo(tmp_path / "repo")
    p = _run("--dir", str(repo), "--version", "0.17.01", "--json",
             "--skip-fde", "--skip-seed", "--skip-remotes")
    assert p.returncode == 0, p.stdout + p.stderr
    d = _json(p)
    assert d["schema"] == "hive.release.check/v1"
    assert d["ok"] is True
    assert d["version"] == "0.17.01"
    assert isinstance(d["checks"], list) and d["checks"]
    for c in d["checks"]:
        assert set(c.keys()) == {"key", "ok", "detail"}
        assert c["ok"] is True, c
    by = _by_key(d)
    for key in ("hive_version", "pyproject_version", "changelog_latest",
                "expected_version", "fde_strict", "fde_checklists",
                "seed_build", "seed_audit", "remotes"):
        assert key in by, key
    assert "跳过" in by["fde_strict"]["detail"]
    assert "跳过" in by["seed_build"]["detail"]
    assert "跳过" in by["remotes"]["detail"]


def test_version_mismatch_fails_exit1(tmp_path: Path):
    repo = _make_repo(tmp_path / "repo")
    p = _run("--dir", str(repo), "--version", "0.17.00", "--json",
             "--skip-fde", "--skip-seed", "--skip-remotes")
    assert p.returncode == 1, p.stdout + p.stderr
    d = _json(p)
    assert d["ok"] is False
    by = _by_key(d)
    assert by["expected_version"]["ok"] is False
    assert "0.17.00" in by["expected_version"]["detail"]
    assert by["hive_version"]["ok"] is True


def test_pyproject_or_changelog_mismatch_fails(tmp_path: Path):
    repo = _make_repo(tmp_path / "repo1", pyproject_version="0.17.00")
    p = _run("--dir", str(repo), "--json", "--skip-fde", "--skip-seed", "--skip-remotes")
    assert p.returncode == 1
    by = _by_key(_json(p))
    assert by["pyproject_version"]["ok"] is False
    assert by["hive_version"]["ok"] is True

    repo2 = _make_repo(tmp_path / "repo2", changelog_version="0.17.02")
    p2 = _run("--dir", str(repo2), "--json", "--skip-fde", "--skip-seed", "--skip-remotes")
    assert p2.returncode == 1
    by2 = _by_key(_json(p2))
    assert by2["changelog_latest"]["ok"] is False


def test_extra_repo_version_check_and_windows_path(tmp_path: Path):
    repo = _make_repo(tmp_path / "hive")
    other = _make_repo(tmp_path / "hiveteam", version="0.8.1")
    # 去掉 hive.py，只留 pyproject，验证通用仓版本探测
    (other / "hive.py").unlink()
    p = _run("--dir", str(repo), "--json", "--skip-fde", "--skip-seed", "--skip-remotes",
             "--repo", f"hiveteam={other}:0.8.1")
    assert p.returncode == 0, p.stdout + p.stderr
    by = _by_key(_json(p))
    assert by["repo:hiveteam"]["ok"] is True
    assert "0.8.1" in by["repo:hiveteam"]["detail"]

    p2 = _run("--dir", str(repo), "--json", "--skip-fde", "--skip-seed", "--skip-remotes",
              "--repo", f"hiveteam={other}:0.8.0")
    assert p2.returncode == 1
    by2 = _by_key(_json(p2))
    assert by2["repo:hiveteam"]["ok"] is False
    assert "0.8.0" in by2["repo:hiveteam"]["detail"]

    # 展示写法 0.7.1-rc1 与 PEP 440 0.7.1rc1 等价
    lh = _make_repo(tmp_path / "lightharness", version="0.7.1rc1")
    (lh / "hive.py").unlink()
    p3 = _run("--dir", str(repo), "--json", "--skip-fde", "--skip-seed", "--skip-remotes",
              "--repo", f"lightharness={lh}:0.7.1-rc1")
    assert p3.returncode == 0, p3.stdout + p3.stderr
    assert _by_key(_json(p3))["repo:lightharness"]["ok"] is True

    # 不存在的仓目录 → 该项失败
    p4 = _run("--dir", str(repo), "--json", "--skip-fde", "--skip-seed", "--skip-remotes",
              "--repo", f"ghost={tmp_path / 'nope'}:1.0.0")
    assert p4.returncode == 1
    assert _by_key(_json(p4))["repo:ghost"]["ok"] is False


def test_bad_args_exit2(tmp_path: Path):
    repo = _make_repo(tmp_path / "repo")
    bad_specs = ["noequals", "name=nocolon", "=dir:1.0", "name=:1.0", "name=dir:"]
    for spec in bad_specs:
        p = _run("--dir", str(repo), "--repo", spec)
        assert p.returncode == 2, (spec, p.returncode, p.stdout, p.stderr)
        assert "repo" in (p.stderr or "").lower()
    p = _run("--dir", str(tmp_path / "missing-dir"))
    assert p.returncode == 2
    p = _run("--dir", str(repo), "--version", "")
    assert p.returncode == 2


def test_seed_check_real_build_and_audit_on_temp_repo(tmp_path: Path):
    """不跳过 seed：make_seed --verify + seed_audit --strict 在临时仓真实跑通。"""
    repo = _make_repo(tmp_path / "repo")
    p = _run("--dir", str(repo), "--json", "--skip-fde", "--skip-remotes")
    assert p.returncode == 0, p.stdout + p.stderr
    d = _json(p)
    assert d["ok"] is True
    by = _by_key(d)
    assert by["seed_build"]["ok"] is True
    assert "make_seed --verify exit=0" in by["seed_build"]["detail"]
    assert by["seed_audit"]["ok"] is True
    assert "seed_audit --strict exit=0" in by["seed_audit"]["detail"]
    assert "errors=0" in by["seed_audit"]["detail"]


def test_remotes_unreachable_not_misjudged(tmp_path: Path):
    """--skip-remotes 之外：远端状态命令不可用/无输出时不误判失败。"""
    repo = _make_repo(tmp_path / "repo")
    p = _run("--dir", str(repo), "--json", "--skip-fde", "--skip-seed")
    assert p.returncode == 0, p.stdout + p.stderr
    d = _json(p)
    by = _by_key(d)
    assert by["remotes"]["ok"] is True
    assert "已忽略" in by["remotes"]["detail"] or "不可得" in by["remotes"]["detail"]


def test_human_output_non_json(tmp_path: Path):
    repo = _make_repo(tmp_path / "repo")
    p = _run("--dir", str(repo), "--skip-fde", "--skip-seed", "--skip-remotes")
    assert p.returncode == 0
    assert "hive.release.check/v1" in p.stdout
    assert "[PASS] hive_version" in p.stdout
    assert "全部通过" in p.stdout
