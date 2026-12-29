"""T-1478 fde-v03 试点治理数据：合同台账 / 租户归属 / local-hmac 外部凭证（纯静态，不调用 git）。"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import hive_contract  # noqa: E402
import hive_discovery  # noqa: E402
import hive_tenant  # noqa: E402

CONTRACT = ROOT / "contracts" / "fde-v03.json"
TENANT = ROOT / "tenants" / "default.json"
ATTEST = ROOT / "discovery" / "fde-v03.attest.json"
HMAC_PROOF = ROOT / "proofs" / "fde-v03.hmac.json"
KEY = ROOT / "proofs" / "pilot-demo.key"
SIGN = ROOT / "discovery" / "fde-v03.sign.json"


def _load(path: Path) -> dict:
    assert path.is_file(), f"缺少文件：{path.relative_to(ROOT)}"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"{path.name} 不是 JSON 对象"
    return data


def test_contract_ledger_exists_and_valid():
    data = _load(CONTRACT)
    errors = hive_contract.validate_contract_data(data, "fde-v03")
    assert errors == [], f"合同台账字段非法：{errors}"
    assert data["schema"] == "fde.contract/v1"
    assert data["customer"].strip() and data["contract_no"].strip()
    assert data["scope"].strip()
    assert data["start"] <= data["end"]
    assert data["status"] == "active"
    assert isinstance(data["deliverables"], list) and len(data["deliverables"]) >= 2


def test_tenant_exists_and_valid():
    data = _load(TENANT)
    errors = hive_tenant.validate_tenant_data(data, "default")
    assert errors == [], f"租户档案字段非法：{errors}"
    assert data["schema"] == "fde.tenant/v1"
    assert data["tenant"] == "default"
    assert data["name"].strip()
    assert "fde-v02" in data["series"] and "fde-v03" in data["series"]
    assert data["status"] == "active"
    # 全仓租户冲突校验（无冲突）
    assert hive_tenant.tenancy_issues(ROOT) == []


def test_attest_and_hmac_proof_consistency():
    att = _load(ATTEST)
    proof = _load(HMAC_PROOF)
    assert att["schema"] == "fde.attest/v1"
    assert att["series"] == "fde-v03"
    assert att["doc"] == "discovery/fde-v03.md"
    assert isinstance(att.get("attests"), list) and att["attests"]
    item = att["attests"][-1]
    assert item["provider"] == "local-hmac"
    assert item["signer"] == "skywalk"
    assert item["proof"] == "proofs/fde-v03.hmac.json"
    proof_sha = hashlib.sha256(HMAC_PROOF.read_bytes()).hexdigest()
    assert item["proof_sha256"] == proof_sha, "attest proof_sha256 与 proof 实际 sha256 不一致"
    assert proof["schema"] == "fde.attest.hmac/v1"
    assert proof["series"] == "fde-v03"
    assert proof["algorithm"] == "HMAC-SHA256"
    sign_rec = _load(SIGN)
    latest = sign_rec["events"][-1]
    assert item["doc_sha256"] == latest["doc_sha256"], (
        "attest doc_sha256 与 discovery/fde-v03.sign.json 最新事件不一致")
    assert proof["doc_sha256"] == latest["doc_sha256"]
    # 用演示 key 重算并核对 MAC
    key_bytes = KEY.read_bytes()
    canonical = hive_discovery.hmac_canonical(
        proof["series"], proof["doc_sha256"], proof["signer"], proof["role"], proof["at"])
    assert hive_discovery.hmac_signature(key_bytes, canonical) == proof["mac"]


def test_demo_key_file_is_non_sensitive():
    assert KEY.is_file(), "缺少演示 key 文件 proofs/pilot-demo.key"
    text = KEY.read_text(encoding="utf-8")
    low = text.lower()
    assert "demo" in low and "not a secret" in low, "key 文件应明确标注演示/非敏感用途"
    assert not re.search(r"[A-Za-z0-9+/]{40,}", text), "key 文件不应含长 token 样式串"
    assert not re.search(r"\b[A-Fa-f0-9]{32,}\b", text), "key 文件不应含长十六进制 token"
    for marker in ("sk-", "ghp_", "AKIA", "Bearer "):
        assert marker not in text, f"key 文件不应含真实凭证样式：{marker}"