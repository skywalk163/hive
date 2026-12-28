"""T-1385 演练样例 examples/fde-pilot + 文档收口 判据。

纯静态/离线断言：读取样例卡与 hive_fde 规则比对，不启服务、不写 tasks/。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import hive_fde  # noqa: E402
from hive import parse_card  # noqa: E402

PILOT = ROOT / "examples" / "fde-pilot"
TASKS = PILOT / "tasks"
README = PILOT / "README.md"
ACCEPTANCE = ROOT / "docs" / "FDE落地验收-20261228.md"
DISCOVERY = ROOT / "discovery" / "internal-light.md"
PLAN = ROOT / "plans" / "internal-light-plan.md"

BLOCK_REASON = "等待 Discovery 签字"


def _cards() -> dict[str, dict]:
    out = {}
    for p in sorted(TASKS.glob("T-*.md")):
        data, body = parse_card(p)
        data["_body"] = body
        out[p.stem] = data
    return out


def _demo_usable(card: dict) -> bool:
    """业务视图「已经能用什么」口径：done/verified 且 demo_ref 非空。"""
    return (str(card.get("state") or "") in ("done", "verified")
            and bool(str(card.get("demo_ref") or "").strip()))


def test_readme_and_acceptance_exist_with_key_items():
    assert README.is_file()
    readme = README.read_text(encoding="utf-8")
    for key in ("?view=business&series=internal-light",
                "discovery/internal-light.md",
                "plans/internal-light-plan.md",
                "T-9101", "T-9102", "T-9103", "T-9104",
                "不参与调度"):
        assert key in readme, f"README 缺关键条目: {key}"

    assert ACCEPTANCE.is_file()
    acc = ACCEPTANCE.read_text(encoding="utf-8")
    for key in ("T1", "T12", "三步走", "已验证可用", BLOCK_REASON,
                "fde_check", "pytest", "未做", "下一步",
                "T-1376", "T-1377", "T-1378", "T-1379", "T-1385"):
        assert key in acc, f"验收记录缺关键条目: {key}"


def test_sample_cards_are_fde_and_consistent_with_hive_fde():
    cards = _cards()
    assert 3 <= len(cards) <= 5, f"样例卡应为 3–5 张，实际 {len(cards)}"
    for tid, card in cards.items():
        assert hive_fde.is_fde_card(card) is True, tid
        assert str(card.get("series") or "") == "internal-light", tid
        assert str(card.get("business_outcome") or "").strip(), f"{tid} 缺 business_outcome"
        assert str(card.get("discovery_ref") or "").strip(), f"{tid} 缺 discovery_ref"
        assert str(card.get("discovery_status") or "").strip() in hive_fde.DISCOVERY_STATUSES


def test_required_four_scenarios_covered():
    cards = _cards()

    # (a) signed + done + demo_ref（可演示）
    usable = [c for c in cards.values()
              if c.get("discovery_status") == "signed"
              and c.get("state") == "done"
              and hive_fde.discovery_ok(c)
              and hive_fde.fde_block_reason(c) == ""
              and str(c.get("demo_ref") or "").strip()]
    assert usable, "缺 (a) signed + done + demo_ref 样例"
    for c in usable:
        demo_path = ROOT / str(c["demo_ref"])
        assert demo_path.is_file(), f"demo_ref 指向的文件不存在: {c['demo_ref']}"

    # (b) signed + 进行中
    in_progress = [c for c in cards.values()
                   if c.get("discovery_status") == "signed"
                   and c.get("state") in ("running", "assigned", "submitted", "in_progress")
                   and hive_fde.discovery_ok(c)]
    assert in_progress, "缺 (b) signed + 进行中 样例"

    # (c) pending 被阻塞，固定原因
    blocked = [c for c in cards.values()
               if c.get("discovery_status") == "pending"]
    assert blocked, "缺 (c) pending 被阻塞 样例"
    for c in blocked:
        assert hive_fde.discovery_ok(c) is False
        assert hive_fde.fde_block_reason(c) == BLOCK_REASON

    # (d) done 但缺 demo：不进「已能用」
    done_no_demo = [c for c in cards.values()
                    if c.get("state") == "done"
                    and not str(c.get("demo_ref") or "").strip()]
    assert done_no_demo, "缺 (d) done 但缺 demo 样例"
    for c in done_no_demo:
        assert not _demo_usable(c), "done 但缺 demo 不得判定为已能用"
        # 与 hive_fde 的签字规则不冲突：它不是被阻塞卡
        assert hive_fde.discovery_ok(c) is True
        assert hive_fde.fde_block_reason(c) == ""


def test_discovery_doc_series_matches_samples():
    assert DISCOVERY.is_file() and PLAN.is_file()
    doc = hive_fde.parse_discovery_doc(DISCOVERY.read_text(encoding="utf-8"))
    assert doc["series"] == "internal-light"
    assert doc["status"] == "signed"
    assert doc["signer"]
    for tid, card in _cards().items():
        assert str(card.get("series")) == doc["series"], tid
    plan_text = PLAN.read_text(encoding="utf-8")
    assert "## 变更记录" in plan_text


def test_negative_removing_demo_ref_leaves_ready_set():
    """反证：把 T-9101 的 demo_ref 去掉后，同一 _demo_usable 判定必须失败（不进已能用）。"""
    cards = _cards()
    usable = next(c for c in cards.values()
                  if c.get("discovery_status") == "signed"
                  and c.get("state") == "done"
                  and str(c.get("demo_ref") or "").strip())
    assert _demo_usable(usable) is True
    broken = dict(usable)
    broken["demo_ref"] = ""
    assert _demo_usable(broken) is False


def test_negative_removing_signature_blocks_card():
    """反证：去掉 signed 状态后，同一 hive_fde.fde_block_reason 必须变为固定阻塞原因。"""
    cards = _cards()
    signed = next(c for c in cards.values() if c.get("discovery_status") == "signed")
    assert hive_fde.fde_block_reason(signed) == ""
    broken = dict(signed)
    broken["discovery_status"] = "pending"
    assert hive_fde.fde_block_reason(broken) == BLOCK_REASON


def test_sample_cards_not_in_tasks_dir():
    """样例卡不写入协调仓 tasks/、不参与调度。"""
    tasks_dir = ROOT / "tasks"
    if tasks_dir.is_dir():
        for tid in _cards():
            assert not list(tasks_dir.rglob(f"{tid}.md")), f"样例卡 {tid} 不应出现在 tasks/"