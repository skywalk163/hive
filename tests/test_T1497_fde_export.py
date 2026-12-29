"""T-1497 判据：hive fde export 离线门户导出（fde.export/v1，单文件 HTML/JSON）。"""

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


def _setup_group(world, group, *, inject=INJECT):
    _write(world.hive1 / "discovery" / f"{group}.md",
           DOC_TMPL.format(group=group, inject=inject))
    p = world.hive("discovery", "sign", group, "--by", "张三", "--role", "负责人")
    assert p.returncode == 0, p.stdout + p.stderr
    _write(world.hive1 / "plans" / f"{group}-plan.md",
           "# 轻量计划\n\n## 变更记录\n\n| 日期 | 变化 | 原因 | 影响 |\n|---|---|---|---|\n"
           "| 2026-12-30 | 首版 | 启动 | 基线 |\n")
    _write(world.hive1 / "contracts" / f"{group}.json", json.dumps({
        "schema": "fde.contract/v1", "series": group,
        "customer": f"客户<img src=x onerror=alert(1)>",
        "contract_no": "HT-001", "scope": "演示", "start": "2026-01-01",
        "end": "2027-03-31", "status": "active", "deliverables": ["简报"],
    }, ensure_ascii=False, indent=2))
    _write(world.hive1 / "tasks" / f"T-9201.md", "\n".join([
        "---", "id: T-9201", "title: 卡 T-9201", "repo: hive", "state: done",
        f"discovery_ref: discovery/{group}.md", "discovery_status: signed",
        "business_outcome: 少做核对", "demo_ref: docs/demo.md",
        f"series: {group}", "---", "", "# 卡 T-9201", ""]))


def _export(world, *args, check=False):
    return world.hive("fde", "export", *args, check=check)


def test_export_json_single_group(world):
    _setup_group(world, "g-exp")
    p = _export(world, "g-exp", "--format", "json")
    assert p.returncode == 0, p.stdout + p.stderr
    d = json.loads(p.stdout)
    assert d["schema"] == "fde.export/v1"
    assert "generated_at" in d and len(d["groups"]) == 1
    g = d["groups"][0]
    assert g["series"] == "g-exp"
    for key in ("brief", "governance", "risk", "checklist", "demo"):
        assert key in g, key
    assert g["governance"]["contract"]["contract_no"] == "HT-001"
    assert isinstance(g["risk"], list) and isinstance(g["checklist"], list)


def test_export_html_single_file_escaped_no_external(world):
    _setup_group(world, "g-html")
    p = _export(world, "g-html", "--format", "html", "--out",
                str(world.root / "out" / "portal.html"))
    assert p.returncode == 0, p.stdout + p.stderr
    saved = (world.root / "out" / "portal.html").read_text(encoding="utf-8")
    assert saved == p.stdout
    html = saved
    assert "<!DOCTYPE html>" in html and "<style>" in html
    # 无外链 / 无外部脚本
    assert "http://" not in html and "https://" not in html
    assert "<script" not in html.lower()
    assert "<img" not in html.lower()
    # 注入内容被转义
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "<img src=x" not in html
    assert "&lt;img src=x onerror=alert(1)&gt;" in html
    # 含组状态与清单结果
    assert "g-html" in html and "风险清单" in html and "交付前检查清单" in html


def test_export_all_and_missing_group_error(world):
    _setup_group(world, "g-a")
    _write(world.hive1 / "discovery" / "g-b.md",
           DOC_TMPL.format(group="g-b", inject="普通诉求"))
    p = _export(world, "--all", "--format", "json")
    assert p.returncode == 0, p.stdout + p.stderr
    d = json.loads(p.stdout)
    assert [g["series"] for g in d["groups"]] == ["g-a", "g-b"]

    bad = _export(world, "no-such-group", "--format", "json", check=False)
    assert bad.returncode != 0
    assert "no-such-group" in (bad.stdout + bad.stderr)

    badfmt = _export(world, "--all", "--format", "xml", check=False)
    assert badfmt.returncode != 0