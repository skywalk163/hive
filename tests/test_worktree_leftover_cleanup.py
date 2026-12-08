"""T-0704：删 worktree 之后不许留下空目录。

旧写法是 `git worktree remove --force` 再 `shutil.rmtree(wt, ignore_errors=True)`：
Windows 上 git 已经把文件和 `.git` 元数据清干净，rmtree 删目录那一步被句柄（或
「当前目录在树里」）挡住，而 ignore_errors 把失败吞了 —— 留下一个空目录。下一次
`git worktree add` 因为路径已存在直接失败（T-0674 现场：路径在、0 项、无 .git）。

这里用四条互不重叠的反证 + 一条边界：

1. 空目录残留 → 删掉；
2. 真 worktree → 删掉，且 `git worktree list` 里不再有它（prune 生效）；
3. 非空且不是 worktree → **不删**，返回文件清单（不替人删别人的目录）；
4. 树里有只读文件 → 仍能删干净（Windows 只读位）；
5. 路径根本不存在 → 直接报 cleaned（幂等）。
"""
from __future__ import annotations

import os
import stat

from hive import git, remove_worktree_dir


def _init_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    git(["init", "-q", str(path)], path, check=False)
    (path / "README.md").write_text("demo\n", encoding="utf-8")
    git(["-c", "user.email=t@t", "-c", "user.name=t", "add", "-A"], path)
    git(["-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-q", "-m", "init"], path)
    return path


def _norm(p) -> str:
    return str(p).replace("\\", "/").lower()


def test_empty_leftover_dir_is_removed(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    wt = tmp_path / "wt-empty"
    wt.mkdir()

    out = remove_worktree_dir(repo, wt)

    assert out["cleaned"] is True, out
    assert not wt.exists(), "空目录残留必须被删掉"


def test_real_worktree_removed_and_pruned(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    wt = tmp_path / "wt-live"
    r = git(["worktree", "add", "-b", "task/t1", str(wt), "HEAD"],
            repo, check=False)
    assert r.returncode == 0, r.stderr
    assert (wt / ".git").exists()

    out = remove_worktree_dir(repo, wt)

    assert out["cleaned"] is True, out
    assert not wt.exists()
    listing = _norm(git(["worktree", "list", "--porcelain"], repo).stdout)
    assert _norm(wt) not in listing, "prune 之后 worktree list 里不该再有它"


def test_non_worktree_nonempty_dir_is_kept(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    wt = tmp_path / "someone-else"
    wt.mkdir()
    (wt / "keep.txt").write_text("mine\n", encoding="utf-8")

    out = remove_worktree_dir(repo, wt)

    assert out["cleaned"] is False, out
    assert (wt / "keep.txt").exists(), "不是 worktree 的非空目录不许删"
    assert "keep.txt" in out["message"] or "keep.txt" in " ".join(out["leftover"])


def test_readonly_file_inside_worktree_still_removed(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    wt = tmp_path / "wt-ro"
    r = git(["worktree", "add", "-b", "task/t2", str(wt), "HEAD"],
            repo, check=False)
    assert r.returncode == 0, r.stderr
    f = wt / "locked.txt"
    f.write_text("x\n", encoding="utf-8")
    os.chmod(f, stat.S_IREAD)

    out = remove_worktree_dir(repo, wt)

    assert out["cleaned"] is True, out
    assert not wt.exists()


def test_missing_path_is_noop(tmp_path):
    repo = _init_repo(tmp_path / "repo")
    out = remove_worktree_dir(repo, tmp_path / "not-there")
    assert out["cleaned"] is True
    assert out["message"] == "目录不存在"
