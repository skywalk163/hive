"""T-1555 判据：hive fde release-notes <组> [--out FILE] [--json]（fde.release_notes/v1）。"""

from __future__ import annotations

import json

DOC_TMPL = """# Discovery：{group}

> 当前状态：待访谈
> 关联任务组：{group}
> 业务负责人签字：（待签）

## 字段说明

| 字段 | 内容 | 填写要求 |
|---|---|---|
| 客户原始诉求 | 每周手工拼进度 | 原话 |
| 真实问题假设 | 每周多花 3 小时 | 问题 |
| 伪需求 / 排除项 | 1. 不做权限系统 | 至少 1 条 |
| 最小验证实验 | 一屏看板演示 | 1 周 |
| 成功标准 | 每周少做 3 次手工核对 | 可感知 |
| 业务负责人签字 | （待签） | 与机读行一致 |
| 当前状态 | 待访谈 | 与机读行一致 |
| 关联任务组 | {group} | 与卡面一致 |
"""


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8") if isinstance(text, str) else text)


def _card(tid, *, group="g-rn", repo="hive", state="done", role=None,
          title="卡标题", outcome="每周少做 3 次核对", demo_ref="docs/demo.md"):
    lines = [
        "---", f"id: {tid}", f"title: {title}", f"repo: {repo}", "base: main",
        f"state: {state}", f"series: {group}",
        f"discovery_ref: discovery/{group}.md", "discovery_status: signed",
        f"business_outcome: {outcome}", "priority: P1",
    ]
    if role:
        lines.append(f"series_role: {role}")
    if demo_ref:
        lines.append(f"demo_ref: {demo_ref}")
    lines += ["---", "", f"# {tid}", ""]
    return "\n".join(lines)


def _setup(world, group="g-rn"):
    root = world.hive1
    _write(root / "discovery" / f"{group}.md", DOC_TMPL.format(group=group))
    p = world.hive("discovery", "sign", group, "--by", "张三", "--role", "负责人")
    assert p.returncode == 0, p.stdout + p.stderr
    _write(root / "tasks" / "T-9001.md", _card(
        "T-9001", group=group, repo="hive", role="code", title="卡一",
        outcome="省掉 3 次手工核对", demo_ref="docs/a.md"))
    _write(root / "tasks" / "T-9002.md", _card(
        "T-9002", group=group, repo="hive", role="verify", title="卡二",
        outcome="验收", demo_ref=""))
    _write(root / "tasks" / "T-9003.md", _card(
        "T-9003", group=group, repo="hiveteam", role="code",
        title="卡三 | 含竖线", outcome="少做报表 | 自动", demo_ref="docs/c.md"))
    _write(root / "tasks" / "T-9004.md", _card(
        "T-9004", group=group, repo="hive", role="code", state="ready"))
    _write(root / "tasks" / "T-9005.md", _card(
        "T-9005", group=group, repo="hive", role="code"))
    _write(root / "tasks" / "T-9006.md", _card(
        "T-9006", group=group, repo="hive", role=None, title="无角色卡"))
    # 其它组 done 卡不应混入
    _write(root / "tasks" / "T-9009.md", _card(
        "T-9009", group=group, repo="hive", role="code"))
    other = (root / "tasks" / "T-9009.md").read_text(encoding="utf-8").replace(
        "g-rn", "g-other")
    _write(root / "tasks" / "T-9009.md", other)
    return root


def test_release_notes_json_groups_by_repo_and_role(world):
    root = _setup(world)
    before = (root / "tasks" / "T-9001.md").read_bytes()
    p = world.hive("fde", "release-notes", "g-rn", "--json", check=False)
    assert p.returncode == 0, p.stdout + p.stderr
    d = json.loads(p.stdout)
    assert d["schema"] == "fde.release_notes/v1"
    assert d["group"] == "g-rn" and d["generated_at"]
    assert d["total"] == 5  # T-9001/9002/9003/9005/9006 done；T-9004 ready 不算；T-9009 别组不算
    keys = [(g["repo"], g["series_role"]) for g in d["groups"]]
    assert keys == [("hive", "(未标 series_role)"), ("hive", "code"),
                    ("hive", "verify"), ("hiveteam", "code")]
    by_key = {(g["repo"], g["series_role"]): g for g in d["groups"]}
    code_hive = by_key[("hive", "code")]
    assert [c["id"] for c in code_hive["cards"]] == ["T-9001", "T-9005"]
    c1 = code_hive["cards"][0]
    for k in ("id", "title", "business_outcome", "demo_ref"):
        assert k in c1
    assert c1["title"] == "卡一" and c1["business_outcome"] == "省掉 3 次手工核对"
    assert c1["demo_ref"] == "docs/a.md"
    verify_items = by_key[("hive", "verify")]["cards"]
    assert verify_items[0]["id"] == "T-9002" and verify_items[0]["demo_ref"] == ""
    assert by_key[("hiveteam", "code")]["cards"][0]["id"] == "T-9003"
    # 只读：不改卡面
    assert (root / "tasks" / "T-9001.md").read_bytes() == before


def test_release_notes_markdown_out_file_and_escape(world):
    root = _setup(world)
    out = world.root / "out" / "release-notes.md"
    p = world.hive("fde", "release-notes", "g-rn", "--out", str(out),
                   check=False)
    assert p.returncode == 0, p.stdout + p.stderr
    assert out.is_file()
    md = out.read_text(encoding="utf-8")
    assert md == p.stdout
    assert md.startswith("# FDE 发布说明：g-rn")
    assert "- done 卡：5 张" in md
    assert "## 仓库：hive / 角色：code（2 张）" in md
    assert "| 卡号 | 标题 | business_outcome | demo_ref |" in md
    assert "| T-9001 | 卡一 | 省掉 3 次手工核对 | docs/a.md |" in md
    assert "###" not in md
    # 竖线被转义，不破坏表格
    assert "卡三 \\| 含竖线" in md and "少做报表 \\| 自动" in md
    # 未标 series_role 组
    assert "## 仓库：hive / 角色：(未标 series_role)（1 张）" in md


def test_release_notes_empty_and_missing_group(world):
    root = _setup(world)
    # 组存在（有文档）但没有 done 卡 → 空态 exit 0
    _write(root / "discovery" / "g-empty.md", DOC_TMPL.format(group="g-empty"))
    pe = world.hive("fde", "release-notes", "g-empty", "--json", check=False)
    assert pe.returncode == 0, pe.stdout + pe.stderr
    de = json.loads(pe.stdout)
    assert de["schema"] == "fde.release_notes/v1"
    assert de["group"] == "g-empty" and de["total"] == 0 and de["groups"] == []
    pt = world.hive("fde", "release-notes", "g-empty", check=False)
    assert pt.returncode == 0 and "暂无 done 卡" in pt.stdout

    # 缺组：报错非零
    pm = world.hive("fde", "release-notes", "no-such", "--json", check=False)
    assert pm.returncode != 0
    assert "no-such" in (pm.stdout + pm.stderr)

    # 非法组名：报错非零
    pb = world.hive("fde", "release-notes", "Bad_Name!", check=False)
    assert pb.returncode != 0