"""T-0703：越界判定以本地 main 为基准，会误报上游已 land 的文件。

现场（2026-12-08 T-0674）：本地 hiveteam main 停在 ``4e03802``，T-0675/T-0676
已 land 到 ``d8d14fb``；worktree 是从 origin/main 建的，于是三点差把别人 11 个
文件算进本卡，报一堆「越界」，只能 pull + retry + 重建 worktree 白跑一轮。

本文件锁住三件事：
1. 基线优先 ``origin/<base>``；
2. 真的越界仍然报（别为了压误报把闸门关掉）；
3. fetch 不可用/没配远端时，提示里明说「可能误报」，而不是静默。

环境前提（T-0710）：本文件每个用例都会走一次 ``fetch_scope_base``，而
``HIVE_NET_TIMEOUT`` 默认 120s。沙箱里 git 一旦卡在 fetch 上，两个用例就能把
280s 的 runner 预算吃光，结果是「没有结论」。这里把网络类 git 操作压到 20s：
本地裸仓 fetch 正常时零耗时，异常时最多多等 20s 并落到下面第 3 条那种明说的路径。
"""

from __future__ import annotations

import pytest

from conftest import module_timeout
from hive import (base_diff_files, delivery_files, fetch_scope_base, git,
                  out_of_paths, scope_base_ref, split_scope,
                  upstream_landed_files)

# 卡死要有确定的失败结论，不能等外层 runner 在 280s 处静默杀掉（T-0710）
pytestmark = module_timeout(110)


@pytest.fixture(autouse=True)
def _bounded_net(monkeypatch):
    """网络类 git 操作最多等 20s（默认 120s），别让一次挂死吃掉整轮预算。"""
    monkeypatch.setenv("HIVE_NET_TIMEOUT", "20")


def _commit(repo, msg: str) -> None:
    git(["add", "-A"], repo)
    git(["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", msg], repo,
        check=False)


def _world(tmp_path):
    """bare origin + seed（已推 main）+ 两个克隆 coord / other。"""
    origin = tmp_path / "origin.git"
    git(["init", "-q", "--bare", "-b", "main", str(origin)], tmp_path)

    seed = tmp_path / "seed"
    seed.mkdir()
    git(["init", "-q", "-b", "main", str(seed)], seed)
    # 别让 core.autocrlf 把「重写文件」变成整文件差异，污染断言
    git(["config", "core.autocrlf", "false"], seed, check=False)
    (seed / ".gitattributes").write_text("* -text\n", encoding="utf-8")
    (seed / "README.md").write_text("基线\n", encoding="utf-8")
    src = seed / "src"
    src.mkdir()
    (src / "a.py").write_text("x = 1\n", encoding="utf-8")
    _commit(seed, "seed")
    git(["remote", "add", "origin", str(origin)], seed)
    # 推失败会被 check=False 吞掉，随后所有用例都倒在「克隆里没有文件」上，
    # 报错点偏离真正的失败点；这里失败即报（T-0710）。
    git(["push", "-q", "-u", "origin", "main"], seed)

    coord = tmp_path / "coord"
    other = tmp_path / "other"
    for dst in (coord, other):
        git(["clone", "-q", str(origin), str(dst)], tmp_path)
        git(["config", "core.autocrlf", "false"], dst, check=False)
        assert (dst / "README.md").is_file(), (
            f"造数失败：{dst.name} 克隆里没有 README.md —— "
            "检查 origin 的 HEAD 是否指向 main、seed 的 push 是否真上去了")
    return origin, coord, other


def _upstream_lands_out_of_scope(other, names=("docs/上游已land.md",)):
    for n in names:
        p = other / n
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("别人 land 的东西\n", encoding="utf-8")
    _commit(other, "land: 别人的产物")
    git(["push", "-q", "origin", "main"], other)


def test_base_ref_prefers_origin(tmp_path):
    _, coord, other = _world(tmp_path)
    _upstream_lands_out_of_scope(other)
    fetch_scope_base(coord, "main")

    assert scope_base_ref(coord, "main") == "origin/main"
    # 本地 main 还没跟上，旧口径（本地 main 做三点差）一定会带上别人的文件
    old = git(["-c", "core.quotePath=false", "diff", "--name-only",
               "main...HEAD"], coord, check=False).stdout
    git(["checkout", "-q", "-b", "work", "origin/main"], coord)
    (coord / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
    _commit(coord, "本卡：改 src/a.py")

    old = git(["-c", "core.quotePath=false", "diff", "--name-only",
               "main...HEAD"], coord, check=False).stdout
    assert "docs/上游已land.md" in old, "造数失败：旧口径应当误报上游文件"

    assert base_diff_files(coord, "main") == ["src/a.py"]


def test_upstream_files_not_counted_as_out_of_scope(tmp_path):
    _, coord, other = _world(tmp_path)
    _upstream_lands_out_of_scope(other)
    fetch_scope_base(coord, "main")
    git(["checkout", "-q", "-b", "work", "origin/main"], coord)
    (coord / "src" / "a.py").write_text("x = 3\n", encoding="utf-8")
    _commit(coord, "本卡：只动 src")

    files = delivery_files(coord, "main")
    assert out_of_paths(["src"], files) == [], (
        f"上游已 land 的文件不该算越界，实际改动：{files}")


def test_real_escape_still_reported(tmp_path):
    _, coord, other = _world(tmp_path)
    _upstream_lands_out_of_scope(other)
    fetch_scope_base(coord, "main")
    git(["checkout", "-q", "-b", "work", "origin/main"], coord)
    (coord / "src" / "a.py").write_text("x = 4\n", encoding="utf-8")
    (coord / "docs").mkdir(exist_ok=True)
    (coord / "docs" / "本卡真越界.md").write_text("没在 paths 里\n", encoding="utf-8")
    _commit(coord, "本卡：顺手改了 docs")

    oop = out_of_paths(["src"], delivery_files(coord, "main"))
    assert "docs/本卡真越界.md" in oop
    real, upstream = split_scope(oop, upstream_landed_files(coord, "main"))
    assert real == ["docs/本卡真越界.md"]
    assert "docs/上游已land.md" not in oop


def test_split_scope_pure():
    real, upstream = split_scope(
        ["a.md", "b.md", "c.md"], ["a.md", "c.md"])
    assert real == ["b.md"] and upstream == ["a.md", "c.md"]
    assert split_scope([], []) == ([], [])
    assert split_scope(["x"], []) == (["x"], [])


def test_fetch_note_says_when_baseline_is_stale(tmp_path, monkeypatch):
    _, coord, other = _world(tmp_path)
    _upstream_lands_out_of_scope(other)

    monkeypatch.setenv("HIVE_NO_FETCH", "1")
    note = fetch_scope_base(coord, "main")
    assert "origin/main" in note and "fetch" in note, note
    assert "已 fetch" not in note, "跳过网络时不能谎称已 fetch"

    # 连远端引用都取不到：必须明说可能误报，而不是安静地按本地口径算
    git(["update-ref", "-d", "refs/remotes/origin/main"], coord, check=False)
    note2 = fetch_scope_base(coord, "main")
    assert "可能" in note2 and "误报" in note2, note2
    assert scope_base_ref(coord, "main") == "main"


@pytest.mark.parametrize("declared", [["src"], ["src/"]])
def test_paths_whitelist_forms(tmp_path, declared):
    _, coord, _ = _world(tmp_path)
    (coord / "src" / "a.py").write_text("x = 9\n", encoding="utf-8")
    assert out_of_paths(declared, delivery_files(coord, "main")) == []
