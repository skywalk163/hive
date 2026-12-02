"""T-0606 系列任务聚合与 series_complete 判定。

判据一律使用**带跳号**的真实形态：T-0590~T-0595、T-0597、T-0598 共 8 张属于
``light-ci-debt-20261201``，T-0596 被别的项目占用、不带 series。跳号只能被展示，
绝不能被补进成员。
"""

from __future__ import annotations

import json
import re

SERIES = "light-ci-debt-20261201"
NUMBERS = [590, 591, 592, 593, 594, 595, 597, 598]
GAP_NUMBER = 596


def _tid(n: int) -> str:
    return f"T-{n:04d}"


def _cards(states=None, roles=None, closed_body=None) -> dict:
    """8 张带 series 的卡 + 1 张同号段但不属于本系列的 T-0596 + 1 张无关卡。"""
    states = states or {}
    roles = roles or {}
    cards = {}
    for n in NUMBERS:
        tid = _tid(n)
        card = {
            "id": tid,
            "title": f"卡{n}",
            "project": "default",
            "state": states.get(n, "done"),
            "owner": "alice",
            "series": SERIES,
        }
        role = roles.get(n)
        if role:
            card["series_role"] = role
        if card["state"] == "closed":
            if closed_body is None:
                card["_body"] = "\n\n---\n\n**关闭作废（2026-12-02）**：重复卡，已并入 T-0590\n"
            else:
                card["_body"] = closed_body
        cards[tid] = card
    # 跳号：T-0596 属于别的项目，明确不带 series。
    cards[_tid(GAP_NUMBER)] = {
        "id": _tid(GAP_NUMBER),
        "title": "别的项目占用的号",
        "project": "stream-workbench",
        "state": "done",
        "owner": "bob",
    }
    cards["T-0700"] = {"id": "T-0700", "state": "running", "title": "无关卡"}
    return cards


# --------------------------------------------------------------------------- #
# collect：成员 / 跳号
# --------------------------------------------------------------------------- #
def test_collect_counts_eight_members_and_marks_gap():
    import hive_series as hs

    groups = hs.collect(_cards())
    assert list(groups) == [SERIES]
    s = groups[SERIES]
    assert s.count == 8
    assert s.members == [_tid(n) for n in NUMBERS]
    assert _tid(GAP_NUMBER) not in s.members
    assert s.gaps == [GAP_NUMBER]
    assert s.by_state == {"done": 8}
    assert s.by_role == {"main": 8}
    assert s.complete is True


def test_gap_card_done_never_becomes_member():
    """即便 T-0596 自己已经 done，只要它没写 series 就不能被“补齐”进成员。"""
    import hive_series as hs

    cards = _cards()
    cards[_tid(GAP_NUMBER)]["state"] = "done"
    s = hs.collect(cards)[SERIES]
    assert s.count == 8
    assert _tid(GAP_NUMBER) not in s.members
    assert s.gaps == [GAP_NUMBER]


def test_collect_accepts_list_and_sorts_by_number():
    import hive_series as hs

    cards = [card for _tid_, card in _cards().items() if card.get("series")]
    shuffled = list(reversed(cards))
    s = hs.collect(shuffled)[SERIES]
    assert s.members == [_tid(n) for n in NUMBERS]


# --------------------------------------------------------------------------- #
# complete：完成矩阵
# --------------------------------------------------------------------------- #
def test_complete_all_done_but_warns_without_verify_card():
    import hive_series as hs

    ok, reasons = hs.complete(_cards(), SERIES)
    assert ok is True
    assert "无收尾核验卡" in reasons


def test_submitted_member_blocks_and_is_named():
    import hive_series as hs

    ok, reasons = hs.complete(_cards(states={592: "submitted"}), SERIES)
    assert ok is False
    assert any("T-0592" in r and "submitted" in r for r in reasons)


def test_open_states_all_block():
    import hive_series as hs

    for state in ("ready", "assigned", "running", "blocked", "shelved", "failed"):
        ok, reasons = hs.complete(_cards(states={597: state}), SERIES)
        assert ok is False, state
        assert any("T-0597" in r for r in reasons), (state, reasons)


def test_verify_role_not_done_blocks():
    import hive_series as hs

    # 收尾核验卡被明确作废（有理由）也算未完成：verify 卡必须 done。
    cards = _cards(roles={598: "verify"}, states={598: "closed"})
    ok, reasons = hs.complete(cards, SERIES)
    assert ok is False
    assert any("T-0598" in r and "收尾核验卡" in r for r in reasons)


def test_verify_role_all_done_completes():
    import hive_series as hs

    cards = _cards(roles={598: "verify"})
    ok, reasons = hs.complete(cards, SERIES)
    assert ok is True
    assert "无收尾核验卡" not in reasons


def test_closed_without_reason_blocks():
    import hive_series as hs

    # 卡面只有「未填原因」的关闭记录 → 没有作废理由，不能算完成。
    cards = _cards(states={594: "closed"},
                   closed_body="\n\n---\n\n**关闭作废（2026-12-02）**：（未填原因）\n")
    ok, reasons = hs.complete(cards, SERIES)
    assert ok is False
    assert any("T-0594" in r and "作废理由" in r for r in reasons)


