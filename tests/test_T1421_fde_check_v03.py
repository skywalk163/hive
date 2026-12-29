"""T-1421 fde_check v0.3 判据：会签/attest/合同台账/租户 + --require-* 开关。"""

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


def _sign_record(doc_text: str, *, cosigners=True, renew=False) -> str:
    sha = hashlib.sha256(doc_text.encode("utf-8")).hexdigest()
    e1 = {
        "seq": 1, "action": "sign", "signer": "张三", "role": "负责人",
        "at": "2026-12-29T08:00:00+08:00", "note": "",
        "doc_sha256": sha, "prev_hash": "",
    }
    if cosigners:
        e1["cosigners"] = [{"name": "李四", "role": "交付负责人"}]
    e1["hash"] = hive_fde.sign_event_hash(e1)
    events = [e1]
    if renew:
        e2 = {
            "seq": 2, "action": "renew", "signer": "张三", "role": "负责人",
            "at": "2026-12-29T09:00:00+08:00", "note": "续签",
            "doc_sha256": sha, "prev_hash": e1["hash"],
        }
        if cosigners:
            e2["cosigners"] = [{"name": "李四", "role": "交付负责人"}]
        e2["hash"] = hive_fde.sign_event_hash(e2)
        events.append(e2)
    return json.dumps({
        "schema": "fde.sign/v1", "series": "g1", "doc": "discovery/g1.md",
        "events": events,
    }, ensure_ascii=False, indent=2)


def _card(*, state="done", demo_ref=True) -> str:
    lines = ["---", "id: T-3001", "title: 卡 T-3001", "repo: hive",
             f"state: {state}",
             "discovery_ref: discovery/g1.md",
             "discovery_status: signed",
             "business_outcome: 每周少做 3 次手工核对",
             "series: g1"]
    if demo_ref:
        lines.append("demo_ref: docs/demo.md")
    lines += ["---", "", "# 卡 T-3001", ""]
    return "\n".join(lines)


def _fixture(root: Path, *, cosigners=True, attest=True, contract=True,
             tenant=True, demo_ref=True, renew=False, card_state="done") -> Path:
    doc_sha = hashlib.sha256(DOC_G1.encode("utf-8")).hexdigest()
    _write(root, "discovery/g1.md", DOC_G1)
    _write(root, "discovery/g1.sign.json",
           _sign_record(DOC_G1, cosigners=cosigners, renew=renew))
    _write(root, "plans/g1-plan.md", PLAN_OK)
    _write(root, "tasks/T-3001.md", _card(state=card_state, demo_ref=demo_ref))
    proof = _write(root, "proofs/proof.txt", "external signed proof\n")
    if attest:
        _write(root, "discovery/g1.attest.json", json.dumps({
            "schema": "fde.attest/v1", "series": "g1", "doc": "discovery/g1.md",
            "attests": [{
                "seq": 1, "provider": "local-hmac", "signer": "张三",
                "at": "2026-12-29T08:30:00+08:00",
                "doc_sha256": doc_sha,
                "proof": "proofs/proof.txt",
                "proof_sha256": hashlib.sha256(proof.read_bytes()).hexdigest(),
                "note": "",
            }],
        }, ensure_ascii=False, indent=2))
    if contract:
        _write(root, "contracts/g1.json", json.dumps({
            "schema": "fde.contract/v1", "series": "g1", "customer": "客户A",
            "contract_no": "HT-001", "scope": "演示", "start": "2026-12-01",
            "end": "2027-03-31", "status": "active",
            "deliverables": ["简报"],
        }, ensure_ascii=False, indent=2))
    if tenant:
        _write(root, "tenants/t1.json", json.dumps({
            "schema": "fde.tenant/v1", "tenant": "t1", "name": "租户一",
            "series": ["g1"], "status": "active",
        }, ensure_ascii=False, indent=2))
    return root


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


def _levels(data, code):
    return [i["level"] for i in data["issues"] if i["code"] == code]


