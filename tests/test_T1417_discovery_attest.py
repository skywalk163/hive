"""T-1417 外部签署凭证判据：attest add/show + fde.attest/v1 + fde_check 校验/--require-attest。"""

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

DOC = """# Discovery：凭证组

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


def _prep(world, group="demo-group") -> Path:
    d = world.hive1 / "discovery"
    d.mkdir(parents=True, exist_ok=True)
    doc = d / f"{group}.md"
    doc.write_bytes(DOC.replace("demo-group", group).encode("utf-8"))
    return doc


def _sign(world, group="demo-group"):
    return world.hive("discovery", "sign", group, "--by", "张三",
                      "--role", "业务负责人")


def _proof(world, rel="proofs/contract-sign.pdf", data=b"signed-pdf-bytes-LF\n"):
    p = world.hive1 / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


def test_attest_add_show_and_structure(world):
    _prep(world)
    _sign(world)
    proof = _proof(world)
    p = world.hive("discovery", "attest", "add", "demo-group",
                   "--provider", "local-hmac", "--signer", "张三",
                   "--file", "proofs/contract-sign.pdf",
                   "--at", "2026-12-29T09:00:00+08:00", "--note", "线下原件")
    assert p.returncode == 0, p.stdout + p.stderr
    assert "seq=1" in p.stdout and "local-hmac" in p.stdout

    sign_rec = json.loads((world.hive1 / "discovery" / "demo-group.sign.json")
                          .read_text(encoding="utf-8"))
    latest = sign_rec["events"][-1]
    att_path = world.hive1 / "discovery" / "demo-group.attest.json"
    data = json.loads(att_path.read_text(encoding="utf-8"))
    assert data["schema"] == "fde.attest/v1"
    assert data["series"] == "demo-group"
    assert data["doc"] == "discovery/demo-group.md"
    assert isinstance(data["attests"], list) and len(data["attests"]) == 1
    item = data["attests"][0]
    assert item["seq"] == 1
    assert item["provider"] == "local-hmac" and item["signer"] == "张三"
    assert item["at"] == "2026-12-29T09:00:00+08:00"
    assert item["doc_sha256"] == latest["doc_sha256"]
    assert item["proof"] == "proofs/contract-sign.pdf"
    assert item["proof_sha256"] == hashlib.sha256(proof.read_bytes()).hexdigest()
    assert item["note"] == "线下原件"

    # show 文本 / JSON
    ps = world.hive("discovery", "attest", "show", "demo-group")
    assert ps.returncode == 0, ps.stdout + ps.stderr
    assert "local-hmac" in ps.stdout and "张三" in ps.stdout
    pj = world.hive_json("discovery", "attest", "show", "demo-group")
    assert pj["exists"] is True and pj["schema"] == "fde.attest/v1"
    assert pj["attests"] == data["attests"]

    # 第二条 seq 递增
    _proof(world, "proofs/contract-sign-2.pdf", b"second-proof\n")
    p2 = world.hive("discovery", "attest", "add", "demo-group",
                    "--provider", "local-hmac", "--signer", "李四",
                    "--file", "proofs/contract-sign-2.pdf")
    assert p2.returncode == 0, p2.stdout + p2.stderr
    data2 = json.loads(att_path.read_text(encoding="utf-8"))
    assert [a["seq"] for a in data2["attests"]] == [1, 2]


def test_attest_show_missing_is_empty_state(world):
    _prep(world, group="empty-group")
    ps = world.hive("discovery", "attest", "show", "empty-group")
    assert ps.returncode == 0
    assert "无" in ps.stdout
    pj = world.hive_json("discovery", "attest", "show", "empty-group")
    assert pj["exists"] is False and pj["attests"] == []


def test_attest_requires_valid_sign(world):
    _prep(world)
    _proof(world)
    r = world.hive("discovery", "attest", "add", "demo-group",
                   "--provider", "local-hmac", "--signer", "张三",
                   "--file", "proofs/contract-sign.pdf", check=False)
    assert r.returncode != 0
    assert "签字记录" in (r.stdout + r.stderr)

    # 已过期（expire）后拒绝登记
    _sign(world)
    world.hive("discovery", "expire", "demo-group", "--reason", "需求变更",
               "--by", "张三")
    r2 = world.hive("discovery", "attest", "add", "demo-group",
                    "--provider", "local-hmac", "--signer", "张三",
                    "--file", "proofs/contract-sign.pdf", check=False)
    assert r2.returncode != 0
    assert "expire" in (r2.stdout + r2.stderr) or "过期" in (r2.stdout + r2.stderr)


def test_attest_rejects_bad_proof_paths(world):
    _prep(world)
    _sign(world)
    _proof(world)
    (world.root / "outside.txt").write_bytes(b"outside\n")
    bad_paths = [
        "C:/Windows/win.ini",
        "/etc/passwd",
        "../outside.txt",
        "proofs/../proofs/contract-sign.pdf",
        "proofs/does-not-exist.pdf",
    ]
    for bad in bad_paths:
        r = world.hive("discovery", "attest", "add", "demo-group",
                       "--provider", "local-hmac", "--signer", "张三",
                       "--file", bad, check=False)
        assert r.returncode != 0, bad
    assert not (world.hive1 / "discovery" / "demo-group.attest.json").exists()


# --------------------------------------------------------------------------- #
# fde_check 校验 + --require-attest
# --------------------------------------------------------------------------- #
PLAN_OK = """# 轻量计划：g1

