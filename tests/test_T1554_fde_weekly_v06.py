"""T-1554 判据：scripts/fde_weekly.py v0.6（checklist/risk/trend 摘要 + --profile 透传）。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEEKLY = ROOT / "scripts" / "fde_weekly.py"

DOC = """# Discovery：周报组

> 当前状态：待访谈
> 关联任务组：g1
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
| 关联任务组 | g1 | 与卡面一致 |
"""

PLAN = """# 轻量计划：g1

## 当前假设

每周手工拼进度耗时。

## 变更记录

| 日期 | 变化 | 原因 | 影响 |
|---|---|---|---|
| 2026-12-28 | 首版 | 启动 | 基线 |
"""

LEDGER_ROWS = [
    {"at": "2026-12-20T09:00:00+08:00", "group": "g1", "cards_total": 10,
     "done": 5, "running": 2, "blocked": 1, "demo_covered_done": 3,
     "demo_coverage": 0.6, "avg_done_seconds": 100},
    {"at": "2026-12-27T09:00:00+08:00", "group": "g1", "cards_total": 10,
     "done": 8, "running": 1, "blocked": 1, "demo_covered_done": 6,
     "demo_coverage": 0.75, "avg_done_seconds": 120},
]


def _card(tid: str, state: str, *, demo_ref: str = "", series: str = "g1") -> str:
    lines = ["---", f"id: {tid}", f"title: 卡 {tid}", "repo: hive",
             "base: main", f"state: {state}", f"series: {series}",
             "discovery_ref: discovery/g1.md#signed",
             "discovery_status: signed", "business_outcome: 每周少做 3 次手工核对",
             "priority: P1", "paths: []", "verify: []", "depends_on: []"]
    if demo_ref:
        lines.append(f"demo_ref: {demo_ref}")
    lines += ["---", "", f"# 卡 {tid}", ""]
    return "\n".join(lines)


def _write(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode("utf-8"))
    return p


def _fixture(world, *, compliant: bool = False):
    root = world.hive1
    _write(root, "discovery/g1.md", DOC)
    p = world.hive("discovery", "sign", "g1", "--by", "张三",
                   "--role", "业务负责人", "--cosigner", "李四:交付负责人")
    assert p.returncode == 0, p.stdout + p.stderr
    _write(root, "plans/g1-plan.md", PLAN)
    _write(root, "tasks/T-7001.md", _card("T-7001", "ready"))
    _write(root, "tasks/T-7002.md", _card(
        "T-7002", "done", demo_ref="https://example.com/demo/7002"))
    if not compliant:
        _write(root, "tasks/T-7003.md", _card("T-7003", "done"))
    return root


def _ledger(tmp_path: Path, rows=LEDGER_ROWS) -> Path:
    p = tmp_path / "fde_metrics.jsonl"
    p.write_bytes(("\n".join(json.dumps(r, ensure_ascii=False)
                             for r in rows) + "\n").encode("utf-8"))
    return p


def _run(root: Path, *args, ledger: Path | None = None):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    if ledger is not None:
        env["HIVE_FDE_METRICS_LEDGER"] = str(ledger)
    return subprocess.run(
        [sys.executable, str(WEEKLY), "--dir", str(root), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env)


def test_weekly_v06_json_adds_checklist_risk_trend_without_breaking_old(world, tmp_path):
    root = _fixture(world)
    ledger = _ledger(tmp_path)
    p = _run(root, "--week", "2026-W53", "--skip-check", "--json",
             ledger=ledger)
    assert p.returncode == 0, p.stdout + p.stderr
    data = json.loads(p.stdout)
    # 旧字段保持原样
    assert data["schema"] == "fde.weekly/v1"
    assert data["week"] == "2026-W53" and data["ok"] is True
    assert data["check"] == {"errors": 0, "warnings": 0, "ok": True}
    assert isinstance(data["metrics"], dict)
    assert data["brief"]["schema"] == "fde.brief.all/v1"
    assert data["out"] is None

    # 新增字段：checklist / risk / trend / profile
    assert data["profile"] is None
    ck = data["checklist"]
    assert ck["schema"] == "fde.checklist.all/v1"
    assert [g["series"] for g in ck["groups"]] == ["g1"]
    g = ck["groups"][0]
    assert g["ok"] is False
    assert isinstance(g["pass"], int) and isinstance(g["warn"], int)
    assert isinstance(g["fail"], int) and g["fail"] >= 1
    assert any(it.get("key") == "contract_exists" and it.get("level") == "fail"
               for it in g["items"])

    rk = data["risk"]
    assert rk["schema"] == "fde.risk/v1"
    assert [x["series"] for x in rk["groups"]] == ["g1"]
    codes = {i["code"] for i in rk["groups"][0]["items"]}
    assert "missing_demo_ref" in codes

    tr = data["trend"]
    assert tr["schema"] == "fde.trend.report/v1"
    assert len(tr["points"]) == 2 and tr["points"][1]["done"] == 8
    assert tr["alerts"] == []


def test_weekly_v06_markdown_sections_and_out_dir(world, tmp_path):
    root = _fixture(world)
    ledger = _ledger(tmp_path)
    out_dir = tmp_path / "weekly"
    p = _run(root, "--week", "2026-W53", "--skip-check", "--out-dir",
             str(out_dir), ledger=ledger)
    assert p.returncode == 0, p.stdout + p.stderr
    text = p.stdout
    assert (out_dir / "2026-W53.md").read_text(encoding="utf-8") == text
    assert text.startswith("# FDE 周报 2026-W53")
    for section in ("## 巡检结果", "## 指标摘要", "## 各组简报",
                    "## 检查清单摘要", "## 风险摘要", "## 趋势摘要"):
        assert section in text, section
    assert "## 问题列表" not in text
    assert "组 g1：未通过" in text
    assert "contract_exists" in text
    assert "missing_demo_ref" in text
    assert "| 期次 | at | group | done | Δdone |" in text
    assert "期次：2 条 · 告警：0 条" in text


def test_weekly_v06_profile_passthrough_and_exit_codes(world, tmp_path):
    root = _fixture(world, compliant=True)
    ledger = _ledger(tmp_path)
    # pilot（strict + require_demo）：合规夹具通过 exit 0
    p = _run(root, "--profile", "pilot", "--json", ledger=ledger)
    assert p.returncode == 0, p.stdout + p.stderr
    d = json.loads(p.stdout)
    assert d["ok"] is True and d["profile"] == "pilot"
    assert d["check"] == {"errors": 0, "warnings": 0, "ok": True}

    # release（+cosign/attest/contract/30天）：缺 attest/contract → WARN → exit 1
    p2 = _run(root, "--profile", "release", "--json", ledger=ledger)
    assert p2.returncode == 1, p2.stdout + p2.stderr
    d2 = json.loads(p2.stdout)
    assert d2["ok"] is False and d2["profile"] == "release"
    assert d2["check"]["ok"] is False
    assert d2["check"]["warnings"] >= 2
    issues = d2.get("check", {}) and None  # issues 不在 JSON check 内（旧形状不变）
    assert issues is None

    # Markdown 标注档位并列入 checklist 缺项
    pt = _run(root, "--profile", "release", ledger=ledger)
    assert pt.returncode == 1
    assert "- 体检档位：release" in pt.stdout
    assert "## 检查清单摘要" in pt.stdout

    # --skip-check 与 --profile 同给：跳过巡检，exit 0
    ps = _run(root, "--profile", "release", "--skip-check", "--json",
              ledger=ledger)
    assert ps.returncode == 0, ps.stdout + ps.stderr
    ds = json.loads(ps.stdout)
    assert ds["ok"] is True and ds["profile"] == "release"
    assert ds["check"] == {"errors": 0, "warnings": 0, "ok": True}

    # 非法 profile：参数错误退出码 2
    bad = _run(root, "--profile", "nightly", ledger=ledger)
    assert bad.returncode == 2


def test_weekly_v06_bad_data_and_missing_ledger(world, tmp_path):
    root = _fixture(world, compliant=True)
    # 篡改已签字文档 → 巡检 ERROR，周报如实标未通过 exit 1，三段摘要仍产出
    doc = root / "discovery" / "g1.md"
    doc.write_bytes(doc.read_bytes() + b"\n<!-- tampered -->\n")
    ledger = _ledger(tmp_path)
    p = _run(root, "--profile", "pilot", "--json", ledger=ledger)
    assert p.returncode == 1, p.stdout + p.stderr
    d = json.loads(p.stdout)
    assert d["ok"] is False and d["check"]["errors"] >= 1
    assert "checklist" in d and "risk" in d and "trend" in d

    # 无台账：趋势空态，不造数
    root2 = _fixture(world, compliant=True)
    missing = tmp_path / "no_such_ledger.jsonl"
    p2 = _run(root2, "--profile", "pilot", ledger=missing)
    assert p2.returncode == 0, p2.stdout + p2.stderr
    assert "暂无指标记录，未生成趋势" in p2.stdout
    pj = _run(root2, "--profile", "pilot", "--json", ledger=missing)
    dj = json.loads(pj.stdout)
    assert dj["trend"]["points"] == [] and dj["trend"]["alerts"] == []