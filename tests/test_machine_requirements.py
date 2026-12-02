"""T-0600：机器硬条件 `machine_requirements` 的语法、解析与展示。

背景：大模型训练类任务的结果物只在训练那台机器上，别的机器领走要么报「没有
相关文件」、要么花几小时拉取。这一步先让「机器条件」成为可写、可解析、可展示
的一等字段（拦截在 T-0601，不在本卡）。

本文件钉住的契约（每条都能反跑）：
1. 三种运算符 `=` / `>=` / `!=` 都能解析，解析值里保留运算符；
2. 未知键报错并列出**全部**合法键；缺值报错；重复键以最后一次为准且给 warning；
3. 软口径：机器没声明的键不拦；
4. `gpu>=24` 按数值比（"9" 不许赢 "24"），`gpu=required` 与 `gpu!=none` 等价；
5. 硬口径：`storage=local_only` / `artifacts_on` 必须显式匹配；
6. CLI：`--machine` 写进卡面，`task list --json` 带 machine/machine_text，
   `prompt` 有独立的「机器条件」段且在正文之前；
7. 没有该字段的卡：machine 为空，`prompt` 不产生任何新增输出。
"""
from __future__ import annotations

import pytest

import hive
import hive_machine
from hive_machine import (
    MachineError,
    MachineWarning,
    check_requirements,
    describe_requirements,
    parse_requirements,
    requirements_from_flags,
)


# --------------------------------------------------------------------------- #
# 语法：三种运算符 / 错误 / 重复键
# --------------------------------------------------------------------------- #

def test_parse_three_operators_keeps_operator_in_value():
    req = parse_requirements(["os=linux", "gpu>=24", "gpu_memory_gb!=8"])
    # 值里保留运算符：`task list --json` 光看 machine 字段就能知道是「等于」
    # 还是「不小于」，不需要再挂第二个 ops 字典。
    assert req == {"os": "linux", "gpu": ">=24", "gpu_memory_gb": "!=8"}


def test_parse_accepts_all_whitelisted_keys():
    req = parse_requirements([f"{k}=1" for k in hive_machine.MACHINE_KEYS])
    assert set(req) == set(hive_machine.MACHINE_KEYS)


def test_unknown_key_raises_and_lists_every_legal_key():
    with pytest.raises(MachineError) as ei:
        parse_requirements(["os=linux", "gpuu>=24"])
    msg = str(ei.value)
    assert "gpuu" in msg
    for key in hive_machine.MACHINE_KEYS:
        assert key in msg, f"错误信息里漏了合法键 {key}"


def test_missing_value_raises():
    with pytest.raises(MachineError):
        parse_requirements(["os="])
    with pytest.raises(MachineError):
        parse_requirements(["gpu>="])


def test_duplicate_key_last_wins_with_warning():
    with pytest.warns(MachineWarning) as rec:
        req = parse_requirements(["gpu>=24", "gpu>=48"])
    assert req == {"gpu": ">=48"}
    assert "重复" in str(rec[0].message)


def test_on_warning_callback_replaces_warning_channel():
    seen: list[str] = []
    req = parse_requirements(["os=linux", "os=freebsd"], on_warning=seen.append)
    assert req == {"os": "freebsd"}
    assert seen and "os" in seen[0]


def test_parse_tolerates_empty_and_comma_forms():
    assert parse_requirements(None) == {}
    assert parse_requirements([]) == {}
    assert parse_requirements(["", "  "]) == {}
    # 一行塞多个条件、以及列表被写成标量（YAML `key: os=linux`）都别丢
    assert parse_requirements(["os=linux, gpu>=24"]) == {"os": "linux", "gpu": ">=24"}
    assert parse_requirements("os=linux") == {"os": "linux"}


def test_try_parse_returns_empty_on_bad_card():
    # 展示路径不能因为一张坏卡整条命令崩掉
    assert hive_machine.try_parse_requirements(["nope=1"]) == {}


# --------------------------------------------------------------------------- #
# 判定：软口径
# --------------------------------------------------------------------------- #

def test_undeclared_key_never_blocks():
    ok, reasons = check_requirements({"name": "win"}, {"os": "linux", "gpu": ">=24"})
    assert ok, reasons
    assert reasons == []