## 变更记录

| 日期 | 变化 | 原因 | 影响 |
|---|---|---|---|
| 2026-12-28 | 首版 | 启动 | 基线 |
"""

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

CARD = ("---\n"
        "id: T-3001\ntitle: 卡 T-3001\nrepo: hive\nstate: ready\n"
        "discovery_ref: discovery/g1.md\n"
        "discovery_status: signed\n"
        "business_outcome: 每周少做 3 次手工核对\n"
        "series: g1\n---\n\n# 卡 T-3001\n")


def _write(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode("utf-8"))
    return p


def _sign_text(doc_text: str) -> tuple[str, str]:
    ev = {
        "seq": 1, "action": "sign", "signer": "张三", "role": "负责人",
        "at": "2026-12-29T08:00:00+08:00", "note": "",
        "doc_sha256": hashlib.sha256(doc_text.encode("utf-8")).hexdigest(),
        "prev_hash": "",
        "cosigners": [{"name": "李四", "role": "交付负责人"}],
    }
    ev["hash"] = hive_fde.sign_event_hash(ev)
    rec = json.dumps({
        "schema": "fde.sign/v1", "series": "g1", "doc": "discovery/g1.md",
        "events": [ev],
    }, ensure_ascii=False, indent=2)
    return rec, ev["doc_sha256"]


def _fixture(tmp_path: Path, *, with_attest=True):
    root = tmp_path / "coord"
    _write(root, "discovery/g1.md", DOC_G1)
    sign_text, doc_sha = _sign_text(DOC_G1)
    _write(root, "discovery/g1.sign.json", sign_text)
    _write(root, "plans/g1-plan.md", PLAN_OK)
    _write(root, "tasks/T-3001.md", CARD)
    proof = _write(root, "proofs/proof.txt", "external signed proof\n")
    if with_attest:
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


def test_fde_check_valid_attest_and_default_unchanged(tmp_path):
    root = _fixture(tmp_path)
    p, d = _json(root)
    assert p.returncode == 0, p.stdout
    assert d["errors"] == 0 and d["issues"] == []

    # 无 attest 文件且不带 --require-attest：旧行为零告警
    root2 = _fixture(tmp_path / "no-attest", with_attest=False)
    p2, d2 = _json(root2)
    assert p2.returncode == 0 and d2["issues"] == []


def test_attest_proof_missing(tmp_path):
    root = _fixture(tmp_path)
    (root / "proofs" / "proof.txt").unlink()
    p, d = _json(root)
    assert p.returncode == 1
    assert "attest_proof_missing" in _codes(d)
    assert any(i["level"] == "ERROR" for i in d["issues"])


def test_attest_proof_mismatch(tmp_path):
    root = _fixture(tmp_path)
    (root / "proofs" / "proof.txt").write_bytes(b"tampered proof\n")
    p, d = _json(root)
    assert p.returncode == 1
    assert "attest_proof_mismatch" in _codes(d)


def test_attest_doc_mismatch_after_renew_or_tamper(tmp_path):
    root = _fixture(tmp_path)
    ap = root / "discovery" / "g1.attest.json"
    rec = json.loads(ap.read_text(encoding="utf-8"))
    rec["attests"][0]["doc_sha256"] = "0" * 64
    ap.write_bytes(json.dumps(rec, ensure_ascii=False).encode("utf-8"))
    p, d = _json(root)
    assert p.returncode == 1
    assert "attest_doc_mismatch" in _codes(d)


def test_attest_schema_series_invalid(tmp_path):
    root = _fixture(tmp_path)
    ap = root / "discovery" / "g1.attest.json"
    rec = json.loads(ap.read_text(encoding="utf-8"))
    rec["schema"] = "fde.attest/v0"
    rec["series"] = "other"
    ap.write_bytes(json.dumps(rec, ensure_ascii=False).encode("utf-8"))
    p, d = _json(root)
    assert p.returncode == 1
    issues = [i for i in d["issues"] if i["code"] == "attest_invalid"]
    assert len(issues) >= 2


def test_require_attest_warn_and_strict(tmp_path):
    root = _fixture(tmp_path, with_attest=False)
    # 默认关：无 missing_attest
    p0, d0 = _json(root)
    assert p0.returncode == 0 and d0["issues"] == []

    p1, d1 = _json(root, "--require-attest")
    assert p1.returncode == 0, p1.stdout
    assert "missing_attest" in _codes(d1)
    assert d1["warnings"] == 1

    p2, d2 = _json(root, "--require-attest", "--strict")
    assert p2.returncode == 1 and d2["ok"] is False

    # 有有效 attest 时 --require-attest 不告警
    root_ok = _fixture(tmp_path / "ok")
    p3, d3 = _json(root_ok, "--require-attest", "--strict")
    assert p3.returncode == 0, p3.stdout
    assert "missing_attest" not in _codes(d3)