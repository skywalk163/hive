"""T-1551 判据：治理事件流 hive fde events [--group G|--all] [--json]（fde.events/v1）。"""

from __future__ import annotations

import json
from datetime import datetime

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

KEY_REL = "proofs/test.key"
EVENT_KEYS = {"at", "group", "kind", "action", "actor", "detail"}


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8") if isinstance(text, str) else text)


def _doc(world, group):
    _write(world.hive1 / "discovery" / f"{group}.md", DOC_TMPL.format(group=group))


def _setup_full(world, group="g1"):
    assert world.hive("discovery", "sign", group, "--by", "张三", "--role",
                      "负责人", "--note", "首签").returncode == 0
    assert world.hive("discovery", "renew", group, "--by", "张三", "--role",
                      "负责人", "--note", "年度续签").returncode == 0
    _write(world.hive1 / KEY_REL, b"events-hmac-key\n")
    assert world.hive("discovery", "attest", "sign", group, "--signer", "李四",
                      "--role", "法务", "--key-file", KEY_REL).returncode == 0
    assert world.hive("discovery", "attest", "revoke", group,
                      "--reason", "签署人离职", "--by", "王五").returncode == 0
    assert world.hive("contract", "new", group, "--customer", "客户A",
                      "--contract-no", "HT-001", "--scope", "演示",
                      "--start", "2026-01-01", "--end", "2027-01-01").returncode == 0
    assert world.hive("contract", "status", group, "active").returncode == 0
    assert world.hive("contract", "renew", group, "--end", "2027-06-30").returncode == 0
    assert world.hive("contract", "milestone", "add", group, "--name", "需求确认",
                      "--due", "2026-12-31").returncode == 0
    assert world.hive("contract", "milestone", "done", group, "--name",
                      "需求确认").returncode == 0
    assert world.hive("tenant", "new", "t1", "--name", "租户一",
                      "--series", group).returncode == 0


def _ts(at: str) -> float:
    return datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp()


def test_events_group_aggregates_all_kinds_desc(world):
    _doc(world, "g1")
    _setup_full(world, "g1")
    p = world.hive("fde", "events", "--group", "g1", "--json", check=False)
    assert p.returncode == 0, p.stdout + p.stderr
    data = json.loads(p.stdout)
    assert data["schema"] == "fde.events/v1"
    assert data["group"] == "g1"
    events = data["events"]
    assert events, "应聚合出事件"
    for e in events:
        assert set(e) == EVENT_KEYS
        assert e["group"] == "g1"
        assert isinstance(e["kind"], str) and e["kind"]
        assert isinstance(e["action"], str) and e["action"]
        assert isinstance(e["actor"], str) and isinstance(e["detail"], str)
        assert e["at"]
    # 时间倒序（允许同秒相等）
    ts_list = [_ts(e["at"]) for e in events]
    assert ts_list == sorted(ts_list, reverse=True)

    kinds = {e["kind"] for e in events}
    assert {"discovery", "attest", "contract", "tenant"} <= kinds
    disc_actions = {e["action"] for e in events if e["kind"] == "discovery"}
    assert {"sign", "renew"} <= disc_actions
    assert any(e["kind"] == "discovery" and e["action"] == "sign"
               and e["actor"] == "张三" and e["detail"] == "首签" for e in events)
    att_actions = {e["action"] for e in events if e["kind"] == "attest"}
    assert {"add", "revoke"} <= att_actions
    assert any(e["kind"] == "attest" and e["action"] == "revoke"
               and e["actor"] == "王五" and "签署人离职" in e["detail"] for e in events)
    con_actions = {e["action"] for e in events if e["kind"] == "contract"}
    assert {"status", "renew", "milestone_add", "milestone_done"} <= con_actions
    ten_actions = {e["action"] for e in events if e["kind"] == "tenant"}
    assert "create" in ten_actions

    # 文本输出
    pt = world.hive("fde", "events", "--group", "g1", check=False)
    assert pt.returncode == 0
    assert "fde.events/v1" in pt.stdout and "g1" in pt.stdout
    assert "discovery/sign" in pt.stdout


