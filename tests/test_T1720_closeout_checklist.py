# -*- coding: utf-8 -*-
"""T-1720 验收：收官发布核对单 + 操作手册/使用指南收口静态检查。"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
CHECKLIST = DOCS / "收官发布核对单.md"
MANUAL = DOCS / "操作手册.md"
GUIDE = DOCS / "使用指南.md"
MATRIX = DOCS / "版本矩阵与发布说明-v0.8.md"


def _read(path: Path) -> str:
    assert path.is_file(), f"缺少文件：{path.relative_to(ROOT)}"
    return path.read_bytes().decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")


def _section(text: str, start: str, end: str | None = None) -> str:
    m = re.search(r"^" + re.escape(start) + r".*$", text, re.M)
    assert m, f"找不到章节：{start}"
    rest = text[m.start():]
    if end is None:
        return rest
    m2 = re.search(r"^" + re.escape(end), rest[len(m.group(0)):], re.M)
    if not m2:
        return rest
    return rest[:len(m.group(0)) + m2.start()]


def _local_links(text: str) -> list[str]:
    links = re.findall(r"\[[^\]]+\]\(([^)]+)\)", text)
    return [ln for ln in links if not re.match(r"^(?:https?://|mailto:|#)", ln)]


def test_checklist_versions_commands_and_checkboxes():
    s = _read(CHECKLIST)
    # 逐项 checkbox
    assert len(re.findall(r"^- \[ \] ", s, re.M)) >= 15, "核对单应包含足够的逐项 checkbox"
    # 四仓目标版本
    for ver in ("0.17.01", "0.8.1", "0.2.1", "0.7.1rc1", "0.7.1-rc1"):
        assert ver in s, f"核对单缺版本：{ver}"
    for repo in ("hive", "hiveteam", "lightmem", "lightharness"):
        assert repo in s, f"核对单缺仓：{repo}"
    # 关键步骤/命令
    for kw in ("CHANGELOG", "fde-v02", "fde-v03", "fde-v04", "fde-v05", "fde-v06",
               "fde-v07", "fde-v08", "fde_check.py --dir . --strict",
               "--require-demo --strict", "release_check.py", "release_pack.py",
               "hive.release.check/v1", "hive.release.pack/v1", "RELEASE.json",
               "seed_audit.py", "make_seed.py", "publish_seed_branch.py",
               "remotes status --json", "remotes sync --apply",
               "T-1715", "T-1716", "T-1717", "T-1718"):
        assert kw in s, f"核对单缺少关键项：{kw}"
    # 边界声明
    for kw in ("CA", "OpenAI", "ECS", "计费", "cosigner", "不入 git"):
        assert kw in s, f"核对单缺少边界：{kw}"
    # 本地链接可解析
    links = _local_links(s)
    assert "版本矩阵与发布说明-v0.8.md" in links
    for ln in links:
        target = ln.split("#", 1)[0]
        assert (DOCS / target).is_file(), f"核对单链接目标不存在：{ln}"


def test_manual_has_closeout_section_and_links():
    s = _read(MANUAL)
    assert len(re.findall(r"^## 19\.", s, re.M)) == 1
    sec = _section(s, "## 19.", "## FAQ")
    for kw in ("收官发布", "版本递增", "最终校验", "0.17.01", "0.8.1", "0.2.1",
               "0.7.1rc1", "0.7.1-rc1", "release_check.py", "release_pack.py",
               "fde checklist", "fde_check.py --dir . --strict",
               "--require-demo --strict", "remotes status --json",
               "remotes sync --apply"):
        assert kw in sec, f"操作手册 §19 缺关键词：{kw}"
    links = _local_links(sec)
    for want in ("收官发布核对单.md", "版本矩阵与发布说明-v0.8.md", "FDE落地.md"):
        assert want in links, f"操作手册 §19 缺链接：{want}"
    for ln in links:
        target = ln.split("#", 1)[0]
        assert (DOCS / target).is_file(), f"操作手册 §19 链接目标不存在：{ln}"


def test_guide_has_closeout_section_and_links():
    s = _read(GUIDE)
    assert len(re.findall(r"^## 14\.", s, re.M)) == 1
    sec = _section(s, "## 14.")
    for kw in ("收官发布", "版本递增", "最终校验", "0.17.01", "0.8.1", "0.2.1",
               "0.7.1rc1", "0.7.1-rc1", "release_check.py", "release_pack.py",
               "fde checklist", "fde_check.py --dir . --strict",
               "remotes status --json", "remotes sync --apply", "RELEASE.json"):
        assert kw in sec, f"使用指南 §14 缺关键词：{kw}"
    links = _local_links(sec)
    for want in ("版本矩阵与发布说明-v0.8.md", "收官发布核对单.md"):
        assert want in links, f"使用指南 §14 缺链接：{want}"
    for ln in links:
        target = ln.split("#", 1)[0]
        assert (DOCS / target).is_file(), f"使用指南 §14 链接目标不存在：{ln}"


def test_matrix_doc_referenced_exists():
    assert MATRIX.is_file()
    assert "版本矩阵" in _read(MATRIX)
