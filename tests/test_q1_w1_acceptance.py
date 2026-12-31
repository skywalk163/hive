# -*- coding: utf-8 -*-
"""T-1795 验收：q1-w1 收官文档静态断言 + 反证（不跨仓执行）。"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "q1-w1-收官验收.md"

REQUIRED_CARD_IDS = [f"T-{n}" for n in range(1782, 1796)]  # T-1782 ~ T-1795 共 14 张
REQUIRED_TOKENS = ["96/126", "76.19%", "35/126", "24/24", "2027-01-01", "诚实边界"]
REQUIRED_PRODUCT_PATHS = [
    "scripts/release_train.py",
    "docs/发布列车.md",
    "docs/releases/2027-01-01.md",
    "deploy/oneclick/docker-compose.yml",
    "deploy/oneclick/install.sh",
    "deploy/oneclick/smoke.sh",
    "deploy/oneclick/README.md",
    "deploy/oneclick/.env.example",
]
STATUS_SENTENCE = "以各卡 verify 结果为准"


def validate_acceptance_doc(text: str, root: Path | None = None) -> list[str]:
    """校验收官文档字符串；返回错误列表（空=通过）。供反证夹具直接调用。"""
    errors: list[str] = []
    if not isinstance(text, str) or not text.strip():
        return ["文档为空"]
    for card in REQUIRED_CARD_IDS:
        if card not in text:
            errors.append(f"缺少卡号: {card}")
    for tok in REQUIRED_TOKENS:
        if tok not in text:
            errors.append(f"缺少关键判据/数字/小节: {tok}")
    if STATUS_SENTENCE not in text:
        errors.append(f"缺少状态口径: {STATUS_SENTENCE}")
    if "| done |" in text.lower() or "状态：done" in text:
        errors.append("状态栏不得预先写 done")
    if root is not None:
        for rel in REQUIRED_PRODUCT_PATHS:
            if not (root / rel).is_file():
                errors.append(f"引用的 hive 侧产物路径不存在: {rel}")
    return errors


def test_doc_exists_and_valid():
    assert DOC.is_file(), "docs/q1-w1-收官验收.md 缺失"
    text = DOC.read_text(encoding="utf-8")
    errors = validate_acceptance_doc(text, ROOT)
    assert errors == [], errors


def test_doc_contains_all_14_cards():
    text = DOC.read_text(encoding="utf-8")
    for card in REQUIRED_CARD_IDS:
        assert card in text, card
    assert len(REQUIRED_CARD_IDS) == 14
    # 系列卡表覆盖 T-1782~T-1795 全部 14 个卡号
    assert "T-1782" in text and "T-1794" in text and "T-1795" in text


def test_doc_contains_key_numbers_and_honest_boundary():
    text = DOC.read_text(encoding="utf-8")
    for tok in ("96/126", "76.19%", "35/126", "24/24", "2027-01-01", "诚实边界"):
        assert tok in text, tok
    # 诚实边界要点
    for phrase in ("真机容器 30 分钟实测待执行", "rc 草案未签发", "PYPI token", "真实 LLM key"):
        assert phrase in text, phrase


def test_required_hive_product_paths_exist():
    for rel in REQUIRED_PRODUCT_PATHS:
        p = ROOT / rel
        assert p.is_file(), f"缺少 hive 侧产物: {rel}"
        assert p.stat().st_size > 0, f"hive 侧产物为空: {rel}"


def test_counterexample_missing_card_id_is_red():
    text = DOC.read_text(encoding="utf-8")
    mutated = text.replace("T-1785", "T-XXXX")
    errors = validate_acceptance_doc(mutated, ROOT)
    assert any("T-1785" in e for e in errors), errors
    assert validate_acceptance_doc(mutated, ROOT) != []


def test_counterexample_wrong_number_and_missing_boundary_are_red():
    text = DOC.read_text(encoding="utf-8")
    bad_num = text.replace("76.19%", "77.19%")
    errors = validate_acceptance_doc(bad_num, ROOT)
    assert any("76.19%" in e for e in errors), errors
    bad_boundary = text.replace("诚实边界", "其他小节")
    errors2 = validate_acceptance_doc(bad_boundary, ROOT)
    assert any("诚实边界" in e for e in errors2), errors2
    # 反证：缺产物路径也必须判红（用空临时根模拟缺文件）
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        errors3 = validate_acceptance_doc(text, Path(td))
    assert any("产物路径不存在" in e for e in errors3), errors3
