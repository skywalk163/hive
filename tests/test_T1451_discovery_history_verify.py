"""T-1451 签字事件史与一键验链：hive discovery history / verify（fde.verify/v1）。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import hive_fde  # noqa: E402

DOC = """# Discovery：验链组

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


def _doc(world, group=GROUP) -> Path:
    d = world.hive1 / "discovery"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{group}.md"
    p.write_bytes(DOC.replace("demo-group", group).encode("utf-8"))
    return p


def _prep(world, group=GROUP, renew=False):
    _doc(world, group)
    world.hive("discovery", "sign", group, "--by", "张三", "--role", "业务负责人",
               "--note", "首次签字", "--cosigner", "李四:交付负责人")
    if renew:
        world.hive("discovery", "renew", group, "--by", "张三", "--role", "业务负责人",
                   "--note", "续签确认")


def test_history_two_events_and_verify_ok(world):
    _prep(world, renew=True)
    sign_rec = json.loads((world.hive1 / "discovery" / f"{GROUP}.sign.json")
                          .read_text(encoding="utf-8"))
    events = sign_rec["events"]
    assert len(events) == 2

    ph = world.hive("discovery", "history", GROUP, "--json")
    assert ph.returncode == 0, ph.stdout + ph.stderr
    rows = json.loads(ph.stdout)
    assert isinstance(rows, list) and len(rows) == 2
    assert [r["seq"] for r in rows] == [1, 2]
    assert [r["action"] for r in rows] == ["sign", "renew"]
    assert rows[0]["signer"] == "张三" and rows[0]["role"] == "业务负责人"
    assert rows[0]["note"] == "首次签字"
    assert rows[0]["cosigners"] == 1 and rows[1]["cosigners"] == 0
    assert rows[0]["hash"] == events[0]["hash"][:12]
    assert rows[1]["prev_hash"] == events[0]["hash"][:12]
    assert rows[0]["prev_hash"] == ""
    assert rows[1]["hash"] == events[1]["hash"][:12]
    for r in rows:
        assert len(r["hash"]) == 12 and len(r["prev_hash"]) <= 12
        assert set(r) >= {"seq", "action", "signer", "role", "at", "note",
                          "hash", "prev_hash", "cosigners"}

    pt = world.hive("discovery", "history", GROUP)
    assert pt.returncode == 0
    assert "renew" in pt.stdout and "张三" in pt.stdout and "seq" in pt.stdout

    # verify 通过
    pv = world.hive("discovery", "verify", GROUP, "--json")
    assert pv.returncode == 0, pv.stdout + pv.stderr
    data = json.loads(pv.stdout)
    assert data["schema"] == "fde.verify/v1"
    assert data["ok"] is True and data["series"] == GROUP
    assert data["chain_ok"] is True and data["doc_sha_match"] is True
    assert data["changed_fields"] == []
    assert data["latest"] == {
        "seq": 2, "action": "renew", "signer": "张三",
        "at": events[1]["at"], "hash": events[1]["hash"],
    }
    assert data["attest"] == {"present": False, "count": 0, "doc_sha_ok": None}

    vt = world.hive("discovery", "verify", GROUP)
    assert vt.returncode == 0 and "通过" in vt.stdout


def test_verify_is_read_only(world):
    _prep(world)
    sign_path = world.hive1 / "discovery" / f"{GROUP}.sign.json"
    doc_path = world.hive1 / "discovery" / f"{GROUP}.md"
    before_sign = sign_path.read_bytes()
    before_doc = doc_path.read_bytes()
    from conftest import sh
    before_log = sh(["git", "-C", str(world.hive1), "log", "-1", "--format=%H"]).stdout
    r = world.hive("discovery", "verify", GROUP)
    assert r.returncode == 0
    assert sign_path.read_bytes() == before_sign
    assert doc_path.read_bytes() == before_doc
    after_log = sh(["git", "-C", str(world.hive1), "log", "-1", "--format=%H"]).stdout
    assert after_log == before_log


def test_tampered_doc_fails_verify(world):
    _prep(world)
    doc = world.hive1 / "discovery" / f"{GROUP}.md"
    text = doc.read_text(encoding="utf-8").replace("每周手工拼进度", "被篡改的诉求")
    doc.write_bytes(text.encode("utf-8"))

    r = world.hive("discovery", "verify", GROUP, "--json", check=False)
    assert r.returncode == 1
    data = json.loads(r.stdout)
    assert data["ok"] is False
    assert data["chain_ok"] is True
    assert data["doc_sha_match"] is False
    assert data["changed_fields"] == ["客户原始诉求"]
    assert data["attest"]["present"] is False

    rt = world.hive("discovery", "verify", GROUP, check=False)
    assert rt.returncode == 1 and "未通过" in rt.stdout


