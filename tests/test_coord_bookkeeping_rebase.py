"""T-0702：hive 自己写的簿记不许把整台机器锁死。

现场：`hive retry T-0674` 把卡面 state 改成 assigned、retries+1、加 fence，改动没提交；
那张卡随后在别处完成并 land，本地这份过期簿记就让 `hive claim T-0678` 直接失败
（"协调仓库落后于 origin/main，且有已跟踪文件被改动，不敢自动 reset"），人得手删。

五条反证：
1. 只改 state → 纯簿记；
2. 改 title → 语义，不算簿记；
3. 改正文 → 语义，不算簿记；
4. 落后 + 纯簿记 → `sync_main` 自动按 origin 覆盖并说明（不抛错）；
5. 落后 + 语义改动 → 仍然拒绝（不许顺手丢人的改动）。
"""
from __future__ import annotations

import pytest

from hive import (Hive, HiveError, card_bookkeeping_diff,
                  classify_bookkeeping_dirty, git)


def _commit(repo, msg):
    git(["-c", "user.email=t@t", "-c", "user.name=t", "add", "-A"], repo)
    r = git(["-c", "user.email=t@t", "-c", "user.name=t",
             "commit", "-q", "-m", msg], repo, check=False)
    assert r.returncode == 0, r.stderr
    return r


def _card_text(state="ready", retries="0", fence="", title="测试卡"):
    lines = [
        "---",
        "id: T-1",
        f"title: {title}",
        "repo: demo",
        "base: main",
        f"state: {state}",
        "owner: null",
        "agent: null",
        "paths:",
        "  - README.md",
        "verify:",
        "  - test -f README.md",
        f"retries: {retries}",
    ]
    if fence:
        lines.append(f"fence: {fence}")
    lines += ["---", "## 正文", "", "这一行是语义内容，动了就该拦。", ""]
    return "\n".join(lines)


def _world(tmp_path):
    """裸仓 origin + seed 提交 + 两个克隆（coord / other）。"""
    origin = tmp_path / "origin.git"
    origin.mkdir()
    git(["init", "--bare", "-q", str(origin)], origin)

    seed = tmp_path / "seed"
    seed.mkdir()
    git(["init", "-q", "-b", "main", str(seed)], seed)
    # Windows 上 core.autocrlf 可能打开：不关掉的话「重写整张卡」会变成
    # 全文件 CRLF↔LF 差异，簿记判定必然失败 —— 那是测试环境噪声，不是被测行为。
    git(["config", "core.autocrlf", "false"], seed, check=False)
    (seed / ".gitattributes").write_text("* -text\n", encoding="utf-8")
    card = seed / "tasks" / "default" / "T-1.md"
    card.parent.mkdir(parents=True, exist_ok=True)
    card.write_text(_card_text(), encoding="utf-8")
    _commit(seed, "seed")
    git(["remote", "add", "origin", str(origin)], seed)
    git(["push", "-q", "-u", "origin", "main"], seed, check=False)

    coord = tmp_path / "coord"
    other = tmp_path / "other"
    for dst in (coord, other):
        git(["clone", "-q", str(origin), str(dst)], tmp_path)
        git(["config", "core.autocrlf", "false"], dst, check=False)
    return origin, coord, other


def _edit_card(clone, **kw):
    p = clone / "tasks" / "default" / "T-1.md"
    p.write_text(_card_text(**kw), encoding="utf-8")
    return p


def test_state_only_change_is_bookkeeping(tmp_path):
    origin, coord, _ = _world(tmp_path)
    _edit_card(coord, state="assigned")

    pure, fields = card_bookkeeping_diff(coord, "tasks/default/T-1.md")

    assert pure is True
    assert fields == {"state"}


def test_title_change_is_not_bookkeeping(tmp_path):
    origin, coord, _ = _world(tmp_path)
    _edit_card(coord, title="改了标题")

    pure, _fields = card_bookkeeping_diff(coord, "tasks/default/T-1.md")

    assert pure is False


def test_body_change_is_not_bookkeeping(tmp_path):
    origin, coord, _ = _world(tmp_path)
    p = coord / "tasks" / "default" / "T-1.md"
    p.write_text(p.read_text(encoding="utf-8").replace("这一行是语义内容", "换了正文"), encoding="utf-8")

    pure, _fields = card_bookkeeping_diff(coord, "tasks/default/T-1.md")

    assert pure is False


def test_sync_main_discards_stale_bookkeeping(tmp_path):
    origin, coord, other = _world(tmp_path)
    # 别处把卡做完并 land
    _edit_card(other, state="done", retries="1")
    _commit(other, "land: 卡完成")
    git(["push", "-q", "origin", "main"], other, check=False)

    # 本地只剩过期簿记（retry 留下的痕迹）
    _edit_card(coord, state="assigned", retries="3", fence="1")
    dirty = git(["status", "--porcelain", "--untracked-files=no"],
                coord, check=False).stdout.strip()
    assert dirty, "造数失败：本地应当有脏卡"
    ok, touched = classify_bookkeeping_dirty(coord, dirty)
    assert ok is True and touched == {"tasks/default/T-1.md": {"state", "retries", "fence"}}

    # 调用方常把 porcelain 整体 .strip() 过，首行第一个空格会没：仍要认得出来
    assert classify_bookkeeping_dirty(coord, "M tasks/default/T-1.md")[0] is True

    Hive(coord).sync_main()          # 不许抛

    text = (coord / "tasks" / "default" / "T-1.md").read_text(encoding="utf-8")
    assert "state: done" in text, "应当采用 origin 上的状态"
    assert "retries: 1" in text
    assert "fence" not in text.split("---")[1], "本地簿记应当被丢弃"
    assert git(["status", "--porcelain", "--untracked-files=no"],
               coord, check=False).stdout.strip() == ""


def test_sync_main_still_refuses_semantic_change(tmp_path):
    origin, coord, other = _world(tmp_path)
    _edit_card(other, state="done")
    _commit(other, "land")
    git(["push", "-q", "origin", "main"], other, check=False)

    _edit_card(coord, title="我自己改的标题")   # 语义改动：不许丢
    with pytest.raises(HiveError) as ei:
        Hive(coord).sync_main()

    assert "tasks/default/T-1.md" in str(ei.value)