def test_full_fixture_all_requires_pass_strict(tmp_path):
    root = _fixture(tmp_path)
    p, d = _json(
        root, "--strict", "--require-cosign", "--require-attest",
        "--require-contract", "--require-demo")
    assert p.returncode == 0, p.stdout
    assert d["ok"] is True and d["errors"] == 0 and d["warnings"] == 0
    assert d["issues"] == []
    assert set(d) >= {"errors", "warnings", "issues", "strict", "ok"}

    # 默认选项也不产生任何新告警
    p0, d0 = _json(root)
    assert p0.returncode == 0 and d0["issues"] == []


def test_default_old_fixture_no_new_warnings(tmp_path):
    root = _fixture(tmp_path, cosigners=False, attest=False, contract=False,
                    tenant=False, demo_ref=False)
    p, d = _json(root)
    assert p.returncode == 0, p.stdout
    assert d["errors"] == 0 and d["warnings"] == 0 and d["issues"] == []
    ps, ds = _json(root, "--strict")
    assert ps.returncode == 0 and ds["ok"] is True


def test_require_cosign_positive_negative(tmp_path):
    bad = _fixture(tmp_path / "bad", cosigners=False)
    p, d = _json(bad, "--require-cosign")
    assert p.returncode == 0
    assert "missing_cosigner" in _codes(d) and _levels(d, "missing_cosigner") == ["WARN"]
    ps, ds = _json(bad, "--require-cosign", "--strict")
    assert ps.returncode == 1 and ds["ok"] is False

    ok = _fixture(tmp_path / "ok", cosigners=True)
    p2, d2 = _json(ok, "--require-cosign", "--strict")
    assert p2.returncode == 0 and "missing_cosigner" not in _codes(d2)


def test_require_attest_positive_negative(tmp_path):
    bad = _fixture(tmp_path / "bad", attest=False)
    p, d = _json(bad, "--require-attest")
    assert p.returncode == 0
    assert "missing_attest" in _codes(d) and _levels(d, "missing_attest") == ["WARN"]
    ps, _ = _json(bad, "--require-attest", "--strict")
    assert ps.returncode == 1

    ok = _fixture(tmp_path / "ok", attest=True)
    p2, d2 = _json(ok, "--require-attest", "--strict")
    assert p2.returncode == 0 and "missing_attest" not in _codes(d2)


def test_require_contract_positive_negative(tmp_path):
    bad = _fixture(tmp_path / "bad", contract=False)
    p, d = _json(bad, "--require-contract")
    assert p.returncode == 0
    assert "missing_contract" in _codes(d) and _levels(d, "missing_contract") == ["WARN"]
    ps, _ = _json(bad, "--require-contract", "--strict")
    assert ps.returncode == 1

    ok = _fixture(tmp_path / "ok", contract=True)
    p2, d2 = _json(ok, "--require-contract", "--strict")
    assert p2.returncode == 0 and "missing_contract" not in _codes(d2)


def test_require_demo_positive_negative(tmp_path):
    bad = _fixture(tmp_path / "bad", demo_ref=False, card_state="done")
    p, d = _json(bad, "--require-demo")
    assert p.returncode == 0
    assert "missing_demo_ref" in _codes(d)
    assert _levels(d, "missing_demo_ref") == ["WARN"]
    assert any(i["task"] == "T-3001" and i["code"] == "missing_demo_ref"
               for i in d["issues"])
    ps, _ = _json(bad, "--require-demo", "--strict")
    assert ps.returncode == 1

    ok = _fixture(tmp_path / "ok", demo_ref=True)
    p2, d2 = _json(ok, "--require-demo", "--strict")
    assert p2.returncode == 0 and "missing_demo_ref" not in _codes(d2)

    # 只有 done 卡才算缺失；ready 卡无 demo_ref 不告警
    ready = _fixture(tmp_path / "ready", demo_ref=False, card_state="ready")
    p3, d3 = _json(ready, "--require-demo", "--strict")
    assert p3.returncode == 0 and "missing_demo_ref" not in _codes(d3)


