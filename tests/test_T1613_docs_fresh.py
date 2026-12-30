"""T-1613：新用户安装文档（README 快速开始 + docs/新用户安装.md）静态检查。

钉住：
1. README 安装章节区分维护者工作区与干净 seed，并给出三种干净安装方式
   （init --fresh / clone -b seed / install-hive 脚本）与 clone-fresh；
2. 新文档 docs/新用户安装.md 含前置依赖、平台差异、workspace status/doctor 验证、
   升级（upgrade_from_seed.py）、FAQ（clone 后看到旧卡怎么办）；
3. 文档明确不写 token/密钥，且不含真实密钥形态串。
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
DOC = ROOT / "docs" / "新用户安装.md"


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def test_readme_install_section_clean_ways():
    s = _read(README)
    for kw in ("维护者", "干净", "seed", "init --fresh", "--dry-run", "--force",
               "clone -b seed", "clone-fresh", "install-hive.sh",
               "install-hive.ps1", "workspace status", "doctor",
               "upgrade_from_seed.py", "token"):
        assert kw in s, kw
    # 旧 init 说明保留但被标注为不清理/非干净安装
    assert "python3 hive/hive.py --dir hive init" in s
    assert "不会清理" in s
    # 文档索引里有新文档链接
    assert "docs/新用户安装.md" in s


def test_new_install_doc_sections_and_keywords():
    s = _read(DOC)
    for kw in ("前置依赖", "Python", "git", "平台差异", "Windows",
               "init --fresh", "--dry-run", "--force", "seed",
               "clone -b seed", "clone-fresh", "install-hive.sh",
               "install-hive.ps1", "workspace status", "doctor",
               "upgrade_from_seed.py", "--apply", "常见问题",
               "旧任务卡", "不写任何 token", "密钥"):
        assert kw in s, kw
    # FAQ：clone 后看到旧卡怎么办
    assert "clone" in s and "怎么办" in s
    # 不应含真实密钥形态
    for pat in (r"ghp_[A-Za-z0-9]{20,}", r"sk-[A-Za-z0-9]{20,}",
                r"-----BEGIN [A-Z ]*PRIVATE KEY-----"):
        assert not re.search(pat, s), pat
