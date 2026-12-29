"""T-1392 hive doctor 集成 FDE 巡检摘要 判据（临时协调仓）。"""

from __future__ import annotations

import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _install_check(world):
    (world.hive1 / "scripts").mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ROOT / "scripts" / "fde_check.py",
                    world.hive1 / "scripts" / "fde_check.py")
    shutil.copyfile(ROOT / "hive_fde.py", world.hive1 / "hive_fde.py")


def _write_plan(world, group="g1"):
    p = world.hive1 / "plans" / f"{group}-plan.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        "# 轻量计划：g1\n\n## 变更记录\n\n"
        "| 日期 | 变化 | 原因 | 影响 |\n|---|---|---|---|\n"
        "| 2026-12-28 | 首版 | 启动 | 基线 |\n", encoding="utf-8")


def _write_complete_doc(world, group="g1", status="待访谈"):
    p = world.hive1 / "discovery" / f"{group}.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        f"# Discovery：{group}\n\n"
        f"> 当前状态：{status}\n> 关联任务组：{group}\n"
        "> 业务负责人签字：张三（负责人）\n\n"
        "## 字段说明\n\n| 字段 | 内容 | 填写要求 |\n|---|---|---|\n"
        "| 客户原始诉求 | 手工拼进度 | 原话 |\n"
        "| 真实问题假设 | 每周多花 3 小时 | 问题 |\n"
        "| 伪需求 / 排除项 | 1. 不做权限系统 | 至少 1 条 |\n"
        "| 最小验证实验 | 一屏演示 | 1 周 |\n"
        "| 成功标准 | 少做 3 次核对 | 可感知 |\n"
        "| 业务负责人签字 | 张三（负责人） | 一致 |\n"
        f"| 当前状态 | {status} | 一致 |\n"
        f"| 关联任务组 | {group} | 一致 |\n", encoding="utf-8")


def _add_card(world, tid, *extra):
    world.hive("task", "new", "--id", tid, "--title", f"卡 {tid}",
               "--repo", "light", "--body", "x", *extra)


def test_doctor_degrades_when_fde_check_missing(world):
    p = world.hive("doctor")
    out = p.stdout + p.stderr
    assert "[FDE] 跳过：fde_check 不可用" in out
    assert p.returncode == 0, out


def test_doctor_zero_fde_cards_green(world):
    _install_check(world)
    p = world.hive("doctor")
    out = p.stdout + p.stderr
    assert "[FDE] FDE 卡 0 张 · 被阻塞 0 张 · 巡检 ERROR 0 / WARN 0" in out
    assert "[FDE] 巡检全部通过" in out
    assert p.returncode == 0, out


def test_doctor_pending_fde_card_blocked_and_green_check(world):
    _install_check(world)
    _write_complete_doc(world, "g1", "待访谈")
    _write_plan(world, "g1")
    _add_card(world, "T-3901", "--series", "g1",
              "--discovery-ref", "discovery/g1.md",
              "--business-outcome", "每周少做 3 次核对")
    p = world.hive("doctor")
    out = p.stdout + p.stderr
    assert ("[FDE] FDE 卡 1 张 · 被阻塞 1 张 · 巡检 ERROR 0 / WARN 0"
            in out), out
    assert "[FDE] 巡检全部通过" in out
    assert p.returncode == 0, out


def test_doctor_lists_fde_errors_without_changing_exit(world):
    _install_check(world)
    # signed 卡 + 缺 Discovery 文档 → fde_check ERROR，但 doctor 原判定不变
    _add_card(world, "T-3902", "--series", "g2",
              "--discovery-ref", "discovery/missing.md",
              "--discovery-status", "signed",
              "--business-outcome", "每周少做 3 次核对")
    p = world.hive("doctor")
    out = p.stdout + p.stderr
    assert "[FDE] FDE 卡 1 张 · 被阻塞 0 张" in out, out
    assert "巡检 ERROR" in out and "ERROR 0" not in out
    assert "[FDE] missing_discovery_doc:" in out
    # 只追加信息段，doctor 本身没有错误 → 退出码仍 0（有 agent 警告也不失败）
    assert p.returncode == 0, out