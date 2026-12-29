"""T-1450 本地 HMAC 外部签署凭证：attest sign/verify（fde.attest.hmac/v1）。"""

from __future__ import annotations

import hashlib
import hmac
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DOC = """# Discovery：HMAC 凭证组

> 当前状态：待访谈
> 关联任务组：demo-group
> 业务负责人签字：（待签）

## 字段说明

| 字段 | 内容 | 填写要求 |
|---|---|---|
| 客户原始诉求 | 每周手工拼进度 | 原话 |
| 真实问题假设 | 每周多花 3 小时 | 问题 |
| 伪需求 / 排除项 | 1. 不做权限系统 | 至少 1 条 |
| 最小验证实验 | 一屏看板演示 | 1 周 |
| 成功标准 | 每周少做 3 次手工核对 | 可感知 |
| 业务负责人签字 | （待签） | 与机读行一致 |
| 当前状态 | 待访谈 | 与机读行一致 |
| 关联任务组 | demo-group | 与卡面一致 |
"""

GROUP = "demo-group"
KEY_REL = "proofs/test.key"
KEY_BYTES = b"test-hmac-key-not-secret\n"


def _prep(world, group=GROUP):
    d = world.hive1 / "discovery"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{group}.md").write_bytes(DOC.replace("demo-group", group).encode("utf-8"))
    world.hive("discovery", "sign", group, "--by", "张三", "--role", "业务负责人")


def _key(world, rel=KEY_REL, data=KEY_BYTES):
    p = world.hive1 / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


def _sign(world, group=GROUP, key_rel=KEY_REL, at="2026-12-29T09:00:00+08:00",
          check=True):
    return world.hive(
        "discovery", "attest", "sign", group, "--signer", "李四",
        "--role", "法务", "--key-file", key_rel, "--at", at,
        "--note", "本地 HMAC 测试", check=check)


