# -*- coding: utf-8 -*-
"""T-0802：claim / take / MCP hive_claim 三个显式入口都必须过 depends_on 闸门。"""
import json
import subprocess
from pathlib import Path

import pytest

import hive
import mcp_server


def _done(world, tid: str) -> None:
    d = world.hive1 / "results"
    d.mkdir(exist_ok=True)
    (d / f"{tid}.json").write_text(
        json.dumps({"task": tid, "status": "done", "agent": "seed"}),
        encoding="utf-8")


def _setup(world):
    world.add_agent("a1", mode="manual")
    world.add_task("T-1001", verify=["true"])
    world.add_task("T-1002", depends=["T-1001"], verify=["true"])
    world.add_task("T-1003", verify=["true"])
    world.add_task("T-1004", depends=["T-1003"], verify=["true"])


def test_claim_and_take_are_rejected(world):
    _setup(world)
    for verb in ("claim", "take"):
        p = world.hive(verb, "T-1002", "--agent", "a1", check=False)
        out = p.stdout + p.stderr
        assert p.returncode != 0, out
        assert "依赖未完成" in out and "T-1001" in out, out
        assert "--force-deps" in out, out


def test_mcp_claim_is_rejected(world):
    _setup(world)
    m = mcp_server.HiveMcp(world.hive2, "a1")
    res = m.t_claim({"task_id": "T-1002"})
    blob = json.dumps(res, ensure_ascii=False)
    assert res.get("isError") or "依赖未完成" in blob, blob


def test_dep_done_then_claimable(world):
    _setup(world)
    _done(world, "T-1001")
    p = world.hive("claim", "T-1002", "--agent", "a1", check=False)
    assert p.returncode == 0, p.stdout + p.stderr


def test_force_deps_marks_store_ops(world):
    _setup(world)
    p = world.hive("take", "T-1004", "--agent", "a1", "--force-deps", check=False)
    out = p.stdout + p.stderr
    assert p.returncode == 0, out
    assert "强领" in out and "T-1003" in out, out
    # git 后端：强领标记随 claim 分支落盘（store 后端走 claim body 的 force_deps）
    payload = subprocess.run(
        ["git", "--git-dir", str(world.hive_origin),
         "show", "claim/T-1004:claims/T-1004.json"],
        capture_output=True, text=True, check=True).stdout
    assert json.loads(payload).get("force_deps") is True, payload


def test_missing_dep_card_is_not_done(world):
    _setup(world)
    world.add_task("T-1005", depends=["T-9999"], verify=["true"])
    p = world.hive("claim", "T-1005", "--agent", "a1", check=False)
    out = p.stdout + p.stderr
    assert p.returncode != 0 and "T-9999" in out, out


def test_auto_loop_cannot_force(world):
    """自动 work 循环（manual=False）即使代码里传了 force_deps 也硬挡。"""
    _setup(world)
    w = hive.Worker(world.hive1, "a1")
    assert w.claim("T-1004", force_deps=True, manual=False) is False
    err = getattr(w, "last_claim_error", None)
    assert err is not None and err.kind == "deps", err


def test_cross_project_dep_warns_not_silent(world, capsys):
    _setup(world)
    w = hive.Worker(world.hive1, "a1")
    w.cfg = {"projects": ["default"]}
    w._dep_done = lambda dep: False
    w.h._project_for = lambda dep: "otherproj"
    missing = w._dep_gate("T-1004", {"depends_on": ["T-1003"]})
    assert missing == ["T-1003"]
    _cap = capsys.readouterr()
    out = _cap.out + _cap.err
    assert "属于项目 otherproj" in out and "不会静默当作无依赖" in out, out
