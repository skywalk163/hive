"""T-1496 判据：hive fde checklist <组> [--json]（fde.checklist/v1）。"""

from __future__ import annotations

import json
from datetime import date, timedelta

SCHEMA = "fde.checklist/v1"

DOC_TMPL = """# Discovery：{group}

> 当前状态：待访谈
> 关联任务组：{group}
> 业务负责人签字：（待签）

## 字段说明

| 字段 | 内容 | 填写要求 |
|---|---|---|
| 客户原始诉求 | 每周手工拼进度 | 原话 |
| 真实问题假设 | 每周多花 3 小时 | 问题 |
| 伪需求 / 排除项 | 1. 不做权限系统 | 至少 1 条 |
| 最小验证实验 | 一屏看板演示 | 1 周 |
| 成功标准 | 每周少做 3 次手工核对 | 可感知 |
| 业务负责人签字 | （待签） | 与机读行一致 |
| 当前状态 | 待访谈 | 与机读行一致 |
| 关联任务组 | {group} | 与卡面一致 |
"""


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8") if isinstance(text, str) else text)


def _sign_group(world, group):
    _write(world.hive1 / "discovery" / f"{group}.md", DOC_TMPL.format(group=group))
    p = world.hive("discovery", "sign", group, "--by", "张三", "--role", "负责人")
    assert p.returncode == 0, p.stdout + p.stderr


def _plan(world, group):
    _write(world.hive1 / "plans" / f"{group}-plan.md",
           "# 轻量计划\n\n## 变更记录\n\n| 日期 | 变化 | 原因 | 影响 |\n|---|---|---|---|\n"
           "| 2026-12-30 | 首版 | 启动 | 基线 |\n")


def _contract(world, group):
    _write(world.hive1 / "contracts" / f"{group}.json", json.dumps({
        "schema": "fde.contract/v1", "series": group, "customer": "客户A",
        "contract_no": "HT-001", "scope": "演示", "start": "2026-01-01",
        "end": (date.today() + timedelta(days=90)).isoformat(),
        "status": "active", "deliverables": ["简报"],
    }, ensure_ascii=False, indent=2))


def _tenant(world, name, series):
    _write(world.hive1 / "tenants" / f"{name}.json", json.dumps({
        "schema": "fde.tenant/v1", "tenant": name, "name": "租户一",
        "series": series, "status": "active",
    }, ensure_ascii=False, indent=2))


def _card(world, group, tid, *, state="done", demo_ref="docs/demo.md",
          role=None):
    lines = ["---", f"id: {tid}", f"title: 卡 {tid}", "repo: hive",
             f"state: {state}",
             f"discovery_ref: discovery/{group}.md",
             "discovery_status: signed",
             "business_outcome: 少做核对"]
    if demo_ref:
        lines.append(f"demo_ref: {demo_ref}")
    if role:
        lines.append(f"series_role: {role}")
    lines += [f"series: {group}", "---", "", f"# 卡 {tid}", ""]
    _write(world.hive1 / "tasks" / f"{tid}.md", "\n".join(lines))


def _attest(world, group):
    _write(world.hive1 / "proofs" / "test.key", b"test-hmac-key\n")
    p = world.hive("discovery", "attest", "sign", group, "--signer", "李四",
                   "--role", "法务", "--key-file", "proofs/test.key",
                   "--at", "2026-12-29T09:00:00+08:00")
    assert p.returncode == 0, p.stdout + p.stderr


def _checklist(world, group, *args, check=False):
    return world.hive("fde", "checklist", group, *args, check=check)


def test_all_green_checklist_exit0(world):
    g = "g-ok"
    _sign_group(world, g)
    _plan(world, g)
    _contract(world, g)
    _tenant(world, "t1", [g])
    _attest(world, g)
    _card(world, g, "T-9101", state="done", role=None)
    _card(world, g, "T-9102", state="done", role="verify")

    p = _checklist(world, g, "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    d = json.loads(p.stdout)
    assert d["schema"] == SCHEMA and d["series"] == g and d["ok"] is True
    items = {i["key"]: i for i in d["items"]}
    for key in ("discovery_signed", "plan_exists", "contract_exists",
                "tenant_assigned", "attest_valid", "demo_coverage",
                "verify_cards_done", "sign_fresh"):
        assert key in items, key
        assert items[key]["pass"] is True and items[key]["level"] == "pass", key
    assert all({"key", "label", "pass", "level", "detail"} <= set(i)
               for i in d["items"])

    pt = _checklist(world, g)
    assert pt.returncode == 0 and "全部通过" in pt.stdout


def test_missing_items_fail_or_warn_exit1(world):
    g = "g-bare"
    _sign_group(world, g)
    # 缺 plan / 合同 / 租户 / attest；done 卡缺 demo_ref；verify 卡未完成
    _card(world, g, "T-9103", state="done", demo_ref="")
    _card(world, g, "T-9104", state="ready", role="verify")

    p = _checklist(world, g, "--json")
    assert p.returncode == 1
    d = json.loads(p.stdout)
    assert d["ok"] is False
    items = {i["key"]: i for i in d["items"]}
    assert items["discovery_signed"]["level"] == "pass"
    assert items["plan_exists"]["level"] == "fail"
    assert items["contract_exists"]["level"] == "fail"
    assert items["tenant_assigned"]["level"] == "fail"
    assert items["attest_valid"]["level"] == "warn"  # 无记录 → warn 而非 fail
    assert items["demo_coverage"]["level"] == "fail"
    assert items["verify_cards_done"]["level"] == "fail"
    assert items["sign_fresh"]["level"] == "pass"

    pt = _checklist(world, g)
    assert pt.returncode == 1 and "未通过" in pt.stdout


def test_no_verify_card_warns_and_missing_discovery_fails(world):
    g = "g-noverify"
    _sign_group(world, g)
    _plan(world, g)
    _contract(world, g)
    _tenant(world, "t2", [g])
    _attest(world, g)
    _card(world, g, "T-9105", state="done")
    p = _checklist(world, g, "--json")
    assert p.returncode == 1
    d = json.loads(p.stdout)
    items = {i["key"]: i for i in d["items"]}
    assert items["verify_cards_done"]["level"] == "warn"
    assert items["verify_cards_done"]["pass"] is False

    # 完全不存在的组：discovery_signed fail，exit 非零
    p2 = _checklist(world, "g-missing", "--json")
    assert p2.returncode == 1
    d2 = json.loads(p2.stdout)
    assert d2["ok"] is False
    items2 = {i["key"]: i for i in d2["items"]}
    assert items2["discovery_signed"]["level"] == "fail"