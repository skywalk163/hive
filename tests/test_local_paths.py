"""claim / submit 必须走本机路径解析，不能直读共享 agent 配置里的别的机器路径。

T-0575 现场：scnet-win 的 agent 登记里 repos.lightprism 与 worktrees 写的是
Windows 盘符路径（G:/dswork/...），但干活的那台终端真实路径不是那个盘符。
claim 报「本地仓库不存在: G:/...」，submit 报「worktree 不存在: G:/...」，
两处都是直接读 agents/<name>.json 的绝对路径造成的。

本文件把新约定钉死：
  * 仓库路径=HIVE_REPO_<NAME> > 本机记忆 > 本机 agent > 扫描 > 主控记忆；
  * worktree 根=HIVE_WORKTREES > 本机可用的 agent 登记 > HIVE_STATE 兜底；
  * claim / take / submit / progress 全部共用这套推导，不再各写各的。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

import hive
from conftest import sh

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _clone(world, dest):
    sh(["git", "clone", "-q", str(world.code_origin), str(dest)],
       env=world.git_env)
    return dest


# --------------------------------------------------------------------------- #
# 纯函数：worktree_root / local_repo_path
# --------------------------------------------------------------------------- #
def test_worktree_root_env_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("HIVE_WORKTREES", str(tmp_path / "my-wt"))
    cfg = {"worktrees": "G:/foreign/machine/.worktrees/agent"}
    got = hive.worktree_root("a1", cfg, tmp_path / "state")
    assert got == tmp_path / "my-wt"


def test_worktree_root_ignores_foreign_configured_path(tmp_path, monkeypatch):
    monkeypatch.delenv("HIVE_WORKTREES", raising=False)
    cfg = {"worktrees": "G:/foreign/machine/.worktrees/agent"}
    got = hive.worktree_root("a1", cfg, tmp_path / "state")
    assert got == tmp_path / "state" / "wt"


def test_worktree_root_uses_local_configured_path(tmp_path, monkeypatch):
    monkeypatch.delenv("HIVE_WORKTREES", raising=False)
    local = tmp_path / "local-wt"
    local.mkdir()
    cfg = {"worktrees": str(local)}
    assert hive.worktree_root("a1", cfg, tmp_path / "state") == local


def test_local_repo_path_env_beats_agent_registration(world, tmp_path, monkeypatch):
    """agent 配置写别的机器的路径，HIVE_REPO_LIGHT 指本机真实 clone，用后者。"""
    real = _clone(world, tmp_path / "real-light")
    monkeypatch.setenv("HIVE_REPO_LIGHT", str(real))
    h = hive.Hive(str(world.hive1))
    cfg = {"repos": {"light": "G:/foreign/machine/light"}}
    assert hive.local_repo_path(h, "light", cfg) == real


def test_local_repo_path_binding_beats_agent_registration(world, tmp_path, monkeypatch):
    """本机 repo bind 的记忆也要胜过共享 agent 登记里的外国路径。"""
    import hive_repos as R
    real = _clone(world, tmp_path / "bound-light")
    h = hive.Hive(str(world.hive1))
    # 测试夹具已把 HIVE_REPO_BINDINGS 指到临时文件；直接写 BindingStore。
    store = R.BindingStore(host=hive.current_host())
    store.set("light", str(real), source="test")
    cfg = {"repos": {"light": "G:/foreign/machine/light"}}
    assert hive.local_repo_path(h, "light", cfg) == real


# --------------------------------------------------------------------------- #
# 集成：take / prepare_submit 走本机解析
# --------------------------------------------------------------------------- #
def test_take_submit_use_local_repo_and_worktree(world, tmp_path, monkeypatch):
    """agent 登记写死外国路径，靠 env/binding 在本机 take + submit 全链路通。"""
    monkeypatch.setenv("HIVE_CLAIM_BACKEND", "git")
    monkeypatch.setenv("HIVE_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("HIVE_LEASE_DIR", str(tmp_path / "leases"))
    real = _clone(world, tmp_path / "real-light")
    monkeypatch.setenv("HIVE_REPO_LIGHT", str(real))
    monkeypatch.setenv("HIVE_WORKTREES", str(tmp_path / "my-wt"))

    # agent 登记里故意写别的机器的路径
    world.add_agent("w1", mode="manual",
                    repos={"light": "G:/foreign/machine/light"},
                    worktrees="G:/foreign/machine/.worktrees/w1")
    world.add_task("T-9001", title="本机路径解析", repo="light",
                   paths=("src/main.py",), verify=("true",))

    world.hive("take", "T-9001", "--agent", "w1")
    wt = tmp_path / "my-wt" / "T-9001"
    assert wt.exists(), f"worktree 应建在本机 HIVE_WORKTREES 下: {wt}"
    (wt / "src" / "main.py").write_text("print('local')\n", encoding="utf-8")
    (wt / ".hive" / "summary.md").write_text("本机路径解析\n", encoding="utf-8")

    h = hive.Hive(str(world.hive1))
    ctx = h.prepare_submit("T-9001")
    assert Path(ctx["wt"]) == wt
    assert Path(ctx["repo_path"]) == real
    assert ctx["head"]
    assert "T-9001" in world.code_refs("refs/heads/task/*")
