"""T-1389 `hive plan show / append-change` 判据（临时协调仓）。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

PLAN = """# 轻量计划：demo

## 当前假设

每周手工拼进度。

## 本阶段目标

1. 一屏回答三问。

## 验证路径

1. 离线演示。

## 明确不做

- 不做权限系统。

## 变更记录

| 日期 | 变化 | 原因 | 影响 |
|---|---|---|---|
| 2026-12-28 | 首版计划 | 启动 | 基线 |
| 2026-12-29 | 增加周报 | 业务需要 | 只读入口 |
"""


def _write_plan(world, text=PLAN, group="demo"):
    p = world.hive1 / "plans" / f"{group}-plan.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def _git(path, *args):
    p = subprocess.run(["git", "-C", str(path), *args], capture_output=True,
                       text=True, encoding="utf-8", errors="replace")
    assert p.returncode == 0, p.stdout + p.stderr
    return p.stdout.strip()


def test_show_and_json(world):
    _write_plan(world)
    p = world.hive("plan", "show", "demo")
    out = p.stdout + p.stderr
    assert "轻量计划：demo" in out
    for kw in ("每周手工拼进度", "一屏回答三问", "离线演示", "不做权限系统",
               "首版计划", "增加周报"):
        assert kw in out

    pj = world.hive("plan", "show", "demo", "--json")
    data = json.loads(pj.stdout)
    assert data["group"] == "demo" and data["path"] == "plans/demo-plan.md"
    assert data["has_change_table"] is True
    assert len(data["change_rows"]) == 2
    assert data["change_rows"][0]["date"] == "2026-12-28"
    assert data["change_rows"][1]["change"] == "增加周报"
    assert "当前假设" in data["sections"] and "变更记录" in data["sections"]


def test_append_change_appends_last_row_and_keeps_rest(world):
    pfile = _write_plan(world)
    before_lines = pfile.read_text(encoding="utf-8").splitlines()
    p = world.hive(
        "plan", "append-change", "demo",
        "--change", "新增导出", "--reason", "客户要离线文件",
        "--impact", "只增只读导出", "--date", "2026-12-30")
    assert p.returncode == 0, p.stdout + p.stderr
    after = pfile.read_text(encoding="utf-8")
    assert "\r\n" not in after
    lines = after.splitlines()
    assert lines[-1] == "| 2026-12-30 | 新增导出 | 客户要离线文件 | 只增只读导出 |"
    assert lines[:len(before_lines)] == before_lines

    # 再次追加应落在上一行之后
    world.hive("plan", "append-change", "demo",
               "--change", "第二次|变化\n换行", "--reason", "原因",
               "--impact", "影响", "--date", "2026-12-31")
    lines2 = pfile.read_text(encoding="utf-8").splitlines()
    assert lines2[-1] == "| 2026-12-31 | 第二次／变化 换行 | 原因 | 影响 |"
    assert lines2[-2] == "| 2026-12-30 | 新增导出 | 客户要离线文件 | 只增只读导出 |"
    log = _git(world.hive1, "log", "-3", "--format=%s")
    assert "plan: append change demo" in log


def test_missing_change_table_header_errors(world):
    bad = PLAN.replace("| 日期 | 变化 | 原因 | 影响 |\n|---|---|---|---|\n", "")
    pfile = _write_plan(world, bad)
    before = pfile.read_text(encoding="utf-8")
    p = world.hive("plan", "append-change", "demo",
                   "--change", "x", "--reason", "y", "--impact", "z",
                   check=False)
    assert p.returncode != 0
    out = p.stdout + p.stderr
    assert "变更记录" in out and "表头" in out
    assert pfile.read_text(encoding="utf-8") == before


def test_dry_run_does_not_write(world):
    pfile = _write_plan(world)
    before = pfile.read_text(encoding="utf-8")
    p = world.hive("plan", "append-change", "demo",
                   "--change", "预览变化", "--reason", "预览原因",
                   "--impact", "预览影响", "--date", "2026-12-30", "--dry-run")
    assert p.returncode == 0
    assert "| 2026-12-30 | 预览变化 | 预览原因 | 预览影响 |" in p.stdout
    assert pfile.read_text(encoding="utf-8") == before


def test_invalid_date_errors(world):
    pfile = _write_plan(world)
    before = pfile.read_text(encoding="utf-8")
    for bad_date in ("2026-13-01", "2026/12/30", "2026-2-3", "not-a-date"):
        p = world.hive("plan", "append-change", "demo",
                       "--change", "x", "--reason", "y", "--impact", "z",
                       "--date", bad_date, check=False)
        assert p.returncode != 0, bad_date
        assert "非法日期" in (p.stdout + p.stderr)
        assert pfile.read_text(encoding="utf-8") == before


def test_missing_plan_errors(world):
    p = world.hive("plan", "show", "nope", check=False)
    assert p.returncode != 0
    assert "计划不存在" in (p.stdout + p.stderr)