def test_gpu_compares_numerically_not_lexicographically():
    # "9" > "24" 是字符串陷阱：真按字符串比，9GB 的机器会领走要 24GB 的卡
    bad, why = check_requirements({"name": "a", "gpu": "9"}, {"gpu": ">=24"})
    assert bad is False and "9" in why[0]
    good, _ = check_requirements({"name": "a", "gpu": "48"}, {"gpu": ">=24"})
    assert good is True
    # 声明里带单位也要能取到数值
    assert check_requirements({"name": "a", "gpu": "24GB"}, {"gpu": ">=24"})[0] is True


def test_required_and_not_none_are_equivalent():
    has = {"name": "a", "gpu": "yes"}
    lacks = {"name": "b", "gpu": "none"}
    silent = {"name": "c"}            # 压根没声明 gpu
    for req in ({"gpu": "required"}, {"gpu": "!=none"}):
        assert check_requirements(has, req)[0] is True
        assert check_requirements(lacks, req)[0] is False
        # 软口径优先：没声明 = 不拦（与 verify_requires 一致，否则新字段会把
        # 队列卡死）。两种写法在这种机器上必须给出同一个答案。
        assert check_requirements(silent, req)[0] is True


def test_string_equality_is_case_insensitive():
    assert check_requirements({"name": "a", "os": "Linux"}, {"os": "linux"})[0] is True
    assert check_requirements({"name": "a", "os": "windows"},
                              {"os": "!=linux"})[0] is True


def test_machine_declarations_read_from_machine_dict_and_capabilities():
    # agent 的机器档案可以写在 machine 字典里，也可能还是老的能力标签
    assert check_requirements(
        {"name": "a", "machine": {"os": "linux"}}, {"os": "linux"})[0] is True
    assert check_requirements(
        {"name": "a", "capabilities": ["os=linux", "gpu=24"]},
        {"os": "linux", "gpu": ">=24"})[0] is True


def test_repo_present_uses_declared_repos():
    agent = {"name": "a", "repos": {"light": "/w/light"}}
    assert check_requirements(agent, {"repo_present": "light"})[0] is True
    assert check_requirements(agent, {"repo_present": "other"})[0] is False
    # 没声明 repos 的机器照旧放行（软口径）
    assert check_requirements({"name": "b"}, {"repo_present": "light"})[0] is True


# --------------------------------------------------------------------------- #
# 判定：两个硬例外
# --------------------------------------------------------------------------- #

def test_storage_local_only_is_hard():
    req = {"storage": "local_only"}
    ok, reasons = check_requirements({"name": "other"}, req)
    assert ok is False and "local_only" in reasons[0]
    assert check_requirements(
        {"name": "a", "machine": {"storage": "local_only"}}, req)[0] is True
    # 声明了别的存储口径同样不够
    assert check_requirements(
        {"name": "a", "machine": {"storage": "shared"}}, req)[0] is False


def test_artifacts_on_only_that_agent():
    req = {"artifacts_on": "fb98-dsh"}
    assert check_requirements({"name": "fb98-dsh"}, req)[0] is True
    ok, reasons = check_requirements({"name": "win11"}, req)
    assert ok is False and "fb98-dsh" in reasons[0]


def test_artifacts_on_wins_over_storage_when_both_present():
    # 两者同时出现时以 artifacts_on 为准：命中的机器不必再声明 storage
    req = {"storage": "local_only", "artifacts_on": "fb98-dsh"}
    assert check_requirements({"name": "fb98-dsh"}, req)[0] is True
    assert check_requirements({"name": "win11"}, req)[0] is False


# --------------------------------------------------------------------------- #
# 展示与人话
# --------------------------------------------------------------------------- #

def test_describe_matches_expected_phrasing():
    assert describe_requirements({"artifacts_on": "fb98-dsh"}) == "仅 fb98-dsh"
    assert describe_requirements({"gpu": ">=24"}) == "需 GPU ≥24GB"
    assert describe_requirements(
        {"artifacts_on": "fb98-dsh", "gpu": ">=24"}) == "仅 fb98-dsh；需 GPU ≥24GB"
    assert describe_requirements({}) == ""


def test_requirements_from_flags_normalizes():
    assert requirements_from_flags(["os=linux", "gpu>=24"]) == ["os=linux", "gpu>=24"]
    assert requirements_from_flags(["os=linux, gpu>=24"]) == ["os=linux", "gpu>=24"]
    assert requirements_from_flags([" gpu "]) == ["gpu=required"]
    with pytest.raises(MachineError):
        requirements_from_flags(["nope=1"])


