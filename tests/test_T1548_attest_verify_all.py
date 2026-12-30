"""T-1548 判据：批量凭证验签 hive discovery attest verify --all [--key-file] [--json]。"""

from __future__ import annotations

import json
from pathlib import Path

DOC = """# Discovery：{group}

> 当前状态：待访谈
> 关联任务组：{group}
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
| 关联任务组 | {group} | 与卡面一致 |
"""

KEY_REL = "proofs/test.key"
KEY_BYTES = b"test-hmac-key-not-secret\n"


def _prep(world, group: str):
    d = world.hive1 / "discovery"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{group}.md").write_bytes(DOC.format(group=group).encode("utf-8"))
    p = world.hive("discovery", "sign", group, "--by", "张三", "--role", "业务负责人")
    assert p.returncode == 0, p.stdout + p.stderr


def _key(world, rel: str = KEY_REL, data: bytes = KEY_BYTES):
    p = world.hive1 / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)


def _sign(world, group: str, at: str = "2026-12-29T09:00:00+08:00"):
    p = world.hive(
        "discovery", "attest", "sign", group, "--signer", "李四",
        "--role", "法务", "--key-file", KEY_REL, "--at", at,
        "--note", "本地 HMAC 测试")
    assert p.returncode == 0, p.stdout + p.stderr


def test_verify_all_passes_two_groups(world):
    for g in ("g1", "g2"):
        _prep(world, g)
    _key(world)
    _sign(world, "g1")
    _sign(world, "g2")

    p = world.hive("discovery", "attest", "verify", "--all",
                   "--key-file", KEY_REL, "--json", check=False)
    assert p.returncode == 0, p.stdout + p.stderr
    d = json.loads(p.stdout)
    assert d["schema"] == "fde.attest.verify.all/v1"
    assert d["ok"] is True
    assert d["checked"] == 2 and d["passed"] == 2
    assert d["failed"] == [] and d["revoked"] == []

    # 不带 --key-file：只校验 proof/doc_sha（既有语义），仍全通过
    p2 = world.hive("discovery", "attest", "verify", "--all", "--json",
                    check=False)
    assert p2.returncode == 0, p2.stdout + p2.stderr
    d2 = json.loads(p2.stdout)
    assert d2["ok"] is True and d2["passed"] == 2

    # 文本输出
    pt = world.hive("discovery", "attest", "verify", "--all",
                    "--key-file", KEY_REL, check=False)
    assert pt.returncode == 0
    assert "fde.attest.verify.all/v1" in pt.stdout and "通过" in pt.stdout

    # 单组 target 用法与输出不变
    s = world.hive("discovery", "attest", "verify", "g1", "--key-file", KEY_REL,
                   "--json", check=False)
    assert s.returncode == 0, s.stdout + s.stderr
    sd = json.loads(s.stdout)
    for key in ("ok", "series", "attest_count", "proof_ok", "doc_sha_ok",
                "mac_checked", "mac_ok"):
        assert key in sd
    assert sd["series"] == "g1" and sd["ok"] is True and sd["mac_ok"] is True


def test_verify_all_empty_world_exit_zero(world):
    p = world.hive("discovery", "attest", "verify", "--all", "--json",
                   check=False)
    assert p.returncode == 0, p.stdout + p.stderr
    d = json.loads(p.stdout)
    assert d["schema"] == "fde.attest.verify.all/v1"
    assert d["ok"] is True and d["checked"] == 0 and d["passed"] == 0
    assert d["failed"] == [] and d["revoked"] == []


def test_verify_all_revoked_group_lists_and_exits_one(world):
    for g in ("g1", "g2"):
        _prep(world, g)
    _key(world)
    _sign(world, "g1")
    _sign(world, "g2")
    rv = world.hive("discovery", "attest", "revoke", "g2",
                    "--reason", "签署人离职", "--by", "王五")
    assert rv.returncode == 0, rv.stdout + rv.stderr

    p = world.hive("discovery", "attest", "verify", "--all",
                   "--key-file", KEY_REL, "--json", check=False)
    assert p.returncode == 1, p.stdout + p.stderr
    d = json.loads(p.stdout)
    assert d["ok"] is False
    assert d["checked"] == 2 and d["passed"] == 1
    assert d["revoked"] == ["g2"]
    assert len(d["failed"]) == 1
    assert d["failed"][0]["series"] == "g2"
    assert "吊销" in d["failed"][0]["reason"]

    pt = world.hive("discovery", "attest", "verify", "--all",
                    "--key-file", KEY_REL, check=False)
    assert pt.returncode == 1
    assert "未通过" in pt.stdout and "g2" in pt.stdout and "已吊销" in pt.stdout


def test_verify_all_reports_tampered_proof_and_wrong_key(world):
    for g in ("g1", "g2", "g3"):
        _prep(world, g)
    _key(world)
    _sign(world, "g1")
    _sign(world, "g2")
    _sign(world, "g3")
    # g2：篡改 proof 文件 → proof 哈希不符
    proof2 = world.hive1 / "proofs" / "g2.hmac.json"
    proof2.write_bytes(proof2.read_bytes() + b" ")
    # g3：用另一把 key 签发，再用正确 key 校验 → MAC 不过
    other_key = "proofs/other.key"
    _key(world, other_key, b"another-key-bytes\n")
    (world.hive1 / "discovery" / "g3.attest.json").unlink()
    (world.hive1 / "proofs" / "g3.hmac.json").unlink()
    p3 = world.hive("discovery", "attest", "sign", "g3", "--signer", "李四",
                    "--role", "法务", "--key-file", other_key)
    assert p3.returncode == 0, p3.stdout + p3.stderr

    p = world.hive("discovery", "attest", "verify", "--all",
                   "--key-file", KEY_REL, "--json", check=False)
    assert p.returncode == 1, p.stdout + p.stderr
    d = json.loads(p.stdout)
    assert d["ok"] is False
    assert d["checked"] == 3 and d["passed"] == 1
    assert d["revoked"] == []
    reasons = {it["series"]: it["reason"] for it in d["failed"]}
    assert set(reasons) == {"g2", "g3"}
    assert "proof" in reasons["g2"]
    assert "MAC" in reasons["g3"]


def test_verify_all_bad_key_file_errors(world):
    _prep(world, "g1")
    _key(world)
    _sign(world, "g1")
    bad = world.hive("discovery", "attest", "verify", "--all",
                     "--key-file", "proofs/missing.key", "--json", check=False)
    assert bad.returncode != 0
    assert "key" in (bad.stdout + bad.stderr).lower()