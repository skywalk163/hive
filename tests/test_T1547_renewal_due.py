"""T-1547 判据：续签提醒聚合 hive discovery renewal-due --days N [--json]（fde.renewal/v1）。"""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import hive_discovery  # noqa: E402
import hive_fde  # noqa: E402


def _doc(group: str, status_cn: str = "已签字") -> str:
    return "\n".join([
        f"# Discovery：{group}",
        "",
        f"> 当前状态：{status_cn}",
        f"> 关联任务组：{group}",
        "> 业务负责人签字：张三（负责人）",
        "",
        "## 字段说明",
        "",
        "| 字段 | 内容 | 填写要求 |",
        "|---|---|---|",
        "| 客户原始诉求 | 每周手工拼进度 | 原话 |",
        "| 真实问题假设 | 每周多花 3 小时 | 问题 |",
        "| 伪需求 / 排除项 | 1. 不做权限系统 | 至少 1 条 |",
        "| 最小验证实验 | 一屏看板演示 | 1 周 |",
        "| 成功标准 | 每周少做 3 次手工核对 | 可感知 |",
        "| 业务负责人签字 | 张三（负责人） | 与机读行一致 |",
        f"| 当前状态 | {status_cn} | 与机读行一致 |",
        f"| 关联任务组 | {group} | 与卡面一致 |",
        "",
    ])


def _event(seq: int, action: str, at: str, doc_sha: str, prev_hash: str,
           signer: str = "张三", role: str = "负责人") -> dict:
    ev = {
        "seq": seq, "action": action, "signer": signer, "role": role,
        "at": at, "note": "", "doc_sha256": doc_sha, "prev_hash": prev_hash,
        "cosigners": [{"name": "李四", "role": "交付负责人"}],
    }
    ev["hash"] = hive_fde.sign_event_hash(ev)
    return ev


def _sign_record(group: str, doc_text: str, *,
                 events_spec: list[tuple[str, float, str]]) -> str:
    """按 [(action, age_days, signer)] 生成合法 hash 链的 sign.json。"""
    doc_sha = hashlib.sha256(doc_text.encode("utf-8")).hexdigest()
    events = []
    prev = ""
    for i, (action, age_days, signer) in enumerate(events_spec, 1):
        at = (datetime.now(timezone.utc) - timedelta(days=age_days)).isoformat(
            timespec="seconds")
        ev = _event(i, action, at, doc_sha, prev, signer=signer)
        events.append(ev)
        prev = ev["hash"]
    return json.dumps({
        "schema": "fde.sign/v1", "series": group,
        "doc": f"discovery/{group}.md", "events": events,
    }, ensure_ascii=False, indent=2)


def _put(root: Path, group: str, doc_text: str, sign_text: str | None) -> None:
    d = root / "discovery"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{group}.md").write_bytes(doc_text.encode("utf-8"))
    if sign_text is not None:
        (d / f"{group}.sign.json").write_bytes(sign_text.encode("utf-8"))


def _run_json(world, *args, check=False):
    p = world.hive("discovery", "renewal-due", *args, "--json", check=check)
    return p, json.loads(p.stdout)


def test_renewal_due_json_fields_and_exit(world):
    # g1：签字 45 天前（due）；g2：签字 5 天前（ok）
    _put(world.hive1, "g1", _doc("g1"),
         _sign_record("g1", _doc("g1"), events_spec=[("sign", 45, "张三")]))
    _put(world.hive1, "g2", _doc("g2"),
         _sign_record("g2", _doc("g2"), events_spec=[("sign", 5, "王五")]))

    p = world.hive("discovery", "renewal-due", "--days", "30", "--json",
                   check=False)
    assert p.returncode == 1, p.stdout + p.stderr  # 有 due 组 → exit 1
    data = json.loads(p.stdout)
    assert data["schema"] == "fde.renewal/v1"
    assert data["days"] == 30
    rows = {g["series"]: g for g in data["groups"]}
    assert set(rows) == {"g1", "g2"}
    for key in ("series", "signer", "signed_at", "age_days", "due"):
        assert key in rows["g1"] and key in rows["g2"]
    assert rows["g1"]["due"] is True and rows["g2"]["due"] is False
    assert rows["g1"]["signer"] == "张三"
    assert 44.0 <= float(rows["g1"]["age_days"]) <= 46.0
    assert 4.0 <= float(rows["g2"]["age_days"]) <= 6.0
    assert rows["g1"]["signed_at"]  # 最新有效签字事件时间
    # 超龄最久的排前面
    assert data["groups"][0]["series"] == "g1"

    # 放宽阈值到 60 天：无 due 组 → exit 0
    p2 = world.hive("discovery", "renewal-due", "--days", "60", "--json",
                    check=False)
    assert p2.returncode == 0, p2.stdout + p2.stderr
    d2 = json.loads(p2.stdout)
    assert d2["days"] == 60
    assert all(g["due"] is False for g in d2["groups"])


