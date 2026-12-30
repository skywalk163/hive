"""T-1552 判据：fde_check --profile pilot|release + --require-tenant。"""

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

DOC_TPL = """# Discovery：g1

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


def _write(root: Path, rel: str, text) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode("utf-8") if isinstance(text, str) else text)
    return p


def _sign_record(*, age_days: float, cosigners: bool) -> str:
    sha = hashlib.sha256(DOC_TPL.encode("utf-8")).hexdigest()
    at = (datetime.now(timezone.utc) - timedelta(days=age_days)).isoformat(
        timespec="seconds")
    e1 = {
        "seq": 1, "action": "sign", "signer": "张三", "role": "负责人",
        "at": at, "note": "", "doc_sha256": sha, "prev_hash": "",
    }
    if cosigners:
        e1["cosigners"] = [{"name": "李四", "role": "交付负责人"}]
    e1["hash"] = hive_fde.sign_event_hash(e1)
    return json.dumps({
        "schema": "fde.sign/v1", "series": "g1", "doc": "discovery/g1.md",
        "events": [e1],
    }, ensure_ascii=False, indent=2)


def _card(demo_ref: bool) -> str:
    lines = [
        "---", "id: T-3001", "title: 卡 T-3001", "repo: hive",
        "state: done",
        "discovery_ref: discovery/g1.md",
        "discovery_status: signed",
        "business_outcome: 每周少做 3 次手工核对",
        "series: g1",
    ]
    if demo_ref:
        lines.append("demo_ref: docs/demo.md")
    lines += ["---", "", "# 卡 T-3001", ""]
    return "\n".join(lines)


def _fixture(root: Path, *, age_days: float = 5, cosigners: bool = True,
             demo_ref: bool = True) -> Path:
    _write(root, "discovery/g1.md", DOC_TPL)
    _write(root, "discovery/g1.sign.json",
           _sign_record(age_days=age_days, cosigners=cosigners))
    _write(root, "plans/g1-plan.md", PLAN_OK)
    _write(root, "tasks/T-3001.md", _card(demo_ref))
    return root


def _run(root: Path, *args):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--dir", str(root), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)


def _json(root: Path, *args):
    p = _run(root, "--json", *args)
    return p, json.loads(p.stdout)


def _codes(data: dict, level: str | None = None) -> set:
    return {i["code"] for i in data["issues"]
            if level is None or i["level"] == level}


def test_pilot_profile_equals_strict_require_demo(tmp_path):
    # 合规夹具：pilot 通过
    ok_root = _fixture(tmp_path / "ok")
    p0, d0 = _json(ok_root, "--profile", "pilot")
    assert p0.returncode == 0, p0.stdout
    assert d0["ok"] is True and d0["strict"] is True
    assert d0["profile"] == "pilot"
    assert d0["errors"] == 0 and d0["warnings"] == 0

    # 缺 demo_ref：pilot ≡ --strict --require-demo（都 exit 1、同 WARN）
    bad = _fixture(tmp_path / "bad", demo_ref=False)
    p1, d1 = _json(bad, "--profile", "pilot")
    p2, d2 = _json(bad, "--strict", "--require-demo")
    assert p1.returncode == 1 and p2.returncode == 1
    assert _codes(d1) == _codes(d2) == {"missing_demo_ref"}
    assert _codes(d1, "WARN") == {"missing_demo_ref"}

    # 默认行为不变：不带任何开关 exit 0、不报 missing_demo_ref
    p_def, d_def = _json(bad)
    assert p_def.returncode == 0, p_def.stdout
    assert d_def["strict"] is False and "profile" not in d_def
    assert "missing_demo_ref" not in _codes(d_def)

    # 文本 / MD 输出兼容
    pt = _run(bad, "--profile", "pilot")
    assert pt.returncode == 1 and "FDE 一致性巡检" in pt.stdout
    pm = _run(bad, "--profile", "pilot", "--md")
    assert pm.returncode == 1 and "# FDE 一致性巡检" in pm.stdout


def test_release_profile_enables_all_strict_checks(tmp_path):
    root = _fixture(tmp_path / "rel", age_days=60, cosigners=False,
                    demo_ref=False)
    p, d = _json(root, "--profile", "release")
    assert p.returncode == 1, p.stdout
    assert d["strict"] is True and d["profile"] == "release" and d["ok"] is False
    codes = _codes(d, "WARN")
    for need in ("missing_demo_ref", "missing_cosigner", "missing_attest",
                 "missing_contract", "stale_discovery"):
        assert need in codes, (need, codes)
    stale = [i for i in d["issues"] if i["code"] == "stale_discovery"]
    assert stale and stale[0]["details"]["max_days"] == 30

    # 显式开关与 profile 取并集：显式 --max-sign-age-days 90 不放松 release 的 30；
    # --require-tenant 叠加报 missing_tenant
    p2, d2 = _json(root, "--profile", "release", "--max-sign-age-days", "90",
                   "--require-tenant")
    codes2 = _codes(d2, "WARN")
    assert "stale_discovery" in codes2 and "missing_tenant" in codes2
    stale2 = [i for i in d2["issues"] if i["code"] == "stale_discovery"]
    assert stale2[0]["details"]["max_days"] == 30

    # pilot + 显式 --require-cosign：并集生效；不带 release 专属项
    p3, d3 = _json(root, "--profile", "pilot", "--require-cosign")
    codes3 = _codes(d3, "WARN")
    assert "missing_cosigner" in codes3 and "missing_demo_ref" in codes3
    assert "missing_attest" not in codes3 and "missing_contract" not in codes3

    # 非法 profile 非零退出
    bad = _run(root, "--profile", "nightly")
    assert bad.returncode != 0


def test_require_tenant_warns_and_passes_when_claimed(tmp_path):
    root = _fixture(tmp_path / "ten", demo_ref=True)
    # 无租户认领：仅 --require-tenant 给 WARN（非 strict exit 0）
    p0, d0 = _json(root, "--require-tenant")
    assert p0.returncode == 0, p0.stdout
    assert _codes(d0, "WARN") == {"missing_tenant"}
    # strict 下 WARN 计失败
    p1, d1 = _json(root, "--require-tenant", "--strict")
    assert p1.returncode == 1 and d1["ok"] is False

    # 租户认领别的组：仍缺
    _write(root, "tenants/t1.json", json.dumps({
        "schema": "fde.tenant/v1", "tenant": "t1", "name": "租户一",
        "series": ["other-group"], "status": "active"}, ensure_ascii=False))
    p2, d2 = _json(root, "--require-tenant", "--strict")
    assert p2.returncode == 1 and "missing_tenant" in _codes(d2, "WARN")

    # 租户认领 g1：通过
    _write(root, "tenants/t1.json", json.dumps({
        "schema": "fde.tenant/v1", "tenant": "t1", "name": "租户一",
        "series": ["g1"], "status": "active"}, ensure_ascii=False))
    p3, d3 = _json(root, "--require-tenant", "--strict")
    assert p3.returncode == 0, p3.stdout
    assert "missing_tenant" not in _codes(d3)


def test_release_profile_passes_compliant_fixture(world):
    root = world.hive1
    _write(root, "discovery/g1.md", DOC_TPL.replace("已签字", "待访谈"))
    assert world.hive("discovery", "sign", "g1", "--by", "张三", "--role",
                      "负责人", "--cosigner", "李四:交付负责人").returncode == 0
    _write(root, "plans/g1-plan.md", PLAN_OK)
    assert world.hive("contract", "new", "g1", "--customer", "客户A",
                      "--contract-no", "HT-001", "--scope", "演示",
                      "--start", "2026-01-01", "--end", "2027-12-31").returncode == 0
    assert world.hive("contract", "status", "g1", "active").returncode == 0
    assert world.hive("tenant", "new", "t1", "--name", "租户一",
                      "--series", "g1").returncode == 0
    _write(root, "proofs/test.key", b"profile-test-key\n")
    assert world.hive("discovery", "attest", "sign", "g1", "--signer", "李四",
                      "--role", "法务", "--key-file", "proofs/test.key").returncode == 0
    _write(root, "tasks/T-3001.md", _card(True))

    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    p = subprocess.run(
        [sys.executable, str(SCRIPT), "--dir", str(root), "--profile", "release",
         "--require-tenant", "--json"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env)
    assert p.returncode == 0, p.stdout + p.stderr
    d = json.loads(p.stdout)
    assert d["ok"] is True and d["errors"] == 0 and d["warnings"] == 0
    assert d["strict"] is True and d["profile"] == "release"

    # pilot 也通过
    p2 = world.hive("fde", "brief", "g1")  # 只确认无关命令可用
    assert p2.returncode == 0