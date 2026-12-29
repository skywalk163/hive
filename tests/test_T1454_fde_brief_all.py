"""T-1454 `hive fde brief --all [--out FILE]` 多组简报与落盘判据。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import hive_fde_brief  # noqa: E402


def _doc(g: str, status: str = "已签字") -> str:
    return (f"# Discovery：{g}\n\n"
            f"> 当前状态：{status}\n"
            f"> 关联任务组：{g}\n"
            f"> 业务负责人签字：张三（负责人）\n\n"
            f"## 字段说明\n\n"
            f"| 字段 | 内容 | 填写要求 |\n|---|---|---|\n"
            f"| 客户原始诉求 | 诉求 | 原话 |\n"
            f"| 真实问题假设 | 假设 | 问题 |\n"
            f"| 伪需求 / 排除项 | 1. 不做权限 | 至少 1 条 |\n"
            f"| 最小验证实验 | 实验 | 1 周 |\n"
            f"| 成功标准 | 标准 | 可感知 |\n"
            f"| 业务负责人签字 | 张三（负责人） | 与机读行一致 |\n"
            f"| 当前状态 | {status} | 与机读行一致 |\n"
            f"| 关联任务组 | {g} | 与卡面一致 |\n")


def _card(tid: str, group: str, state: str, *, demo_ref="") -> str:
    lines = ["---", f"id: {tid}", f"title: 卡 {tid}", "repo: hive",
             f"state: {state}", f"series: {group}",
             f"discovery_ref: discovery/{group}.md",
             "discovery_status: signed", "business_outcome: 业务结果"]
    if demo_ref:
        lines.append(f"demo_ref: {demo_ref}")
    lines += ["---", "", f"# 卡 {tid}", ""]
    return "\n".join(lines)


def _write(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode("utf-8"))
    return p


def _fixture(world):
    root = world.hive1
    _write(root, "discovery/alpha.md", _doc("alpha"))
    _write(root, "discovery/middle.md", _doc("middle", "待访谈"))
    _write(root, "discovery/zeta.md", _doc("zeta"))
    # 下划线开头模板/草稿必须被跳过
    _write(root, "discovery/_template.md", _doc("template"))
    _write(root, "discovery/_draft.md", _doc("draft"))
    _write(root, "tasks/T-1001.md", _card(
        "T-1001", "alpha", "done", demo_ref="https://example.com/demo/1001"))
    _write(root, "tasks/T-1002.md", _card("T-1002", "alpha", "done"))
    _write(root, "tasks/T-1003.md", _card("T-1003", "alpha", "ready"))
    _write(root, "tasks/T-1004.md", _card(
        "T-1004", "zeta", "done", demo_ref="https://example.com/demo/1004"))
    _write(root, "tasks/T-1005.md", _card("T-1005", "zeta", "blocked"))


def test_brief_all_json_sorted_and_matches_single(world):
    _fixture(world)
    p = world.hive("fde", "brief", "--all", "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    data = json.loads(p.stdout)
    assert data["schema"] == "fde.brief.all/v1"
    groups = data["groups"]
    assert [g["series"] for g in groups] == ["alpha", "middle", "zeta"]
    for g in groups:
        assert g["schema"] == "fde.brief/v1"

    alpha = groups[0]
    assert alpha["cards"] == {"total": 3, "done": 2, "running": 0, "blocked": 0}
    assert alpha["pending_demo"] == ["T-1002"]
    assert alpha["available_cards"] == ["T-1001"]
    assert alpha["status"] == "signed" and alpha["signer"] == "张三（负责人）"
    zeta = groups[2]
    assert zeta["cards"] == {"total": 2, "done": 1, "running": 0, "blocked": 1}
    assert zeta["available_cards"] == ["T-1004"] and zeta["pending_demo"] == []

    # 每组的 dict 与单组 brief --json 完全一致
    assert alpha == world.hive_json("fde", "brief", "alpha")
    assert zeta == world.hive_json("fde", "brief", "zeta")


def test_brief_all_text_groups_in_order(world):
    _fixture(world)
    p = world.hive("fde", "brief", "--all")
    assert p.returncode == 0, p.stdout + p.stderr
    out = p.stdout
    assert out.index("## 组：alpha") < out.index("## 组：middle") < out.index("## 组：zeta")
    assert "template" not in out and "_draft" not in out
    # 核心行
    assert "状态：" in out and "业务负责人签字：" in out
    assert "卡统计：total 3 · done 2 · running 0 · blocked 0" in out
    assert "待补 demo：T-1002" in out
    assert "已可用：T-1001" in out


def test_brief_all_empty_state(world):
    # 没有 discovery 目录
    p = world.hive("fde", "brief", "--all", "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    assert json.loads(p.stdout) == {"schema": "fde.brief.all/v1", "groups": []}
    pt = world.hive("fde", "brief", "--all")
    assert pt.returncode == 0 and "没有正式 Discovery 文档" in pt.stdout

    # 只有 _ 开头的模板文件 → 仍为空
    _write(world.hive1, "discovery/_template.md", _doc("tpl"))
    p2 = world.hive("fde", "brief", "--all", "--json")
    assert p2.returncode == 0
    assert json.loads(p2.stdout) == {"schema": "fde.brief.all/v1", "groups": []}


def test_out_writes_same_content_and_creates_dirs(world, tmp_path):
    _fixture(world)
    out_dir = tmp_path / "brief_out"

    # --all --json --out（父目录多级不存在自动建）
    pj = world.hive("fde", "brief", "--all", "--json", "--out",
                    str(out_dir / "nested" / "all.json"))
    assert pj.returncode == 0, pj.stdout + pj.stderr
    fjson = out_dir / "nested" / "all.json"
    assert fjson.is_file()
    assert fjson.read_bytes() == pj.stdout.encode("utf-8")
    assert json.loads(fjson.read_text(encoding="utf-8"))["schema"] == "fde.brief.all/v1"

    # --all 文本 --out
    pt = world.hive("fde", "brief", "--all", "--out", str(out_dir / "all.md"))
    assert pt.returncode == 0
    fmd = out_dir / "all.md"
    assert fmd.is_file() and fmd.read_bytes() == pt.stdout.encode("utf-8")
    assert "## 组：alpha" in fmd.read_text(encoding="utf-8")

    # 单组 --out（文本 + JSON）
    ps = world.hive("fde", "brief", "alpha", "--out", str(out_dir / "alpha.md"))
    assert ps.returncode == 0
    assert (out_dir / "alpha.md").read_text(encoding="utf-8") == ps.stdout
    psj = world.hive("fde", "brief", "alpha", "--json",
                     "--out", str(out_dir / "alpha.json"))
    assert psj.returncode == 0
    assert (out_dir / "alpha.json").read_bytes() == psj.stdout.encode("utf-8")
    assert json.loads((out_dir / "alpha.json").read_text(encoding="utf-8"))["series"] == "alpha"


def test_single_group_brief_regression(world):
    _fixture(world)
    root = world.hive1
    expected = hive_fde_brief.build_brief(root, "alpha")
    got = world.hive_json("fde", "brief", "alpha")
    assert got == expected
    pt = world.hive("fde", "brief", "alpha")
    assert pt.returncode == 0
    assert pt.stdout == hive_fde_brief.format_brief(expected)
    # 仍包含原有全部章节
    for title in ("# FDE 简报：alpha", "## Discovery", "## 外部签署凭证",
                  "## 签约台账", "## 所属租户", "## 轻量计划", "## 卡统计"):
        assert title in pt.stdout
    # 单组 --json 顶层字段不变
    assert set(got) == {
        "schema", "series", "doc", "status", "status_raw", "signer",
        "cosigners", "latest_event", "attest", "contract", "tenant", "plan",
        "cards", "blocked_cards", "pending_demo", "available_cards",
        "recent_changes",
    }
    # --help 暴露 --all / --out
    ph = world.hive("fde", "--help")
    assert "--all" in ph.stdout and "--out" in ph.stdout