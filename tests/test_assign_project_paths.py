"""T-0733 回归：assign / take 等只写一张卡的入口，非 default 项目也要提交卡面。

现场（派 P4/P5 批次 T-0722~T-0732，project=hiveteam 时实测）：
`hive assign T-0722 --agent fb98-dsh`（git 后端）返回成功，提交里却**只有**
`inbox/fb98-dsh/T-0722.md`；卡面 `tasks/hiveteam/T-0722.md` 的
state/owner/dispatched_to 改动留在工作区没进提交。

根因：`cmd_assign` 调 `_card_paths(tid, agent)` 时没带 project，路径按
default 算成 `tasks/T-0722.md` —— 该文件不存在、也没被跟踪，`_add` 按
「不存在且未跟踪就跳过」丢掉，于是卡面改动永远不入提交。

修复口径：只改路径计算（`_card_commit_paths` 按卡实际所在项目取路径，
dispatch 批量提交按卡对象取 project），不动状态机语义；default 项目下
路径字面量与行为逐字节不变。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from conftest import sh  # noqa: E402
from hive import DEFAULT_PROJECT, card_relpath  # noqa: E402

PROJECT = "hiveteam"


def _head_stat(world) -> str:
    return sh(["git", "-C", str(world.hive1), "show", "--stat", "--format=",
               "HEAD"]).stdout


def _head_files(world) -> list[str]:
    out = sh(["git", "-C", str(world.hive1), "show", "--name-only",
              "--format=", "HEAD"]).stdout
    return sorted(p for p in out.split() if p)


def _porcelain(world) -> str:
    return sh(["git", "-C", str(world.hive1), "status", "--porcelain"]).stdout


def _head_card_text(world, tid: str, project: str = DEFAULT_PROJECT) -> str:
    return sh(["git", "-C", str(world.hive1), "show",
               f"HEAD:{card_relpath(tid, project)}"]).stdout


def _front(text: str) -> dict:
    parts = text.split("---", 2)
    assert len(parts) >= 3, f"卡面没有 front matter：{text[:80]!r}"
    out: dict = {}
    for line in parts[1].splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            out[k.strip()] = v.strip()
    return out


def _new_project_card(world, tid: str) -> None:
    world.hive("task", "new", "--id", tid, "--title", "项目卡",
               "--repo", "light", "--project", PROJECT, "--body", "x")


# -- 主回归：非 default 项目 assign 必须提交卡面 ----------------------------- #

def test_assign_commits_card_face_in_non_default_project(world):
    """复现本 bug：修复前 HEAD 里只有 inbox 便条，没有 projects 卡面。"""
    tid = "T-7001"
    world.add_agent("fb", mode="manual")
    _new_project_card(world, tid)

    world.hive("assign", tid, "--agent", "fb")

    stat = _head_stat(world)
    assert f"tasks/{PROJECT}/{tid}.md" in stat, (
        f"assign 没有把 {PROJECT} 的卡面提交进去：{stat}")
    assert f"inbox/fb/{tid}.md" in stat, stat
    # 不能把 default 下的同名路径当卡面（那是不存在的路径）
    assert f"tasks/{tid}.md" not in stat, stat

    front = _front(_head_card_text(world, tid, PROJECT))
    assert front["state"] == "assigned", front
    assert front["owner"] == "fb", front
    assert front["dispatched_to"] == "fb", front

    # 卡面已入提交，工作区不该再留着这张卡的改动
    assert f"tasks/{PROJECT}/{tid}.md" not in _porcelain(world), _porcelain(world)


def test_take_commits_card_face_in_non_default_project(world, monkeypatch,
                                                       tmp_path):
    """同类入口（take）走同一份路径计算，非 default 项目也要提交卡面。"""
    tid = "T-7002"
    monkeypatch.setenv("HIVE_STATE", str(tmp_path / "state"))
    world.add_agent("w1", mode="manual")
    _new_project_card(world, tid)

    world.hive("take", tid, "--agent", "w1")

    stat = _head_stat(world)
    assert f"tasks/{PROJECT}/{tid}.md" in stat, (
        f"take 没有把 {PROJECT} 的卡面提交进去：{stat}")
    assert f"tasks/{tid}.md" not in stat, stat

    front = _front(_head_card_text(world, tid, PROJECT))
    assert front["state"] == "assigned", front
    assert front["owner"] == "w1", front


# -- 反向断言：default 项目行为一个字都不变 -------------------------------- #

def test_assign_default_project_commit_paths_unchanged(world):
    """default 项目的卡：提交仍只含 tasks/<tid>.md + inbox/<agent>/<tid>.md。"""
    tid = "T-7003"
    world.add_agent("fb", mode="manual")
    world.add_task(tid)

    world.hive("assign", tid, "--agent", "fb")

    assert _head_files(world) == [f"inbox/fb/{tid}.md", f"tasks/{tid}.md"]

    front = _front(_head_card_text(world, tid))
    assert front["state"] == "assigned", front
    assert front["owner"] == "fb", front


def test_card_relpath_default_is_still_flat():
    """路径字面量兜底：default 仍是不带项目段的平路径。"""
    assert card_relpath("T-7004") == "tasks/T-7004.md"
    assert card_relpath("T-7004", PROJECT) == f"tasks/{PROJECT}/T-7004.md"
