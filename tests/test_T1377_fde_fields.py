"""T-1377 FDE 字段与 CLI：discovery_ref / discovery_status / business_outcome / demo_ref。

临时协调仓 + git 初始化由 conftest.world 提供（HIVE_CLAIM_BACKEND=git）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import hive_fde as fde  # noqa: E402
from hive import parse_card  # noqa: E402

FDE_KEYS = set(fde.FDE_FIELDS) | {"discovery_ok", "blocked_reason"}


def _card(world, tid: str) -> dict:
    data, _body = parse_card(world.hive1 / "tasks" / f"{tid}.md")
    return data


def _make(world, tid: str, *extra, check=True):
    return world.hive("task", "new", "--id", tid, "--title", f"卡 {tid}",
                      "--repo", "light", "--body", "x", *extra, check=check)


def _status_row(world, tid: str) -> dict:
    rows = json.loads(world.hive("status", "--json").stdout)
    return next(r for r in rows if r["id"] == tid)


def _list_row(world, tid: str) -> dict:
    rows = json.loads(world.hive("task", "list", "--json").stdout)
    return next(r for r in rows if r["id"] == tid)


# --------------------------------------------------------------------------- #
# CLI 写入
# --------------------------------------------------------------------------- #
def test_cli_writes_all_four_fde_fields(world):
    _make(world, "T-1001",
          "--discovery-ref", "discovery/internal-light.md#signed",
          "--discovery-status", "signed",
          "--business-outcome", "每周少做 3 次手工核对",
          "--demo-ref", "https://example.com/demo")
    c = _card(world, "T-1001")
    assert c["discovery_ref"] == "discovery/internal-light.md#signed"
    assert c["discovery_status"] == "signed"
    assert c["business_outcome"] == "每周少做 3 次手工核对"
    assert c["demo_ref"] == "https://example.com/demo"


def test_ref_only_defaults_to_pending(world):
    _make(world, "T-1002", "--discovery-ref", "discovery/internal-light.md")
    c = _card(world, "T-1002")
    assert c["discovery_ref"] == "discovery/internal-light.md"
    assert c["discovery_status"] == "pending"
    assert "business_outcome" not in c
    assert "demo_ref" not in c


def test_explicit_enum_values_accepted(world):
    for i, status in enumerate(fde.DISCOVERY_STATUSES):
        tid = f"T-101{i}"
        _make(world, tid, "--discovery-ref", f"discovery/g{i}.md",
              "--discovery-status", status)
        assert _card(world, tid)["discovery_status"] == status


def test_signed_without_ref_rejected(world):
    r = _make(world, "T-1020", "--discovery-status", "signed", check=False)
    assert r.returncode != 0
    out = r.stdout + r.stderr
    assert "discovery-ref" in out
    assert not (world.hive1 / "tasks" / "T-1020.md").exists()


def test_invalid_enum_rejected_lists_legal_values(world):
    r = _make(world, "T-1021", "--discovery-ref", "discovery/a.md",
              "--discovery-status", "bogus", check=False)
    assert r.returncode != 0
    out = r.stdout + r.stderr
    for v in fde.DISCOVERY_STATUSES:
        assert v in out, f"报错没列出合法值 {v}: {out}"
    assert not (world.hive1 / "tasks" / "T-1021.md").exists()


def test_invalid_discovery_ref_paths_rejected(world):
    bad_paths = [
        "C:\\secret\\discovery.md",
        "/etc/discovery.md",
        "../discovery/a.md",
        "discovery/../secret.md",
        "discovery/a.txt",
        "other/a.md",
        "discovery\\a.md",
        "discovery/a b.md",
    ]
    for i, path in enumerate(bad_paths):
        tid = f"T-103{i}"
        r = _make(world, tid, "--discovery-ref", path, check=False)
        assert r.returncode != 0, f"非法路径应被拒绝: {path!r}"
        assert not (world.hive1 / "tasks" / f"{tid}.md").exists()


def test_no_fde_flags_keeps_old_card_shape(world):
    _make(world, "T-1040")
    c = _card(world, "T-1040")
    for k in fde.FDE_FIELDS:
        assert k not in c


# --------------------------------------------------------------------------- #
# status --json / task list --json 透出
# --------------------------------------------------------------------------- #
def test_status_and_list_expose_fde_fields_to_json(world):
    _make(world, "T-1050",
          "--discovery-ref", "discovery/internal-light.md#signed",
          "--discovery-status", "signed",
          "--business-outcome", "每周少做 3 次手工核对",
          "--demo-ref", "https://example.com/demo")
    _make(world, "T-1051", "--discovery-ref", "discovery/internal-light.md")
    _make(world, "T-1052")   # 老卡

    for get_row in (_status_row, _list_row):
        row = get_row(world, "T-1050")
        assert row["discovery_ref"] == "discovery/internal-light.md#signed"
        assert row["discovery_status"] == "signed"
        assert row["business_outcome"] == "每周少做 3 次手工核对"
        assert row["demo_ref"] == "https://example.com/demo"
        assert row["discovery_ok"] is True
        assert row["blocked_reason"] == ""

        pending = get_row(world, "T-1051")
        assert pending["discovery_ref"] == "discovery/internal-light.md"
        assert pending["discovery_status"] == "pending"
        assert pending["discovery_ok"] is False
        assert pending["blocked_reason"] == "等待 Discovery 签字"
        assert "business_outcome" not in pending
        assert "demo_ref" not in pending

        old = get_row(world, "T-1052")
        assert not (FDE_KEYS & set(old)), f"老卡不应出现 FDE 键: {FDE_KEYS & set(old)}"


# --------------------------------------------------------------------------- #
# hive_fde 单元规则
# --------------------------------------------------------------------------- #
def test_fde_module_rules():
    old = {"id": "T-1", "title": "老卡"}
    assert fde.is_fde_card(old) is False
    assert fde.discovery_ok(old) is False
    assert fde.fde_block_reason(old) == ""
    assert fde.fde_row_fields(old) == {}

    only_outcome = {"business_outcome": "少做核对"}
    assert fde.is_fde_card(only_outcome) is True
    assert fde.discovery_ok(only_outcome) is False
    assert fde.fde_block_reason(only_outcome) == "等待 Discovery 签字"

    expired = {"discovery_ref": "discovery/a.md", "discovery_status": "expired"}
    assert fde.fde_block_reason(expired) == "等待 Discovery 签字"

    signed = {"discovery_ref": "discovery/a.md", "discovery_status": "signed"}
    assert fde.discovery_ok(signed) is True
    assert fde.fde_block_reason(signed) == ""
    assert fde.fde_row_fields(signed) == {
        "discovery_ref": "discovery/a.md",
        "discovery_status": "signed",
        "discovery_ok": True,
        "blocked_reason": "",
    }


def test_parse_discovery_doc_machine_lines():
    text = (
        "# Discovery\n\n"
        "> 当前状态：假设待验证\n"
        "> 关联任务组：internal-light\n"
        "> 业务负责人签字：周明（内部研发负责人）\n"
    )
    d = fde.parse_discovery_doc(text)
    assert d["status_raw"] == "假设待验证"
    assert d["status"] == "pending"
    assert d["series"] == "internal-light"
    assert d["signer"] == "周明（内部研发负责人）"

    for cn, enum in (("待访谈", "pending"), ("已签字", "signed"), ("已转 Build", "signed")):
        assert fde.parse_discovery_doc(f"> 当前状态：{cn}\n")["status"] == enum

    empty = fde.parse_discovery_doc("没有机读行")
    assert empty == {"status_raw": "", "status": "", "series": "", "signer": ""}
    # 半角冒号 / 缺行都不抛异常
    d2 = fde.parse_discovery_doc("> 当前状态: 已签字\n")
    assert d2["status"] == "signed"
    assert d2["series"] == ""