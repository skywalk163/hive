"""T-1556 判据：hive fde portfolio [--json] [--out FILE]（fde.portfolio/v1）。"""

from __future__ import annotations

import json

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

PLAN = """# 轻量计划：{group}

## 变更记录

| 日期 | 变化 | 原因 | 影响 |
|---|---|---|---|
| 2026-12-30 | 首版 | 启动 | 基线 |
"""


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8") if isinstance(text, str) else text)


def _card(tid, *, group, state="done", demo_ref=""):
    lines = [
        "---", f"id: {tid}", f"title: 卡 {tid}", "repo: hive", "base: main",
        f"state: {state}", f"series: {group}",
        f"discovery_ref: discovery/{group}.md", "discovery_status: signed",
        "business_outcome: 每周少做 3 次手工核对", "priority: P1",
    ]
    if demo_ref:
        lines.append(f"demo_ref: {demo_ref}")
    lines += ["---", "", f"# {tid}", ""]
    return "\n".join(lines)


def _group(world, group, *, cards):
    root = world.hive1
    _write(root / "discovery" / f"{group}.md", DOC_TMPL.format(group=group))
    p = world.hive("discovery", "sign", group, "--by", "张三", "--role",
                   "负责人")
    assert p.returncode == 0, p.stdout + p.stderr
    _write(root / "plans" / f"{group}-plan.md", PLAN.format(group=group))
    for tid, state, demo in cards:
        _write(root / "tasks" / f"{tid}.md",
               _card(tid, group=group, state=state, demo_ref=demo))


def _setup(world):
    _group(world, "fde-v90", cards=[
        ("T-9601", "done", "docs/v90.md"),
        ("T-9602", "ready", ""),
    ])
    _group(world, "fde-v91", cards=[
        ("T-9611", "done", ""),
        ("T-9612", "blocked", ""),
    ])
    # 非 fde-v* 组不进组合总览
    _group(world, "g-other", cards=[("T-9699", "done", "docs/other.md")])


def _snapshot(root):
    out = {}
    for d in ("discovery", "plans", "contracts", "tenants", "proofs"):
        base = root / d
        if base.is_dir():
            for p in sorted(base.rglob("*")):
                if p.is_file():
                    out[p.relative_to(root).as_posix()] = p.read_bytes()
    return out


def test_portfolio_json_summary_and_groups(world):
    _setup(world)
    p = world.hive("fde", "portfolio", "--json", check=False)
    assert p.returncode == 0, p.stdout + p.stderr
    d = json.loads(p.stdout)
    assert d["schema"] == "fde.portfolio/v1" and d["generated_at"]
    assert [g["series"] for g in d["groups"]] == ["fde-v90", "fde-v91"]

    g90, g91 = d["groups"]
    assert g90["cards"] == {"total": 2, "done": 1, "running": 0, "blocked": 0}
    assert g90["demo_coverage"] == 1.0 and g90["demo_covered_done"] == 1
    assert g90["pending_demo"] == []
    assert g90["checklist_ok"] is False  # 缺合同/租户等
    assert isinstance(g90["checklist"], dict)
    assert g90["checklist"]["fail"] >= 1
    assert g90["risk_level"] in ("ok", "warn", "high")

    assert g91["cards"] == {"total": 2, "done": 1, "running": 0, "blocked": 1}
    assert g91["demo_coverage"] == 0.0
    assert "T-9611" in g91["pending_demo"]
    assert g91["risk_level"] == "high"  # blocked_cards 属高风险
    assert g91["risk_items"] >= 2

    s = d["summary"]
    assert s["groups"] == 2
    assert s["cards_total"] == 4 and s["done"] == 2 and s["blocked"] == 1
    assert s["high_risk"] == 1
    assert s["checklist_failed"] >= 1


def test_portfolio_markdown_out_file(world):
    _setup(world)
    out = world.root / "out" / "portfolio.md"
    p = world.hive("fde", "portfolio", "--out", str(out), check=False)
    assert p.returncode == 0, p.stdout + p.stderr
    assert out.is_file()
    md = out.read_text(encoding="utf-8")
    assert md == p.stdout
    assert md.startswith("# FDE 组合总览（fde.portfolio/v1）")
    assert "| 组 | 卡总数 | 完成 | 阻塞 | demo 覆盖率 | 风险等级 | checklist |" in md
    assert "| fde-v90 | 2 | 1 | 0 | 100.0% |" in md
    assert "| fde-v91 | 2 | 1 | 1 | 0.0% | high | 未通过 |" in md
    assert "g-other" not in md


def test_portfolio_empty_state_and_readonly(world):
    # 无 fde-v* 组：空态 exit 0
    p0 = world.hive("fde", "portfolio", "--json", check=False)
    assert p0.returncode == 0, p0.stdout + p0.stderr
    d0 = json.loads(p0.stdout)
    assert d0["schema"] == "fde.portfolio/v1"
    assert d0["groups"] == []
    assert d0["summary"]["groups"] == 0 and d0["summary"]["cards_total"] == 0
    pt = world.hive("fde", "portfolio", check=False)
    assert pt.returncode == 0 and "暂无 fde-v* 组" in pt.stdout

    # 不修改治理文件
    _setup(world)
    before = _snapshot(world.hive1)
    p = world.hive("fde", "portfolio", "--json", check=False)
    assert p.returncode == 0
    assert _snapshot(world.hive1) == before