def test_renewal_due_text_output_and_negative_days(world):
    _put(world.hive1, "g1", _doc("g1"),
         _sign_record("g1", _doc("g1"), events_spec=[("sign", 45, "张三")]))
    pt = world.hive("discovery", "renewal-due", "--days", "30", check=False)
    assert pt.returncode == 1
    assert "fde.renewal/v1" in pt.stdout and "DUE" in pt.stdout and "g1" in pt.stdout

    bad = world.hive("discovery", "renewal-due", "--days", "-1", check=False)
    assert bad.returncode != 0
    assert "负数" in (bad.stdout + bad.stderr)


def test_renewal_due_empty_world_exits_zero(world):
    p = world.hive("discovery", "renewal-due", "--days", "30", "--json",
                   check=False)
    assert p.returncode == 0, p.stdout + p.stderr
    data = json.loads(p.stdout)
    assert data == {"schema": "fde.renewal/v1", "days": 30, "groups": []}
    pt = world.hive("discovery", "renewal-due", "--days", "30", check=False)
    assert pt.returncode == 0 and "没有已签字" in pt.stdout


def test_renewal_due_skips_non_signed_and_unreadable(world):
    # 非签字文档（待访谈）：不纳入
    _put(world.hive1, "pending-g", _doc("pending-g", "待访谈"), None)
    # 模板文件：不纳入
    _put(world.hive1, "_template", _doc("_template"), None)
    # signed 但缺 sign.json：跳过（由 fde_check 报 missing_sign_record）
    _put(world.hive1, "nosign-g", _doc("nosign-g"), None)
    # signed 但签字链被篡改：跳过
    tampered = json.loads(_sign_record(
        "broken-g", _doc("broken-g"), events_spec=[("sign", 50, "张三")]))
    tampered["events"][0]["note"] = "被改过"
    _put(world.hive1, "broken-g", _doc("broken-g"),
         json.dumps(tampered, ensure_ascii=False, indent=2))
    # signed 但最新事件是 expire：跳过
    exp_doc = _doc("expired-g")
    _put(world.hive1, "expired-g", exp_doc, _sign_record(
        "expired-g", exp_doc,
        events_spec=[("sign", 60, "张三"), ("expire", 40, "张三")]))
    # 唯一有效组：先 sign 后 renew，以 renew 的时间/签字人为准（10 天前 → 不 due）
    rn_doc = _doc("renewed-g")
    _put(world.hive1, "renewed-g", rn_doc, _sign_record(
        "renewed-g", rn_doc,
        events_spec=[("sign", 70, "张三"), ("renew", 10, "赵六")]))

    p = world.hive("discovery", "renewal-due", "--days", "30", "--json",
                   check=False)
    assert p.returncode == 0, p.stdout + p.stderr
    data = json.loads(p.stdout)
    assert [g["series"] for g in data["groups"]] == ["renewed-g"]
    row = data["groups"][0]
    assert row["signer"] == "赵六"
    assert row["due"] is False
    assert 9.0 <= float(row["age_days"]) <= 11.0


def test_renewal_due_unit_now_injection(tmp_path):
    doc = _doc("g1")
    (tmp_path / "discovery").mkdir()
    (tmp_path / "discovery" / "g1.md").write_bytes(doc.encode("utf-8"))
    fixed_at = "2026-01-01T00:00:00+00:00"
    doc_sha = hashlib.sha256(doc.encode("utf-8")).hexdigest()
    ev = _event(1, "sign", fixed_at, doc_sha, "")
    rec = {"schema": "fde.sign/v1", "series": "g1",
           "doc": "discovery/g1.md", "events": [ev]}
    (tmp_path / "discovery" / "g1.sign.json").write_bytes(
        json.dumps(rec).encode("utf-8"))
    now = datetime(2026, 2, 15, 0, 0, tzinfo=timezone.utc)  # 第 45 天
    data = hive_discovery.renewal_due(tmp_path, days=30, now=now)
    assert data["schema"] == hive_discovery.RENEWAL_SCHEMA
    g = data["groups"][0]
    assert g["series"] == "g1" and g["signer"] == "张三"
    assert g["signed_at"] == fixed_at
    assert g["age_days"] == 45.0 and g["due"] is True
    assert hive_discovery.renewal_due(tmp_path, days=45, now=now)["groups"][0]["due"] is False
    with pytest.raises(hive_discovery.DiscoveryError):
        hive_discovery.renewal_due(tmp_path, days="abc")