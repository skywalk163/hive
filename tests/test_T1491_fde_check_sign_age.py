"""T-1491 判据：fde_check 签字新鲜度门禁 --max-sign-age-days N（warn stale_discovery）。"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "fde_check.py"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import hive_fde  # noqa: E402

DOC_G1 = """# Discovery：g1

> 当前状态：已签字
> 关联任务组：g1
> 业务负责人签字：张三（负责人）

## 字段说明

| 字段 | 内容 | 填写要求 |
|---|---|---|
| 客户原始诉求 | 每周拼进度 | 原话 |
| 真实问题假设 | 每周多花 3 小时 | 问题 |
| 伪需求 / 排除项 | 1. 不做权限系统 | 至少 1 条 |
| 最小验证实验 | 一屏演示 | 1 周 |
| 成功标准 | 少做 3 次核对 | 可感知 |
| 业务负责人签字 | 张三（负责人） | 与机读行一致 |
| 当前状态 | 已签字 | 与机读行一致 |
| 关联任务组 | g1 | 与卡面一致 |
"""

PLAN_OK = """# 轻量计划：g1

## 变更记录

| 日期 | 变化 | 原因 | 影响 |
|---|---|---|---|
| 2026-12-28 | 首版 | 启动 | 基线 |
"""


def _write(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode("utf-8"))
    return p


def _sign_record(doc_text: str, *, age_days: float) -> str:
    sha = hashlib.sha256(doc_text.encode("utf-8")).hexdigest()
    at = (datetime.now(timezone.utc) - timedelta(days=age_days)).isoformat(
        timespec="seconds")
    e1 = {
        "seq": 1, "action": "sign", "signer": "张三", "role": "负责人",
        "at": at, "note": "",
        "doc_sha256": sha, "prev_hash": "",
        "cosigners": [{"name": "李四", "role": "交付负责人"}],
    }
    e1["hash"] = hive_fde.sign_event_hash(e1)
    return json.dumps({
        "schema": "fde.sign/v1", "series": "g1", "doc": "discovery/g1.md",
        "events": [e1],
    }, ensure_ascii=False, indent=2)


def _card() -> str:
    return "\n".join([
        "---", "id: T-3001", "title: 卡 T-3001", "repo: hive",
        "state: done",
        "discovery_ref: discovery/g1.md",
        "discovery_status: signed",
        "business_outcome: 每周少做 3 次手工核对",
        "demo_ref: docs/demo.md",
        "series: g1", "---", "", "# 卡 T-3001", ""])


def _fixture(root: Path, *, age_days: float = 60, write_sign: bool = True) -> Path:
    _write(root, "discovery/g1.md", DOC_G1)
    if write_sign:
        _write(root, "discovery/g1.sign.json", _sign_record(DOC_G1, age_days=age_days))
    _write(root, "plans/g1-plan.md", PLAN_OK)
    _write(root, "tasks/T-3001.md", _card())
    return root


def _run(root: Path, *args):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--dir", str(root), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)


def _json(root: Path, *args):
    p = _run(root, "--json", *args)
    return p, json.loads(p.stdout)


def _stale(data):
    return [i for i in data["issues"] if i["code"] == "stale_discovery"]


def test_old_sign_warns_only_when_switch_enabled(tmp_path):
    root = _fixture(tmp_path, age_days=60)

    # 不启用：缺省行为不变，exit 0，不产生 stale_discovery
    p0, d0 = _json(root)
    assert p0.returncode == 0, p0.stdout
    assert _stale(d0) == []

    # 启用 --max-sign-age-days 30：报 WARN stale_discovery（非 strict 仍 exit 0）
    p1, d1 = _json(root, "--max-sign-age-days", "30")
    assert p1.returncode == 0, p1.stdout
    stale = _stale(d1)
    assert len(stale) == 1
    assert stale[0]["level"] == "WARN"
    details = stale[0]["details"]
    assert details["series"] == "g1"
    assert details["max_days"] == 30
    assert 59.0 <= float(details["age_days"]) <= 61.0

    # --strict 下 warn 计失败，exit 非零
    p2, d2 = _json(root, "--strict", "--max-sign-age-days", "30")
    assert p2.returncode == 1
    assert d2["ok"] is False and _stale(d2)

    # 文本输出也提示 stale_discovery
    pt = _run(root, "--max-sign-age-days", "30")
    assert pt.returncode == 0
    assert "stale_discovery" in pt.stdout


def test_recent_sign_not_reported(tmp_path):
    root = _fixture(tmp_path, age_days=5)
    p, d = _json(root, "--strict", "--max-sign-age-days", "30")
    assert p.returncode == 0, p.stdout
    assert _stale(d) == []
    assert d["warnings"] == 0


def test_non_signed_or_missing_sign_not_reported(tmp_path):
    # 未签字（已过期）文档且无 sign.json：不因本开关报错/告警
    r1 = _fixture(tmp_path / "expired", write_sign=False)
    doc = DOC_G1.replace("> 当前状态：已签字", "> 当前状态：已过期").replace(
        "| 当前状态 | 已签字 |", "| 当前状态 | 已过期 |")
    _write(r1, "discovery/g1.md", doc)
    _write(r1, "tasks/T-3001.md", _card().replace(
        "discovery_status: signed", "discovery_status: expired"))
    p1, d1 = _json(r1, "--strict", "--max-sign-age-days", "30")
    assert p1.returncode == 0, p1.stdout
    assert _stale(d1) == []

    # signed 但缺 sign.json：仍走既有缺签字 ERROR，不产生 stale_discovery
    r2 = _fixture(tmp_path / "nosign", write_sign=False)
    p2, d2 = _json(r2, "--max-sign-age-days", "30")
    assert p2.returncode == 1
    assert "missing_sign_record" in {i["code"] for i in d2["issues"]}
    assert _stale(d2) == []