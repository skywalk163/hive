"""T-1444 fde-v02 试点组 demo 补齐：演示索引 + 25 张卡 demo_ref + 覆盖测试（纯静态）。"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import hive_fde  # noqa: E402
from hive import parse_card  # noqa: E402

INDEX_REL = "docs/FDE演示索引.md"
INDEX = ROOT / INDEX_REL


def _fde_v02_cards() -> dict[str, dict]:
    """扫描 tasks/T-*.md（含子目录）中 series=fde-v02 的 FDE 卡。"""
    cards: dict[str, dict] = {}
    for path in sorted((ROOT / "tasks").glob("**/T-*.md")):
        data, _body = parse_card(path)
        if str(data.get("series") or "").strip() != "fde-v02":
            continue
        cards[path.stem] = data
    return cards


def test_index_document_exists():
    assert INDEX.is_file(), f"缺少演示索引：{INDEX_REL}"
    text = INDEX.read_text(encoding="utf-8")
    assert text.strip(), "演示索引为空"


def test_fde_v02_done_cards_have_valid_demo_ref():
    cards = _fde_v02_cards()
    assert len(cards) == 29, f"fde-v02 应为 29 张卡，实际 {len(cards)}"
    done = {tid: c for tid, c in cards.items() if c.get("state") == "done"}
    assert len(done) == 29, f"fde-v02 done 卡应为 29 张，实际 {len(done)}"
    missing = [tid for tid, c in done.items()
               if not str(c.get("demo_ref") or "").strip()]
    assert not missing, f"done 卡缺 demo_ref：{missing}"
    for tid, card in done.items():
        ref = str(card.get("demo_ref") or "").strip()
        # 形状合法（相对路径、无空白/反斜杠/盘符）
        hive_fde.validate_demo_ref(ref)
        # 新增/已有 demo_ref 均指向演示索引或至少形状合法；缺索引锚点的必须命中索引
        if ref.startswith(INDEX_REL + "#"):
            anchor = ref.split("#", 1)[1]
            assert re.fullmatch(r"t-\d{4}", anchor), f"{tid} demo_ref 锚点形状非法: {ref}"


def test_index_has_section_for_every_fde_v02_card():
    cards = _fde_v02_cards()
    text = INDEX.read_text(encoding="utf-8")
    headings = set(re.findall(r"^## (T-\d{4})\s*$", text, re.M))
    missing = sorted(set(cards) - headings)
    assert not missing, f"演示索引缺卡号小节：{missing}"
    stripped = [tid for tid in sorted(cards)
                if not str(cards[tid].get("demo_ref") or "").strip().startswith(
                    INDEX_REL + "#")]
    # 已可用 4 张（T-1398/1405/1410/1414）保留原 demo_ref；其余 25 张必须指向本索引对应锚点
    for tid in sorted(cards):
        card = cards[tid]
        ref = str(card.get("demo_ref") or "").strip()
        if ref.startswith(INDEX_REL + "#"):
            anchor = ref.split("#", 1)[1]
            assert anchor == tid.lower(), f"{tid} demo_ref 锚点应指向自身小节: {ref}"
    assert len(stripped) == 4, f"应仅 4 张既有卡保留其它 demo_ref，实际 {stripped}"


def test_fde_v02_discovery_ref_and_status_unchanged():
    cards = _fde_v02_cards()
    for tid, card in cards.items():
        ref = str(card.get("discovery_ref") or "").strip()
        status = str(card.get("discovery_status") or "").strip()
        assert ref == "discovery/fde-v02.md#signed", f"{tid} discovery_ref 被改动: {ref!r}"
        assert status == "signed", f"{tid} discovery_status 被改动: {status!r}"
    doc_ref = _fde_v02_cards()
    assert doc_ref, "未扫到 fde-v02 卡"
    assert (ROOT / "discovery" / "fde-v02.md").is_file()