def test_sign_then_verify_with_key_ok(world):
    _prep(world)
    _key(world)
    p = _sign(world)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "local-hmac" in p.stdout and "fde.attest.hmac" not in p.stdout
    assert KEY_BYTES.decode() not in p.stdout  # 不打印 key 内容

    proof_path = world.hive1 / "proofs" / f"{GROUP}.hmac.json"
    assert proof_path.is_file()
    proof = json.loads(proof_path.read_text(encoding="utf-8"))
    assert proof["schema"] == "fde.attest.hmac/v1"
    assert proof["series"] == GROUP
    assert proof["signer"] == "李四" and proof["role"] == "法务"
    assert proof["at"] == "2026-12-29T09:00:00+08:00"
    assert proof["algorithm"] == "HMAC-SHA256"
    sign_rec = json.loads((world.hive1 / "discovery" / f"{GROUP}.sign.json")
                          .read_text(encoding="utf-8"))
    latest = sign_rec["events"][-1]
    assert proof["doc_sha256"] == latest["doc_sha256"]
    canonical = json.dumps({
        "series": GROUP, "doc_sha256": latest["doc_sha256"],
        "signer": "李四", "role": "法务", "at": "2026-12-29T09:00:00+08:00",
    }, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    expected_mac = hmac.new(KEY_BYTES, canonical, hashlib.sha256).hexdigest()
    assert proof["mac"] == expected_mac

    att = json.loads((world.hive1 / "discovery" / f"{GROUP}.attest.json")
                     .read_text(encoding="utf-8"))
    assert att["schema"] == "fde.attest/v1"
    assert len(att["attests"]) == 1
    item = att["attests"][0]
    assert item["provider"] == "local-hmac" and item["signer"] == "李四"
    assert item["proof"] == f"proofs/{GROUP}.hmac.json"
    assert item["proof_sha256"] == hashlib.sha256(proof_path.read_bytes()).hexdigest()
    assert item["doc_sha256"] == latest["doc_sha256"]
    assert item["note"] == "本地 HMAC 测试"

    from conftest import sh
    log = sh(["git", "-C", str(world.hive1), "log", "-1", "--format=%s"]).stdout
    assert f"discovery: attest sign {GROUP}" in log

    # verify --key-file --json
    v = world.hive("discovery", "attest", "verify", GROUP,
                   "--key-file", KEY_REL, "--json")
    assert v.returncode == 0, v.stdout + v.stderr
    data = json.loads(v.stdout)
    assert data == {
        "ok": True, "series": GROUP, "attest_count": 1,
        "proof_ok": True, "doc_sha_ok": True,
        "mac_checked": True, "mac_ok": True,
    }
    assert KEY_BYTES.decode() not in v.stdout

    # 文本模式通过
    vt = world.hive("discovery", "attest", "verify", GROUP, "--key-file", KEY_REL)
    assert vt.returncode == 0 and "通过" in vt.stdout


def test_verify_without_key_skips_mac(world):
    _prep(world)
    _key(world)
    assert _sign(world).returncode == 0

    vj = world.hive("discovery", "attest", "verify", GROUP, "--json")
    assert vj.returncode == 0, vj.stdout + vj.stderr
    data = json.loads(vj.stdout)
    assert data["ok"] is True
    assert data["mac_checked"] is False and data["mac_ok"] is None
    assert data["proof_ok"] is True and data["doc_sha_ok"] is True
    assert data["attest_count"] == 1


def test_tampered_proof_fails_verify(world):
    _prep(world)
    _key(world)
    assert _sign(world).returncode == 0
    proof_path = world.hive1 / "proofs" / f"{GROUP}.hmac.json"
    proof = json.loads(proof_path.read_text(encoding="utf-8"))
    proof["signer"] = "篡改者"
    proof_path.write_bytes(
        (json.dumps(proof, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))

    r = world.hive("discovery", "attest", "verify", GROUP, "--json", check=False)
    assert r.returncode == 1
    data = json.loads(r.stdout)
    assert data["ok"] is False and data["proof_ok"] is False
    assert data["doc_sha_ok"] is True
    assert data["mac_checked"] is False and data["mac_ok"] is None

    rk = world.hive("discovery", "attest", "verify", GROUP,
                    "--key-file", KEY_REL, "--json", check=False)
    assert rk.returncode == 1
    dk = json.loads(rk.stdout)
    assert dk["ok"] is False and dk["proof_ok"] is False and dk["mac_ok"] is False

    rt = world.hive("discovery", "attest", "verify", GROUP, "--key-file", KEY_REL,
                    check=False)
    assert rt.returncode == 1 and "未通过" in rt.stdout


def test_wrong_key_mac_mismatch(world):
    _prep(world)
    _key(world)
    assert _sign(world).returncode == 0
    _key(world, "proofs/other.key", b"another-wrong-key\n")

    r = world.hive("discovery", "attest", "verify", GROUP,
                   "--key-file", "proofs/other.key", "--json", check=False)
    assert r.returncode == 1
    data = json.loads(r.stdout)
    assert data["ok"] is False
    assert data["mac_checked"] is True and data["mac_ok"] is False
    assert data["proof_ok"] is True and data["doc_sha_ok"] is True


def test_doc_changed_and_renewed_fails_doc_sha(world):
    _prep(world)
    _key(world)
    assert _sign(world).returncode == 0
    doc = world.hive1 / "discovery" / f"{GROUP}.md"
    doc.write_bytes(doc.read_bytes() + b"\n<!-- tamper -->\n")
    world.hive("discovery", "renew", GROUP, "--by", "张三", "--role", "业务负责人")

    r = world.hive("discovery", "attest", "verify", GROUP,
                   "--key-file", KEY_REL, "--json", check=False)
    assert r.returncode == 1
    data = json.loads(r.stdout)
    assert data["ok"] is False and data["doc_sha_ok"] is False


def test_reject_bad_key_files(world):
    _prep(world)
    _key(world, "proofs/empty.key", b"")
    _key(world, "proofs/blank.key", b"  \n")
    outside = world.root / "outside.key"
    outside.write_bytes(b"outside-key")

    bad = [
        "C:/Windows/win.ini",
        str(outside),
        str((world.hive1 / "proofs" / "test.key").resolve()),
        "/etc/passwd",
        "../outside.key",
        "proofs/missing.key",
        "proofs/empty.key",
        "proofs/blank.key",
    ]
    for bad_path in bad:
        r = _sign(world, key_rel=bad_path, check=False)
        assert r.returncode != 0, bad_path
        # sign 失败不留 proof / attest
        assert not (world.hive1 / "proofs" / f"{GROUP}.hmac.json").exists(), bad_path
        assert not (world.hive1 / "discovery" / f"{GROUP}.attest.json").exists(), bad_path

    # 未签字（或无 attest）时 verify 缺省输出 ok=false exit 1；坏 key 路径直接报错
    _key(world)
    v_bad = world.hive("discovery", "attest", "verify", GROUP,
                       "--key-file", "proofs/missing.key", check=False)
    assert v_bad.returncode != 0 and "key 文件不存在" in (v_bad.stdout + v_bad.stderr)
    v_abs = world.hive("discovery", "attest", "verify", GROUP,
                       "--key-file", "C:/Windows/win.ini", check=False)
    assert v_abs.returncode != 0
    v_empty = world.hive("discovery", "attest", "verify", GROUP,
                         "--key-file", "proofs/empty.key", check=False)
    assert v_empty.returncode != 0 and "为空" in (v_empty.stdout + v_empty.stderr)


def test_verify_missing_attest_is_not_ok(world):
    _prep(world)
    r = world.hive("discovery", "attest", "verify", GROUP, "--json", check=False)
    assert r.returncode == 1
    data = json.loads(r.stdout)
    assert data["ok"] is False and data["attest_count"] == 0
    assert data["proof_ok"] is False and data["doc_sha_ok"] is False
    assert data["mac_checked"] is False and data["mac_ok"] is None


def test_sign_requires_valid_doc_and_sign_chain(world):
    # 文档存在但未签字 → 拒绝签发
    d = world.hive1 / "discovery"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{GROUP}.md").write_bytes(DOC.encode("utf-8"))
    _key(world)
    r = _sign(world, check=False)
    assert r.returncode != 0
    assert not (world.hive1 / "proofs" / f"{GROUP}.hmac.json").exists()

    # 签字并 expire 后拒绝签发
    world.hive("discovery", "sign", GROUP, "--by", "张三", "--role", "业务负责人")
    world.hive("discovery", "expire", GROUP, "--reason", "需求变更", "--by", "张三")
    r2 = _sign(world, check=False)
    assert r2.returncode != 0
    assert "expire" in (r2.stdout + r2.stderr) or "过期" in (r2.stdout + r2.stderr)
    assert not (world.hive1 / "proofs" / f"{GROUP}.hmac.json").exists()

    # 缺 --signer / --role 拒绝
    _prep(world, group="g2")
    r3 = world.hive("discovery", "attest", "sign", "g2", "--signer", "李四",
                    "--key-file", KEY_REL, check=False)
    assert r3.returncode != 0