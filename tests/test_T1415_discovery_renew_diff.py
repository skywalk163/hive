"""T-1415 `hive discovery renew` 续签 + `hive discovery diff` 字段级变更对比判据。

覆盖：sign 事件带 field_digests（8 字段 sha256）；改文档字段后 diff 报 changed 且
列出变更字段；renew 后 diff changed=false 且哈希链 seq/prev_hash 连续；expire 后
renew 拒绝；旧事件无 field_digests 的文档 diff 不崩；renew 无签字记录报错。
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import hive_discovery  # noqa: E402
import hive_fde as fde  # noqa: E402

DOC = """# Discovery：演示组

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


def _prep(world, group="demo-group", text=DOC) -> Path:
    d = world.hive1 / "discovery"
    d.mkdir(parents=True, exist_ok=True)
    doc = d / f"{group}.md"
    doc.write_bytes(text.encode("utf-8"))  # LF：doc_sha256 按字节算
    return doc


def _sign(world, group="demo-group", by="张三", role="业务负责人", check=True):
    return world.hive("discovery", "sign", group, "--by", by, "--role", role,
                      check=check)


def _renew(world, group="demo-group", by="李四", role="项目负责人",
           note="", check=True):
    args = ["discovery", "renew", group, "--by", by, "--role", role]
    if note:
        args += ["--note", note]
    return world.hive(*args, check=check)


def _diff(world, group="demo-group", as_json=True, check=True):
    args = ["discovery", "diff", group]
    if as_json:
        args.append("--json")
    return world.hive(*args, check=check)


def test_sign_event_has_field_digests_for_eight_fields(world):
    doc = _prep(world)
    p = _sign(world)
    assert p.returncode == 0, p.stdout + p.stderr
    rec = json.loads((world.hive1 / "discovery" / "demo-group.sign.json")
                     .read_text(encoding="utf-8"))
    ev = rec["events"][0]
    assert "field_digests" in ev
    digests = ev["field_digests"]
    assert set(digests) == set(hive_discovery.DOC_FIELD_NAMES)
    # 签字后的文档：当前状态=已签字、业务负责人签字=张三（业务负责人）
    doc_text = doc.read_text(encoding="utf-8")
    fields = hive_discovery.parse_doc_field_values(doc_text)
    assert fields["当前状态"] == "已签字"
    assert fields["业务负责人签字"] == "张三（业务负责人）"
    for name in hive_discovery.DOC_FIELD_NAMES:
        expect = hashlib.sha256(
            str(fields.get(name, "")).strip().encode("utf-8")).hexdigest()
        assert digests[name] == expect, name
    assert fde.verify_sign_chain(rec)["ok"] is True


