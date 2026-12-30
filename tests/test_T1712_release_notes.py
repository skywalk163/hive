# -*- coding: utf-8 -*-
"""T-1712 验收：v0.8 版本矩阵与发布说明静态检查（版本/章节/链接/无密钥）。"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "版本矩阵与发布说明-v0.8.md"
DOCS = ROOT / "docs"


def _read() -> str:
    assert DOC.is_file(), "缺少 docs/版本矩阵与发布说明-v0.8.md"
    # Windows(core.autocrlf=true) checkout 可能把文档转为 CRLF：按文本读取并归一行尾，
    # 不让行尾差异造成四平台误报（文档内容/章节/链接/版本仍逐项校验）。
    raw = DOC.read_bytes()
    return raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def test_versions_and_matrix():
    s = _read()
    for ver in ("0.17.01", "0.8.1", "0.2.1", "0.7.1rc1", "0.7.1-rc1"):
        assert ver in s, f"缺少关键版本：{ver}"
    for repo in ("hive", "hiveteam", "lightmem", "lightharness"):
        assert repo in s, f"版本矩阵缺少仓：{repo}"
    assert "版本矩阵" in s and "四仓" in s
    # 四仓在同一行内各自对应版本
    for line in s.splitlines():
        if line.startswith("| hive |"):
            assert "0.17.01" in line
        if line.startswith("| hiveteam |"):
            assert "0.8.1" in line
        if line.startswith("| lightmem |"):
            assert "0.2.1" in line
        if line.startswith("| lightharness |"):
            assert "0.7.1rc1" in line and "0.7.1-rc1" in line


def test_sections_and_milestones():
    s = _read()
    for heading in ("四仓版本矩阵", "里程碑", "主要能力索引", "版本递增规则",
                    "发布、验证与回滚", "已知边界", "收官声明"):
        assert heading in s, f"缺少章节：{heading}"
    for v in range(1, 9):
        assert f"v0.{v}" in s, f"里程碑缺少 v0.{v}"
    for kw in ("治理", "业务视图", "记忆", "Demo", "分发", "外网 Agent", "大文件中转"):
        assert kw in s, f"能力索引缺少：{kw}"
    assert "+0.0.1" in s and "CHANGELOG" in s and "release.json" in s
    for boundary in ("CA", "OpenAI", "ECS", "计费", "cosigner", "fde-v02"):
        assert boundary in s, f"已知边界缺少：{boundary}"
    for cmd in ("scripts/release_check.py", "scripts/release_pack.py",
                "scripts/fde_check.py", "scripts/make_seed.py",
                "scripts/seed_audit.py", "tests/test_release_version.py"):
        assert cmd in s, f"缺少验证命令/脚本：{cmd}"
    assert "回滚" in s and "收官" in s


def test_local_links_resolve():
    s = _read()
    links = re.findall(r"\[[^\]]+\]\(([^)]+)\)", s)
    local = [ln for ln in links if not re.match(r"^(?:https?://|mailto:|#)", ln)]
    assert local, "文档应包含本地文档链接"
    for ln in local:
        target = ln.split("#", 1)[0]
        assert (DOCS / target).is_file(), f"本地链接目标不存在：{ln}"


def test_doc_has_no_secret_patterns():
    s = _read()
    for pat in (r"ghp_[A-Za-z0-9]{20,}", r"sk-[A-Za-z0-9]{20,}",
                r"github_pat_[A-Za-z0-9_]{20,}",
                r"-----BEGIN [A-Z ]*PRIVATE KEY-----"):
        assert not re.search(pat, s), f"文档含疑似密钥模式：{pat}"
