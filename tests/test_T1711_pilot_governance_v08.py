"""T-1711 fde-v08 收官治理数据补齐：合同台账 / 租户归属 / local-hmac 外部凭证（纯静态，不调用 git）。"""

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

CONTRACT = ROOT / "contracts" / "fde-v08.json"
TENANT = ROOT / "tenants" / "default.json"
ATTEST = ROOT / "discovery" / "fde-v08.attest.json"
HMAC_PROOF = ROOT / "proofs" / "fde-v08.hmac.json"
KEY = ROOT / "proofs" / "pilot-demo.key"
SIGN = ROOT / "discovery" / "fde-v08.sign.json"
DOC = ROOT / "discovery" / "fde-v08.md"


def _load(path: Path) -> dict:
    assert path.is_file(), f"缺少文件：{path.relative_to(ROOT)}"
    raw = path.read_bytes()
    assert b"\r\n" not in raw, f"{path.name} 含 CRLF（应使用 LF）"
    data = json.loads(raw.decode("utf-8"))
    assert isinstance(data, dict), f"{path.name} 不是 JSON 对象"
    return data


def test_contract_ledger_exists_and_valid():
    data = _load(CONTRACT)
    errors = hive_contract.validate_contract_data(data, "fde-v08")
    assert errors == [], f"合同台账字段非法：{errors}"
    assert data["schema"] == "fde.contract/v1"
    assert data["series"] == "fde-v08"
    assert data["customer"].strip() and data["contract_no"].strip()
    assert data["scope"].strip()
    assert "v0.8" in data["scope"] and "收官" in data["scope"]
    assert data["start"] <= data["end"]
    assert data["status"] == "active"
    assert isinstance(data["deliverables"], list) and len(data["deliverables"]) >= 2


def test_tenant_assigned_and_valid():
    data = _load(TENANT)
    errors = hive_tenant.validate_tenant_data(data, "default")
    assert errors == [], f"租户档案字段非法：{errors}"
    assert data["schema"] == "fde.tenant/v1"
    assert data["tenant"] == "default"
    assert data["name"].strip()
    assert "fde-v02" in data["series"] and "fde-v08" in data["series"]
    assert "fde-v07" in data["series"]
    assert data["status"] == "active"
    assert hive_tenant.tenancy_issues(ROOT) == []


def test_attest_and_hmac_proof_consistency():
    att = _load(ATTEST)
    proof = _load(HMAC_PROOF)
    assert att["schema"] == "fde.attest/v1"
    assert att["series"] == "fde-v08"
    assert att["doc"] == "discovery/fde-v08.md"
    assert isinstance(att.get("attests"), list) and att["attests"]
    item = att["attests"][-1]
    assert item["provider"] == "local-hmac"
    assert item["signer"] == "skywalk"
    assert proof["signer"] == "skywalk" and proof["role"] == "项目负责人"
    assert item["proof"] == "proofs/fde-v08.hmac.json"
    proof_sha = hashlib.sha256(HMAC_PROOF.read_bytes()).hexdigest()
    assert item["proof_sha256"] == proof_sha, "attest proof_sha256 与 proof 实际 sha256 不一致"
    assert proof["schema"] == "fde.attest.hmac/v1"
    assert proof["series"] == "fde-v08"
    assert proof["algorithm"] == "HMAC-SHA256"
    sign_rec = _load(SIGN)
    latest = sign_rec["events"][-1]
    assert item["doc_sha256"] == latest["doc_sha256"], (
        "attest doc_sha256 与 discovery/fde-v08.sign.json 最新事件不一致")
    assert proof["doc_sha256"] == latest["doc_sha256"]
    key_bytes = KEY.read_bytes()
    canonical = hive_discovery.hmac_canonical(
        proof["series"], proof["doc_sha256"], proof["signer"], proof["role"], proof["at"])
    assert hive_discovery.hmac_signature(key_bytes, canonical) == proof["mac"]
    r = hive_discovery.attest_verify(ROOT, "fde-v08",
                                     key_file="proofs/pilot-demo.key")
    assert r["ok"] is True and r["mac_ok"] is True


def test_doc_and_sign_chain_untouched():
    # 不改 discovery 正文与 sign.json 签字链：仍为 signed 且校验通过；不虚构会签人
    text = DOC.read_text(encoding="utf-8")
    assert "当前状态：已签字" in text
    machine = hive_discovery.validate_doc_content(text) if hasattr(
        hive_discovery, "validate_doc_content") else None
    assert machine is None or machine == []
    rec = _load(SIGN)
    assert not any(ev.get("cosigners") for ev in rec["events"]), "不应虚构会签人"
    vr = hive_discovery.verify_sign_chain(rec) if hasattr(
        hive_discovery, "verify_sign_chain") else None
    assert vr is None or vr.get("ok") is True


def test_checklist_governance_items_all_pass():
    # 治理数据补齐后 fde-v08 检查清单的治理项全部通过；
    # verify_cards_done 需等 T-1715~T-1718 收尾卡完成后复验，这里只做类型合法性检查。
    import hive_fde_checklist  # noqa: E402
    out = hive_fde_checklist.build_checklist(ROOT, "fde-v08")
    assert out["schema"] == "fde.checklist/v1"
    by_key = {it.get("key"): it for it in out["items"]}
    for key in ("discovery_signed", "plan_exists", "contract_exists",
                "tenant_assigned", "attest_valid", "sign_fresh",
                "demo_coverage"):
        assert key in by_key, f"清单缺少项：{key}"
        assert by_key[key].get("level") == "pass", f"{key} 未通过：{by_key[key]}"
    assert "verify_cards_done" in by_key
    assert by_key["verify_cards_done"].get("level") in ("pass", "fail")


def test_demo_key_file_is_non_sensitive_and_no_crlf():
    assert KEY.is_file(), "缺少演示 key 文件 proofs/pilot-demo.key"
    raw = KEY.read_bytes()
    assert b"\r\n" not in raw
    text = raw.decode("utf-8")
    low = text.lower()
    assert "demo" in low and "not a secret" in low, "key 文件应明确标注演示/非敏感用途"
    assert not re.search(r"[A-Za-z0-9+/]{40,}", text), "key 文件不应含长 token 样式串"
    assert not re.search(r"\b[A-Fa-f0-9]{32,}\b", text), "key 文件不应含长十六进制 token"
    for marker in ("sk-", "ghp_", "AKIA", "Bearer "):
        assert marker not in text, f"key 文件不应含真实凭证样式：{marker}"
    key_line = [ln for ln in text.splitlines()
                if ln.strip() and not ln.strip().startswith("#")][0].strip()
    for p in (CONTRACT, TENANT, ATTEST, HMAC_PROOF):
        body = p.read_text(encoding="utf-8")
        assert key_line not in body, f"{p.name} 不应包含演示 key 原文"
