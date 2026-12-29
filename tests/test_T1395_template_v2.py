"""T-1395 Discovery 模板 v0.2：业务术语表 / 组织与干系人 / 合规红线 / 数据 quirks 可选节。

只做静态断言 + 既有解析/巡检的向后兼容验证：
- 模板含 4 个新二级节与固定表头；
- 机读行 / 8 字段 / 占位符保持原格式（v0.1 断言仍成立）；
- 老文档（无新节）经 hive_fde.parse_discovery_doc 解析结果不变；
- scripts/fde_check.py 对「旧文档无新节」不新增告警。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import hive_fde  # noqa: E402

DISCOVERY = ROOT / "discovery"
SCRIPT = ROOT / "scripts" / "fde_check.py"

NEW_SECTIONS = {
    "业务术语表": "| 术语 | 含义 | 业务方说法 |",
    "组织与干系人": "| 姓名 | 角色 | 关注点 |",
    "合规红线": None,
    "数据 quirks": None,
}
OPTIONAL_NOTE = "可选：缺失不影响签字门禁与巡检"
V1_FIELDS = [
    "客户原始诉求", "真实问题假设", "排除项", "最小验证实验", "成功标准",
    "业务负责人签字", "当前状态", "关联任务组",
]
MACHINE_LINES = [
    "> 当前状态：", "> 关联任务组：", "> 业务负责人签字：",
]

PLAN_OK = """# 轻量计划：internal-light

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
"""


def _section(text: str, title: str) -> str:
    """取 `## <title>` 到下一个 `## ` 之间的正文（找不到返回空串）。"""
    marker = f"## {title}"
    lines = text.splitlines()
    out: list[str] = []
    inside = False
    for line in lines:
        if line.strip() == marker:
            inside = True
            continue
        if inside and line.startswith("## "):
            break
        if inside:
            out.append(line)
    return "\n".join(out)


def check_template_v2(text: str) -> list:
    """返回缺失项列表；空列表表示模板 v0.2 断言全过。"""
    missing: list[str] = []
    for title, header in NEW_SECTIONS.items():
        body = _section(text, title)
        if not body.strip():
            missing.append(f"缺二级节 ## {title}")
            continue
        if OPTIONAL_NOTE not in body:
            missing.append(f"## {title} 未注明「{OPTIONAL_NOTE}」")
        if header is not None:
            if header not in body:
                missing.append(f"## {title} 缺固定表头 {header}")
            else:
                after = body.split(header, 1)[1]
                rows = [ln for ln in after.splitlines()
                        if ln.strip().startswith("|") and "---" not in ln]
                if not rows:
                    missing.append(f"## {title} 缺示例行")
        else:
            if not any(ln.strip().startswith("- ") for ln in body.splitlines()):
                missing.append(f"## {title} 缺无序列表示例项")
    return missing


def check_v1_shape(text: str) -> list:
    missing: list[str] = []
    for field in V1_FIELDS:
        if field not in text:
            missing.append(f"缺 8 字段之一：{field}")
    for line in MACHINE_LINES:
        if line not in text:
            missing.append(f"缺机读行：{line}")
    for placeholder in ("<客户 / 业务场景名>", "<series 名>"):
        if placeholder not in text:
            missing.append(f"缺占位符：{placeholder}")
    return missing


# --------------------------------------------------------------------------- #
# 模板本体
# --------------------------------------------------------------------------- #
def test_template_has_four_optional_sections():
    text = (DISCOVERY / "_template.md").read_text(encoding="utf-8")
    assert check_template_v2(text) == []
    for title, header in NEW_SECTIONS.items():
        body = _section(text, title)
        assert OPTIONAL_NOTE in body, f"## {title} 必须注明可选"
        if header:
            assert header in body, f"## {title} 必须含固定表头 {header}"


def test_template_keeps_v1_fields_machine_lines_and_placeholders():
    text = (DISCOVERY / "_template.md").read_text(encoding="utf-8")
    assert check_v1_shape(text) == []
    # 三行机读行仍可被既有解析器读出（模板占位不影响机读行格式）
    d = hive_fde.parse_discovery_doc(text)
    assert d["status_raw"] == "待访谈"
    assert d["status"] == "pending"
    assert d["series"] == "<series 名>"
    assert d["signer"] == "<姓名>（<角色>）"


def test_negative_removing_section_or_note_fails_same_check():
    text = (DISCOVERY / "_template.md").read_text(encoding="utf-8")
    no_terms = text.replace("## 业务术语表", "## 其他")
    assert any("业务术语表" in m for m in check_template_v2(no_terms))
    no_note = text.replace(OPTIONAL_NOTE, "", 1)
    assert any(OPTIONAL_NOTE in m for m in check_template_v2(no_note))
    no_header = text.replace("| 姓名 | 角色 | 关注点 |", "| 姓名 | 角色 |")
    assert any("固定表头" in m for m in check_template_v2(no_header))


# --------------------------------------------------------------------------- #
# 老文档 / 无新节文本：解析结果不变
# --------------------------------------------------------------------------- #
def test_old_doc_without_new_sections_parses_same():
    old_text = (DISCOVERY / "internal-light.md").read_text(encoding="utf-8")
    for title in NEW_SECTIONS:
        assert f"## {title}" not in old_text, f"旧文档不应含新节 {title}"
    d = hive_fde.parse_discovery_doc(old_text)
    assert d == {
        "status_raw": "已签字",
        "status": "signed",
        "series": "internal-light",
        "signer": "周明（内部研发负责人）",
    }

    pilot = (DISCOVERY / "fde-v02.md").read_text(encoding="utf-8")
    d2 = hive_fde.parse_discovery_doc(pilot)
    assert d2["status"] == "signed"
    assert d2["series"] == "fde-v02"
    assert d2["signer"] == "skywalk（项目负责人）"


def test_parse_unchanged_with_or_without_new_sections():
    base = (
        "# Discovery：老文档\n\n"
        "> 当前状态：假设待验证\n"
        "> 关联任务组：legacy-group\n"
        "> 业务负责人签字：李四（业务负责人）\n"
    )
    with_new = base + "\n" + "\n".join(
        _section((DISCOVERY / "_template.md").read_text(encoding="utf-8"), t)
        for t in NEW_SECTIONS)
    assert hive_fde.parse_discovery_doc(base) == hive_fde.parse_discovery_doc(with_new)
    assert hive_fde.parse_discovery_doc(with_new) == {
        "status_raw": "假设待验证",
        "status": "pending",
        "series": "legacy-group",
        "signer": "李四（业务负责人）",
    }


# --------------------------------------------------------------------------- #
# scripts/fde_check.py：旧文档无新节不新增告警
# --------------------------------------------------------------------------- #
def _run_check(root: Path, *args):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--dir", str(root), "--json", *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)


def test_fde_check_old_doc_without_new_sections_no_new_warning(tmp_path):
    # 临时协调仓：旧文档（真实 internal-light.md 副本，无新节）+ 计划 + 已签字 FDE 卡
    (tmp_path / "discovery").mkdir()
    shutil.copyfile(DISCOVERY / "internal-light.md",
                    tmp_path / "discovery" / "internal-light.md")
    # T-1388 起，被 signed FDE 卡引用的组必须有有效签字记录；
    # 这里只补签字夹具，本用例仍验证旧文档缺 v0.2 新节不产生新告警。
    doc_path = tmp_path / "discovery" / "internal-light.md"
    ev = {
        "seq": 1, "action": "sign", "signer": "周明",
        "role": "内部研发负责人", "at": "2026-12-28T09:00:00+08:00",
        "note": "", "doc_sha256": hive_fde.doc_sha256(doc_path),
        "prev_hash": "",
    }
    ev["hash"] = hive_fde.sign_event_hash(ev)
    (tmp_path / "discovery" / "internal-light.sign.json").write_text(
        json.dumps({
            "schema": "fde.sign/v1", "series": "internal-light",
            "doc": "discovery/internal-light.md", "events": [ev],
        }, ensure_ascii=False, indent=2), encoding="utf-8")
    (tmp_path / "plans").mkdir()
    (tmp_path / "plans" / "internal-light-plan.md").write_text(
        PLAN_OK, encoding="utf-8")
    (tmp_path / "tasks").mkdir()
    (tmp_path / "tasks" / "T-0001.md").write_text(
        "---\nid: T-0001\ntitle: 老卡样例\nrepo: hive\nstate: done\n"
        "discovery_ref: discovery/internal-light.md#signed\n"
        "discovery_status: signed\n"
        "business_outcome: 每周少做 3 次手工核对\n"
        "series: internal-light\n---\n\n# 老卡样例\n", encoding="utf-8")

    p = _run_check(tmp_path)
    assert p.returncode == 0, p.stdout + p.stderr
    data = json.loads(p.stdout)
    assert data["errors"] == 0, data["issues"]
    assert data["warnings"] == 0, data["issues"]
    assert data["issues"] == []
    blob = json.dumps(data, ensure_ascii=False)
    for title in NEW_SECTIONS:
        assert title not in blob, f"巡检不应因缺 {title} 产生告警"


def test_fde_check_real_repo_old_docs_exit_zero():
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    p = subprocess.run(
        [sys.executable, str(SCRIPT), "--dir", str(ROOT), "--json"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)
    assert p.returncode == 0, p.stdout + p.stderr
    data = json.loads(p.stdout)
    assert data["errors"] == 0, data["issues"]
    blob = json.dumps(data, ensure_ascii=False)
    for title in NEW_SECTIONS:
        assert title not in blob, f"真实协调仓巡检不应因缺 {title} 告警"


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-q"]))