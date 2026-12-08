"""T-0707：MCP 工具面不可发现 + worktree 根推导落在别人机器上。

现场：卡面写「调用 MCP 工具 hive_claim」，但 agent 侧 tool_search 两次都查不到
任何 hive 工具，只能猜 CLI；而 CLI 的 `claim` 只抢锁不写 owner，`submit` 依赖
`HIVE_WORKTREES`，没设就按共享 agent 登记解析到**别的机器的盘符**报
「worktree 不存在」（T-0575）。

本文件锁住：
1. `hive mcp --selftest` 退出码 0，且清单里必须有 claim / submit / result；
2. `HIVE_WORKTREES` 未设置时，站在某棵 worktree 里能按当前目录推导根，
   不再落到共享配置里的别的机器路径；
3. 「worktree 不存在」的提示必须给可操作的修复动作。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

from conftest import HIVE, _utf8_env, sh
from hive import (TASK_DIR_RE, worktree_missing_hint, worktree_root,
                  worktree_root_from_cwd)


def test_mcp_selftest_lists_required_tools(tmp_path):
    p = subprocess.run([sys.executable, str(HIVE), "mcp", "--selftest"],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", env=_utf8_env(), cwd=str(tmp_path))
    assert p.returncode == 0, f"selftest 应当成功：{p.stdout}\n{p.stderr}"
    for name in ("hive_claim", "hive_submit", "hive_result"):
        assert name in p.stdout, f"清单里缺 {name}：{p.stdout[:400]}"
    assert "mcpServers" in p.stdout, "应给出可直接粘贴的配置片段"


def test_mcp_selftest_json(tmp_path):
    p = subprocess.run([sys.executable, str(HIVE), "mcp", "--selftest", "--json"],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", env=_utf8_env(), cwd=str(tmp_path))
    assert p.returncode == 0
    data = json.loads(p.stdout)
    names = [t["name"] for t in data["tools"]]
    assert data["ok"] is True and data["missing"] == []
    assert {"hive_claim", "hive_submit", "hive_result"} <= set(names)
    assert data["config"]["mcpServers"]["hive"]["command"] == sys.executable


def test_worktree_root_from_cwd(tmp_path, monkeypatch):
    root = tmp_path / "worktrees" / "doubao-win"
    wt = root / "T-0123"
    (wt / "sub").mkdir(parents=True)
    monkeypatch.chdir(wt / "sub")
    assert worktree_root_from_cwd() == root
    monkeypatch.chdir(wt)
    assert worktree_root_from_cwd() == root


def test_worktree_root_prefers_cwd_over_shared_config(tmp_path, monkeypatch):
    """共享登记写的是别的机器盘符时，当前目录才是本机的真相。"""
    root = tmp_path / "worktrees" / "doubao-win"
    (root / "T-0126").mkdir(parents=True)
    monkeypatch.delenv("HIVE_WORKTREES", raising=False)
    monkeypatch.chdir(root / "T-0126")

    other_machine = {"worktrees": str(tmp_path / "worktrees" / "scnet-win")}
    assert worktree_root("doubao-win", other_machine) == root


def test_env_still_wins(tmp_path, monkeypatch):
    root = tmp_path / "worktrees" / "mine"
    (root / "T-0127").mkdir(parents=True)
    monkeypatch.chdir(root / "T-0127")
    monkeypatch.setenv("HIVE_WORKTREES", str(tmp_path / "explicit"))
    assert worktree_root("doubao-win", {"worktrees": str(root)}) == tmp_path / "explicit"


def test_outside_worktree_keeps_old_behaviour(tmp_path, monkeypatch):
    plain = tmp_path / "plain" / "T-0128"
    plain.mkdir(parents=True)
    monkeypatch.chdir(plain)
    monkeypatch.delenv("HIVE_WORKTREES", raising=False)
    # 目录名像任务号但父目录不叫 worktrees/*：不许瞎猜
    assert worktree_root_from_cwd() is None
    state = tmp_path / "state"
    assert worktree_root("a", {}, state_root=state) == state / "wt"


def test_missing_worktree_hint_is_actionable(tmp_path):
    msg = worktree_missing_hint("T-0129", tmp_path / "wt" / "T-0129",
                                tmp_path / "repo")
    assert "hive take T-0129" in msg
    assert "HIVE_WORKTREES" in msg
    assert "cd 进" in msg, "要告诉人可以直接站到 worktree 目录里跑"


def test_task_dir_regex():
    assert TASK_DIR_RE.match("T-0123")
    assert not TASK_DIR_RE.match("T12")
    assert not TASK_DIR_RE.match("task-T-1")
