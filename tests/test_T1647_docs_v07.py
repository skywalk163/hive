# -*- coding: utf-8 -*-
"""T-1647 验收：v0.7 文档（操作手册 §18 + 使用指南 §13）静态检查。"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANUAL = ROOT / "docs" / "操作手册.md"
GUIDE = ROOT / "docs" / "使用指南.md"
DOCS = ROOT / "docs"


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def _section(text: str, start_marker: str, end_marker: str = None) -> str:
    m = re.search(r"^" + re.escape(start_marker) + r".*$", text, re.M)
    assert m, start_marker
    start = m.start()
    if end_marker is None:
        return text[start:]
    m2 = re.search(r"^" + re.escape(end_marker), text[start + len(start_marker):], re.M)
    if not m2:
        return text[start:]
    end = start + len(start_marker) + m2.start()
    return text[start:end]


def _local_links(section: str):
    links = re.findall(r"\[[^\]]+\]\(([^)]+)\)", section)
    return [ln for ln in links if not re.match(r"^(?:https?://|mailto:|#)", ln)]


def test_manual_section_18_commands_paths_and_security():
    s = _read(MANUAL)
    assert len(re.findall(r"^## 18\.", s, re.M)) == 1
    sec = _section(s, "## 18.", "## FAQ")
    for kw in ("init --fresh", "make_seed.py", "publish_seed_branch.py",
               "workspace status", "upgrade_from_seed.py", "clone-fresh",
               "seed_audit.py", "install-hive.sh", "install-hive.ps1",
               "external pull", "external list", "external show",
               "external trial", "artifact_relay.py add", " stage ",
               " relay ", " push ", " pull ", " verify ", " gc ",
               "audit", "remotes status", "remotes sync", "--apply",
               "--dry-run", "hive.artifact.audit/v1", "hive.remotes/v1",
               "HIVE_EXTERNAL_MAX_ENTRIES", "HIVE_EXTERNAL_MAX_UNCOMPRESSED",
               ".git", "不直连 hive/gitea", "main 写权限", "环境变量",
               "脱敏", "skipped_demo_key", "proofs/pilot-demo.key"):
        assert kw in sec, kw
    # 安全提示：权限边界与不自动合入
    assert "不自动合入" in sec or "绝不自动合入" in sec
    # 链接目标存在于 docs/
    links = _local_links(sec)
    assert "新用户安装.md" in links
    assert "大文件中转与OpenI.md" in links
    assert "OpenI-数据集模型接口.md" in links
    for ln in links:
        assert (DOCS / ln).exists(), ln
    # 外网 Agent 接入文档明确指向 hiveteam 仓
    assert "hiveteam" in sec and "外网Agent接入-v0.1.md" in sec


def test_guide_section_13_quickstart_and_links():
    s = _read(GUIDE)
    assert len(re.findall(r"^## 13\.", s, re.M)) == 1
    sec = _section(s, "## 13.")
    for kw in ("首次干净安装", "init --fresh", "clone -b seed", "clone-fresh",
               "install-hive.sh", "install-hive.ps1", "workspace status",
               "doctor", "upgrade_from_seed.py", "--apply",
               "外部 Agent 接入", "external pull", "external trial",
               "OpenI 大文件流转", "artifact_relay.py", "audit",
               "不直连 hive/gitea", "main 写权限", "pending_review",
               "脱敏", "OpenI token", "环境变量", "外网Agent接入-v0.1.md"):
        assert kw in sec, kw
    links = _local_links(sec)
    for want in ("新用户安装.md", "大文件中转与OpenI.md",
                 "OpenI-数据集模型接口.md"):
        assert want in links, want
    for ln in links:
        assert (DOCS / ln).exists(), ln


def test_docs_do_not_embed_real_secret_patterns():
    for p in (MANUAL, GUIDE):
        s = _read(p)
        for pat in (r"ghp_[A-Za-z0-9]{20,}", r"sk-[A-Za-z0-9]{20,}",
                    r"github_pat_[A-Za-z0-9_]{20,}",
                    r"-----BEGIN [A-Z ]*PRIVATE KEY-----"):
            assert not re.search(pat, s), (p.name, pat)
