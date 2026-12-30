"""T-1614：hive clone-fresh <dest> 一条命令干净克隆。

钉住：
1. 本地临时 bare repo 模拟远端：clone-fresh 后目标目录无 live 任务卡（T-9999 消失）、
   `.hive/workspace.json` kind=seed，且 `hive --dir dest workspace status --json` kind=seed/clean；
2. `--branch seed` 同样得到干净工作区；
3. 重复目标（非空目录）拒绝且不破坏原文件；
4. `--dry-run` 不写任何文件；clone 失败清理目标目录并 exit 非零；
5. 不自动 push（远端分支不变）。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HIVE = ROOT / "hive.py"


def _git(repo, *args):
    r = subprocess.run(["git", "-C", str(repo), *args],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert r.returncode == 0, (args, r.stdout, r.stderr)
    return r.stdout.strip()


def _make_bare_remote(tmp: Path) -> Path:
    src = tmp / "src"
    src.mkdir()
    for name in ("hive.py", "hive_init.py", "hive_workspace.py", "README.md"):
        shutil.copy2(ROOT / name, src / name)
    (src / "tasks").mkdir()
    (src / "tasks" / "T-9999.md").write_text("---\nid: T-9999\n---\n", encoding="utf-8")
    (src / "results").mkdir()
    (src / "results" / "T-9999.json").write_text("{}", encoding="utf-8")
    (src / "discovery").mkdir()
    (src / "discovery" / "_template.md").write_text("tpl\n", encoding="utf-8")
    (src / "inbox" / "a").mkdir(parents=True)
    (src / "inbox" / "a" / "m.md").write_text("msg", encoding="utf-8")
    _git(src, "init", "-q", "-b", "main")
    _git(src, "add", "-A")
    _git(src, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "main")
    # 构建孤儿 seed 分支（干净内容）
    _git(src, "checkout", "-q", "--orphan", "seed")
    _git(src, "rm", "-rq", "--cached", ".")
    shutil.rmtree(src / "tasks")
    shutil.rmtree(src / "results")
    shutil.rmtree(src / "inbox")
    (src / "tasks").mkdir()
    (src / "tasks" / ".gitkeep").write_text("", encoding="utf-8")
    (src / "results").mkdir()
    (src / "results" / ".gitkeep").write_text("", encoding="utf-8")
    _git(src, "add", "-A")
    _git(src, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "seed")
    _git(src, "checkout", "-q", "main")
    bare = tmp / "remote.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(src), str(bare)], check=True)
    return bare


def _run(args, cwd=None):
    return subprocess.run([sys.executable, str(HIVE), *args],
                          cwd=str(cwd) if cwd else None,
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace")


def test_clone_fresh_main_cleans_and_marks_seed(tmp_path):
    bare = _make_bare_remote(tmp_path)
    before_refs = subprocess.run(["git", "--git-dir", str(bare), "for-each-ref"],
                                 capture_output=True, text=True).stdout
    dest = tmp_path / "dest"
    r = _run(["clone-fresh", str(dest), "--remote", str(bare), "--branch", "main", "--json"])
    assert r.returncode == 0, r.stdout + r.stderr
    payload = json.loads(r.stdout)
    assert payload["ok"] is True and payload["dry_run"] is False
    assert payload["marker"]["kind"] == "seed"
    assert payload["status"]["kind"] == "seed"
    assert not (dest / "tasks" / "T-9999.md").exists()
    assert not (dest / "results" / "T-9999.json").exists()
    assert (dest / "discovery" / "_template.md").exists()
    marker = json.loads((dest / ".hive" / "workspace.json").read_text(encoding="utf-8"))
    assert marker["kind"] == "seed"
    # 目标目录里的 workspace status 命令可运行且 kind=seed
    st = _run(["--dir", str(dest), "workspace", "status", "--json"])
    assert st.returncode == 0, st.stdout + st.stderr
    stj = json.loads(st.stdout)
    assert stj["kind"] == "seed" and stj["clean"] is True
    # 不自动 push：远端分支不变
    after_refs = subprocess.run(["git", "--git-dir", str(bare), "for-each-ref"],
                                capture_output=True, text=True).stdout
    assert before_refs == after_refs
    # 打印的下一步含验证命令
    assert any("workspace status" in x for x in payload["next_steps"])


def test_clone_fresh_seed_branch(tmp_path):
    bare = _make_bare_remote(tmp_path)
    dest = tmp_path / "dest_seed"
    r = _run(["clone-fresh", str(dest), "--remote", str(bare), "--branch", "seed", "--json"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert not (dest / "tasks" / "T-9999.md").exists()
    marker = json.loads((dest / ".hive" / "workspace.json").read_text(encoding="utf-8"))
    assert marker["kind"] == "seed"


def test_clone_fresh_refuses_non_empty_target(tmp_path):
    bare = _make_bare_remote(tmp_path)
    dest = tmp_path / "occupied"
    dest.mkdir()
    (dest / "keep.txt").write_text("keep", encoding="utf-8")
    r = _run(["clone-fresh", str(dest), "--remote", str(bare)])
    assert r.returncode != 0
    assert "非空" in (r.stdout + r.stderr)
    assert (dest / "keep.txt").read_text(encoding="utf-8") == "keep"


def test_clone_fresh_dry_run_writes_nothing(tmp_path):
    bare = _make_bare_remote(tmp_path)
    dest = tmp_path / "dry"
    r = _run(["clone-fresh", str(dest), "--remote", str(bare), "--dry-run", "--json"])
    assert r.returncode == 0, r.stdout + r.stderr
    payload = json.loads(r.stdout)
    assert payload["dry_run"] is True and payload["ok"] is True
    assert any("git clone" in s for s in payload["steps"])
    assert not dest.exists()


def test_clone_fresh_failure_cleans_up(tmp_path):
    dest = tmp_path / "bad"
    r = _run(["clone-fresh", str(dest), "--remote", str(tmp_path / "no-such-repo"),
              "--branch", "main"])
    assert r.returncode != 0
    assert not dest.exists(), "clone 失败后应清理目标目录"
    # 空目录目标也允许，且失败后仍为空目录
    dest2 = tmp_path / "empty"
    dest2.mkdir()
    r2 = _run(["clone-fresh", str(dest2), "--remote", str(tmp_path / "no-such-repo")])
    assert r2.returncode != 0
    assert dest2.is_dir() and list(dest2.iterdir()) == []