def test_local_artifacts_flags_pins_both_entries():
    assert hive_machine.local_artifacts_flags("fb98-dsh") == [
        "storage=local_only", "artifacts_on=fb98-dsh"]
    with pytest.raises(MachineError):
        hive_machine.local_artifacts_flags("")


def test_machine_digest_is_stable_and_order_insensitive():
    a = {"name": "a", "machine": {"os": "linux", "gpu": "24"}}
    b = {"name": "a", "machine": {"gpu": "24", "os": "linux"}}
    assert hive_machine.machine_digest(a) == hive_machine.machine_digest(b)
    c = {"name": "a", "machine": {"os": "linux", "gpu": "48"}}
    assert hive_machine.machine_digest(a) != hive_machine.machine_digest(c)


# --------------------------------------------------------------------------- #
# CLI：字段落盘、列表展示、prompt 段落
# --------------------------------------------------------------------------- #

def _new_machine_task(world, tid="T-0600", machine=("os=linux", "gpu>=24")):
    args = ["task", "new", "--id", tid, "--title", "带机器条件的卡",
            "--repo", "light", "--body", "测试任务"]
    for m in machine:
        args += ["--machine", m]
    world.hive(*args)


def test_task_new_writes_machine_requirements(world):
    _new_machine_task(world)
    card = world.card("T-0600")
    # 列表形态落盘：复用 parse_card_text 既有的 `key:` + `  - item` 分支
    assert card["machine_requirements"] == ["os=linux", "gpu>=24"]
    raw = (world.hive1 / "tasks" / "T-0600.md").read_text(encoding="utf-8")
    assert "machine_requirements:" in raw and "  - gpu>=24" in raw


def test_task_new_rejects_unknown_key(world):
    p = world.hive("task", "new", "--id", "T-0601", "--title", "x", "--repo",
                   "light", "--machine", "gpuu>=24", check=False)
    assert p.returncode != 0
    assert "合法键" in (p.stdout + p.stderr)


def test_task_list_json_exposes_machine_fields(world):
    _new_machine_task(world)
    rows = {r["id"]: r for r in world.hive_json("task", "list")}
    row = rows["T-0600"]
    assert row["machine"] == {"os": "linux", "gpu": ">=24"}
    assert row["machine_text"] == "需系统 linux；需 GPU ≥24GB"


def test_prompt_renders_machine_section_before_contract(world):
    _new_machine_task(world)
    out = world.hive("prompt", "T-0600").stdout
    assert "机器条件：" in out
    assert "  - gpu>=24" in out
    # 独立的机器条件段必须出现在正文（执行契约）之前
    assert out.index("机器条件：") < out.index("执行契约：")


def test_card_without_machine_field_changes_nothing(world):
    world.add_task("T-0610")          # 不带 --machine 的老卡
    card = world.card("T-0610")
    assert "machine_requirements" not in card

    row = {r["id"]: r for r in world.hive_json("task", "list")}["T-0610"]
    assert row["machine"] == {}
    assert row["machine_text"] == ""

    out = world.hive("prompt", "T-0610").stdout
    assert "机器条件" not in out
    # 段落没插进来：摘要 / 代码仓之后紧跟执行契约，不多一行空行
    lines = out.splitlines()
    assert lines[1].startswith("任务摘要：")
    assert lines[2] == "代码仓：light"
    assert lines[3] == "执行契约："


def test_doctor_reports_bad_machine_requirements(world):
    # 直接往卡面写一条非法条件（模拟手写卡 / 合并冲突残留）：`>` 不在支持的
    # 三种运算符里，必须在体检时连卡号带原文报出来，而不是静默忽略。
    world.add_task("T-0620")
    p = world.hive1 / "tasks" / "T-0620.md"
    text = p.read_text(encoding="utf-8")
    # frontmatter 的结束标记是文本里第一个 "\n---\n"，把新字段插在它前面
    text = text.replace("\n---\n",
                        "\nmachine_requirements:\n  - gpu>24\n---\n", 1)
    p.write_text(text, encoding="utf-8")
    hive.Hive(str(world.hive1)).commit_and_push(
        "task: bad machine_requirements on T-0620", ["tasks/T-0620.md"])

    out = world.hive("doctor", check=False).stdout
    assert "T-0620" in out and "machine_requirements 非法" in out
    assert "gpu>24" in out          # 原文必须报出来，不许静默忽略
