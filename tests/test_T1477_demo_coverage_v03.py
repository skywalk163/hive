"""T-1477 fde-v03 试点组 demo 补齐：演示索引 + 31 张卡 demo_ref + 覆盖测试（纯静态）。"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import hive_fde  # noqa: E402
from hive import parse_card  # noqa: E402

INDEX_REL = "docs/FDE演示索引-v03.md"
INDEX = ROOT / INDEX_REL
# 已可用的 4 张 v0.3 卡保留各自原 demo_ref，不指向本索引
PRESERVED_IDS = {"T-1434", "T-1439", "T-1440", "T-1449"}


def _cards(series: str) -> dict[str, dict]:
    """扫描 tasks/T-*.md（含子目录）中指定 series 的 FDE 卡。"""
    cards: dict[str, dict] = {}
    for path in sorted((ROOT / "tasks").glob("**/T-*.md")):
        data, _body = parse_card(path)
        if str(data.get("series") or "").strip() != series:
            continue
        cards[path.stem] = data
    return cards


def test_index_document_exists():
    assert INDEX.is_file(), f"缺少演示索引：{INDEX_REL}"
    text = INDEX.read_text(encoding="utf-8")
    assert text.strip(), "演示索引为空"


def test_fde_v03_done_cards_have_valid_demo_ref():
    cards = _cards("fde-v03")
    assert len(cards) == 35, f"fde-v03 应为 35 张卡，实际 {len(cards)}"
    done = {tid: c for tid, c in cards.items() if c.get("state") == "done"}
    assert len(done) == 35, f"fde-v03 done 卡应为 35 张，实际 {len(done)}"
    missing = [tid for tid, c in done.items()
               if not str(c.get("demo_ref") or "").strip()]
    assert not missing, f"done 卡缺 demo_ref：{missing}"
    for tid, card in done.items():
        ref = str(card.get("demo_ref") or "").strip()
        hive_fde.validate_demo_ref(ref)
        if ref.startswith(INDEX_REL + "#"):
            anchor = ref.split("#", 1)[1]
            assert re.fullmatch(r"t-\d{4}", anchor), f"{tid} demo_ref 锚点形状非法: {ref}"
            assert anchor == tid.lower(), f"{tid} demo_ref 锚点应指向自身小节: {ref}"


def test_index_has_section_for_every_fde_v03_card():
    cards = _cards("fde-v03")
    text = INDEX.read_text(encoding="utf-8")
    headings = set(re.findall(r"^## (T-\d{4})\s*$", text, re.M))
    missing = sorted(set(cards) - headings)
    assert not missing, f"演示索引缺卡号小节：{missing}"
    preserved = sorted(
        tid for tid in cards
        if not str(cards[tid].get("demo_ref") or "").strip().startswith(INDEX_REL + "#"))
    assert set(preserved) == PRESERVED_IDS, (
        f"应仅 4 张既可有可用入口的卡保留原 demo_ref，实际 {preserved}")


def test_fde_v03_discovery_ref_and_status_unchanged():
    cards = _cards("fde-v03")
    for tid, card in cards.items():
        ref = str(card.get("discovery_ref") or "").strip()
        status = str(card.get("discovery_status") or "").strip()
        assert ref == "discovery/fde-v03.md#signed", f"{tid} discovery_ref 被改动: {ref!r}"
        assert status == "signed", f"{tid} discovery_status 被改动: {status!r}"
    assert (ROOT / "discovery" / "fde-v03.md").is_file()


def test_all_done_fde_cards_have_demo_ref_for_require_demo():
    """fde_check --require-demo 扫描全仓 done FDE 卡：v0.2/v0.3/v0.4 均不得留空。"""
    checked = 0
    for series in ("fde-v02", "fde-v03", "fde-v04"):
        for tid, card in _cards(series).items():
            if str(card.get("state") or "").strip().lower() != "done":
                continue
            if not hive_fde.is_fde_card(card):
                continue
            ref = str(card.get("demo_ref") or "").strip()
            assert ref, f"{tid}（{series}）done 但缺 demo_ref"
            hive_fde.validate_demo_ref(ref)
            checked += 1
    assert checked >= 88, f"应扫描到全部 done FDE 卡，实际仅 {checked}"