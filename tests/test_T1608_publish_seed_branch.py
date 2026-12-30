"""T-1608：scripts/publish_seed_branch.py 构建/校验孤儿 seed 分支。

钉住：
1. 基于 make_seed 产物在隔离仓构建孤儿 ``seed`` 分支（单提交、无父提交）；
2. 树中只含系统文件/模板/manifest，无 live 任务卡、results/inbox、.hive、密钥；
3. 提交到当前仓 refs/heads/seed（不自动 push）；可 push 到 bare 远端并 ``git clone -b seed``；
4. 重复运行幂等（同内容同 commit，changed=false）；源码变更后能更新；
5. --dry-run 不写 ref；verify 失败（密钥/伪造 live 卡）不落 ref 且不回显明文；
6. --out-worktree 保留检出，非空目录拒绝覆盖。
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "publish_seed_branch.py"
MAKE_SEED = ROOT / "scripts" / "make_seed.py"


def _run(*args):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )


def _git(repo: Path, *args, check: bool = True):
    r = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if check and r.returncode != 0:
        raise AssertionError(f"git {args} failed: {r.stderr or r.stdout}")
    return r


def _make_repo(tmp: Path, with_secret: bool = False) -> Path:
    repo = tmp / "repo"
    repo.mkdir()
    (repo / "hive.py").write_text('VERSION = "9.9.99"\n', encoding="utf-8")
    (repo / "README.md").write_text("# demo hive\n", encoding="utf-8")
    (repo / "scripts").mkdir()
    shutil.copy2(MAKE_SEED, repo / "scripts" / "make_seed.py")
    shutil.copy2(SCRIPT, repo / "scripts" / "publish_seed_branch.py")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_x.py").write_text("def test_x():\n    assert True\n",
                                              encoding="utf-8")
    (repo / "docs").mkdir()
    (repo / "docs" / "guide.md").write_text("# guide\n", encoding="utf-8")
    (repo / "examples").mkdir()
    (repo / "examples" / "ex1.md").write_text("example\n", encoding="utf-8")
    # live 运行数据
    (repo / "tasks").mkdir()
    (repo / "tasks" / "T-9999.md").write_text("---\nid: T-9999\n---\n", encoding="utf-8")
    (repo / "tasks" / "_template.md").write_text("template\n", encoding="utf-8")
    (repo / "results").mkdir()
    (repo / "results" / "T-9999.json").write_text("{}", encoding="utf-8")
    (repo / "inbox").mkdir()
    (repo / "inbox" / "a.md").write_text("dispatch", encoding="utf-8")
    (repo / "contracts").mkdir()
    (repo / "contracts" / "fde-x.json").write_text("{}", encoding="utf-8")
    (repo / "proofs").mkdir()
    (repo / "proofs" / "pilot-demo.key").write_text("demo-key-not-secret\n", encoding="utf-8")
    (repo / ".hive").mkdir()
    (repo / ".hive" / "workspace.json").write_text("{}", encoding="utf-8")
    (repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (repo / "config.json").write_text('{"token": "x"}', encoding="utf-8")
    (repo / "certs").mkdir()
    (repo / "certs" / "server.key").write_text("dummy", encoding="utf-8")
    # 模拟真实仓 .gitignore：忽略运行目录；发布时仍须把空目录占位 .gitkeep 收进 seed 分支
    (repo / ".gitignore").write_text("results/\n.gitkeep\n*.log\n", encoding="utf-8")
    if with_secret:
        fake_token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"
        (repo / "docs" / "leak.md").write_text(f"token={fake_token}\n", encoding="utf-8")
    # 初始化真实 git 仓 + main 提交（带 live 文件）
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "live main")
    return repo


def _tree_paths(repo: Path, rev: str) -> list[str]:
    out = _git(repo, "ls-tree", "-r", "--name-only", rev).stdout
    return [x for x in out.splitlines() if x.strip()]


def test_publish_builds_orphan_seed_branch_and_bare_clone(tmp_path):
    repo = _make_repo(tmp_path, with_secret=False)
    main_before = _git(repo, "rev-parse", "HEAD").stdout.strip()

    r = _run("--repo", str(repo), "--json")
    assert r.returncode == 0, r.stdout + r.stderr
    res = json.loads(r.stdout)
    assert res["ok"] is True and res["orphan"] is True and res["verified"] is True
    assert res["changed"] is True and res["dry_run"] is False
    commit = res["commit"]

    # 本地 refs/heads/seed 已更新，且为孤儿单提交
    assert _git(repo, "rev-parse", "refs/heads/seed").stdout.strip() == commit
    parents = _git(repo, "rev-list", "--parents", "-n", "1", commit).stdout.split()
    assert len(parents) == 1, f"seed 应是孤儿单提交，实际 parents={parents}"

    # main 与工作区未被动过
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == main_before
    assert _git(repo, "branch", "--show-current").stdout.strip() == "main"
    assert (repo / "tasks" / "T-9999.md").exists()

    paths = _tree_paths(repo, commit)
    assert "seed-manifest.json" in paths
    for must in ("hive.py", "README.md", "scripts/make_seed.py",
                 "tests/test_x.py", "docs/guide.md", "examples/ex1.md",
                 "tasks/_template.md"):
        assert must in paths, must
    for banned in ("tasks/T-9999.md", "results/T-9999.json", "inbox/a.md",
                   "contracts/fde-x.json", "proofs/pilot-demo.key",
                   ".hive/workspace.json", ".env", "config.json",
                   "certs/server.key"):
        assert banned not in paths, banned

    # push 到临时 bare 远端后 git clone -b seed 得到同样干净树
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    _git(repo, "push", "-q", str(bare), "seed")
    cloned = tmp_path / "cloned"
    subprocess.run(["git", "clone", "-q", "-b", "seed", str(bare), str(cloned)],
                   check=True, capture_output=True)
    assert _git(cloned, "rev-parse", "HEAD").stdout.strip() == commit
    assert (cloned / "hive.py").is_file()
    assert (cloned / "seed-manifest.json").is_file()
    assert not (cloned / "tasks" / "T-9999.md").exists()
    # 空数据目录只保留 .gitkeep，不带任何 live 结果
    assert [p.name for p in (cloned / "results").iterdir()] == [".gitkeep"]


def test_repeated_run_is_idempotent_and_updates_on_change(tmp_path):
    repo = _make_repo(tmp_path)
    r1 = _run("--repo", str(repo), "--json")
    assert r1.returncode == 0, r1.stdout + r1.stderr
    res1 = json.loads(r1.stdout)
    r2 = _run("--repo", str(repo), "--json")
    assert r2.returncode == 0, r2.stdout + r2.stderr
    res2 = json.loads(r2.stdout)
    assert res2["ok"] is True
    assert res2["commit"] == res1["commit"]
    assert res2["changed"] is False and res2["would_change"] is False
    assert _git(repo, "rev-parse", "refs/heads/seed").stdout.strip() == res1["commit"]

    # 源码变更后重新发布：产生新 commit 并更新 refs/heads/seed
    (repo / "README.md").write_text("# demo hive v2\n", encoding="utf-8")
    r3 = _run("--repo", str(repo), "--json")
    assert r3.returncode == 0, r3.stdout + r3.stderr
    res3 = json.loads(r3.stdout)
    assert res3["ok"] is True and res3["changed"] is True
    assert res3["commit"] != res1["commit"]
    assert _git(repo, "rev-parse", "refs/heads/seed").stdout.strip() == res3["commit"]


def test_dry_run_does_not_update_ref(tmp_path):
    repo = _make_repo(tmp_path)
    r = _run("--repo", str(repo), "--dry-run", "--json")
    assert r.returncode == 0, r.stdout + r.stderr
    res = json.loads(r.stdout)
    assert res["ok"] is True and res["dry_run"] is True
    assert res["would_change"] is True and res["changed"] is False
    chk = _git(repo, "rev-parse", "--verify", "--quiet", "refs/heads/seed", check=False)
    assert chk.returncode != 0, "dry-run 不得写 refs/heads/seed"


def test_secret_content_fails_without_echo_or_ref(tmp_path):
    repo = _make_repo(tmp_path, with_secret=True)
    r = _run("--repo", str(repo), "--json")
    assert r.returncode != 0
    res = json.loads(r.stdout)
    assert res["ok"] is False
    codes = [i["code"] for i in res.get("issues") or []]
    assert any(c.startswith("secret_content") for c in codes), codes
    assert "A1b2C3d4E5f6G7h8I9j0K1l2M3n4" not in r.stdout + r.stderr
    chk = _git(repo, "rev-parse", "--verify", "--quiet", "refs/heads/seed", check=False)
    assert chk.returncode != 0


def test_live_card_in_system_area_fails(tmp_path):
    repo = _make_repo(tmp_path)
    (repo / "scripts" / "T-7777.md").write_text("---\nid: T-7777\n---\n", encoding="utf-8")
    r = _run("--repo", str(repo), "--json")
    assert r.returncode != 0
    res = json.loads(r.stdout)
    assert res["ok"] is False
    assert any(i["code"] == "live_task_card" for i in res.get("issues") or [])


def test_out_worktree_is_kept_and_non_empty_refused(tmp_path):
    repo = _make_repo(tmp_path)
    out = tmp_path / "seed-wt"
    r = _run("--repo", str(repo), "--out-worktree", str(out), "--json")
    assert r.returncode == 0, r.stdout + r.stderr
    res = json.loads(r.stdout)
    assert res["ok"] is True
    assert Path(res["out_worktree"]).resolve() == out.resolve()
    assert (out / "hive.py").is_file()
    assert (out / "seed-manifest.json").is_file()
    assert (out / ".git").exists()
    assert not (out / "tasks" / "T-9999.md").exists()
    assert _git(out, "branch", "--show-current").stdout.strip() == "seed"
    # 再次指定同一非空目录：拒绝覆盖
    r2 = _run("--repo", str(repo), "--out-worktree", str(out), "--json")
    assert r2.returncode != 0
    assert json.loads(r2.stdout)["ok"] is False