def test_old_event_without_field_digests_gives_null_changed_fields(world):
    _prep(world)
    sign_path = world.hive1 / "discovery" / f"{GROUP}.sign.json"
    rec = json.loads(sign_path.read_text(encoding="utf-8"))
    ev = rec["events"][-1]
    ev.pop("field_digests", None)
    ev["hash"] = hive_fde.sign_event_hash(ev)
    sign_path.write_bytes(
        (json.dumps(rec, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))

    p = world.hive("discovery", "verify", GROUP, "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    data = json.loads(p.stdout)
    assert data["ok"] is True and data["chain_ok"] is True
    assert data["doc_sha_match"] is True
    assert data["changed_fields"] is None
    pt = world.hive("discovery", "verify", GROUP)
    assert pt.returncode == 0 and "无法判定" in pt.stdout


def test_broken_chain_and_missing_or_bad_sign_record(world):
    # 无 sign.json：history / verify 均报错非零
    _doc(world)
    for args in (("history", GROUP), ("history", GROUP, "--json"),
                 ("verify", GROUP), ("verify", GROUP, "--json")):
        r = world.hive("discovery", *args, check=False)
        assert r.returncode != 0, args
        assert "签字记录" in (r.stdout + r.stderr) or "没有" in (r.stdout + r.stderr)

    # 坏 JSON
    sign_path = world.hive1 / "discovery" / f"{GROUP}.sign.json"
    sign_path.write_bytes(b"{broken json")
    r_bad = world.hive("discovery", "history", GROUP, check=False)
    assert r_bad.returncode != 0
    r_bad2 = world.hive("discovery", "verify", GROUP, check=False)
    assert r_bad2.returncode != 0

    # 空 events
    sign_path.write_bytes(json.dumps({
        "schema": "fde.sign/v1", "series": GROUP,
        "doc": f"discovery/{GROUP}.md", "events": [],
    }).encode("utf-8"))
    r_empty = world.hive("discovery", "history", GROUP, check=False)
    assert r_empty.returncode != 0
    r_empty2 = world.hive("discovery", "verify", GROUP, check=False)
    assert r_empty2.returncode != 0

    # 链被篡改（改 signer 不重算 hash）：chain_ok=false → ok=false exit 1
    sign_path.unlink()
    _prep(world)
    rec = json.loads(sign_path.read_text(encoding="utf-8"))
    rec["events"][0]["signer"] = "篡改者"
    sign_path.write_bytes(json.dumps(rec, ensure_ascii=False, indent=2).encode("utf-8"))
    r_chain = world.hive("discovery", "verify", GROUP, "--json", check=False)
    assert r_chain.returncode == 1
    dc = json.loads(r_chain.stdout)
    assert dc["ok"] is False and dc["chain_ok"] is False


def test_attest_summary_present_ok_and_mismatch(world):
    _prep(world)
    proof = world.hive1 / "proofs" / "proof.txt"
    proof.parent.mkdir(parents=True, exist_ok=True)
    proof.write_bytes(b"external proof\n")
    p = world.hive("discovery", "attest", "add", GROUP, "--provider", "local-hmac",
                   "--signer", "张三", "--file", "proofs/proof.txt")
    assert p.returncode == 0, p.stdout + p.stderr

    rv = world.hive("discovery", "verify", GROUP, "--json")
    assert rv.returncode == 0, rv.stdout + rv.stderr
    data = json.loads(rv.stdout)
    assert data["ok"] is True
    assert data["attest"] == {"present": True, "count": 1, "doc_sha_ok": True}
    vt = world.hive("discovery", "verify", GROUP)
    assert vt.returncode == 0 and "共 1 条" in vt.stdout

    # attest doc_sha256 与最新有效签字事件不一致 → ok=false / exit 1
    ap = world.hive1 / "discovery" / f"{GROUP}.attest.json"
    rec = json.loads(ap.read_text(encoding="utf-8"))
    rec["attests"][0]["doc_sha256"] = "0" * 64
    ap.write_bytes(json.dumps(rec, ensure_ascii=False, indent=2).encode("utf-8"))
    rm = world.hive("discovery", "verify", GROUP, "--json", check=False)
    assert rm.returncode == 1
    dm = json.loads(rm.stdout)
    assert dm["ok"] is False
    assert dm["attest"] == {"present": True, "count": 1, "doc_sha_ok": False}