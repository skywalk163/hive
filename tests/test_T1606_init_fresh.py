"""T-1606：hive init --fresh [--dry-run] [--force] 干净初始化。

钉住的口径：
1. ``--dry-run`` 只列将删除 / 保留的文件，不写任何文件；
2. 非空工作区不加 ``--force`` 只打印用法、退出非零、不删任何东西；
3. ``--force`` 清理 tasks/results/inbox/drafts/discovery/plans/contracts/tenants/
   proofs/agents 里的非模板文件与 .hive 运行缓存，保留 _template.md 与系统代码/
   docs/tests/scripts/examples/windows，重建空目录并写 .hive/workspace.json
   （schema=hive.workspace/v1, kind=seed）；
4. 已干净工作区幂等；
5. 路径安全：拒绝仓库外路径与 .git，符号链接只删链接本身不跟过去；
6. 真实仓临时副本：当前 live T-xxxx 卡全部消失，hive.py/模板/README 保留，
   ``hive.py --dir <tmp> status --json`` 可运行。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HIVE = ROOT / "hive.py"
sys.path.insert(0, str(ROOT))
import hive_init  # noqa: E402


def _run(args, cwd=None):
    return subprocess.run(
        [sys.executable, str(HIVE), *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace")


def _copy_system(dst: Path):
    for name in ("hive.py", "hive_init.py", "README.md"):
        shutil.copy2(ROOT / name, dst / name)


def _make_live_workspace(tmp_path: Path, with_origin: bool = False) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    _copy_system(ws)
    for d in ("tasks", "results", "inbox", "drafts", "discovery", "plans",
              "contracts", "tenants", "proofs", "agents", "scripts", "docs",
              "tests", "examples", "windows"):
        (ws / d).mkdir()
    (ws / "tasks" / "T-9999.md").write_text("---\nid: T-9999\n---\nfake\n", encoding="utf-8")
    (ws / "tasks" / "T-9998.md").write_text("---\nid: T-9998\n---\nfake\n", encoding="utf-8")
    (ws / "results" / "T-9999.json").write_text("{}", encoding="utf-8")
    (ws / "inbox" / "doubao-mac").mkdir()
    (ws / "inbox" / "doubao-mac" / "T-9999.md").write_text("dispatch", encoding="utf-8")
    (ws / "discovery" / "_template.md").write_text("template\n", encoding="utf-8")
    (ws / "plans" / "_template.md").write_text("template\n", encoding="utf-8")
    (ws / "discovery" / "fde-v07.md").write_text("live discovery\n", encoding="utf-8")
    (ws / "contracts" / "fde-v07.json").write_text("{}", encoding="utf-8")
    (ws / "tenants" / "t1.json").write_text("{}", encoding="utf-8")
    (ws / "proofs" / "demo.txt").write_text("x", encoding="utf-8")
    (ws / "agents" / "a.json").write_text("{}", encoding="utf-8")
    (ws / "scripts" / "keep_me.py").write_text("print(1)\n", encoding="utf-8")
    (ws / "docs" / "keep_me.md").write_text("doc\n", encoding="utf-8")
    (ws / "tests" / "keep_me.py").write_text("", encoding="utf-8")
    (ws / "examples" / "keep_me.txt").write_text("", encoding="utf-8")
    (ws / "windows" / "keep_me.ps1").write_text("", encoding="utf-8")
    (ws / ".hive").mkdir()
    (ws / ".hive" / "status-cache.json").write_text("{}", encoding="utf-8")
    if with_origin:
        bare = tmp_path / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
        _git(ws, "init", "-q", "-b", "main")
        _git(ws, "add", "-A")
        _git(ws, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
        _git(ws, "remote", "add", "origin", str(bare))
        _git(ws, "push", "-q", "-u", "origin", "main")
    return ws


def test_dry_run_lists_without_writing(tmp_path):
    ws = _make_live_workspace(tmp_path)
    before = sorted(p.relative_to(ws).as_posix() for p in ws.rglob("*") if p.is_file())
    r = _run(["--dir", str(ws), "init", "--fresh", "--dry-run"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "tasks/T-9999.md" in r.stdout
    assert "results/T-9999.json" in r.stdout
    assert "discovery/_template.md" in r.stdout  # 保留清单里列出
    assert "已清理" not in r.stdout
    after = sorted(p.relative_to(ws).as_posix() for p in ws.rglob("*") if p.is_file())
    assert before == after, "dry-run 不得写/删任何文件"
    assert not (ws / ".hive" / "workspace.json").exists()


def test_fresh_without_force_refuses_non_empty(tmp_path):
    ws = _make_live_workspace(tmp_path)
    r = _run(["--dir", str(ws), "init", "--fresh"])
    assert r.returncode != 0
    assert "--force" in r.stdout
    assert (ws / "tasks" / "T-9999.md").exists()
    assert (ws / "discovery" / "fde-v07.md").exists()
    assert not (ws / ".hive" / "workspace.json").exists()


def test_fresh_force_cleans_and_keeps_system(tmp_path):
    ws = _make_live_workspace(tmp_path)
    r = _run(["--dir", str(ws), "init", "--fresh", "--force"])
    assert r.returncode == 0, r.stdout + r.stderr
    # live 数据全清
    assert list((ws / "tasks").glob("T-*.md")) == []
    assert not (ws / "results" / "T-9999.json").exists()
    assert not (ws / "inbox" / "doubao-mac").exists()
    assert not (ws / "discovery" / "fde-v07.md").exists()
    assert not (ws / "contracts" / "fde-v07.json").exists()
    assert not (ws / "tenants" / "t1.json").exists()
    assert not (ws / "proofs" / "demo.txt").exists()
    assert not (ws / "agents" / "a.json").exists()
    assert not (ws / ".hive" / "status-cache.json").exists()
    # 模板与系统代码保留
    assert (ws / "discovery" / "_template.md").exists()
    assert (ws / "plans" / "_template.md").exists()
    for rel in ("hive.py", "hive_init.py", "README.md", "scripts/keep_me.py",
                "docs/keep_me.md", "tests/keep_me.py", "examples/keep_me.txt",
                "windows/keep_me.ps1"):
        assert (ws / rel).exists(), rel
    # 空目录重建（.gitkeep）
    for d in hive_init.LIVE_DATA_DIRS:
        assert (ws / d).is_dir(), d
        assert (ws / d / ".gitkeep").exists(), d
    # marker
    marker = json.loads((ws / ".hive" / "workspace.json").read_text(encoding="utf-8"))
    assert marker["schema"] == "hive.workspace/v1"
    assert marker["kind"] == "seed"
    assert marker["created_at"]
    assert marker["version"]


def test_fresh_idempotent_on_clean_workspace(tmp_path):
    ws = _make_live_workspace(tmp_path)
    assert _run(["--dir", str(ws), "init", "--fresh", "--force"]).returncode == 0
    marker1 = json.loads((ws / ".hive" / "workspace.json").read_text(encoding="utf-8"))
    r2 = _run(["--dir", str(ws), "init", "--fresh", "--force"])
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert "干净" in r2.stdout
    marker2 = json.loads((ws / ".hive" / "workspace.json").read_text(encoding="utf-8"))
    assert marker2["kind"] == "seed"
    assert marker2["created_at"] == marker1["created_at"]
    # 不带 --force 的 --fresh 在已干净工作区也幂等成功
    r3 = _run(["--dir", str(ws), "init", "--fresh"])
    assert r3.returncode == 0, r3.stdout + r3.stderr


def test_path_safety_rejects_outside_and_git(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("keep", encoding="utf-8")
    assert hive_init._safe_target(root.resolve(), outside) is False
    assert hive_init._safe_target(root.resolve(), root.resolve()) is False
    assert hive_init._safe_target(root.resolve(), root / ".git" / "config") is False
    assert hive_init._safe_target(root.resolve(), root / "tasks" / "T-1.md") is True


def test_symlink_is_unlinked_not_followed(tmp_path):
    ws = _make_live_workspace(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("do not delete", encoding="utf-8")
    try:
        (ws / "tasks" / "link.md").symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("当前平台/权限不支持建符号链接")
    r = _run(["--dir", str(ws), "init", "--fresh", "--force"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert not (ws / "tasks" / "link.md").exists()
    assert outside.read_text(encoding="utf-8") == "do not delete"


def test_fresh_on_copy_of_real_workspace(tmp_path):
    """当前 live T-xxxx 卡全部消失，但 hive.py/模板/README 保留且 status --json 可跑。"""
    ws = tmp_path / "copy"
    ws.mkdir()
    _copy_system(ws)
    # 只拷真实仓的运行时数据目录（跳过 .git / 代码），验证「当前 live 卡全部消失」
    for d in hive_init.LIVE_DATA_DIRS:
        src = ROOT / d
        if src.exists():
            shutil.copytree(src, ws / d)
    assert list((ws / "tasks").glob("T-*.md")), "前置：真实仓应带有 live 任务卡"
    assert (ws / "discovery" / "_template.md").exists()
    assert (ws / "plans" / "_template.md").exists()
    # 建 git 仓 + 本地 bare origin，供 fresh 提交与 status --json fetch
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    _git(ws, "init", "-q", "-b", "main")
    _git(ws, "add", "-A")
    _git(ws, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    _git(ws, "remote", "add", "origin", str(bare))
    _git(ws, "push", "-q", "-u", "origin", "main")

    r = _run(["--dir", str(ws), "init", "--fresh", "--force"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert list((ws / "tasks").glob("T-*.md")) == []
    for rel in ("hive.py", "hive_init.py", "README.md",
                "discovery/_template.md", "plans/_template.md"):
        assert (ws / rel).exists(), rel
    st = _run(["--dir", str(ws), "status", "--json"])
    assert st.returncode == 0, st.stdout + st.stderr
    assert json.loads(st.stdout) == []
