"""T-1387 Discovery 签字 / 过期 / 审计链（fde.sign/v1）判据。

覆盖：sign 更新机读行 + 8 字段表、写 sign.json、verify_sign_chain；
二次 sign 链延续；expire 改状态并追加事件；缺文档 / 缺机读行 / 非法组名报错；
真实仓库 discovery/fde-v02.sign.json 校验通过。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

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
| 关联任务组 | demo-group | 与卡面 series 一致 |
"""


def _prep(world, group="demo-group", text=DOC):
    d = world.hive1 / "discovery"
    d.mkdir(parents=True, exist_ok=True)
    doc = d / f"{group}.md"
    doc.write_text(text, encoding="utf-8")
    return doc


def _sign(world, group="demo-group", by="张三", role="业务负责人", note="", check=True):
    args = ["discovery", "sign", group, "--by", by, "--role", role]
    if note:
        args += ["--note", note]
    return world.hive(*args, check=check)


def test_sign_updates_doc_table_and_writes_chain(world):
    doc = _prep(world)
    p = _sign(world, note="首版签字")
    assert p.returncode == 0, p.stdout + p.stderr
    out = p.stdout + p.stderr
    assert "张三" in out and "业务负责人" in out
    assert "doc_sha256=" in out and "hash=" in out

    text = doc.read_text(encoding="utf-8")
    assert "> 当前状态：已签字" in text
    assert "> 业务负责人签字：张三（业务负责人）" in text
    assert "| 业务负责人签字 | 张三（业务负责人） | 与机读行一致 |" in text
    assert "| 当前状态 | 已签字 | 与机读行一致 |" in text
    assert "| 客户原始诉求 | 每周手工拼进度 | 原话 |" in text

    sign_path = world.hive1 / "discovery" / "demo-group.sign.json"
    rec = json.loads(sign_path.read_text(encoding="utf-8"))
    assert rec["schema"] == "fde.sign/v1"
    assert rec["series"] == "demo-group"
    assert rec["doc"] == "discovery/demo-group.md"
    assert len(rec["events"]) == 1
    ev = rec["events"][0]
    assert ev["seq"] == 1 and ev["action"] == "sign"
    assert ev["signer"] == "张三" and ev["role"] == "业务负责人"
    assert ev["note"] == "首版签字"
    assert ev["prev_hash"] == ""
    assert ev["doc_sha256"] == fde.doc_sha256(doc)
    assert ev["hash"] == fde.sign_event_hash(ev)
    vr = fde.verify_sign_chain(rec)
    assert vr["ok"] is True and vr["count"] == 1
    assert vr["latest"]["hash"] == ev["hash"]

    # commit_and_push 已提交（临时协调仓）
    from conftest import sh
    log = sh(["git", "-C", str(world.hive1), "log", "-1", "--format=%s"]).stdout
    assert "discovery: sign demo-group" in log


def test_second_sign_chains_prev_hash(world):
    _prep(world)
    _sign(world)
    _sign(world, by="李四", role="复核人", note="复核签字")
    rec = json.loads((world.hive1 / "discovery" / "demo-group.sign.json")
                     .read_text(encoding="utf-8"))
    assert len(rec["events"]) == 2
    e1, e2 = rec["events"]
    assert e2["seq"] == 2 and e2["prev_hash"] == e1["hash"]
    assert e2["signer"] == "李四" and e2["note"] == "复核签字"
    assert fde.verify_sign_chain(rec)["ok"] is True
    doc_text = (world.hive1 / "discovery" / "demo-group.md").read_text(encoding="utf-8")
    assert "> 业务负责人签字：李四（复核人）" in doc_text


def test_expire_updates_status_and_extends_chain(world):
    doc = _prep(world)
    _sign(world)
    p = world.hive("discovery", "expire", "demo-group",
                   "--reason", "需求变更", "--by", "张三")
    assert p.returncode == 0, p.stdout + p.stderr
    text = doc.read_text(encoding="utf-8")
    assert "> 当前状态：已过期" in text
    assert "| 当前状态 | 已过期 |" in text
    assert "> 业务负责人签字：张三（业务负责人）" in text

    rec = json.loads((world.hive1 / "discovery" / "demo-group.sign.json")
                     .read_text(encoding="utf-8"))
    assert len(rec["events"]) == 2
    e1, e2 = rec["events"]
    assert e2["action"] == "expire" and e2["note"] == "需求变更"
    assert e2["prev_hash"] == e1["hash"]
    assert e2["doc_sha256"] == fde.doc_sha256(doc)
    vr = fde.verify_sign_chain(rec)
    assert vr["ok"] is True and vr["latest"]["action"] == "expire"


def test_errors_missing_doc_machine_line_and_bad_group(world):
    d = world.hive1 / "discovery"
    d.mkdir(parents=True, exist_ok=True)
    r = _sign(world, check=False)
    assert r.returncode != 0
    assert "没有 Discovery 文档" in (r.stdout + r.stderr)

    _prep(world, group="no-lines", text="# 没有机读行\n\n正文\n")
    r = _sign(world, group="no-lines", check=False)
    assert r.returncode != 0
    assert "机读行" in (r.stdout + r.stderr)

    r = _sign(world, group="Bad_Group!", check=False)
    assert r.returncode != 0
    assert "非法组名" in (r.stdout + r.stderr)


def test_real_repo_sign_record_verifies():
    rec = json.loads((ROOT / "discovery" / "fde-v02.sign.json")
                     .read_text(encoding="utf-8"))
    vr = fde.verify_sign_chain(rec)
    assert vr["ok"] is True, vr["errors"]
    assert vr["count"] == 1 and vr["latest"]["action"] == "sign"
    assert vr["latest"]["doc_sha256"] == fde.doc_sha256(
        ROOT / "discovery" / "fde-v02.md")