def test_attest_errors_without_switches(tmp_path):
    # proof 缺失
    r1 = _fixture(tmp_path / "miss")
    (r1 / "proofs" / "proof.txt").unlink()
    p1, d1 = _json(r1)
    assert p1.returncode == 1
    assert "attest_proof_missing" in _codes(d1)
    assert _levels(d1, "attest_proof_missing") == ["ERROR"]

    # proof 被改
    r2 = _fixture(tmp_path / "tamper-proof")
    (r2 / "proofs" / "proof.txt").write_bytes(b"changed proof\n")
    p2, d2 = _json(r2)
    assert p2.returncode == 1
    assert "attest_proof_mismatch" in _codes(d2)
    assert _levels(d2, "attest_proof_mismatch") == ["ERROR"]

    # doc_sha256 与最新有效签字不一致
    r3 = _fixture(tmp_path / "doc-mismatch")
    ap = r3 / "discovery" / "g1.attest.json"
    rec = json.loads(ap.read_text(encoding="utf-8"))
    rec["attests"][0]["doc_sha256"] = "f" * 64
    ap.write_bytes(json.dumps(rec, ensure_ascii=False).encode("utf-8"))
    p3, d3 = _json(r3)
    assert p3.returncode == 1
    assert "attest_doc_mismatch" in _codes(d3)
    assert _levels(d3, "attest_doc_mismatch") == ["ERROR"]


def test_contract_invalid_error(tmp_path):
    root = _fixture(tmp_path)
    _write(root, "contracts/bad.json", json.dumps({
        "schema": "fde.contract/v1", "series": "bad", "customer": "c",
        "contract_no": "n", "scope": "s", "start": "2026-12-31",
        "end": "2026-12-01", "status": "active", "deliverables": [],
    }, ensure_ascii=False))
    p, d = _json(root)
    assert p.returncode == 1
    assert "contract_invalid" in _codes(d)
    assert _levels(d, "contract_invalid") == ["ERROR"]
    assert any("bad" in i["message"] for i in d["issues"])


def test_tenant_invalid_and_conflict_error(tmp_path):
    root = _fixture(tmp_path)
    _write(root, "tenants/bad.json", json.dumps({
        "schema": "fde.tenant/v0", "tenant": "other", "name": "",
        "series": [], "status": "zzz",
    }, ensure_ascii=False))
    _write(root, "tenants/t2.json", json.dumps({
        "schema": "fde.tenant/v1", "tenant": "t2", "name": "租户二",
        "series": ["g1"], "status": "active",
    }, ensure_ascii=False))
    p, d = _json(root)
    assert p.returncode == 1
    assert "tenant_invalid" in _codes(d)
    assert "tenant_conflict" in _codes(d)
    assert _levels(d, "tenant_invalid") and set(_levels(d, "tenant_invalid")) == {"ERROR"}
    assert _levels(d, "tenant_conflict") == ["ERROR"]
    assert any("g1" in i["message"] for i in d["issues"]
               if i["code"] == "tenant_conflict")


def test_renew_treated_as_valid_sign(tmp_path):
    root = _fixture(tmp_path, renew=True, cosigners=True)
    p, d = _json(root, "--strict", "--require-cosign", "--require-attest",
                 "--require-contract", "--require-demo")
    assert p.returncode == 0, p.stdout
    assert d["errors"] == 0 and d["warnings"] == 0
    assert "sign_chain_broken" not in _codes(d)
    assert "sign_not_active" not in _codes(d)


def test_json_issue_shape_stable(tmp_path):
    root = _fixture(tmp_path, demo_ref=False)
    p, d = _json(root, "--require-demo")
    assert p.returncode == 0
    assert "ok" in d and "strict" in d
    assert isinstance(d["errors"], int) and isinstance(d["warnings"], int)
    assert isinstance(d["issues"], list)
    for item in d["issues"]:
        assert set(item) >= {"level", "code", "task", "message"}