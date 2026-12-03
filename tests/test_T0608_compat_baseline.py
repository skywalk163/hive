"""T-0608：旧卡兼容比对脚本（tests/compat_baseline_T0608.py）自身的回归。

任务书要求「已有字段的值、卡片数量、顺序（按 id）必须完全一致，只允许新增
machine / project / series 等字段」。这里把判据钉死，防止以后有人把比对脚本
放宽成「差不多就行」。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

import compat_baseline_T0608 as compat  # noqa: E402

BASE = [
    {"id": "T-0001", "state": "done", "title": "a", "priority": "P1"},
    {"id": "T-0002", "state": "ready", "title": "b", "priority": "P2"},
]


def _after_rows():
    rows = [dict(row) for row in BASE]
    for row in rows:
        row.update({"machine": {}, "machine_text": "", "machine_ok": None,
                    "machine_reasons": []})
    return rows


def test_identical_snapshot_passes_with_zero_new_fields():
    report = compat.compare(BASE, [dict(row) for row in BASE])
    assert report["ok"], report["errors"]
    assert report["cards"] == 2
    assert report["new_fields"] == []
    assert "仅新增字段 0 个" in report["summary"]


def test_allowed_new_fields_pass():
    report = compat.compare(BASE, _after_rows())
    assert report["ok"], report["errors"]
    assert report["new_fields"] == sorted(
        ["machine", "machine_text", "machine_ok", "machine_reasons"])
    assert "2 张卡" in report["summary"] and "无值变更" in report["summary"]


def test_value_change_fails():
    after = _after_rows()
    after[1]["state"] = "running"
    report = compat.compare(BASE, after)
    assert not report["ok"]
    assert any("T-0002 字段 state 值变了" in e for e in report["errors"])


def test_card_count_change_fails():
    report = compat.compare(BASE, _after_rows()[:1])
    assert not report["ok"]
    assert any("卡片数量变了" in e for e in report["errors"])


def test_order_change_fails():
    after = list(reversed(_after_rows()))
    report = compat.compare(BASE, after)
    assert not report["ok"]
    assert any("顺序变了" in e for e in report["errors"])


def test_unknown_new_field_fails():
    after = _after_rows()
    after[0]["surprise"] = 1
    report = compat.compare(BASE, after)
    assert not report["ok"]
    assert any("未登记的新字段 surprise" in e for e in report["errors"])


def test_missing_old_field_fails():
    after = _after_rows()
    del after[0]["priority"]
    report = compat.compare(BASE, after)
    assert not report["ok"]
    assert any("T-0001 丢了字段 priority" in e for e in report["errors"])


def test_type_change_is_not_equal():
    """`"12"` 与 `12`、`None` 与 `false` 都算值变更，不能靠 == 糊过去。"""
    after = _after_rows()
    after[0]["priority"] = 1
    report = compat.compare(BASE, after)
    assert not report["ok"]
