"""T-1376 FDE Discovery / 轻量计划模板与内部演练文档（纯静态断言）。

不起服务、不依赖网络。反证用例把机读行 / 排除项从文本副本里删掉后，
断言函数必须失败，证明断言不是空转。
"""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DISCOVERY = ROOT / "discovery"
PLANS = ROOT / "plans"
DOC = ROOT / "docs" / "FDE落地.md"

DISCOVERY_FIELDS = [
    "客户原始诉求",
    "真实问题假设",
    "排除项",
    "最小验证实验",
    "成功标准",
    "业务负责人签字",
    "当前状态",
    "关联任务组",
]
MACHINE_LINES = [
    "> 当前状态：",
    "> 关联任务组：",
    "> 业务负责人签字：",
]
PLAN_SECTIONS = [
    "## 当前假设",
    "## 本阶段目标",
    "## 验证路径",
    "## 明确不做",
    "## 变更记录",
]
CHANGE_HEADER = "| 日期 | 变化 | 原因 | 影响 |"


def assert_discovery_template(text: str) -> None:
    missing = [f for f in DISCOVERY_FIELDS if f not in text]
    assert not missing, f"Discovery 模板缺字段: {missing}"
    assert text.count("|") >= 8, "Discovery 模板应为表格 + 说明"
    for line in MACHINE_LINES:
        assert line in text, f"Discovery 模板缺机读行: {line}"


def assert_plan_template(text: str) -> None:
    for sec in PLAN_SECTIONS:
        assert sec in text, f"轻量计划模板缺小节: {sec}"
    assert CHANGE_HEADER in text, "轻量计划模板缺固定变更记录表头"
    assert "| 2026-" in text or "| 202" in text, "变更记录至少给一条示例行"


def assert_internal_discovery(text: str) -> None:
    for field in DISCOVERY_FIELDS:
        assert field in text, f"演练 Discovery 缺字段: {field}"
    assert "> 当前状态：已签字" in text, "演练 Discovery 必须已签字"
    assert "> 关联任务组：internal-light" in text, "演练 Discovery 关联任务组必须是 internal-light"
    assert "> 业务负责人签字：" in text, "演练 Discovery 缺签字机读行"
    assert "排除项" in text, "演练 Discovery 缺排除项"
    # 排除项至少 1 条：表格中该行有编号条目
    excl_line = next((ln for ln in text.splitlines() if "排除项" in ln and ln.startswith("|")), "")
    assert "1." in excl_line, f"演练 Discovery 排除项至少 1 条: {excl_line!r}"


def assert_internal_plan(text: str) -> None:
    for sec in PLAN_SECTIONS:
        assert sec in text, f"演练计划缺小节: {sec}"
    assert CHANGE_HEADER in text, "演练计划缺变更记录表头"
    rows = [
        ln for ln in text.splitlines()
        if ln.startswith("| 2026-") and ln.count("|") >= 5
    ]
    assert rows, "演练计划至少 1 条真实变更记录"


def assert_handbook(text: str) -> None:
    # 中文 ↔ 英文状态枚举映射
    assert "待访谈" in text and "pending" in text
    assert "已签字" in text and "signed" in text
    assert "unreferenced" in text and "expired" in text
    # 固定阻塞原因
    assert "等待 Discovery 签字" in text
    # 不新增卡片类型 + 复用 series + 不新造 group 字段
    assert "series" in text
    assert "group" in text
    assert "不新增卡片类型" in text or "不新增任务卡片类型" in text
    # 文档放协调仓的原因
    assert "只读" in text
    # 四文档分工
    for name in ("discovery/_template.md", "discovery/internal-light.md",
                 "plans/internal-light-plan.md", "docs/FDE落地.md"):
        assert name in text, f"手册缺四文档分工: {name}"
    assert len(text.splitlines()) <= 150, "手册应 ≤150 行"


def test_discovery_template_exists_and_complete():
    p = DISCOVERY / "_template.md"
    assert p.is_file()
    assert_discovery_template(p.read_text(encoding="utf-8"))


def test_plan_template_exists_and_complete():
    p = PLANS / "_template.md"
    assert p.is_file()
    assert_plan_template(p.read_text(encoding="utf-8"))


def test_internal_discovery_signed_and_complete():
    p = DISCOVERY / "internal-light.md"
    assert p.is_file()
    assert_internal_discovery(p.read_text(encoding="utf-8"))


def test_internal_plan_has_change_record():
    p = PLANS / "internal-light-plan.md"
    assert p.is_file()
    assert_internal_plan(p.read_text(encoding="utf-8"))


def test_handbook_status_map_and_series_rule():
    assert DOC.is_file()
    assert_handbook(DOC.read_text(encoding="utf-8"))


def test_negative_removing_machine_line_fails_same_assert():
    text = (DISCOVERY / "_template.md").read_text(encoding="utf-8")
    broken = text.replace("> 当前状态：", "")
    with pytest.raises(AssertionError):
        assert_discovery_template(broken)


def test_negative_removing_exclusion_fails_same_assert():
    text = (DISCOVERY / "internal-light.md").read_text(encoding="utf-8")
    broken = text.replace("排除项", "")
    with pytest.raises(AssertionError):
        assert_internal_discovery(broken)


def test_negative_removing_signature_line_fails_same_assert():
    text = (DISCOVERY / "internal-light.md").read_text(encoding="utf-8")
    broken = text.replace("> 业务负责人签字：", "")
    with pytest.raises(AssertionError):
        assert_internal_discovery(broken)