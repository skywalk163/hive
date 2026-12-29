"""T-1390 建卡联动 `--from-discovery` + demo_ref 形状校验 + 文档一致性。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from hive import parse_card  # noqa: E402

DOC = """# Discovery：g1

> 当前状态：{status}
> 关联任务组：{series}
> 业务负责人签字：张三（负责人）
"""


def _write_doc(world, group="g1", status="已签字", series="g1"):
    p = world.hive1 / "discovery" / f"{group}.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(DOC.format(status=status, series=series), encoding="utf-8")
    return p


def _card(world, tid):
    data, _ = parse_card(world.hive1 / "tasks" / f"{tid}.md")
    return data


def _make(world, tid, *extra, check=True):
    return world.hive("task", "new", "--id", tid, "--title", f"卡 {tid}",
                      "--repo", "light", "--body", "x", *extra, check=check)


def test_from_discovery_signed_derives_fields(world):
    _write_doc(world, "g1", "已签字", "g1")
    p = _make(world, "T-1201", "--from-discovery", "g1",
              "--business-outcome", "每周少做 3 次手工核对")
    assert p.returncode == 0, p.stdout + p.stderr
    c = _card(world, "T-1201")
    assert c["series"] == "g1"
    assert c["discovery_ref"] == "discovery/g1.md#signed"
    assert c["discovery_status"] == "signed"
    assert c["business_outcome"] == "每周少做 3 次手工核对"


def test_from_discovery_requires_business_outcome(world):
    _write_doc(world, "g1", "已签字", "g1")
    p = _make(world, "T-1202", "--from-discovery", "g1", check=False)
    assert p.returncode != 0
    out = p.stdout + p.stderr
    assert "business-outcome" in out
    assert not (world.hive1 / "tasks" / "T-1202.md").exists()


def test_from_discovery_pending_doc(world):
    _write_doc(world, "g2", "待访谈", "g2")
    p = _make(world, "T-1203", "--from-discovery", "g2",
              "--business-outcome", "潜在价值")
    assert p.returncode == 0, p.stdout + p.stderr
    c = _card(world, "T-1203")
    assert c["series"] == "g2"
    assert c["discovery_ref"] == "discovery/g2.md"
    assert c["discovery_status"] == "pending"


def test_from_discovery_series_mismatch_rejected(world):
    _write_doc(world, "g3", "已签字", "other-group")
    p = _make(world, "T-1204", "--from-discovery", "g3",
              "--business-outcome", "x", check=False)
    assert p.returncode != 0
    assert "不一致" in (p.stdout + p.stderr)
    assert not (world.hive1 / "tasks" / "T-1204.md").exists()


def test_from_discovery_explicit_conflicts_rejected_same_accepted(world):
    _write_doc(world, "g4", "已签字", "g4")
    p = _make(world, "T-1205", "--from-discovery", "g4",
              "--business-outcome", "x",
              "--discovery-status", "pending", check=False)
    assert p.returncode != 0 and "冲突" in (p.stdout + p.stderr)

    p = _make(world, "T-1206", "--from-discovery", "g4",
              "--business-outcome", "x", "--series", "other", check=False)
    assert p.returncode != 0 and "冲突" in (p.stdout + p.stderr)

    p = _make(world, "T-1207", "--from-discovery", "g4",
              "--business-outcome", "x", "--series", "g4",
              "--discovery-ref", "discovery/g4.md#signed",
              "--discovery-status", "signed")
    assert p.returncode == 0, p.stdout + p.stderr
    assert _card(world, "T-1207")["series"] == "g4"


def test_demo_ref_shapes(world):
    _write_doc(world, "g5", "已签字", "g5")
    for i, ok_ref in enumerate(("https://example.com/demo",
                                "docs/demo.md", "build/demo/index.html")):
        p = _make(world, f"T-121{i}", "--from-discovery", "g5",
                  "--business-outcome", "x", "--demo-ref", ok_ref)
        assert p.returncode == 0, (ok_ref, p.stdout, p.stderr)
        assert _card(world, f"T-121{i}")["demo_ref"] == ok_ref

    bad_refs = ["C:\\demo\\a.html", "C:/demo/a.html", "a\\b.html",
                "../secret.md", "docs/../x", "javascript:alert(1)",
                "https://example.com/a b", "ftp://example.com/demo"]
    for i, bad in enumerate(bad_refs):
        tid = f"T-122{i}"
        p = _make(world, tid, "--from-discovery", "g5",
                  "--business-outcome", "x", "--demo-ref", bad, check=False)
        assert p.returncode != 0, bad
        assert "demo_ref" in (p.stdout + p.stderr)
        assert not (world.hive1 / "tasks" / f"{tid}.md").exists()


def test_general_series_doc_consistency_when_doc_exists(world):
    _write_doc(world, "g6", "已签字", "g6")
    p = _make(world, "T-1231", "--series", "other",
              "--discovery-ref", "discovery/g6.md",
              "--business-outcome", "x", check=False)
    assert p.returncode != 0
    assert "不一致" in (p.stdout + p.stderr)
    assert not (world.hive1 / "tasks" / "T-1231.md").exists()

    # 文档不存在时不阻断（留给 fde_check 报 ERROR）
    p = _make(world, "T-1232", "--series", "ghost",
              "--discovery-ref", "discovery/ghost.md",
              "--business-outcome", "x")
    assert p.returncode == 0, p.stdout + p.stderr
    assert _card(world, "T-1232")["series"] == "ghost"