"""T-1386 `hive discovery list|show|new` 判据（临时协调仓，conftest.world 提供）。

覆盖：空仓 list 不报错；已有 internal-light 文档时 list / list --json / show / show --json；
show 的 8 字段表格、关联 FDE 卡、计划变更条数、签字记录概要；
new 生成文件含机读行占位与 8 字段并 commit+push；重名 new 报错且不覆盖；非法组名 / 空场景报错。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import hive_discovery as hd  # noqa: E402

TEMPLATE = ROOT / "discovery" / "_template.md"
INTERNAL = ROOT / "discovery" / "internal-light.md"
V1_FIELDS = [
    "客户原始诉求", "真实问题假设", "伪需求 / 排除项", "最小验证实验", "成功标准",
    "业务负责人签字", "当前状态", "关联任务组",
]
REQUIRED_JSON_KEYS = {
    "series", "status", "status_raw", "doc_series", "signer",
    "fde_cards", "plan_exists", "sign_record_exists",
}
PLAN_TWO_CHANGES = """# 轻量计划：internal-light

## 当前假设

内部研发负责人每周需手工拼进度。

## 本阶段目标

1. 一屏回答三问。

## 验证路径

1. 离线样例演示。

## 明确不做

- 不新增卡片类型。

## 变更记录

