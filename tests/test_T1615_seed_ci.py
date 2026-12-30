"""T-1615：.github/workflows/seed-check.yml 静态检查 + 本地命令回归。

钉住：
1. 触发：push + pull_request；
2. 覆盖 ubuntu-latest 与 windows-latest 两平台；
3. 含 seed 构建命令（scripts/make_seed.py --out ... --format dir --verify）
   与审计命令（scripts/seed_audit.py --dir ... --strict）；
4. 含对 seed 目录的 workspace status / doctor 冒烟命令；
5. 无跳过 / continue-on-error / || true 等绕过，不依赖真实凭据（无 secrets.*）；
6. 本地把 workflow 的关键命令在真仓跑一遍：make_seed --verify + seed_audit --strict 通过。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WF = ROOT / ".github" / "workflows" / "seed-check.yml"


def _read() -> str:
    return WF.read_text(encoding="utf-8")


def test_workflow_exists_and_triggers():
    assert WF.is_file()
    s = _read()
    assert "push:" in s
    assert "pull_request" in s
    assert "workflow_dispatch" in s


def test_workflow_covers_ubuntu_and_windows():
    s = _read()
    assert "ubuntu-latest" in s
    assert "windows-latest" in s
    assert "matrix" in s and "runs-on:" in s


def test_workflow_contains_build_and_audit_commands():
    s = _read()
    assert "scripts/make_seed.py" in s
    assert "--out" in s and "--format dir" in s and "--verify" in s
    assert "scripts/seed_audit.py" in s
    assert "--dir" in s and "--strict" in s
    # 对 seed 目录的 workspace / doctor 冒烟
    assert "workspace status" in s
    assert "doctor" in s


def test_workflow_has_no_bypass_or_real_credentials():
    s = _read()
    for bad in ("continue-on-error", "|| true", "|| exit 0", "set +e",
                "if: false", "--no-verify", "secrets."):
        assert bad not in s, bad


def test_workflow_commands_pass_on_repo(tmp_path):
    """本地复跑 workflow 的 seed 构建 + 审计两步（在真仓上）。"""
    seed = tmp_path / "seed"
    r1 = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "make_seed.py"),
         "--out", str(seed), "--format", "dir", "--verify"],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert r1.returncode == 0, r1.stdout + r1.stderr
    r2 = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "seed_audit.py"),
         "--dir", str(seed), "--strict"],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert "ok=true" in r2.stdout