def test_closed_with_reason_counts_as_complete():
    import hive_series as hs

    cards = _cards(states={594: "closed"})
    ok, _reasons = hs.complete(cards, SERIES)
    assert ok is True


def test_complete_unknown_series():
    import hive_series as hs

    ok, reasons = hs.complete(_cards(), "no-such-series")
    assert ok is False
    assert reasons


# --------------------------------------------------------------------------- #
# brief：8 行成员 + 跳号标注
# --------------------------------------------------------------------------- #
def test_brief_has_eight_member_lines_and_gap_marker():
    import hive_series as hs

    cards = _cards(states={591: "running"})
    s = hs.collect(cards)[SERIES]
    text = hs.brief(s, cards)
    member_lines = [ln for ln in text.splitlines()
                    if re.match(r"\s+T-\d{4}\s+(done|closed|running|submitted|"
                                r"ready|assigned|blocked|shelved|failed|unknown)\b",
                                ln)]
    assert len(member_lines) == 8, text
    assert "T-0596" in text and "跳号" in text
    assert "T-0596  " not in "\n".join(member_lines)


# --------------------------------------------------------------------------- #
# CLI：task new --series / series list|show|tag
# --------------------------------------------------------------------------- #
def _new_card(world, n, *extra):
    world.hive("task", "new", "--id", _tid(n), "--title", f"卡{n}",
               "--repo", "light", "--body", "测试", *extra)


def test_cli_series_list_show_and_brief(world):
    for n in NUMBERS:
        _new_card(world, n, "--series", SERIES)
    # 同号段的另一张卡：别的项目，不带 series
    world.hive("task", "new", "--id", _tid(GAP_NUMBER), "--title", "别的项目",
               "--repo", "light", "--project", "stream-workbench", "--body", "测试")

    listed = json.loads(world.hive("series", "list", "--json").stdout)
    assert len(listed) == 1
    assert listed[0]["name"] == SERIES
    assert listed[0]["count"] == 8
    assert listed[0]["gaps"] == [GAP_NUMBER]

    shown = json.loads(world.hive("series", "show", SERIES, "--json").stdout)
    assert shown["count"] == 8
    gap_rows = [r for r in shown["member_rows"] if r["gap"]]
    assert [r["id"] for r in gap_rows] == [_tid(GAP_NUMBER)]
    assert shown["member_rows"][0]["project"] == "default"

    brief = world.hive("series", "show", SERIES, "--brief").stdout
    assert "T-0596" in brief and "跳号" in brief
    assert brief.count("卡") >= 8

    table = world.hive("series", "show", SERIES).stdout
    assert "跳号" in table


def test_cli_series_tag_is_idempotent(world):
    for n in NUMBERS:
        _new_card(world, n)
    args = ["series", "tag", SERIES] + [_tid(n) for n in NUMBERS]
    first = world.hive(*args).stderr
    assert "已打标 8 张" in first
    card = world.card(_tid(590))
    assert card["series"] == SERIES

    second = world.hive(*args).stderr
    assert "跳过 8 张" in second
    assert json.loads(world.hive("series", "list", "--json").stdout)[0]["count"] == 8


def test_cli_task_new_series_role_verify(world):
    _new_card(world, 590, "--series", SERIES)
    _new_card(world, 591, "--series", SERIES, "--series-role", "verify")

    card = world.card(_tid(591))
    assert card["series_role"] == "verify"
    # main 是缺省值，不写盘
    assert "series_role" not in world.card(_tid(590))

    shown = json.loads(world.hive("series", "show", SERIES, "--json").stdout)
    assert shown["verify_total"] == 1
    assert shown["verify_done"] == 0
    assert shown["complete"] is False


def test_dashboard_series_api(tmp_path):
    """看板 /api/series：只读快照现算，跳号行必须是占位而不是成员。"""
    import urllib.request

    from test_dashboard_auth import _serve

    cards = _cards(states={597: "submitted"})
    rows = [dict(c) for c in cards.values()]
    status = tmp_path / "status.json"
    status.write_text(json.dumps({"tasks": rows}, ensure_ascii=False), encoding="utf-8")
    base, shutdown = _serve(status, "off")
    try:
        with urllib.request.urlopen(base + "/api/series", timeout=20) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    finally:
        shutdown()

    assert body["ok"] is True and body["count"] == 1
    s = body["series"][0]
    assert s["name"] == SERIES
    assert s["count"] == 8
    assert s["gaps"] == [GAP_NUMBER]
    assert s["progress"] == {"done": 7, "total": 8}
    gap_rows = [r for r in s["member_rows"] if r["gap"]]
    assert [r["id"] for r in gap_rows] == [_tid(GAP_NUMBER)]


def test_cli_rejects_bad_series_and_orphan_role(world):
    bad = world.hive("task", "new", "--id", "T-0801", "--title", "x", "--repo", "light",
                     "--series", "Bad_Name", check=False)
    assert bad.returncode != 0
    assert "系列名" in bad.stderr

    orphan = world.hive("task", "new", "--id", "T-0802", "--title", "x", "--repo", "light",
                        "--series-role", "verify", check=False)
    assert orphan.returncode != 0
    assert "--series" in orphan.stderr

    missing = world.hive("series", "tag", SERIES, "T-0999", check=False)
    assert missing.returncode != 0
    assert "T-0999" in missing.stderr