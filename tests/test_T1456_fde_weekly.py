"""T-1456 scripts/fde_weekly.py：FDE 周流程编排（巡检 + 指标 + 多组简报 → 周报）判据。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import date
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


def _card(tid: str, state: str, *, demo_ref: str = "") -> str:
    lines = ["---", f"id: {tid}", f"title: 卡 {tid}", "repo: hive",
             "base: main", f"state: {state}", "series: g1",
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


def _fixture(world):
    root = world.hive1
    _write(root, "discovery/g1.md", DOC)
    world.hive("discovery", "sign", "g1", "--by", "张三",
               "--role", "业务负责人", "--cosigner", "李四:交付负责人")
    _write(root, "plans/g1-plan.md", PLAN)
    _write(root, "tasks/T-7001.md", _card("T-7001", "ready"))
    _write(root, "tasks/T-7002.md", _card(
        "T-7002", "done", demo_ref="https://example.com/demo/7002"))
    _write(root, "tasks/T-7003.md", _card("T-7003", "done"))
    return root


def _run(root: Path, *args):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    return subprocess.run(
        [sys.executable, str(WEEKLY), "--dir", str(root), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env)


def _current_week() -> str:
    iso = date.today().isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def test_weekly_skip_check_json_and_out_file(world, tmp_path):
    root = _fixture(world)
    out_dir = tmp_path / "weekly_out"  # 不存在，自动建
    p = _run(root, "--week", "2026-W53", "--skip-check", "--json",
             "--out-dir", str(out_dir))
    assert p.returncode == 0, p.stdout + p.stderr
    data = json.loads(p.stdout)
    assert data["schema"] == "fde.weekly/v1"
    assert data["week"] == "2026-W53"
    assert data["ok"] is True
    assert data["check"] == {"errors": 0, "warnings": 0, "ok": True}
    assert isinstance(data["metrics"], dict)
    m = data["metrics"]
    assert m["schema"] == "fde.metrics/v1"
    assert m["cards_total"] == 3 and m["done"] == 2
    assert m["demo_coverage"] == 0.5 and m["demo_covered_done"] == 1
    assert isinstance(data["brief"], dict)
    assert data["brief"]["schema"] == "fde.brief.all/v1"
    groups = data["brief"]["groups"]
    assert [g["series"] for g in groups] == ["g1"]
    assert groups[0]["pending_demo"] == ["T-7003"]
    assert groups[0]["available_cards"] == ["T-7002"]
    expect_out = (out_dir / "2026-W53.md").resolve()
    assert data["out"] is not None
    assert Path(data["out"]) == expect_out
    assert expect_out.is_file()

    text = expect_out.read_text(encoding="utf-8")
    assert text.startswith("# FDE 周报 2026-W53")
    assert "生成时间" in text
    for section in ("## 巡检结果", "## 指标摘要", "## 各组简报"):
        assert section in text
    assert "已跳过（--skip-check）" in text
    assert "卡统计：total 3 · done 2" in text
    assert "### 组：g1" in text
    assert "T-7003" in text and "T-7002" in text
    assert "## 问题列表" not in text


def test_weekly_with_check_pass_and_default_week(world, tmp_path):
    root = _fixture(world)
    p = _run(root, "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    data = json.loads(p.stdout)
    assert data["week"] == _current_week()
    assert data["ok"] is True
    assert data["check"] == {"errors": 0, "warnings": 0, "ok": True}
    assert data["metrics"] is not None and data["brief"]["groups"]
    assert data["out"] is None

    out_dir = tmp_path / "deep" / "nested" / "weekly"
    pt = _run(root, "--skip-check", "--out-dir", str(out_dir))
    assert pt.returncode == 0, pt.stdout + pt.stderr
    assert pt.stdout.startswith(f"# FDE 周报 {_current_week()}")
    report_file = out_dir / f"{_current_week()}.md"
    assert report_file.is_file()
    assert report_file.read_text(encoding="utf-8") == pt.stdout
    # 不跳过时也生成同样结构文件（文本模式）
    pt2 = _run(root, "--out-dir", str(out_dir))
    assert pt2.returncode == 0, pt2.stdout + pt2.stderr
    assert report_file.read_text(encoding="utf-8") == pt2.stdout
    assert "## 巡检结果" in pt2.stdout and "通过" in pt2.stdout


def test_weekly_check_failure_exit1_still_reports(world, tmp_path):
    root = _fixture(world)
    # 篡改已签字文档 → fde_check --strict 报 ERROR
    doc = root / "discovery" / "g1.md"
    doc.write_bytes(doc.read_bytes() + b"\n<!-- tampered -->\n")

    out_dir = tmp_path / "bad_weekly"
    p = _run(root, "--week", "2026-W01", "--json", "--out-dir", str(out_dir))
    assert p.returncode == 1, p.stdout + p.stderr
    data = json.loads(p.stdout)
    assert data["schema"] == "fde.weekly/v1"
    assert data["week"] == "2026-W01"
    assert data["ok"] is False
    assert data["check"]["ok"] is False
    assert data["check"]["errors"] >= 1
    assert isinstance(data["check"]["warnings"], int)
    # 指标与简报仍产出
    assert isinstance(data["metrics"], dict)
    assert [g["series"] for g in data["brief"]["groups"]] == ["g1"]
    out_file = out_dir / "2026-W01.md"
    assert data["out"] is not None and Path(data["out"]) == out_file.resolve()
    assert out_file.is_file()
    text = out_file.read_text(encoding="utf-8")
    assert text.startswith("# FDE 周报 2026-W01")
    assert "未通过" in text
    assert "## 问题列表" in text
    assert "signed_doc_tampered" in text
    assert "## 指标摘要" in text and "## 各组简报" in text

    # 同一坏数据加 --skip-check → 跳过巡检 exit 0，报告仍生成
    out2 = tmp_path / "skip_bad"
    ps = _run(root, "--week", "2026-W01", "--skip-check", "--json",
              "--out-dir", str(out2))
    assert ps.returncode == 0, ps.stdout + ps.stderr
    d2 = json.loads(ps.stdout)
    assert d2["ok"] is True and d2["check"] == {
        "errors": 0, "warnings": 0, "ok": True}
    assert (out2 / "2026-W01.md").is_file()
    assert "## 问题列表" not in (out2 / "2026-W01.md").read_text(encoding="utf-8")


def test_week_validation_and_missing_dir(world):
    root = _fixture(world)
    for bad in ("2026-53", "bad", "2026-W99", "2026-W00", "2026W53"):
        r = _run(root, "--week", bad, "--skip-check", "--json")
        assert r.returncode == 2, bad
        assert "week" in (r.stdout + r.stderr).lower() or "W" in r.stderr

    missing = _run(WEEKLY.parent.parent / "no-such-dir", "--skip-check", "--json")
    assert missing.returncode == 2
    assert "不存在" in (missing.stdout + missing.stderr)