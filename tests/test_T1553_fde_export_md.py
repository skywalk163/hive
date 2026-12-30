"""T-1553 判据：hive fde export --format md [--out FILE]（Markdown 离线门户）。"""

from __future__ import annotations

import json

INJECT = "<script>alert(1)</script>"

DOC_TMPL = """# Discovery：{group}

> 当前状态：待访谈
> 关联任务组：{group}
> 业务负责人签字：（待签）

## 字段说明

| 字段 | 内容 | 填写要求 |
|---|---|---|
| 客户原始诉求 | {inject} 每周手工拼进度 | 原话 |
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


def _setup_group(world, group, *, customer="客户A", inject=INJECT, tid="T-9301"):
    _write(world.hive1 / "discovery" / f"{group}.md",
           DOC_TMPL.format(group=group, inject=inject))
    p = world.hive("discovery", "sign", group, "--by", "张三", "--role", "负责人")
    assert p.returncode == 0, p.stdout + p.stderr
    _write(world.hive1 / "plans" / f"{group}-plan.md",
           "# 轻量计划\n\n## 变更记录\n\n| 日期 | 变化 | 原因 | 影响 |\n|---|---|---|---|\n"
           "| 2026-12-30 | 首版 | 启动 | 基线 |\n")
    _write(world.hive1 / "contracts" / f"{group}.json", json.dumps({
        "schema": "fde.contract/v1", "series": group, "customer": customer,
        "contract_no": "HT-001", "scope": "演示", "start": "2026-01-01",
        "end": "2027-03-31", "status": "active", "deliverables": ["简报"],
    }, ensure_ascii=False, indent=2))
    _write(world.hive1 / "tenants" / "t1.json", json.dumps({
        "schema": "fde.tenant/v1", "tenant": "t1", "name": "租户一",
        "series": [group], "status": "active"}, ensure_ascii=False))
    _write(world.hive1 / "tasks" / f"{tid}.md", "\n".join([
        "---", f"id: {tid}", f"title: 卡 {tid}", "repo: hive", "state: done",
        f"discovery_ref: discovery/{group}.md", "discovery_status: signed",
        "business_outcome: 少做核对", "demo_ref: docs/demo.md",
        f"series: {group}", "---", "", f"# 卡 {tid}", ""]))


def test_export_md_single_group_sections_and_escaped(world):
    _setup_group(world, "g-md", customer="客户<img src=x onerror=alert(1)>")
    p = world.hive("fde", "export", "g-md", "--format", "md", check=False)
    assert p.returncode == 0, p.stdout + p.stderr
    md = p.stdout
    assert md.lstrip().startswith("# FDE 离线交付门户")
    assert "fde.export/v1" in md
    for heading in ("## 组：g-md", "### 摘要", "### 风险清单",
                    "### 交付前检查清单", "### 演示入口"):
        assert heading in md, heading
    assert "| 代码 | 说明 |" in md
    assert "| 级别 | 检查项 | 标签 | 说明 |" in md
    assert "| 可用 demo 卡 |" in md and "| 待补 demo_ref |" in md
    assert "HT-001" in md and "status=active" in md
    assert "T-9301" in md
    # 单文件无外链
    assert "http://" not in md and "https://" not in md
    # 注入内容被转义（不出现原始 HTML 标签）
    assert "<script" not in md.lower()
    assert "<img" not in md.lower()
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in md
    assert "&lt;img src=x onerror=alert(1)&gt;" in md


def test_export_md_out_file_all_groups(world):
    _setup_group(world, "g-a", tid="T-9301")
    _setup_group(world, "g-b", tid="T-9302", inject="普通诉求")
    out = world.root / "out" / "portal.md"
    p = world.hive("fde", "export", "--all", "--format", "md", "--out",
                   str(out), check=False)
    assert p.returncode == 0, p.stdout + p.stderr
    assert out.is_file()
    saved = out.read_text(encoding="utf-8")
    assert saved == p.stdout
    assert "## 组：g-a" in saved and "## 组：g-b" in saved
    assert saved.index("## 组：g-a") < saved.index("## 组：g-b")


def test_export_md_escapes_pipe_in_cells(world):
    _setup_group(world, "g-pipe", customer="客户A | 恶意列 <b>")
    p = world.hive("fde", "export", "g-pipe", "--format", "md", check=False)
    assert p.returncode == 0, p.stdout + p.stderr
    md = p.stdout
    assert "客户A \\| 恶意列 &lt;b&gt;" in md
    for line in md.splitlines():
        if line.startswith("| 合同 |"):
            # 行内只有表格边框一个未转义竖线在首尾，内容里的 | 必须已转义
            inner = line.strip()
            assert inner.startswith("| 合同 | ") and inner.endswith(" |")
            body = inner[len("| 合同 | "):-len(" |")]
            assert "\\|" in body and " | " not in body


def test_export_md_empty_and_json_html_unchanged(world):
    p0 = world.hive("fde", "export", "--all", "--format", "md", check=False)
    assert p0.returncode == 0, p0.stdout + p0.stderr
    assert "无正式 Discovery 文档组" in p0.stdout

    _setup_group(world, "g-x")
    pj = world.hive("fde", "export", "g-x", "--format", "json", check=False)
    assert pj.returncode == 0
    d = json.loads(pj.stdout)
    assert d["schema"] == "fde.export/v1" and d["groups"][0]["series"] == "g-x"
    ph = world.hive("fde", "export", "g-x", "--format", "html", check=False)
    assert ph.returncode == 0
    assert "<!DOCTYPE html>" in ph.stdout and "&lt;script&gt;alert(1)&lt;/script&gt;" in ph.stdout
    # 不支持的格式仍报错
    bad = world.hive("fde", "export", "g-x", "--format", "xml", check=False)
    assert bad.returncode != 0