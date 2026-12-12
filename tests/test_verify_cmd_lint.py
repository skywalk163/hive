# -*- coding: utf-8 -*-
"""T-0801：建卡时校验 verify，拒绝把中文口径说明混进可执行命令。"""
import pytest

import hive

BAD_T0798 = ("HIVE_STATUS_LOCAL_ONLY=1 python3 ./hive.py status --json "
             "60秒内 git 网络进程数为0；三态判定不变")
BAD_T0800 = ("HIVE_CLUSTER_SYNC_LOCAL_ONLY=1 启动 cluster serve 后 60秒内协调仓 "
             "git fetch/ls-remote 实例数为0（T2兜底除外）；三态判定不变")

LEGAL = [
    'python3 -m pytest -q tests/unit/test_x.py',
    'HIVE_X=1 python3 ./hive.py status --json',
    'bash scripts/check.sh && python3 -m pytest -q tests/test_a.py',
    'python3 -c "print(1)"',
    'python3 -m pytest -q "tests/unit/test a.py"',
    'FOO=1 BAR=2 bash scripts/x.sh',
]


def test_two_real_bad_examples_are_rejected():
    for bad in (BAD_T0798, BAD_T0800):
        reason = hive.lint_verify_command(bad)
        assert reason, bad
        assert "中文" in reason or "全角" in reason or "动词" in reason, reason


def test_bare_assertion_words_are_rejected():
    assert hive.lint_verify_command("python3 ./check.py 实例数为0")
    assert hive.lint_verify_command("python3 ./check.py 结果不变")


def test_legal_commands_pass():
    for cmd in LEGAL:
        assert hive.lint_verify_command(cmd) == "", cmd


def test_suggestion_is_pasteable():
    s = hive.verify_lint_suggestion(BAD_T0798)
    assert s == "HIVE_STATUS_LOCAL_ONLY=1 python3 ./hive.py status --json", s
    assert hive.lint_verify_command(s) == ""


def test_task_new_rejects_bad_verify(world):
    with pytest.raises(AssertionError) as ei:
        world.add_task("T-1001", verify=[BAD_T0798])
    msg = str(ei.value)
    assert "verify 里有不像可执行命令" in msg, msg
    assert "口径说明" in msg and "--verify-prose" in msg, msg


def test_task_new_verify_prose_escape(world):
    world.hive("task", "new", "--id", "T-1002", "--title", "口径卡",
               "--repo", "light", "--verify", BAD_T0800, "--verify-prose")
    card = world.card("T-1002")
    assert card.get("verify_prose") is True, card
    assert card.get("verify") == [BAD_T0800], card


def test_existing_cards_are_not_retro_linted(world):
    """老卡（已存在）不因新闸门被改写/报错：只有 task new 的入口会体检。"""
    world.add_task("T-1003", verify=["python3 -m pytest -q tests/test_a.py"])
    p = world.hive1 / "tasks" / "T-1003.md"
    text = p.read_text(encoding="utf-8")
    p.write_text(text.replace("python3 -m pytest -q tests/test_a.py", BAD_T0798),
                 encoding="utf-8")
    out = world.hive("task", "list").stdout
    assert "T-1003" in out