def test_diff_reports_changed_fields_then_renew_clears(world):
    doc = _prep(world)
    _sign(world)

    # 刚签完：无变化
    p0 = _diff(world)
    assert p0.returncode == 0, p0.stdout + p0.stderr
    d0 = json.loads(p0.stdout)
    assert d0["changed"] is False and d0["doc_sha256_changed"] is False
    assert d0["changed_fields"] == []
    assert d0["current_fields"]["客户原始诉求"] == "每周手工拼进度"

    # 改两个字段（基于当前已签字文档，保持机读行/其它字段不变，LF 写盘）
    signed_text = doc.read_text(encoding="utf-8")
    changed_text = (signed_text.replace("每周手工拼进度", "每周手工拼进度 + 客户月报")
                                .replace("每周少做 3 次手工核对", "每周少做 5 次手工核对"))
    doc.write_bytes(changed_text.encode("utf-8"))
    p1 = _diff(world)
    assert p1.returncode == 0, p1.stdout + p1.stderr
    d1 = json.loads(p1.stdout)
    assert d1["changed"] is True
    assert d1["doc_sha256_changed"] is True
    assert d1["changed_fields"] == ["客户原始诉求", "成功标准"]
    assert d1["current_fields"]["客户原始诉求"] == "每周手工拼进度 + 客户月报"
    assert d1["current_fields"]["成功标准"] == "每周少做 5 次手工核对"
    assert d1["latest_event"]["action"] == "sign"
    assert d1["latest_event"]["seq"] == 1

    pt = _diff(world, as_json=False)
    assert pt.returncode == 0, pt.stdout + pt.stderr
    assert "是否变化：是" in pt.stdout
    assert "客户原始诉求" in pt.stdout

    # renew：更新签字段并追加 renew 事件
    pr = _renew(world, note="字段更新后续签")
    assert pr.returncode == 0, pr.stdout + pr.stderr
    assert "已续签" in pr.stdout and "seq=2" in pr.stdout
    rec = json.loads((world.hive1 / "discovery" / "demo-group.sign.json")
                     .read_text(encoding="utf-8"))
    assert len(rec["events"]) == 2
    e1, e2 = rec["events"]
    assert e2["seq"] == 2 and e2["action"] == "renew"
    assert e2["prev_hash"] == e1["hash"]
    assert e2["signer"] == "李四" and e2["role"] == "项目负责人"
    assert e2["note"] == "字段更新后续签"
    assert "field_digests" in e2 and len(e2["field_digests"]) == 8
    assert e2["doc_sha256"] == fde.doc_sha256(doc)
    vr = fde.verify_sign_chain(rec)
    assert vr["ok"] is True and vr["latest"]["action"] == "renew"
    assert vr["count"] == 2

    # 续签后文档机读行/表格更新
    text = doc.read_text(encoding="utf-8")
    assert "> 当前状态：已签字" in text
    assert "> 业务负责人签字：李四（项目负责人）" in text
    assert "| 当前状态 | 已签字 |" in text

    # 续签后 diff 归零
    p2 = _diff(world)
    assert p2.returncode == 0, p2.stdout + p2.stderr
    d2 = json.loads(p2.stdout)
    assert d2["changed"] is False
    assert d2["doc_sha256_changed"] is False
    assert d2["changed_fields"] == []
    assert d2["latest_event"]["action"] == "renew"

    # show 能展示 renew 最近事件
    ps = world.hive("discovery", "show", "demo-group")
    assert ps.returncode == 0, ps.stdout + ps.stderr
    assert "renew" in ps.stdout


def test_expire_then_renew_rejected(world):
    _prep(world)
    _sign(world)
    pe = world.hive("discovery", "expire", "demo-group", "--reason", "需求变更",
                    "--by", "张三")
    assert pe.returncode == 0, pe.stdout + pe.stderr
    pr = _renew(world, check=False)
    assert pr.returncode != 0
    out = pr.stdout + pr.stderr
    assert "expire" in out or "已过期" in out
    rec = json.loads((world.hive1 / "discovery" / "demo-group.sign.json")
                     .read_text(encoding="utf-8"))
    assert len(rec["events"]) == 2  # 未追加 renew


def test_renew_without_sign_record_rejected(world):
    _prep(world)
    pr = _renew(world, check=False)
    assert pr.returncode != 0
    assert "没有签字记录" in (pr.stdout + pr.stderr)


def test_old_event_without_field_digests_diff_does_not_crash(world):
    doc = _prep(world)
    text = doc.read_text(encoding="utf-8")
    ev = {
        "seq": 1, "action": "sign", "signer": "张三", "role": "负责人",
        "at": "2026-12-28T10:00:00+08:00", "note": "",
        "doc_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "prev_hash": "",
    }
    ev["hash"] = fde.sign_event_hash(ev)
    sign_path = world.hive1 / "discovery" / "demo-group.sign.json"
    sign_path.write_bytes(json.dumps({
        "schema": "fde.sign/v1", "series": "demo-group",
        "doc": "discovery/demo-group.md", "events": [ev],
    }, ensure_ascii=False, indent=2).encode("utf-8"))
    doc.write_bytes((text + "\n补充一行\n").encode("utf-8"))

    p = _diff(world, as_json=True)
    assert p.returncode == 0, p.stdout + p.stderr
    d = json.loads(p.stdout)
    assert d["changed"] is True
    assert d["doc_sha256_changed"] is True
    assert d["changed_fields"] is None

    pt = _diff(world, as_json=False)
    assert pt.returncode == 0, pt.stdout + pt.stderr
    assert "无法判定" in pt.stdout