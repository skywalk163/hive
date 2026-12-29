"""T-1500 判据：hive doctor --fde [--json]（fde.doctor/v1）。"""

from __future__ import annotations

import json
from datetime import date, timedelta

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


def _signed(world, group):
    _write(world.hive1 / "discovery" / f"{group}.md", DOC_TMPL.format(group=group))
    p = world.hive("discovery", "sign", group, "--by", "张三", "--role", "负责人")
    assert p.returncode == 0, p.stdout + p.stderr


def _clean_group(world, group):
    _signed(world, group)
    _write(world.hive1 / "plans" / f"{group}-plan.md",
           "# 轻量计划\n\n## 变更记录\n\n| 日期 | 变化 | 原因 | 影响 |\n|---|---|---|---|\n"
           "| 2026-12-30 | 首版 | 启动 | 基线 |\n")
    _write(world.hive1 / "contracts" / f"{group}.json", json.dumps({
        "schema": "fde.contract/v1", "series": group, "customer": "客户A",
        "contract_no": "HT-001", "scope": "演示", "start": "2026-01-01",
        "end": (date.today() + timedelta(days=90)).isoformat(),
        "status": "active", "deliverables": ["简报"]}, ensure_ascii=False))
    _write(world.hive1 / "tenants" / "t1.json", json.dumps({
        "schema": "fde.tenant/v1", "tenant": "t1", "name": "租户一",
        "series": [group], "status": "active"}, ensure_ascii=False))
    _write(world.hive1 / "proofs" / "test.key", b"k\n")
    p = world.hive("discovery", "attest", "sign", group, "--signer", "李四",
                   "--role", "法务", "--key-file", "proofs/test.key",
                   "--at", "2026-12-29T09:00:00+08:00")
    assert p.returncode == 0, p.stdout + p.stderr
    for tid, role, state in (("T-9301", None, "done"), ("T-9302", "verify", "done")):
        lines = ["---", f"id: {tid}", f"title: 卡 {tid}", "repo: hive",
                 f"state: {state}", f"discovery_ref: discovery/{group}.md",
                 "discovery_status: signed", "business_outcome: 少做核对",
                 "demo_ref: docs/demo.md"]
        if role:
            lines.append(f"series_role: {role}")
        lines += [f"series: {group}", "---", "", f"# 卡 {tid}", ""]
        _write(world.hive1 / "tasks" / f"{tid}.md", "\n".join(lines))


def test_doctor_fde_all_green_exit0(world):
    _clean_group(world, "g-ok")
    p = world.hive("doctor", "--fde", "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    d = json.loads(p.stdout)
    assert d["schema"] == "fde.doctor/v1"
    assert d["groups"] == [{"series": "g-ok", "checklist_ok": True,
                            "risk_level": "ok"}]
    pt = world.hive("doctor", "--fde")
    assert pt.returncode == 0 and "g-ok" in pt.stdout and "[FDE] OK" in pt.stdout


def test_doctor_fde_bad_group_exit1(world):
    _clean_group(world, "g-ok")
    # 坏组：未签字 + blocked 卡 → high 风险、checklist 不过
    _write(world.hive1 / "discovery" / "g-bad.md", DOC_TMPL.format(group="g-bad"))
    _write(world.hive1 / "tasks" / "T-9310.md", "\n".join([
        "---", "id: T-9310", "title: 卡 T-9310", "repo: hive", "state: blocked",
        "discovery_ref: discovery/g-bad.md", "discovery_status: signed",
        "business_outcome: 少做核对", "series: g-bad", "---", "", "# 卡", ""]))
    p = world.hive("doctor", "--fde", "--json", check=False)
    assert p.returncode == 1
    d = json.loads(p.stdout)
    assert d["schema"] == "fde.doctor/v1"
    by = {g["series"]: g for g in d["groups"]}
    assert by["g-ok"]["checklist_ok"] is True and by["g-ok"]["risk_level"] == "ok"
    assert by["g-bad"]["checklist_ok"] is False
    assert by["g-bad"]["risk_level"] in ("warn", "high")
    assert by["g-bad"]["risk_level"] == "high"  # blocked_cards 属 high


def test_doctor_without_fde_unchanged(world):
    _clean_group(world, "g-ok")
    p = world.hive("doctor", check=False)
    # 非 --fde：仍走既有 doctor，不输出 fde.doctor/v1 JSON
    assert "fde.doctor/v1" not in p.stdout