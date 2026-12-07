"""T-0656：发号必须扫全仓（含 tasks/<project>/），不能只看顶层。

2026-12-06 实测：hiveteam 建卡拿到 T-0654，但该号已被 lightprism 顶层卡
tasks/T-0654.md 占用；result store 用**全局任务号**作 key，一撞号就串结果。

回归口径：
  * next_task_id 的 max 来自 iter_card_files（顶层 + 项目子目录）；
  * task new / draft new 的自动号都跳过项目子目录里已有的更大号；
  * 显式 --id 撞到别的项目里已用的号也要拒绝（同号双卡 = 串号源头）。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hive import card_relpath, iter_card_files, next_task_id  # noqa: E402

PROJECT = "hiveteam"


def _seed(world, top_id: str, project_id: str) -> None:
    """顶层先有 top_id，项目子目录里再放一个更大的 project_id。"""
    world.hive("task", "new", "--id", top_id, "--title", "顶层卡",
               "--repo", "light", "--body", "x")
    world.hive("task", "new", "--id", project_id, "--title", "项目卡",
               "--repo", "light", "--project", PROJECT, "--body", "x")


def test_next_task_id_counts_project_subdir(world):
    _seed(world, "T-0002", "T-0009")
    # 只扫顶层的老实现会发 T-0003；统一口径后必须越过项目子目录里的 T-0009。
    assert next_task_id(world.hive1) == "T-0010"
    assert max(int(p.stem.split("-")[1])
               for p in iter_card_files(world.hive1)) == 9


def test_task_new_skips_project_numbers(world):
    _seed(world, "T-0002", "T-0009")
    r = world.hive("task", "new", "--title", "自动号", "--repo", "light",
                   "--body", "x")
    m = re.search(r"已创建 (T-\d+)", r.stderr)
    assert m, f"没从输出里拿到任务号：{r.stdout}\n{r.stderr}"
    tid = m.group(1)
    assert int(tid.split("-")[1]) > 9
    assert (world.hive1 / card_relpath(tid)).exists()
    # 任何项目目录里都不该出现同号第二份
    assert len(list((world.hive1 / "tasks").rglob(f"{tid}.md"))) == 1


def test_draft_new_skips_project_numbers(world):
    _seed(world, "T-0005", "T-0012")
    world.hive("draft", "new", "--repo", "light")
    drafts = sorted((world.hive1 / "drafts").glob("T-*.md"))
    assert [p.stem for p in drafts] == ["T-0013"]


def test_draft_adopt_skips_project_numbers(world):
    _seed(world, "T-0003", "T-0007")
    world.add_agent("a1", mode="manual")           # repo 有 agent 才允许草稿转正
    world.hive("draft", "new", "--repo", "light")  # 会建 drafts/T-0008.md
    draft = world.hive1 / "drafts" / "T-0008.md"
    draft.write_text(
        draft.read_text(encoding="utf-8")
        .replace("title: （一句话说清要做什么）", "title: 项目发号回归")
        .replace("verify: []", "verify:\n  - python -m pytest -q"),
        encoding="utf-8")
    r = world.hive("draft", "adopt", "T-0008.md")
    m = re.search(r"已转为 (T-\d+)", r.stderr)
    assert m, f"没从输出里拿到任务号：{r.stdout}\n{r.stderr}"
    tid = m.group(1)
    assert int(tid.split("-")[1]) > 7


def test_explicit_id_collision_across_projects_rejected(world):
    world.hive("task", "new", "--id", "T-0004", "--title", "项目卡",
               "--repo", "light", "--project", PROJECT, "--body", "x")
    r = world.hive("task", "new", "--id", "T-0004", "--title", "顶层卡",
                   "--repo", "light", "--body", "x", check=False)
    assert r.returncode != 0
    assert "已存在" in (r.stdout + r.stderr)
