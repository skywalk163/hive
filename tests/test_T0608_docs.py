"""T-0608：三改收尾文档的落地守卫。

任务书要求「三份文档 + runbook 均存在且被索引」「文档中的命令必须逐条可复制
执行，写完至少在 shell 里跑一遍 `--help` 级别验证」。这里把结构与被索引关系
钉死，并对文档里出现的 CLI 子命令做一次 `--help` 冒烟（不跑真实写操作）。
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"

PROJECT_DOC = DOCS / "项目组与系列任务.md"
MACHINE_DOC = DOCS / "机器条件与产物归属.md"
TEMPLATE_DOC = DOCS / "任务卡模板.md"
RUNBOOK = DOCS / "升级-项目组与机器条件-v1.md"

MACHINE_KEYS = ("os", "arch", "gpu", "gpu_memory_gb", "storage",
                "repo_present", "artifacts_on", "inet", "disk_free_gb")


def test_required_docs_exist():
    for path in (PROJECT_DOC, MACHINE_DOC, TEMPLATE_DOC, RUNBOOK):
        assert path.exists(), path


def test_project_vs_series_doc_has_table_and_commands():
    text = PROJECT_DOC.read_text(encoding="utf-8")
    assert "| 维度 | `project`（项目组） | `series`（系列） |" in text
    for needle in ("task new", "--project", "--projects",
                   "series tag", "series show",
                   "@command:plan create", "不提供组级领取"):
        assert needle in text, needle


def test_machine_doc_lists_all_keys_and_soft_rule():
    text = MACHINE_DOC.read_text(encoding="utf-8")
    for key in MACHINE_KEYS:
        assert f"`{key}`" in text, f"机器条件文档缺少键 {key}"
    assert "未声明不拦" in text
    assert "storage=local_only" in text and "artifacts_on" in text
    assert "hive.py bounce" in text and "skip.jsonl" in text


def test_task_template_has_four_new_fields_and_example():
    text = TEMPLATE_DOC.read_text(encoding="utf-8")
    for field in ("`project`", "`series`", "`series_role`",
                  "`machine_requirements`"):
        assert field in text, field
    assert "模板 E" in text
    assert "machine_requirements:" in text
    assert "--local-artifacts" in text


def test_runbook_covers_rollout_switches_and_rollback():
    text = RUNBOOK.read_text(encoding="utf-8")
    for needle in ("A 段", "B 段", "C 段", "观察一天", "单项目灰度",
                   "HIVE_FETCH_ALL=1", "HIVE_MACHINE_PREFLIGHT=0",
                   "HIVE_PLANS_SERIES", "回滚", "tasks/<slug>/",
                   "git -C hive switch --detach", "跨项目 `depends_on`"):
        assert needle in text, needle


def test_docs_are_indexed_in_readme_and_guide():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    guide = (DOCS / "使用指南.md").read_text(encoding="utf-8")
    for doc in ("项目组与系列任务.md", "机器条件与产物归属.md",
                "升级-项目组与机器条件-v1.md"):
        assert f"docs/{doc}" in readme, f"README 没索引 {doc}"
        assert doc in guide, f"使用指南没索引 {doc}"


@pytest.mark.parametrize("argv", [
    ["series", "--help"],
    ["series", "tag", "--help"],
    ["task", "new", "--help"],
    ["task", "move", "--help"],
    ["agent", "add", "--help"],
    ["agent", "show", "--help"],
    ["take", "--help"],
    ["bounce", "--help"],
])
def test_documented_cli_help_smoke(argv):
    """文档里出现的子命令，至少 `--help` 能正常退出（0）。"""
    proc = subprocess.run(
        [sys.executable, str(ROOT / "hive.py"), *argv],
        cwd=str(ROOT), capture_output=True, text=True, timeout=120,
        encoding="utf-8", errors="replace")
    assert proc.returncode == 0, (argv, proc.returncode, proc.stderr[-500:])


def test_compat_script_help_smoke():
    proc = subprocess.run(
        [sys.executable, str(ROOT / "tests" / "compat_baseline_T0608.py"), "--help"],
        cwd=str(ROOT), capture_output=True, text=True, timeout=60,
        encoding="utf-8", errors="replace")
    assert proc.returncode == 0, proc.stderr[-500:]
    assert "--before" in proc.stdout and "--after" in proc.stdout
