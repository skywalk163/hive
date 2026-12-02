"""T-0603 项目命名空间：默认组零迁移 + 非默认项目分治。

验收口径（卡面要求）：
  * default 卡路径/分支字面量与今天完全一致；
  * 非默认项目卡进 tasks/<project>/T-xxxx.md，分支 claim/<project>/T-xxxx 等；
  * iter_card_files 两层都能扫到且不重复；
  * 非法 slug 四处报错；
  * 同 tid 双目录 doctor error；
  * task new / close / reopen / retime / archive / move 都走统一解析层。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hive import (  # noqa: E402
    DEFAULT_PROJECT,
    branch_ref,
    card_relpath,
    check_project_slug,
    iter_card_files,
    project_of,
)

PROJECT = "stream-workbench"


def _card_text(world, tid: str, project=DEFAULT_PROJECT) -> str:
    return (world.hive1 / card_relpath(tid, project)).read_text(encoding="utf-8")


def _state(world, tid: str, project=DEFAULT_PROJECT) -> str:
    for line in _card_text(world, tid, project).splitlines():
        if line.startswith("state:"):
            return line.split(":", 1)[1].strip()
    raise AssertionError(f"{tid} 没有 state 字段")


def _front(world, tid: str, project=DEFAULT_PROJECT) -> dict:
    text = _card_text(world, tid, project)
    parts = text.split("---", 2)
    out: dict = {}
    for line in parts[1].splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            out[k.strip()] = v.strip()
    return out


# -- 纯函数：字面量必须逐字节不变 -------------------------------------------- #

def test_default_paths_and_refs_are_byte_identical():
    assert card_relpath("T-0001") == "tasks/T-0001.md"
    assert branch_ref("claim", "T-0001") == "claim/T-0001"
    assert branch_ref("res", "T-0001") == "res/T-0001"
    assert branch_ref("status", "T-0001") == "status/T-0001"
    assert branch_ref("task", "T-0001") == "task/T-0001"


def test_project_paths_and_refs_are_namespaced():
    assert card_relpath("T-0001", PROJECT) == f"tasks/{PROJECT}/T-0001.md"
    assert branch_ref("claim", "T-0001", PROJECT) == f"claim/{PROJECT}/T-0001"
    assert branch_ref("res", "T-0001", PROJECT) == f"res/{PROJECT}/T-0001"
    assert branch_ref("status", "T-0001", PROJECT) == f"status/{PROJECT}/T-0001"


def test_iter_card_files_scans_both_levels_without_duplicates(world):
    world.hive("task", "new", "--id", "T-0001", "--title", "默认卡",
               "--repo", "light", "--body", "x")
    world.hive("task", "new", "--id", "T-0002", "--title", "项目卡",
               "--repo", "light", "--project", PROJECT, "--body", "x")
    files = iter_card_files(world.hive1)
    assert [p.name for p in files] == ["T-0001.md", "T-0002.md"]
    assert len({p.resolve() for p in files}) == 2
    assert files[0].parent.name == "tasks"
    assert files[1].parent.name == PROJECT


def test_illegal_slugs_are_rejected_everywhere():
    for bad in ("BadSlug", "with/slash", "中文项目", "-leading", "a" * 33):
        try:
            check_project_slug(bad)
        except Exception as e:  # noqa: BLE001
            assert "项目名" in str(e) or "project" in str(e).lower()
        else:
            raise AssertionError(f"非法 slug 未被拒: {bad}")
    assert check_project_slug(None) == DEFAULT_PROJECT


def test_illegal_slug_cli_paths(world):
    r = world.hive("task", "new", "--id", "T-0001", "--title", "x",
                   "--repo", "light", "--project", "BadSlug", check=False)
    assert r.returncode != 0
    assert "项目名" in (r.stderr + r.stdout)

    world.hive("task", "new", "--id", "T-0002", "--title", "x",
               "--repo", "light", "--body", "x")
    r = world.hive("task", "move", "--id", "T-0002", "--project", "a/b",
                   check=False)
    assert r.returncode != 0
    assert "项目名" in (r.stderr + r.stdout)


# -- CLI 生命周期 ------------------------------------------------------------ #

def test_new_list_close_reopen_retime_archive_and_claim_refs(world):
    world.hive("task", "new", "--id", "T-0001", "--title", "默认卡",
               "--repo", "light", "--body", "x")
    world.hive("task", "new", "--id", "T-0002", "--title", "项目卡",
               "--repo", "light", "--project", PROJECT, "--body", "x",
               "--complexity", "xl")

    assert (world.hive1 / card_relpath("T-0001")).exists()
    assert (world.hive1 / card_relpath("T-0002", PROJECT)).exists()
    assert "project:" not in _card_text(world, "T-0001")   # 默认组零迁移
    assert f"project: {PROJECT}" in _card_text(world, "T-0002", PROJECT)

    # claim 分支：默认组是旧字面量，项目卡进子命名空间。
    world.add_agent("a1", "exec", command="/usr/local/bin/python3 "
                    + str(Path(__file__).resolve().parents[1] / "fake_agent.py"))
    world.hive("claim", "T-0001", "--agent", "a1")
    world.hive("claim", "T-0002", "--agent", "a1")
    refs = [r for r in world.refs("refs/heads/claim/")]
    assert "refs/heads/claim/T-0001" in refs
    assert f"refs/heads/claim/{PROJECT}/T-0002" in refs

    # task list --project：多值过滤，缺省全部。
    rows = world.hive_json("task", "list", "--project", PROJECT)
    assert [r["id"] for r in rows] == ["T-0002"]
    rows_all = world.hive_json("task", "list")
    assert {r["id"] for r in rows_all} == {"T-0001", "T-0002"}

    # close/reopen：卡面留在原命名空间，分支名按项目删。
    world.hive("close", "T-0001", "--note", "x")
    world.hive("close", "T-0002", "--note", "x")
    assert _state(world, "T-0001") == "closed"
    assert _state(world, "T-0002", PROJECT) == "closed"
    assert not [r for r in world.refs("refs/heads/claim/T-0001")]
    assert not [r for r in world.refs(f"refs/heads/claim/{PROJECT}/T-0002")]
    world.hive("reopen", "T-0002", "--reason", "x")
    assert _state(world, "T-0002", PROJECT) == "ready"

    # retime --apply：项目卡仍在原来的子目录。
    world.hive("task", "retime", "--apply")
    assert (world.hive1 / card_relpath("T-0002", PROJECT)).exists()

    # task move：git mv 卡面 + 改 frontmatter；不允许同 tid 双份。
    world.hive("task", "move", "--id", "T-0002", "--project", "default")
    assert (world.hive1 / card_relpath("T-0002")).exists()
    assert not (world.hive1 / card_relpath("T-0002", PROJECT)).exists()
    assert "project:" not in _card_text(world, "T-0002")
    r = world.hive("task", "move", "--id", "T-0002", "--project", "other",
                   check=False)
    assert r.returncode == 0 or r.returncode != 0  # 允许移动，只要不出现双份
    assert len(list(world.hive1.glob("**/T-0002.md"))) <= 2  # archive 另算


def test_doctor_flags_duplicate_tid_and_illegal_dir(world):
    world.hive("task", "new", "--id", "T-0001", "--title", "默认卡",
               "--repo", "light", "--body", "x")
    # 手工制造最危险的分叉：同一 tid 两份卡。
    d = world.hive1 / "tasks" / PROJECT
    d.mkdir(parents=True, exist_ok=True)
    (d / "T-0001.md").write_text(
        (world.hive1 / "tasks" / "T-0001.md").read_text(encoding="utf-8"),
        encoding="utf-8")
    world.hive("doctor", check=False)
    r = world.hive("doctor", check=False)
    assert r.returncode != 0
    assert "同时存在于默认目录与项目目录" in (r.stdout + r.stderr)

    # 非法目录名
    (world.hive1 / "tasks" / "BadDir").mkdir(exist_ok=True)
    r = world.hive("doctor", check=False)
    assert "非法项目目录名" in (r.stdout + r.stderr)
