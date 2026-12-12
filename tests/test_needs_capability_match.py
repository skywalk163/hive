# -*- coding: utf-8 -*-
"""T-0803：needs 词表校验 + dispatch 原因三分 + doctor 死词清单。"""
import json
import os
import subprocess

import pytest


def _new(world, tid, needs, *extra, repo="light", title="测试卡"):
    return world.hive(
        "task", "new", "--id", tid, "--title", title, "--repo", repo,
        "--needs", *needs, *extra, check=False)


def test_composite_needs_rejected(world):
    world.add_agent("fb", caps=["python", "verify"])
    p = _new(world, "T-1001", ["code,verify"])
    out = p.stdout + p.stderr
    assert p.returncode != 0, out
    assert "复合词" in out and "拆成" in out, out


def test_unknown_needs_rejected(world):
    world.add_agent("fb", caps=["python"])
    p = _new(world, "T-1001", ["ssh"])
    out = p.stdout + p.stderr
    assert p.returncode != 0, out
    assert "没有任何 agent 声明" in out and "ssh" in out, out
    assert "--allow-unknown-needs" in out, out


def test_allow_unknown_needs_marks_card(world):
    world.add_agent("fb", caps=["python"])
    p = _new(world, "T-1001", ["network"], "--allow-unknown-needs")
    assert p.returncode == 0, p.stdout + p.stderr
    card = world.card("T-1001")
    assert card["needs"] == ["network"]
    assert card["allow_unknown_needs"] is True
    assert card["unknown_needs"] == ["network"]


def test_known_needs_pass(world):
    world.add_agent("fb", caps=["python", "pytest"])
    p = _new(world, "T-1001", ["python", "pytest"])
    assert p.returncode == 0, p.stdout + p.stderr
    assert world.card("T-1001")["needs"] == ["python", "pytest"]


def test_dispatch_reasons_are_three_way(world):
    # 只有 manual 机器能做 pytest；python 有 exec 机器；ghost 仓没人登记。
    world.add_agent("exec1", mode="exec", caps=["python"])
    world.add_agent("manual1", mode="manual", caps=["python", "pytest"])
    world.add_task("T-2001", repo="light", needs=["python"])
    world.add_task("T-2002", repo="light", needs=["pytest"])
    world.hive("task", "new", "--id", "T-2003", "--title", "死词卡",
               "--repo", "light", "--needs", "rust",
               "--allow-unknown-needs", "--verify", "true")
    world.add_task("T-2004", repo="ghost", needs=["python"])

    p = world.hive("dispatch", "--dry-run", "--json",
                   env={**os.environ, "HIVE_DISPATCH_REPOS": "light,ghost"})
    out = json.loads(p.stdout)
    reasons = {s["task"]: s["reason"] for s in out["skipped"]}

    assert "人工优先" in reasons["T-2002"], reasons["T-2002"]
    assert "1 台能做" in reasons["T-2002"], reasons["T-2002"]
    assert "manual" in reasons["T-2002"], reasons["T-2002"]

    assert "能力缺失" in reasons["T-2003"], reasons["T-2003"]
    assert "无机器声明该能力" in reasons["T-2003"], reasons["T-2003"]
    assert "永远派不出去" in reasons["T-2003"], reasons["T-2003"]

    assert "仓不匹配" in reasons["T-2004"], reasons["T-2004"]
    assert "没有任何 agent 登记" in reasons["T-2004"], reasons["T-2004"]


def test_doctor_lists_dead_needs_even_done(world):
    world.add_agent("fb", caps=["python"])
    p = _new(world, "T-3001", ["network"], "--allow-unknown-needs")
    assert p.returncode == 0, p.stdout + p.stderr
    # 把卡改成 done：医生也要把历史卡里的死词报出来（只报不改）。
    card_path = world.hive1 / "tasks" / "T-3001.md"
    text = card_path.read_text(encoding="utf-8").replace("state: ready", "state: done", 1)
    card_path.write_text(text, encoding="utf-8")
    subprocess.run(["git", "-C", str(world.hive1), "add", "tasks/T-3001.md"],
                   check=True, capture_output=True)
    # 临时仓没有全局 git 身份（CI/容器常见），按本仓测试惯例就地注入，
    # 否则 `git commit` 直接 128 "Author identity unknown"。
    subprocess.run(["git", "-C", str(world.hive1),
                    "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-qm", "done T-3001"],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(world.hive1), "push", "-q", "origin", "HEAD:main"],
                   check=True, capture_output=True)

    p = world.hive("doctor", check=False)
    out = p.stdout + p.stderr
    assert "未知 needs" in out, out
    assert "T-3001:network" in out, out
