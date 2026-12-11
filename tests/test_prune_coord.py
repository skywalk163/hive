"""T-0769：`hive prune --coord`（协调仓模式）的回归。

钉住三条判据（卡面「要做什么」第 3 条），缺一不可：
1. 卡**已归档**（`tasks/archive/*/<tid>.md` 或卡面 `archived: true`）；
2. 分支**已合并**进 `origin/main`（`res/*` 另认「results/<tid>.json 内容已在 main」）；
3. 卡**不在飞**。

另外钉住两件不能坏的事：
* 默认 dry-run，一个分支都不删；
* 现有代码仓模式（不带 `--coord`）语义不变。
"""
from __future__ import annotations

from conftest import sh, module_timeout

pytestmark = module_timeout(240)


def _commit_all(world, msg: str) -> None:
    sh(["git", "-C", world.hive1, "add", "-A"], env=world.git_env)
    sh(["git", "-C", world.hive1, "commit", "-q", "-m", msg], env=world.git_env)


def _push(world, ref: str) -> None:
    sh(["git", "-C", world.hive1, "push", "-q", "origin", ref], env=world.git_env)


def _remote_refs(world) -> set[str]:
    out = sh(["git", "--git-dir", world.hive_origin, "for-each-ref",
              "--format=%(refname)", "refs/heads/task/", "refs/heads/res/"]).stdout
    return set(out.split())


def _build_world(world):
    """造三张卡 + 四种分支：

    * T-9001：已归档、task 与 res 都已合并且结果已在 main → 两个都该删；
    * T-9002：已归档、但 task 分支未合并 → 该留；
    * T-9003：在飞（assigned 无结果），分支已合并 → 该留。
    """
    world.add_agent("a1")
    world.add_task("T-9001", title="归档卡")
    world.add_task("T-9002", title="未合并卡")
    world.add_task("T-9003", title="在飞卡")

    # T-9001 归档：卡挪进冷目录，结果同时在 main 留底（res 的「内容已在」判据要用）
    arch = world.hive1 / "tasks" / "archive" / "2026-12"
    arch.mkdir(parents=True, exist_ok=True)
    (world.hive1 / "tasks" / "T-9001.md").rename(arch / "T-9001.md")
    # T-9002 也归档：它要验的是「归档了但分支没合并 → 仍保留」
    (world.hive1 / "tasks" / "T-9002.md").rename(arch / "T-9002.md")
    (world.hive1 / "results").mkdir(exist_ok=True)
    (world.hive1 / "results" / "T-9001.json").write_text(
        '{"task": "T-9001", "status": "done"}\n', encoding="utf-8")

    # T-9003 在飞：assigned + 无结果
    world.hive("assign", "T-9003", "--agent", "a1")

    _commit_all(world, "cards + archive")
    _push(world, "main")

    head = sh(["git", "-C", world.hive1, "rev-parse", "HEAD"],
              env=world.git_env).stdout.strip()
    # 已合并的 task 分支：直接指向 main tip
    for tid in ("T-9001", "T-9003"):
        sh(["git", "-C", world.hive1, "branch", f"task/{tid}", head], env=world.git_env)
        _push(world, f"task/{tid}")
    # 已归档但未合并：多一个提交
    sh(["git", "-C", world.hive1, "checkout", "-q", "-b", "task/T-9002"], env=world.git_env)
    (world.hive1 / "extra.txt").write_text("unmerged\n", encoding="utf-8")
    _commit_all(world, "unmerged work")
    _push(world, "task/T-9002")
    sh(["git", "-C", world.hive1, "checkout", "-q", "main"], env=world.git_env)
    # res 分支：结果文件已在 main，分支指向 main tip
    sh(["git", "-C", world.hive1, "branch", "res/T-9001", head], env=world.git_env)
    _push(world, "res/T-9001")


def test_prune_coord_dry_run_reports_only(world):
    _build_world(world)
    before = _remote_refs(world)

    p = world.hive("prune", "--coord")
    out = p.stdout + p.stderr          # log() 走 stderr

    # 只有「已归档 + 已合并 + 不在飞」的才进将删列表
    assert "task/T-9001" in out and "将删除" in out
    assert "res/T-9001" in out
    assert "T-9002" in out and "未合并" in out
    assert "T-9003" in out and "在飞" in out
    assert "删除 2，保留 2" in out, out
    # dry-run 不动任何分支
    assert _remote_refs(world) == before


def test_prune_coord_apply_deletes_only_archived_merged(world):
    _build_world(world)

    p = world.hive("prune", "--coord", "--apply")
    out = p.stdout + p.stderr
    refs = _remote_refs(world)

    assert "refs/heads/task/T-9001" not in refs
    assert "refs/heads/res/T-9001" not in refs
    assert "refs/heads/task/T-9002" in refs          # 未合并
    assert "refs/heads/task/T-9003" in refs          # 在飞
    assert "已删除" in out


def test_prune_without_coord_unchanged(world):
    """不带 --coord 时仍是代码仓模式：协调仓自己的 task/* 一个都不碰。"""
    _build_world(world)
    before = _remote_refs(world)

    p = world.hive("prune", "--apply")
    out = p.stdout + p.stderr
    assert "prune --coord" not in out
    assert _remote_refs(world) == before


def test_prune_coord_rejects_repo_flag(world):
    _build_world(world)
    p = world.hive("prune", "--coord", "--repo", "light", check=False)
    assert p.returncode != 0
    assert "--coord" in (p.stdout + p.stderr)
