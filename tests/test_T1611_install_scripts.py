"""T-1611：跨平台安装脚本 scripts/install-hive.sh + install-hive.ps1。

钉住：
1. 静态断言：两个脚本都含 fresh/force/clone/branch/remote/target 处理，且无硬编码密钥/token；
2. `sh -n` 语法检查（有 sh 时）；有 pwsh 时做 PowerShell 语法解析；
3. 假 git + 临时目录模拟 clone：默认 clone → init --fresh --force → 干净工作区
   （T-9999 消失、workspace marker kind=seed、打印下一步）；
4. 目标目录非空 → 拒绝且不删任何文件、不调用 git；
5. --branch / --remote 透传给 git clone；--no-fresh 跳过初始化。
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SH = ROOT / "scripts" / "install-hive.sh"
PS1 = ROOT / "scripts" / "install-hive.ps1"


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def test_scripts_exist_and_static_keywords():
    sh_text, ps_text = _read(SH), _read(PS1)
    for text in (sh_text, ps_text):
        for kw in ("init", "--fresh", "--force", "clone"):
            assert kw in text, kw
    for kw in ("--branch", "--remote"):
        assert kw in sh_text, kw
    assert "-d" in sh_text and "--target" in sh_text
    assert "-Target" in ps_text and "-Branch" in ps_text and "-Remote" in ps_text
    assert "-Fresh" in ps_text and "-NoFresh" in ps_text
    # 非空目录保护
    assert "非空" in sh_text and "非空" in ps_text
    # 无硬编码密钥/token
    for text in (sh_text, ps_text):
        for bad in ("ghp_", "sk-", "PRIVATE KEY", "token="):
            assert bad not in text, bad


def test_sh_syntax_check():
    sh = shutil.which("sh") or shutil.which("bash")
    if not sh:
        pytest.skip("没有 sh")
    r = subprocess.run([sh, "-n", str(SH)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_ps1_syntax_if_pwsh_available():
    pwsh = shutil.which("pwsh")
    if not pwsh:
        pytest.skip("当前环境没有 pwsh，跳过 PowerShell 解析")
    cmd = (
        "$e=$null; [void][System.Management.Automation.Language.Parser]::ParseFile("
        f"'{PS1}', [ref]$null, [ref]$e); if ($e.Count -gt 0) {{ $e | Out-String | Write-Error; exit 1 }}"
    )
    r = subprocess.run([pwsh, "-NoProfile", "-Command", cmd],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def _make_fake_git(tmp: Path) -> Path:
    """假 git：记录参数并在 clone 时造出「含 live 数据」的目标目录。"""
    fake = tmp / "fakegit.sh"
    fake.write_text(
        "#!/bin/sh\n"
        'echo "$@" >> "$FAKE_GIT_LOG"\n'
        'if [ "$1" = "clone" ]; then\n'
        '  for a in "$@"; do target="$a"; done\n'
        '  mkdir -p "$target/tasks" "$target/results" "$target/discovery"\n'
        '  cp "$FAKE_SRC/hive.py" "$target/hive.py"\n'
        '  cp "$FAKE_SRC/hive_init.py" "$target/hive_init.py"\n'
        '  cp "$FAKE_SRC/hive_workspace.py" "$target/hive_workspace.py"\n'
        '  echo tpl > "$target/discovery/_template.md"\n'
        '  echo live > "$target/tasks/T-9999.md"\n'
        '  echo "{}" > "$target/results/T-9999.json"\n'
        'fi\n'
        "exit 0\n",
        encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    return fake


def _run_sh(args, tmp: Path, fake: Path, log: Path):
    sh = shutil.which("sh") or shutil.which("bash")
    if not sh:
        pytest.skip("没有 sh")
    env = dict(os.environ)
    env.update({
        "HIVE_GIT": str(fake), "HIVE_PYTHON": sys.executable,
        "FAKE_GIT_LOG": str(log), "FAKE_SRC": str(ROOT),
    })
    return subprocess.run([sh, str(SH), *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env, cwd=str(tmp))


def test_fake_git_clone_and_fresh_install(tmp_path):
    fake = _make_fake_git(tmp_path)
    log = tmp_path / "git.log"
    target = tmp_path / "hive-install"
    r = _run_sh(["-d", str(target)], tmp_path, fake, log)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (target / "hive.py").exists()
    assert not (target / "tasks" / "T-9999.md").exists(), "fresh 应清掉 live 卡"
    assert not (target / "results" / "T-9999.json").exists()
    assert (target / "discovery" / "_template.md").exists()
    marker = json.loads((target / ".hive" / "workspace.json").read_text(encoding="utf-8"))
    assert marker["kind"] == "seed"
    assert "workspace status" in r.stdout and "doctor" in r.stdout
    logged = log.read_text(encoding="utf-8")
    assert "clone --branch main" in logged


def test_refuses_non_empty_target_without_deleting(tmp_path):
    fake = _make_fake_git(tmp_path)
    log = tmp_path / "git.log"
    target = tmp_path / "occupied"
    target.mkdir()
    (target / "keep.txt").write_text("do not delete", encoding="utf-8")
    r = _run_sh(["-d", str(target)], tmp_path, fake, log)
    assert r.returncode != 0
    assert "非空" in (r.stdout + r.stderr)
    assert (target / "keep.txt").read_text(encoding="utf-8") == "do not delete"
    assert not log.exists(), "拒绝时不应调用 git"


def test_branch_and_remote_passthrough(tmp_path):
    fake = _make_fake_git(tmp_path)
    log = tmp_path / "git.log"
    target = tmp_path / "seedclone"
    r = _run_sh(["-d", str(target), "-r", "fake://repo.git", "-b", "seed"],
                tmp_path, fake, log)
    assert r.returncode == 0, r.stdout + r.stderr
    logged = log.read_text(encoding="utf-8")
    assert "clone --branch seed fake://repo.git" in logged


def test_no_fresh_skips_init(tmp_path):
    fake = _make_fake_git(tmp_path)
    log = tmp_path / "git.log"
    target = tmp_path / "nofresh"
    r = _run_sh(["-d", str(target), "--no-fresh"], tmp_path, fake, log)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (target / "tasks" / "T-9999.md").exists(), "--no-fresh 不应清理 live 数据"
    assert not (target / ".hive" / "workspace.json").exists()
