"""T-1391 fde_check Discovery 8 字段完整性 + 占位符 + 签字过期 WARN 判据。"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "fde_check.py"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import hive_fde  # noqa: E402

PLAN_OK = """# 轻量计划：g1

## 变更记录

| 日期 | 变化 | 原因 | 影响 |
|---|---|---|---|
| 2026-12-28 | 首版 | 启动 | 基线 |
"""

DEFAULTS = {
    "客户原始诉求": "每周手工拼进度",
    "真实问题假设": "每周多花 3 小时",
    "伪需求 / 排除项": "1. 不做权限系统；2. 不做外部服务",
    "最小验证实验": "一屏看板演示",
    "成功标准": "每周少做 3 次手工核对",
    "业务负责人签字": "张三（负责人）",
    "当前状态": "已签字",
    "关联任务组": "g1",
}


def _doc(fields=None, *, machine_signer="张三（负责人）", table=True) -> str:
    f = dict(DEFAULTS)
    if fields:
        f.update(fields)
    lines = ["# Discovery：g1", "",
             f"> 当前状态：{f['当前状态']}",
             "> 关联任务组：g1",
             f"> 业务负责人签字：{machine_signer}"]
    if table:
        lines += ["", "## 字段说明", "",
                  "| 字段 | 内容 | 填写要求 |", "|---|---|---|"]
        for k in DEFAULTS:
            lines.append(f"| {k} | {f[k]} | 要求 |")
    return "\n".join(lines) + "\n"


def _card(status="signed") -> str:
    return ("---\n"
            "id: T-3001\ntitle: 卡 T-3001\nrepo: hive\nstate: ready\n"
            "discovery_ref: discovery/g1.md\n"
            f"discovery_status: {status}\n"
            "business_outcome: 每周少做 3 次手工核对\n"
            "series: g1\n---\n\n# 卡 T-3001\n")


def _sign(group, doc_text, *, at="2026-12-29T08:00:00+08:00"):
    ev = {
        "seq": 1, "action": "sign", "signer": "张三", "role": "负责人",
        "at": at, "note": "",
        "doc_sha256": hashlib.sha256(doc_text.encode("utf-8")).hexdigest(),
        "prev_hash": "",
    }
    ev["hash"] = hive_fde.sign_event_hash(ev)
    return json.dumps({
        "schema": "fde.sign/v1", "series": group,
        "doc": f"discovery/{group}.md", "events": [ev],
    }, ensure_ascii=False, indent=2)


def _write(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    # LF 行尾写盘（T-1423）：doc_sha256 按字节计算，Windows 默认 newline 写 CRLF 会假失败。
    p.write_bytes(text.encode("utf-8"))
    return p


def _world(tmp_path: Path, *, doc_text=None, sign_text=None,
           card_text=None) -> Path:
    doc_text = doc_text if doc_text is not None else _doc()
    _write(tmp_path, "discovery/g1.md", doc_text)
    if sign_text is None:
        sign_text = _sign("g1", doc_text)
    if sign_text is not False:
        _write(tmp_path, "discovery/g1.sign.json", sign_text)
    _write(tmp_path, "plans/g1-plan.md", PLAN_OK)
    _write(tmp_path, "tasks/T-3001.md",
           card_text if card_text is not None else _card())
    return tmp_path


def _run(root: Path, *args):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--dir", str(root), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)


def _json(root: Path, *args):
    p = _run(root, "--json", *args)
    return p, json.loads(p.stdout)


def _codes(data):
    return {i["code"] for i in data["issues"]}


def test_complete_doc_no_error(tmp_path):
    p, data = _json(_world(tmp_path))
    assert p.returncode == 0, p.stdout
    assert data["errors"] == 0 and data["issues"] == []


def test_complete_doc_list_syntax(tmp_path):
    doc = ("# Discovery：g1\n\n> 当前状态：已签字\n> 关联任务组：g1\n"
           "> 业务负责人签字：张三（负责人）\n\n## 字段说明\n\n"
           "- 客户原始诉求：每周拼进度\n"
           "- 真实问题假设：每周多花 3 小时\n"
           "- 伪需求 / 排除项：1. 不做权限系统；2. 不做外部服务\n"
           "- 最小验证实验：一屏演示\n"
           "- 成功标准：少做 3 次核对\n"
           "- 业务负责人签字：张三（负责人）\n"
           "- 当前状态：已签字\n"
           "- 关联任务组：g1\n")
    p, data = _json(_world(tmp_path, doc_text=doc))
    assert p.returncode == 0, p.stdout
    assert data["errors"] == 0


def test_missing_field_and_placeholder(tmp_path):
    f = dict(DEFAULTS)
    f.pop("最小验证实验")
    doc = _doc()
    doc = "\n".join(l for l in doc.splitlines()
                    if not l.startswith("| 最小验证实验")) + "\n"
    p, data = _json(_world(tmp_path, doc_text=doc))
    assert p.returncode == 1
    issue = next(i for i in data["issues"]
                 if i["code"] == "incomplete_discovery_doc")
    assert "最小验证实验" in issue["message"]

    p2, data2 = _json(_world(tmp_path / "b",
                             doc_text=_doc({"客户原始诉求": "<客户 / 业务场景名>"})))
    assert p2.returncode == 1
    issue2 = next(i for i in data2["issues"]
                  if i["code"] == "incomplete_discovery_doc")
    assert "客户原始诉求" in issue2["message"]


def test_no_exclusion_items(tmp_path):
    p, data = _json(_world(tmp_path,
                           doc_text=_doc({"伪需求 / 排除项": "无"})))
    assert p.returncode == 1
    issue = next(i for i in data["issues"]
                 if i["code"] == "incomplete_discovery_doc")
    assert "排除项" in issue["message"]


def test_empty_signer_machine_line(tmp_path):
    doc = _doc(machine_signer="")
    p, data = _json(_world(tmp_path, doc_text=doc))
    assert p.returncode == 1
    issue = next(i for i in data["issues"]
                 if i["code"] == "incomplete_discovery_doc")
    assert "业务负责人签字" in issue["message"]


def test_stale_sign_warn_and_disable(tmp_path):
    doc = _doc()
    root = _world(tmp_path, doc_text=doc,
                  sign_text=_sign("g1", doc, at="2020-01-01T00:00:00+08:00"))
    p, data = _json(root)
    assert p.returncode == 0, p.stdout
    assert data["errors"] == 0
    assert "discovery_signed_stale" in _codes(data)
    stale = next(i for i in data["issues"]
                 if i["code"] == "discovery_signed_stale")
    assert stale["level"] == "WARN"

    ps, data_s = _json(root, "--strict")
    assert ps.returncode == 1 and data_s["ok"] is False

    p0, data0 = _json(root, "--stale-days", "0")
    assert p0.returncode == 0
    assert "discovery_signed_stale" not in _codes(data0)


def test_stale_fallback_to_doc_mtime(tmp_path):
    # 未被 FDE 卡引用的 signed 文档且无 sign.json → 按文档 mtime 判过期
    doc = _doc()
    _write(tmp_path, "discovery/old-doc.md", doc)
    p = _write(tmp_path, "discovery/old-doc.md", doc)
    old_ts = 1577836800  # 2020-01-01
    os.utime(p, (old_ts, old_ts))
    p_run, data = _json(tmp_path)
    assert p_run.returncode == 0, p_run.stdout
    assert "discovery_signed_stale" in _codes(data)
    p0, data0 = _json(tmp_path, "--stale-days", "0")
    assert "discovery_signed_stale" not in _codes(data0)


def test_real_repo_strict_passes():
    p = _run(ROOT, "--strict")
    assert p.returncode == 0, p.stdout + p.stderr
    assert "0 error" in p.stdout