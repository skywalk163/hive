"""T-0710：仓根不许留下 agent 的临时产物（`feature.txt` 那次事故的护栏）。

现场：T-0703 的端到端自测由 `fake_agent.py` 跑假 agent，而它按相对路径写文件
（`pathlib.Path("feature.txt")`）。worker 若以仓根为 cwd 起 agent，产物就落进
仓根并被顺手提交进 main：`feature.txt`，一行 `made by win for T-0703`。

它不影响任何用例——正经用例都在 `tmp_path` 里自建同名文件（见 test_core.py 的
`main:feature.txt` 断言）——但会污染仓库、让后人以为它是产品文件。

这里锁两件事：
1. 仓根没有 `feature.txt` 这类 agent 临时产物；
2. 它也没被 git 跟踪（光删本地文件不算修好，仍会随别人的 checkout 回来）。
"""

from __future__ import annotations

from pathlib import Path

from conftest import sh

ROOT = Path(__file__).resolve().parents[1]

# agent 会按 cwd 相对路径写出来的产物名（见 fake_agent.py）
AGENT_ARTIFACTS = ("feature.txt",)


def test_repo_root_has_no_agent_artifacts():
    for name in AGENT_ARTIFACTS:
        p = ROOT / name
        assert not p.exists(), (
            f"仓根出现了 agent 临时产物 {name}：{p} —— "
            "它是 fake_agent.py 按 cwd 写的，别提交，用例自有 tmp_path 副本")


def test_agent_artifacts_are_not_tracked():
    for name in AGENT_ARTIFACTS:
        tracked = sh(["git", "-C", str(ROOT), "ls-files", "--", name],
                     check=False).stdout.strip()
        assert tracked == "", (
            f"{name} 被 git 跟踪了（{tracked}）：它不是产品文件，"
            "应 `git rm --cached` 掉，只允许出现在各用例的 tmp_path 里")
