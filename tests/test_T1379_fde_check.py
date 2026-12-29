"""T-1379 scripts/fde_check.py 只读巡检判据。

临时协调仓夹具（不需要 git）：discovery/*.md + plans/*-plan.md + tasks/**.md。
覆盖全绿、五类 ERROR、WARN 与 --strict、--json 结构、archive 跳过、老卡不报、
缺模板不误报。
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "fde_check.py"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import hive_fde  # noqa: E402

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


def _write(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    # LF 行尾写盘：fde.sign/v1 按文档字节算 sha256，Windows 默认 newline 会写 CRLF
    # 导致签字夹具误报 signed_doc_tampered（T-1423）。
    p.write_bytes(text.encode("utf-8"))
    return p


def _doc(status="已签字", series="internal-light") -> str:
    lines = ["# Discovery：internal-light", ""]
    if status is not None:
        lines.append(f"> 当前状态：{status}")
    if series is not None:
        lines.append(f"> 关联任务组：{series}")
    lines.append("> 业务负责人签字：张三（负责人）")
    status_v = status if status is not None else ""
    series_v = series if series is not None else ""
    lines += [
        "", "## 字段说明", "",
        "| 字段 | 内容 | 填写要求 |",
        "|---|---|---|",
        "| 客户原始诉求 | 每周手工拼进度 | 原话 |",
        "| 真实问题假设 | 每周多花 3 小时 | 问题 |",
        "| 伪需求 / 排除项 | 1. 不做权限系统；2. 不做外部服务 | 至少 1 条 |",
        "| 最小验证实验 | 一屏看板演示 | 1 周 |",
        "| 成功标准 | 每周少做 3 次手工核对 | 可感知 |",
        f"| 业务负责人签字 | 张三（负责人） | 与机读行一致 |",
        f"| 当前状态 | {status_v} | 与机读行一致 |",
        f"| 关联任务组 | {series_v} | 与卡面一致 |",
    ]
    return "\n".join(lines) + "\n"


def _card(tid="T-0001", ref="discovery/internal-light.md", status="signed",
          outcome="每周少做 3 次手工核对", series="internal-light") -> str:
    lines = ["---", f"id: {tid}", f"title: 卡 {tid}", "repo: hive", "state: ready"]
    if ref is not None:
        lines.append(f"discovery_ref: {ref}")
    if status is not None:
        lines.append(f"discovery_status: {status}")
    if outcome is not None:
        lines.append(f"business_outcome: {outcome}")
    if series is not None:
        lines.append(f"series: {series}")
    lines += ["---", "", f"# 卡 {tid}", ""]
    return "\n".join(lines)


def _write_sign(root: Path, group: str, doc_text: str, *,
                action: str = "sign") -> None:
    """写一份最小合法 fde.sign/v1 签字记录（T-1388 起绿色样例必须具备）。"""
    ev = {
        "seq": 1, "action": action, "signer": "张三", "role": "负责人",
        "at": "2026-12-28T23:00:00+08:00", "note": "",
        "doc_sha256": hashlib.sha256(doc_text.encode("utf-8")).hexdigest(),
        "prev_hash": "",
    }
    ev["hash"] = hive_fde.sign_event_hash(ev)
    _write(root, f"discovery/{group}.sign.json", json.dumps({
        "schema": "fde.sign/v1", "series": group,
        "doc": f"discovery/{group}.md", "events": [ev],
    }, ensure_ascii=False, indent=2))


def _green(tmp_path: Path) -> Path:
    doc_text = _doc()
    _write(tmp_path, "discovery/internal-light.md", doc_text)
    _write_sign(tmp_path, "internal-light", doc_text)
    _write(tmp_path, "plans/internal-light-plan.md", PLAN_OK)
    _write(tmp_path, "tasks/T-0001.md", _card())
    return tmp_path


def _run(root: Path, *args):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--dir", str(root), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)


def _json(root: Path, *args):
    p = _run(root, "--json", *args)
    return p, json.loads(p.stdout)


# --------------------------------------------------------------------------- #
# 全绿与输出结构
# --------------------------------------------------------------------------- #
def test_green_sample_exit_zero(tmp_path):
    root = _green(tmp_path)
    p = _run(root)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "全部通过" in p.stdout
    assert "0 error" in p.stdout and "0 warn" in p.stdout

    pj, data = _json(root)
    assert pj.returncode == 0
    assert data["ok"] is True
    assert data["errors"] == 0 and data["warnings"] == 0
    assert data["fde_cards"] == 1 and data["cards_scanned"] == 1
    assert data["issues"] == []
    assert data["strict"] is False
    assert data["groups"] == ["internal-light"]

    pm = _run(root, "--md")
    assert pm.returncode == 0
    assert "FDE 一致性巡检" in pm.stdout


# --------------------------------------------------------------------------- #
# 五类 ERROR
# --------------------------------------------------------------------------- #
def test_error_missing_discovery_doc(tmp_path):
    root = _green(tmp_path)
    _write(root, "tasks/T-0001.md", _card(ref="discovery/does-not-exist.md"))
    p, data = _json(root)
    assert p.returncode == 1
    assert data["ok"] is False and data["errors"] == 1
    issue = data["issues"][0]
    assert issue["level"] == "ERROR" and issue["code"] == "missing_discovery_doc"
    assert issue["task"] == "T-0001"


def test_error_status_mismatch(tmp_path):
    root = _green(tmp_path)
    _write(root, "tasks/T-0001.md", _card(status="pending"))
    p, data = _json(root)
    assert p.returncode == 1
    codes = {i["code"] for i in data["issues"]}
    assert "status_mismatch" in codes, data
    assert all(i["level"] == "ERROR" for i in data["issues"])


def test_error_series_mismatch(tmp_path):
    root = _green(tmp_path)
    _write(root, "tasks/T-0001.md", _card(series="other-group"))
    _write(root, "plans/other-group-plan.md", PLAN_OK)
    p, data = _json(root)
    assert p.returncode == 1
    codes = {i["code"] for i in data["issues"] if i["level"] == "ERROR"}
    assert "series_mismatch" in codes, data


def test_error_missing_doc_series(tmp_path):
    root = _green(tmp_path)
    _write(root, "discovery/internal-light.md", _doc(series=None))
    p, data = _json(root)
    assert p.returncode == 1
    codes = {i["code"] for i in data["issues"] if i["level"] == "ERROR"}
    assert "missing_doc_series" in codes, data


def test_error_missing_business_outcome(tmp_path):
    root = _green(tmp_path)
    _write(root, "tasks/T-0001.md", _card(outcome=None))
    p, data = _json(root)
    assert p.returncode == 1
    codes = {i["code"] for i in data["issues"] if i["level"] == "ERROR"}
    assert "missing_business_outcome" in codes, data


def test_error_signed_without_ref(tmp_path):
    root = _green(tmp_path)
    _write(root, "tasks/T-0001.md", _card(ref=None, status="signed"))
    p, data = _json(root)
    assert p.returncode == 1
    codes = {i["code"] for i in data["issues"] if i["level"] == "ERROR"}
    assert "signed_without_ref" in codes, data


# --------------------------------------------------------------------------- #
# WARN 与 --strict
# --------------------------------------------------------------------------- #
def test_warn_missing_plan_exit_zero_unless_strict(tmp_path):
    root = _green(tmp_path)
    (root / "plans" / "internal-light-plan.md").unlink()
    p, data = _json(root)
    assert p.returncode == 0, p.stdout
    assert data["ok"] is True and data["errors"] == 0 and data["warnings"] == 1
    assert data["issues"][0]["level"] == "WARN"
    assert data["issues"][0]["code"] == "missing_plan"

    ps, data_s = _json(root, "--strict")
    assert ps.returncode == 1
    assert data_s["ok"] is False and data_s["strict"] is True
    assert "strict" in _run(root, "--strict").stdout


def test_warn_plan_missing_change_log_table(tmp_path):
    root = _green(tmp_path)
    broken_plan = PLAN_OK.replace("| 日期 | 变化 | 原因 | 影响 |", "| 无表头 |")
    _write(root, "plans/internal-light-plan.md", broken_plan)
    p, data = _json(root)
    assert p.returncode == 0
    codes = {i["code"] for i in data["issues"] if i["level"] == "WARN"}
    assert "plan_missing_change_log" in codes, data


# --------------------------------------------------------------------------- #
# 范围：archive 跳过、老卡不报、模板不误报
# --------------------------------------------------------------------------- #
def test_archive_cards_are_skipped(tmp_path):
    root = _green(tmp_path)
    _write(root, "tasks/archive/2026-12/T-9999.md",
           _card(tid="T-9999", ref=None, status="signed", outcome=None))
    p, data = _json(root)
    assert p.returncode == 0, p.stdout
    assert data["fde_cards"] == 1
    assert data["issues"] == []


def test_non_fde_old_cards_ignored(tmp_path):
    root = _green(tmp_path)
    _write(root, "tasks/T-0002.md",
           "---\nid: T-0002\ntitle: 老卡\nrepo: hive\nstate: ready\n---\n\n# 老卡\n")
    p, data = _json(root)
    assert p.returncode == 0, p.stdout
    assert data["cards_scanned"] == 2 and data["fde_cards"] == 1
    assert data["issues"] == []


def test_missing_templates_not_reported(tmp_path):
    root = tmp_path
    doc_text = _doc()
    _write(root, "discovery/internal-light.md", doc_text)
    _write_sign(root, "internal-light", doc_text)
    _write(root, "plans/internal-light-plan.md", PLAN_OK)
    _write(root, "tasks/hiveteam/T-0003.md", _card(tid="T-0003"))
    assert not (root / "discovery" / "_template.md").exists()
    assert not (root / "plans" / "_template.md").exists()
    p, data = _json(root)
    assert p.returncode == 0, p.stdout
    assert data["errors"] == 0 and data["issues"] == []
    assert data["fde_cards"] == 1


def test_template_files_with_placeholders_do_not_trigger(tmp_path):
    root = _green(tmp_path)
    _write(root, "discovery/_template.md",
           "# 模板\n\n> 当前状态：待访谈\n> 关联任务组：<series 名>\n"
           "> 业务负责人签字：<姓名>（<角色>）\n")
    _write(root, "plans/_template.md", "# 模板\n\n## 变更记录\n")
    p, data = _json(root)
    assert p.returncode == 0 and data["issues"] == []