def test_events_empty_group_exit_zero(world):
    _doc(world, "g1")
    p = world.hive("fde", "events", "--group", "ghost", "--json", check=False)
    assert p.returncode == 0, p.stdout + p.stderr
    data = json.loads(p.stdout)
    assert data == {"schema": "fde.events/v1", "group": "ghost", "events": []}
    pt = world.hive("fde", "events", "--group", "ghost", check=False)
    assert pt.returncode == 0 and "无事件" in pt.stdout


def test_events_all_cross_group(world):
    _doc(world, "g1")
    _doc(world, "g2")
    assert world.hive("discovery", "sign", "g1", "--by", "张三", "--role",
                      "负责人").returncode == 0
    assert world.hive("discovery", "sign", "g2", "--by", "李四", "--role",
                      "负责人").returncode == 0
    assert world.hive("contract", "new", "g2", "--customer", "客户B",
                      "--contract-no", "HT-002", "--scope", "二期",
                      "--start", "2026-02-01", "--end", "2027-02-01").returncode == 0
    assert world.hive("tenant", "new", "t1", "--name", "租户一",
                      "--series", "g1").returncode == 0
    assert world.hive("tenant", "assign", "t1", "--series", "g2").returncode == 0

    p = world.hive("fde", "events", "--all", "--json", check=False)
    assert p.returncode == 0, p.stdout + p.stderr
    data = json.loads(p.stdout)
    assert data["schema"] == "fde.events/v1"
    assert data["group"] is None
    events = data["events"]
    assert {e["group"] for e in events} == {"g1", "g2"}
    assert any(e["group"] == "g2" and e["kind"] == "discovery" and e["actor"] == "李四"
               for e in events)
    assert any(e["group"] == "g2" and e["kind"] == "contract" for e in events)
    assert any(e["group"] == "g2" and e["kind"] == "tenant" and e["action"] == "assign"
               for e in events)
    ts_list = [_ts(e["at"]) for e in events]
    assert ts_list == sorted(ts_list, reverse=True)

    # 不带 --group/--all 默认也是跨组
    p0 = world.hive("fde", "events", "--json", check=False)
    assert p0.returncode == 0
    assert json.loads(p0.stdout)["group"] is None


def test_events_tenant_assign_remove_scoped_to_group(world):
    _doc(world, "g1")
    _doc(world, "g2")
    assert world.hive("discovery", "sign", "g1", "--by", "张三", "--role",
                      "负责人").returncode == 0
    assert world.hive("discovery", "sign", "g2", "--by", "张三", "--role",
                      "负责人").returncode == 0
    assert world.hive("tenant", "new", "t1", "--name", "租户一",
                      "--series", "g1").returncode == 0
    assert world.hive("tenant", "assign", "t1", "--series", "g2").returncode == 0
    assert world.hive("tenant", "remove", "t1", "--series", "g2").returncode == 0

    g2 = json.loads(world.hive("fde", "events", "--group", "g2", "--json").stdout)
    g2_ten = [(e["action"], e["detail"]) for e in g2["events"] if e["kind"] == "tenant"]
    assert any(a == "assign" and "g2" in d for a, d in g2_ten)
    assert any(a == "remove" and "g2" in d for a, d in g2_ten)
    # g1 的事件不掺 g2 的 assign/remove
    g1 = json.loads(world.hive("fde", "events", "--group", "g1", "--json").stdout)
    g1_ten_actions = {e["action"] for e in g1["events"] if e["kind"] == "tenant"}
    assert "create" in g1_ten_actions
    assert "remove" not in g1_ten_actions


def test_events_invalid_group_rejected(world):
    r = world.hive("fde", "events", "--group", "Bad_Name!", "--json", check=False)
    assert r.returncode != 0
    assert "非法" in (r.stdout + r.stderr)