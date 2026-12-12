# -*- coding: utf-8 -*-
"""T-0797：paths 漏登的流程闸门（改卡留痕 / 提交强比对 / 反推 paths）。"""
import json
import re
from pathlib import Path

import pytest

import hive


def _worktree_from_take(stdout: str) -> Path:
    m = re.search(r"工作目录:\s*(.+)", stdout)
    assert m, stdout
    return Path(m.group(1).strip())


def _rewrite_card(world, tid: str, mutate) -> None:
    p = world.hive1 / "tasks" / f"{tid}.md"
    data, body = hive.parse_card(p)
    mutate(data)
    hive.write_card(p, data, body)


def test_paths_amendment_of_detects_added_and_removed(tmp_path):
    """卡面 paths 相对「新增该卡」的提交发生变化时要能算出来。"""
    repo = tmp_path / "coord"
    repo.mkdir()
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    import subprocess
    import os
    e = {**os.environ, **env, "PYTHONIOENCODING": "utf-8"}
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, env=e)
    (repo / "tasks").mkdir()
    card = ("---\nid: T-9001\ntitle: x\nrepo: hive\nstate: ready\n"
            "paths:\n  - hive.py\n  - docs/\n---\nbody\n")
    (repo / "tasks" / "T-9001.md").write_text(card, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, env=e)
    subprocess.run(["git", "commit", "-qm", "add"], cwd=repo, check=True, env=e)

    assert hive.paths_amendment_of(repo, "T-9001",
                                   {"paths": ["hive.py", "docs/"]}) is None
    amend = hive.paths_amendment_of(
        repo, "T-9001", {"paths": ["hive.py", "tests/", "README.md"]})
    assert amend == {"added": ["tests/", "README.md"], "removed": ["docs/"]}


def test_manual_submit_rejects_outside_paths(world, monkeypatch, tmp_path):
    """卡面 paths 不含 rogue.txt，手工 submit 必须拒绝并给可操作提示。"""
    monkeypatch.setenv("HIVE_STATE", str(tmp_path / "state"))
    world.add_agent("dev", mode="manual")
    world.add_task("T-0001", paths=["docs/"], verify=["true"])
    wt = _worktree_from_take(world.hive("take", "T-0001", "--agent", "dev").stdout)
    (wt / "rogue.txt").write_text("x\n", encoding="utf-8")

    p = world.hive("submit", "T-0001", check=False)
    out = p.stdout + p.stderr
    assert p.returncode != 0, out
    assert "越界改动" in out, out
    assert "allow_outside_paths" in out, out
    assert "--paths-from-diff" in out, out
    # 被拒后不能悄悄产出 done 结果
    assert not (world.hive1 / "results" / "T-0001.json").exists()


def test_allow_outside_paths_permits_and_leaves_trace(world, monkeypatch, tmp_path):
    """显式 allow_outside_paths 可放行，且结果里能看到用了哪几个文件。"""
    monkeypatch.setenv("HIVE_STATE", str(tmp_path / "state"))
    world.add_agent("dev", mode="manual")
    world.add_task("T-0001", paths=["docs/"], verify=["true"])
    _rewrite_card(world, "T-0001",
                  lambda d: d.__setitem__("allow_outside_paths", ["rogue.txt"]))
    wt = _worktree_from_take(world.hive("take", "T-0001", "--agent", "dev").stdout)
    (wt / "rogue.txt").write_text("x\n", encoding="utf-8")
    (wt / ".hive").mkdir(exist_ok=True)
    (wt / ".hive" / "summary.md").write_text("probe\n", encoding="utf-8")

    p = world.hive("submit", "T-0001", check=False)
    assert p.returncode == 0, p.stdout + p.stderr
    res = json.loads(world.hive("result", "T-0001", "--json").stdout)
    assert res["status"] == "done", (res.get("error"), res)
    assert res["outside_allow_used"] == ["rogue.txt"], res
    assert res["allow_outside_paths"] == ["rogue.txt"], res
    human = world.hive("result", "T-0001").stdout
    assert "越界放行" in human, human


def test_paths_amendment_lands_in_result(world, monkeypatch, tmp_path):
    """领取后把 paths 改宽，提交结果里要留 paths_amended。"""
    monkeypatch.setenv("HIVE_STATE", str(tmp_path / "state"))
    world.add_agent("dev", mode="manual")
    world.add_task("T-0001", paths=["docs/"], verify=["true"])

    def widen(d):
        d["paths"] = ["docs/", "extra.txt"]

    _rewrite_card(world, "T-0001", widen)
    wt = _worktree_from_take(world.hive("take", "T-0001", "--agent", "dev").stdout)
    (wt / "extra.txt").write_text("x\n", encoding="utf-8")
    (wt / ".hive").mkdir(exist_ok=True)
    (wt / ".hive" / "summary.md").write_text("probe\n", encoding="utf-8")

    p = world.hive("submit", "T-0001", check=False)
    assert p.returncode == 0, p.stdout + p.stderr
    res = json.loads(world.hive("result", "T-0001", "--json").stdout)
    assert res["paths_amended"]["added"] == ["extra.txt"], res
    assert res["paths_amended"]["by"] == "dev", res
    human = world.hive("result", "T-0001").stdout
    assert "paths 变更" in human and "extra.txt" in human, human


def test_task_paths_helpers_follow_git(tmp_path):
    """--paths-from-commit / --paths-from-diff 的反推口径。"""
    import os
    import subprocess
    repo = tmp_path / "code"
    repo.mkdir()
    e = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
         "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, env=e)
    (repo / "a.py").write_text("1\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, env=e)
    subprocess.run(["git", "commit", "-qm", "a"], cwd=repo, check=True, env=e)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True,
                         capture_output=True, text=True, env=e).stdout.strip()
    assert hive.task_paths_from_commit(repo, sha) == ["a.py"]

    (repo / "b.py").write_text("2\n", encoding="utf-8")
    (repo / "c.py").write_text("3\n", encoding="utf-8")
    subprocess.run(["git", "add", "b.py"], cwd=repo, check=True, env=e)
    assert set(hive.task_paths_from_diff(repo)) == {"b.py", "c.py"}