| 日期 | 变化 | 原因 | 影响 |
|---|---|---|---|
| 2026-12-28 | 首版计划 | 启动 | 基线 |
| 2026-12-29 | 增加周报命令 | 每周要汇报 | 多一条只读入口 |
"""


def _git(path: Path, *args) -> str:
    p = subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, text=True,
        encoding="utf-8", errors="replace")
    assert p.returncode == 0, p.stdout + p.stderr
    return p.stdout.strip()


def _git_dir(git_dir: Path, *args) -> str:
    p = subprocess.run(
        ["git", f"--git-dir={git_dir}", *args], capture_output=True, text=True,
        encoding="utf-8", errors="replace")
    assert p.returncode == 0, p.stdout + p.stderr
    return p.stdout.strip()


def _prep_template(world) -> Path:
    d = world.hive1 / "discovery"
    d.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(TEMPLATE, d / "_template.md")
    return d


def _prep_internal(world) -> Path:
    d = _prep_template(world)
    shutil.copyfile(INTERNAL, d / "internal-light.md")
    (world.hive1 / "plans").mkdir(parents=True, exist_ok=True)
    (world.hive1 / "plans" / "internal-light-plan.md").write_text(
        PLAN_TWO_CHANGES, encoding="utf-8")
    (d / "internal-light.sign.json").write_text(json.dumps({
        "schema": "fde.sign/v1",
        "series": "internal-light",
        "doc": "discovery/internal-light.md",
        "events": [
            {"seq": 1, "action": "sign", "signer": "周明", "role": "负责人",
             "at": "2026-12-28T23:00:00+08:00"},
            {"seq": 2, "action": "sign", "signer": "skywalk", "role": "项目负责人",
             "at": "2026-12-29T09:30:00+08:00"},
        ],
    }, ensure_ascii=False), encoding="utf-8")
    return d


def _new_card(world, tid: str, *extra, check=True):
    return world.hive(
        "task", "new", "--id", tid, "--title", f"卡 {tid}", "--repo", "light",
        "--body", "x", *extra, check=check)


def _list_json(world) -> list:
    return json.loads(world.hive("discovery", "list", "--json").stdout)


# --------------------------------------------------------------------------- #
# 空仓 / 基础
# --------------------------------------------------------------------------- #
def test_empty_repo_list_ok_and_json_empty_array(world):
    p = world.hive("discovery", "list")
    assert "没有正式 Discovery 文档" in p.stdout
    rows = _list_json(world)
    assert rows == []
    missing = world.hive("discovery", "show", "internal-light", check=False)
    assert missing.returncode != 0
    assert "没有 Discovery 文档" in (missing.stdout + missing.stderr)


def test_discovery_help_lists_three_actions(world):
    p = world.hive("discovery", "--help")
    out = p.stdout + p.stderr
    for word in ("list", "show", "new"):
        assert word in out, f"--help 应可见 {word}: {out}"


# --------------------------------------------------------------------------- #
# list / show（已有 internal-light）
# --------------------------------------------------------------------------- #
def test_list_and_json_with_internal_light(world):
    _prep_internal(world)
    # 2 张关联 FDE 卡：一张带 discovery_ref，一张无 ref 但 series 同组
    _new_card(world, "T-1101", "--series", "internal-light",
              "--discovery-ref", "discovery/internal-light.md#signed",
              "--discovery-status", "signed",
              "--business-outcome", "每周少做 3 次手工核对")
    _new_card(world, "T-1102", "--series", "internal-light",
              "--business-outcome", "周报一条命令生成")
    # 老卡（非 FDE）即使 series 同组也不计入
    _new_card(world, "T-1103", "--series", "internal-light")

    p = world.hive("discovery", "list")
    out = p.stdout
    assert "internal-light" in out
    assert "已签字（signed）" in out
    assert "周明（内部研发负责人）" in out
    assert "\t2\t有\t有" in out, f"FDE 卡数 / 计划 / 签字记录列应分别为 2/有/有: {out!r}"

    rows = _list_json(world)
    assert [r["series"] for r in rows] == ["internal-light"], "模板/非正式文档不应进列表"
    row = rows[0]
    assert REQUIRED_JSON_KEYS <= set(row), f"缺字段: {REQUIRED_JSON_KEYS - set(row)}"
    assert row["doc"] == "discovery/internal-light.md"
    assert row["status"] == "signed"
    assert row["status_raw"] == "已签字"
    assert row["doc_series"] == "internal-light"
    assert row["signer"] == "周明（内部研发负责人）"
    assert row["fde_cards"] == 2
    assert row["plan_exists"] is True
    assert row["sign_record_exists"] is True


def test_json_without_plan_or_sign_record(world):
    d = _prep_template(world)
    shutil.copyfile(INTERNAL, d / "internal-light.md")
    rows = _list_json(world)
    row = rows[0]
    assert row["series"] == "internal-light"
    assert row["fde_cards"] == 0
    assert row["plan_exists"] is False
    assert row["sign_record_exists"] is False


def test_show_text_and_json_detail(world):
    _prep_internal(world)
    _new_card(world, "T-1101", "--series", "internal-light",
              "--discovery-ref", "discovery/internal-light.md#signed",
              "--discovery-status", "signed",
              "--business-outcome", "每周少做 3 次手工核对")
    _new_card(world, "T-1102", "--series", "internal-light",
              "--discovery-ref", "discovery/internal-light.md",
              "--business-outcome", "周报一条命令生成")

    p = world.hive("discovery", "show", "internal-light")
    out = p.stdout
    assert "discovery/internal-light.md" in out
    assert "已签字（signed）" in out
    assert "周明（内部研发负责人）" in out
    assert "T-1101" in out and "T-1102" in out
    assert "变更记录 2 条" in out
    assert "events=2" in out
    assert "sign @2026-12-29T09:30:00+08:00 by skywalk" in out
    assert "| 客户原始诉求 |" in out
    assert "| 关联任务组 | internal-light |" in out

    detail = json.loads(world.hive("discovery", "show", "internal-light", "--json").stdout)
    assert REQUIRED_JSON_KEYS <= set(detail), f"缺字段: {REQUIRED_JSON_KEYS - set(detail)}"
    assert detail["series"] == "internal-light"
    assert detail["status"] == "signed" and detail["status_raw"] == "已签字"
    assert detail["doc_series"] == "internal-light"
    assert detail["signer"] == "周明（内部研发负责人）"
    assert detail["fde_cards"] == 2
    assert detail["plan_exists"] is True
    assert detail["sign_record_exists"] is True
    assert detail["card_ids"] == ["T-1101", "T-1102"]
    assert detail["plan_changes"] == 2
    assert detail["machine"] == {
        "status_raw": "已签字", "status": "signed",
        "series": "internal-light", "signer": "周明（内部研发负责人）",
    }
    rec = detail["sign_record"]
    assert rec["events"] == 2
    assert rec["latest"] == {
        "action": "sign",
        "at": "2026-12-29T09:30:00+08:00",
        "signer": "skywalk",
    }
    fields = {item["field"]: item["content"] for item in detail["fields"]}
    assert len(detail["fields"]) == 8, detail["fields"]
    for name in V1_FIELDS:
        assert name in fields, f"8 字段表格缺 {name}"
        assert fields[name], f"{name} 内容为空"
    assert fields["当前状态"] == "已签字"
    assert fields["关联任务组"] == "internal-light"


def test_show_missing_or_invalid_group_nonzero(world):
    _prep_internal(world)
    missing = world.hive("discovery", "show", "no-such-group", check=False)
    assert missing.returncode != 0
    assert "没有 Discovery 文档" in (missing.stdout + missing.stderr)
    bad = world.hive("discovery", "show", "Bad_Name", check=False)
    assert bad.returncode != 0
    assert "非法组名" in (bad.stdout + bad.stderr)


# --------------------------------------------------------------------------- #
# new
# --------------------------------------------------------------------------- #
def test_new_creates_doc_with_machine_lines_and_8_fields(world):
    d = _prep_template(world)
    p = world.hive("discovery", "new", "demo-group", "--scenario", "演示业务场景")
    dst = d / "demo-group.md"
    assert dst.is_file(), p.stdout + p.stderr
    text = dst.read_text(encoding="utf-8")
    assert text.startswith("# Discovery：演示业务场景\n")
    assert "> 当前状态：待访谈" in text
    assert "> 关联任务组：demo-group" in text
    assert "> 业务负责人签字：<姓名>（<角色>）" in text
    for name in V1_FIELDS:
        assert name in text, f"新文档缺字段 {name}"
    assert "<客户 / 业务场景名>" not in text
    assert "<series 名>" not in text
    assert b"\r\n" not in dst.read_bytes(), "新文档必须为 LF 行尾"

    # 写后 commit_and_push：本地 main 与 origin/main 都能看到提交
    assert _git(world.hive1, "log", "-1", "--format=%s") == "discovery: new demo-group"
    assert _git_dir(world.hive_origin, "log", "-1", "--format=%s", "main") \
        == "discovery: new demo-group"
    assert "discovery/demo-group.md" in _git(world.hive1, "show", "--name-only",
                                             "--format=", "HEAD")

    rows = _list_json(world)
    row = next(r for r in rows if r["series"] == "demo-group")
    assert row["status"] == "pending" and row["status_raw"] == "待访谈"
    assert row["doc_series"] == "demo-group"
    assert row["signer"] == "<姓名>（<角色>）"
    assert row["fde_cards"] == 0
    assert row["plan_exists"] is False
    assert row["sign_record_exists"] is False


def test_new_existing_not_overwritten(world):
    d = _prep_template(world)
    world.hive("discovery", "new", "demo-group", "--scenario", "第一版")
    dst = d / "demo-group.md"
    marker = "用户手改的正文，不许被覆盖\n"
    dst.write_text(marker, encoding="utf-8")
    head_before = _git(world.hive1, "rev-parse", "HEAD")

    again = world.hive("discovery", "new", "demo-group", "--scenario", "第二版", check=False)
    assert again.returncode != 0
    assert "已存在" in (again.stdout + again.stderr)
    assert dst.read_text(encoding="utf-8") == marker
    assert _git(world.hive1, "rev-parse", "HEAD") == head_before


def test_new_invalid_group_names_rejected(world):
    d = _prep_template(world)
    bad_names = ["BadName", "中文组", "a" * 33, "a b", "a_b", "a/b"]
    for i, name in enumerate(bad_names):
        r = world.hive("discovery", "new", name, "--scenario", "场景", check=False)
        assert r.returncode != 0, f"非法组名应被拒绝: {name!r}"
        assert "非法组名" in (r.stdout + r.stderr)
        assert not (d / f"{name}.md").exists()
    # 合法边界：1 位与 32 位均可
    world.hive("discovery", "new", "a", "--scenario", "场景")
    world.hive("discovery", "new", "g" * 32, "--scenario", "场景")
    assert (d / "a.md").is_file() and (d / ("g" * 32 + ".md")).is_file()


def test_new_empty_scenario_rejected(world):
    d = _prep_template(world)
    no_arg = world.hive("discovery", "new", "demo-group", check=False)
    assert no_arg.returncode != 0
    assert "--scenario" in (no_arg.stdout + no_arg.stderr)
    blank = world.hive("discovery", "new", "demo-group", "--scenario", "   ", check=False)
    assert blank.returncode != 0
    assert "不能为空" in (blank.stdout + blank.stderr)
    assert not (d / "demo-group.md").exists()


def test_new_without_template_reports_clear_error(world):
    r = world.hive("discovery", "new", "demo-group", "--scenario", "场景", check=False)
    assert r.returncode != 0
    assert "_template.md" in (r.stdout + r.stderr)


# --------------------------------------------------------------------------- #
# 模块级规则
# --------------------------------------------------------------------------- #
def test_check_group_slug_rule():
    assert hd.check_group_slug("internal-light") == "internal-light"
    assert hd.check_group_slug("a") == "a"
    assert hd.check_group_slug("a" * 32) == "a" * 32
    for bad in ("", " ", "A", "a_b", "-a", "a" * 33, "中文", "a/b"):
        with pytest.raises(hd.DiscoveryError):
            hd.check_group_slug(bad)