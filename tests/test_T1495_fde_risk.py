"""T-1495 判据：hive fde risk 跨组风险清单（fde.risk/v1）。"""

from __future__ import annotations

import json
from datetime import date, timedelta

SCHEMA = "fde.risk/v1"

DOC_TMPL = """# Discovery：{group}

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


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8") if isinstance(text, str) else text)


def _signed_group(world, group):
    d = world.hive1 / "discovery"
    _write(d / f"{group}.md", DOC_TMPL.format(group=group))
    p = world.hive("discovery", "sign", group, "--by", "张三", "--role", "负责人")
    assert p.returncode == 0, p.stdout + p.stderr


def _contract(world, group, *, status="active", end=None):
    end = end or (date.today() + timedelta(days=120)).isoformat()
    _write(world.hive1 / "contracts" / f"{group}.json", json.dumps({
        "schema": "fde.contract/v1", "series": group, "customer": "客户A",
        "contract_no": "HT-001", "scope": "演示", "start": "2026-01-01",
        "end": end, "status": status, "deliverables": ["简报"],
    }, ensure_ascii=False, indent=2))


def _card(world, group, tid, *, state="done", demo_ref="docs/demo.md"):
    lines = ["---", f"id: {tid}", f"title: 卡 {tid}", "repo: hive",
             f"state: {state}",
             f"discovery_ref: discovery/{group}.md",
             "discovery_status: signed",
             "business_outcome: 少做核对"]
    if demo_ref:
        lines.append(f"demo_ref: {demo_ref}")
    lines += [f"series: {group}", "---", "", f"# 卡 {tid}", ""]
    _write(world.hive1 / "tasks" / f"{tid}.md", "\n".join(lines))


def _risk(world, *args, check=False):
    return world.hive("fde", "risk", *args, check=check)


def _json(p):
    return json.loads(p.stdout)


def test_no_groups_returns_empty_ok(world):
    p = _risk(world, "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    d = _json(p)
    assert d["schema"] == SCHEMA
    assert d["groups"] == []
    assert "generated_at" in d


def test_clean_group_ok(world):
    _signed_group(world, "g-ok")
    _contract(world, "g-ok")
    _card(world, "g-ok", "T-9001")
    p = _risk(world, "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    d = _json(p)
    g = d["groups"][0]
    assert g["series"] == "g-ok" and g["level"] == "ok" and g["items"] == []


def test_warn_level_risks(world):
    _signed_group(world, "g-warn")
    # 合同 10 天后到期
    _contract(world, "g-warn", end=(date.today() + timedelta(days=10)).isoformat())
    # done 卡缺 demo_ref
    _card(world, "g-warn", "T-9002", demo_ref="")
    # 未签字组
    _write(world.hive1 / "discovery" / "g-nosign.md",
           DOC_TMPL.format(group="g-nosign"))
    # 旧签字组（把签字事件 at 改成 60 天前并重算 hash）
    _signed_group(world, "g-stale")
    import hive_fde
    from datetime import datetime, timezone, timedelta as td
    sp = world.hive1 / "discovery" / "g-stale.sign.json"
    rec = json.loads(sp.read_text(encoding="utf-8"))
    ev = rec["events"][0]
    ev["at"] = (datetime.now(timezone.utc) - td(days=60)).isoformat(timespec="seconds")
    ev.pop("hash", None)
    ev["hash"] = hive_fde.sign_event_hash(ev)
    sp.write_bytes(json.dumps(rec, ensure_ascii=False, indent=2).encode("utf-8"))
    # 修回 doc sha 不变（仅改 at 不影响 doc_sha256）

    p = _risk(world, "--json")
    assert p.returncode == 0, p.stdout + p.stderr  # 只有 warn，不 exit 1
    d = _json(p)
    by = {g["series"]: g for g in d["groups"]}
    warn = by["g-warn"]
    assert warn["level"] == "warn"
    codes = {i["code"] for i in warn["items"]}
    assert {"contract_expiring", "missing_demo_ref"} <= codes
    nosign = by["g-nosign"]
    assert nosign["level"] == "warn"
    assert "no_signature" in {i["code"] for i in nosign["items"]}
    stale = by["g-stale"]
    assert stale["level"] == "warn"
    assert "stale_signature" in {i["code"] for i in stale["items"]}

    # --group 过滤只输出指定组
    pg = _risk(world, "--group", "g-warn", "--json")
    assert pg.returncode == 0
    dg = _json(pg)
    assert [g["series"] for g in dg["groups"]] == ["g-warn"]


def test_high_risks_and_out_file(world):
    _signed_group(world, "g-high")
    _contract(world, "g-high")
    _card(world, "g-high", "T-9003", state="blocked")
    # 吊销 attest → attest_invalid
    key = world.hive1 / "proofs" / "test.key"
    _write(key, b"test-hmac-key\n")
    sg = world.hive(
        "discovery", "attest", "sign", "g-high", "--signer", "李四",
        "--role", "法务", "--key-file", "proofs/test.key",
        "--at", "2026-12-29T09:00:00+08:00")
    assert sg.returncode == 0, sg.stdout + sg.stderr
    ap = world.hive1 / "discovery" / "g-high.attest.json"
    att = json.loads(ap.read_text(encoding="utf-8"))
    att["attests"][0]["revoked"] = True
    att["attests"][0]["revoked_reason"] = "作废"
    ap.write_bytes(json.dumps(att, ensure_ascii=False, indent=2).encode("utf-8"))

    out_file = world.root / "reports" / "risk.json"
    p = _risk(world, "--all", "--json", "--out", str(out_file))
    assert p.returncode == 1
    d = _json(p)
    g = [x for x in d["groups"] if x["series"] == "g-high"][0]
    assert g["level"] == "high"
    codes = {i["code"] for i in g["items"]}
    assert {"blocked_cards", "attest_invalid"} <= codes
    saved = json.loads(out_file.read_text(encoding="utf-8"))
    assert saved == d
    # 文本模式也有输出
    pt = _risk(world, "--all")
    assert pt.returncode == 1 and "g-high" in pt.stdout