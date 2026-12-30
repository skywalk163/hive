"""T-1525 判据：scripts/fde_demo_overview.py 生成/校验跨组 FDE 演示总览。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "fde_demo_overview.py"


def _write(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode("utf-8"))
    return p


def _card(tid: str, series: str, *, state="done", demo_ref=""):
    lines = ["---", f"id: {tid}", f"title: 卡 {tid}", "repo: hive",
             f"state: {state}", f"series: {series}"]
    if demo_ref:
        lines.append(f"demo_ref: {demo_ref}")
    lines += ["---", "", f"# {tid}", ""]
    return "\n".join(lines)


def _fixture(tmp: Path) -> Path:
    root = tmp / "coord"
    _write(root, "docs/FDE演示索引.md",
           "# FDE 演示索引\n\n## T-9001\n\n演示入口。\n\n## T-9002\n\n演示入口。\n")
    _write(root, "tasks/T-9001.md", _card(
        "T-9001", "fde-v02", demo_ref="docs/FDE演示索引.md#t-9001"))
    _write(root, "tasks/T-9002.md", _card(
        "T-9002", "fde-v03", demo_ref="docs/FDE演示索引.md#t-9002"))
    _write(root, "tasks/T-9003.md", _card("T-9003", "fde-v05", state="ready"))
    return root


def _run(root: Path, *args):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--dir", str(root), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env)


def test_generate_then_check_pass(tmp_path):
    root = _fixture(tmp_path)
    p = _run(root, "--out", "docs/FDE演示总览.md")
    assert p.returncode == 0, p.stdout + p.stderr
    overview = (root / "docs" / "FDE演示总览.md").read_text(encoding="utf-8")
    for sec in ("## fde-v02", "## fde-v03", "## fde-v05"):
        assert sec in overview
    assert "覆盖：1/1" in overview

    c = _run(root, "--check")
    assert c.returncode == 0, c.stdout + c.stderr

    j = _run(root, "--json")
    assert j.returncode == 0
    d = json.loads(j.stdout)
    assert d["schema"] == "fde.demo.overview/v1"
    by = {g["series"]: g for g in d["groups"]}
    assert by["fde-v02"]["done"] == 1 and by["fde-v02"]["covered"] == 1
    assert by["fde-v05"]["done"] == 0 and by["fde-v05"]["missing"] == []


def test_check_fails_after_card_change(tmp_path):
    root = _fixture(tmp_path)
    assert _run(root, "--out", "docs/FDE演示总览.md").returncode == 0
    # 新增一张 done 卡但缺 demo_ref：总览过期 + 缺失清单变化 → check 失败
    _write(root, "tasks/T-9004.md", _card("T-9004", "fde-v02", demo_ref=""))
    c = _run(root, "--check")
    assert c.returncode == 1
    assert "不一致" in c.stdout

    # 重新生成后 check 通过，且缺失清单列出 T-9004
    assert _run(root, "--out", "docs/FDE演示总览.md").returncode == 0
    c2 = _run(root, "--check")
    assert c2.returncode == 0, c2.stdout
    d = json.loads(_run(root, "--json").stdout)
    v2 = [g for g in d["groups"] if g["series"] == "fde-v02"][0]
    assert v2["missing"] == ["T-9004"] and v2["covered"] == 1


def test_missing_target_and_anchor_reported(tmp_path):
    root = _fixture(tmp_path)
    # 再加一张卡指向不存在的文件与不存在的锚点
    _write(root, "tasks/T-9005.md", _card(
        "T-9005", "fde-v03", demo_ref="docs/不存在.md#t-9005"))
    _write(root, "tasks/T-9006.md", _card(
        "T-9006", "fde-v03", demo_ref="docs/FDE演示索引.md#t-9999"))
    g = _run(root, "--out", "docs/FDE演示总览.md")
    # 生成不崩溃，缺失清单如实列出
    assert g.returncode == 0, g.stdout + g.stderr
    j = json.loads(_run(root, "--json").stdout)
    v3 = [x for x in j["groups"] if x["series"] == "fde-v03"][0]
    assert "docs/不存在.md" in v3["missing_targets"]
    docs = {d["path"]: d for d in v3["docs"]}
    assert "t-9999" in docs["docs/FDE演示索引.md"]["anchors_missing"]

    c = _run(root, "--check")
    assert c.returncode == 1
    assert "docs/不存在.md" in c.stdout
    assert "t-9999" in c.stdout