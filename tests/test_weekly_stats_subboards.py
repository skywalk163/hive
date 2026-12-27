# -*- coding: utf-8 -*-
"""T-1337 · 周报四板统计 + closed 卡归档回归测试。

覆盖：
- 迷你协调仓（default + beacon/hiveteam/liang 四板，含 closed 卡、manual 无 result 的 done 卡）：
  * 四板全计数（12 卡：default 5 + beacon 3 + hiveteam 2 + liang 2）；
  * done ≠ closed 区分（done=5、closed=2，且 closed 不当失败）；
  * manual 无 result 标注（T-0003 / T-2001 单列）；
  * 窗口过滤（创建或关闭任一落在窗口内；窗口外卡不计入 window_cards）；
  * 窗口内 agent-hours / agents 汇总；
  * 归档后统计口径（热卡减少、archived 单列、total_with_archived 不变）；
  * 反证：只扫顶层 tasks/*.md 会少算子板卡（锁住 202 vs 290 的坑）。
- 空仓不报错；--json/--md 输出；docstring 参考数字。
- hive_archive --ids 最小扩展：只归档指定卡（closed 作废卡），不改 done 卡既有行为，
  保留原始关闭说明，dry-run 不动文件，--days 0 逃生阀不变。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import hive_archive as ha  # noqa: E402
import weekly_report as wr  # noqa: E402

AS_OF = "2026-12-26T23:59:59+08:00"


def _card(tid, *, state, created, updated="", title=None, repo=None,
          project="", body="", extra=""):
    lines = [
        "---",
        f"id: {tid}",
        f"title: {title or f'卡片{tid}'}",
        f"repo: {repo or 'light'}",
        "base: main",
        f"state: {state}",
        "owner: null",
        "agent: null",
    ]
    if project:
        lines.append(f"project: {project}")
    lines += [
        "priority: P1",
        "paths:",
        "  - docs/x.md",
        "verify:",
        "  - python -m pytest -q tests/test_x.py",
        f"created: {created}",
    ]
    if updated:
        lines.append(f"updated: {updated}")
    if extra:
        lines += extra.splitlines()
    lines += ["---", "", body, ""]
    return "\n".join(lines)


def _write(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def _result(root: Path, tid: str, *, finished_at, duration_s, agent):
    _write(root, f"results/{tid}.json", json.dumps({
        "task": tid, "agent": agent, "mode": "agent", "status": "done",
        "started_at": finished_at, "finished_at": finished_at,
        "duration_s": duration_s, "summary": "ok",
    }, ensure_ascii=False))


def _build_mini(root: Path) -> None:
    """12 张热卡：default 5 + beacon 3 + hiveteam 2 + liang 2。"""
    # ---- default 顶层板（repo=light） ----
    _write(root, "tasks/T-0001.md", _card(
        "T-0001", state="ready", created="2026-12-20T09:00:00+08:00"))
    _write(root, "tasks/T-0002.md", _card(
        "T-0002", state="done", created="2026-12-20T10:00:00+08:00"))
    _write(root, "tasks/T-0003.md", _card(
        "T-0003", state="done", created="2026-12-21T10:00:00+08:00"))
    _write(root, "tasks/T-0004.md", _card(
        "T-0004", state="closed", created="2026-12-18T10:00:00+08:00",
        body="**关闭作废（2026-12-22T23:58:55+08:00）**：重复卡，留档"))
    _write(root, "tasks/T-0005.md", _card(
        "T-0005", state="assigned", created="2026-12-10T10:00:00+08:00"))
    # ---- beacon 子板 ----
    _write(root, "tasks/beacon/T-1001.md", _card(
        "T-1001", state="done", created="2026-12-20T10:00:00+08:00",
        repo="beacon", project="beacon"))
    _write(root, "tasks/beacon/T-1002.md", _card(
        "T-1002", state="closed", created="2026-12-18T11:00:00+08:00",
        repo="beacon", project="beacon",
        body="**关闭作废（2026-12-22T23:58:55+08:00）**：重复卡"))
    _write(root, "tasks/beacon/T-1003.md", _card(
        "T-1003", state="ready", created="2026-12-26T09:00:00+08:00",
        repo="beacon", project="beacon"))
    # ---- hiveteam 子板 ----
    _write(root, "tasks/hiveteam/T-2001.md", _card(
        "T-2001", state="done", created="2026-12-23T09:00:00+08:00",
        repo="hiveteam", project="hiveteam"))
    _write(root, "tasks/hiveteam/T-2002.md", _card(
        "T-2002", state="shelved", created="2026-12-15T09:00:00+08:00",
        repo="hiveteam", project="hiveteam"))
    # ---- liang 子板 ----
    _write(root, "tasks/liang/T-3001.md", _card(
        "T-3001", state="blocked", created="2026-12-24T09:00:00+08:00",
        repo="liang", project="liang"))
    _write(root, "tasks/liang/T-3002.md", _card(
        "T-3002", state="done", created="2026-12-20T09:00:00+08:00",
        repo="liang", project="liang"))
    # ---- 结果文件：3 张有 result；T-0003/T-2001 是 manual done 无 result ----
    _result(root, "T-0002", finished_at="2026-12-24T10:00:00+08:00",
            duration_s=3600, agent="agent-a")
    _result(root, "T-1001", finished_at="2026-12-25T10:00:00+08:00",
            duration_s=7200, agent="agent-b")
    _result(root, "T-3002", finished_at="2026-12-26T10:00:00+08:00",
            duration_s=1800, agent="agent-c")
    # 其它目录/干扰项：archive 目录、results 里的 .gitkeep 不应被当卡
    (root / "tasks" / "archive").mkdir(parents=True, exist_ok=True)
    (root / "results" / ".gitkeep").write_text("", encoding="utf-8")


def test_four_boards_full_count_and_state_distinction(tmp_path):
    _build_mini(tmp_path)
    report = wr.build_report(tmp_path, days=7, as_of=AS_OF)
    assert report["boards"] == ["beacon", "default", "hiveteam", "liang"]
    assert report["total_cards"] == 12
    assert {b: report["by_board"][b]["total"] for b in report["boards"]} == {
        "default": 5, "beacon": 3, "hiveteam": 2, "liang": 2}
    # 状态区分：done=5, closed=2, ready=2, assigned=1, shelved=1, blocked=1
    assert report["by_state"]["done"] == 5
    assert report["by_state"]["closed"] == 2
    assert report["by_state"]["ready"] == 2
    assert report["by_state"]["assigned"] == 1
    assert report["by_state"]["shelved"] == 1
    assert report["by_state"]["blocked"] == 1
    assert sum(report["by_state"][k] for k in wr.CANONICAL_STATES) == 12
    # done ≠ closed：closed 单独记账，不计入 done，也不当失败（无 failed 桶）
    assert "failed" not in report["by_state"]
    default_states = report["by_board"]["default"]["states"]
    assert default_states["done"] == 2 and default_states["closed"] == 1
    # 按 repo / project 统计
    assert report["by_repo"]["beacon"]["total"] == 3
    assert report["by_repo"]["beacon"]["states"]["closed"] == 1
    assert report["by_repo"]["light"]["total"] == 5
    assert report["by_repo"]["hiveteam"]["states"]["shelved"] == 1
    assert report["by_repo"]["liang"]["states"]["blocked"] == 1
    assert set(report["by_project"]) == {"default", "beacon", "hiveteam", "liang"}
    # results 统计
    assert report["with_result"] == 3
    assert report["without_result"] == 9


def test_manual_done_without_result_is_marked_not_failed(tmp_path):
    _build_mini(tmp_path)
    report = wr.build_report(tmp_path, days=7, as_of=AS_OF)
    assert report["manual_done_without_result"] == ["T-0003", "T-2001"]
    assert report["by_board"]["default"]["manual_done_without_result"] == ["T-0003"]
    assert report["by_board"]["hiveteam"]["manual_done_without_result"] == ["T-2001"]
    # 缺 result 的 manual done 仍计入 done，但标了 manual_done_without_result
    rows = {c["id"]: c for c in report["window_cards"]}
    assert rows["T-0003"]["state"] == "done"
    assert rows["T-0003"]["manual_done_without_result"] is True
    assert rows["T-0003"]["has_result"] is False
    # 有 result 的 done 不标
    assert rows["T-0002"]["manual_done_without_result"] is False
    assert rows["T-0002"]["has_result"] is True


def test_window_filter_created_or_closed(tmp_path):
    _build_mini(tmp_path)
    report = wr.build_report(tmp_path, days=7, as_of=AS_OF)
    window_ids = {c["id"] for c in report["window_cards"]}
    # 窗口 [2026-12-19T23:59:59+08:00, 2026-12-26T23:59:59+08:00]
    # 排除：T-0005（12-10 创建、未关闭）、T-2002（12-15 创建、未关闭）
    assert window_ids == {"T-0001", "T-0002", "T-0003", "T-0004",
                          "T-1001", "T-1002", "T-1003",
                          "T-2001", "T-3001", "T-3002"}
    assert report["window_card_count"] == 10
    rows = {c["id"]: c for c in report["window_cards"]}
    # T-0004：创建在窗口外（12-18），但 12-22 关闭在窗口内 → 因关闭被列入
    assert rows["T-0004"]["created_in_window"] is False
    assert rows["T-0004"]["closed_in_window"] is True
    assert rows["T-0004"]["closed_at"].startswith("2026-12-22T23:58:55")
    # window_results：窗口内关闭且有 result 的 3 张
    assert report["window_results"]["completed_cards"] == 3
    assert report["window_results"]["agent_hours"] == 3.5
    assert report["window_results"]["agents"] == ["agent-a", "agent-b", "agent-c"]
    assert report["window_results"]["agent_count"] == 3
    # 缩小窗口（1 天）只剩窗口内创建或关闭的（12-26 当天：T-1003 创建、T-3002 关闭）
    narrow = wr.build_report(tmp_path, days=1, as_of=AS_OF)
    assert {c["id"] for c in narrow["window_cards"]} == {"T-1003", "T-3002"}
    assert narrow["window_results"]["agent_hours"] == 0.5
    assert narrow["window_results"]["agents"] == ["agent-c"]


def test_counterproof_toplevel_only_undercounts(tmp_path):
    _build_mini(tmp_path)
    report = wr.build_report(tmp_path, days=7, as_of=AS_OF)
    # 反证：只扫顶层 tasks/*.md 只有 5 张，会漏掉三个子板的 7 张
    top_level = sorted((tmp_path / "tasks").glob("T-*.md"))
    assert len(top_level) == 5
    sub_board_cards = sum(report["by_board"][b]["total"]
                          for b in ("beacon", "hiveteam", "liang"))
    assert sub_board_cards == 7
    assert len(top_level) < report["total_cards"]
    assert report["total_cards"] - len(top_level) == sub_board_cards
    # 锁住 202 vs 290 的坑：docstring 写清参考口径与参考数字
    doc = wr.__doc__ or ""
    for token in ("290", "202", "88", "76.8", "12 agents", "manual"):
        assert token in doc, f"weekly_report docstring 缺口径/参考数字：{token}"


def test_archive_changes_hot_counts_and_keeps_archived_separate(tmp_path):
    _build_mini(tmp_path)
    before = wr.build_report(tmp_path, days=7, as_of=AS_OF)
    assert before["total_cards"] == 12
    assert before["archived"]["total"] == 0
    assert before["total_with_archived"] == 12

    # 归档：default 的 T-0004 + beacon 的 T-1002（closed 作废卡）超过 1 天冷窗口
    items = ha.plan(tmp_path, days=1, ids=["T-0004", "T-1002"])
    assert sorted(i["id"] for i in items) == ["T-0004", "T-1002"]
    targets = {i["id"]: i["target_rel"] for i in items}
    assert targets["T-0004"].startswith("tasks/archive/2026-12/")
    assert targets["T-1002"].startswith("tasks/beacon/archive/2026-12/")
    moved = ha.apply_archive(tmp_path, items)
    assert len(moved) == 2
    # 原热目录已无这两张卡，内容保留（关闭说明原文 + archived 标记）
    assert not (tmp_path / "tasks" / "T-0004.md").exists()
    assert not (tmp_path / "tasks" / "beacon" / "T-1002.md").exists()
    archived_text = (tmp_path / targets["T-1002"]).read_text(encoding="utf-8")
    assert "archived: true" in archived_text
    assert "关闭作废（2026-12-22T23:58:55+08:00）" in archived_text

    after = wr.build_report(tmp_path, days=7, as_of=AS_OF)
    # 热卡 12 → 10；closed 2 → 0；done 不变
    assert after["total_cards"] == 10
    assert after["by_state"]["closed"] == 0
    assert after["by_state"]["done"] == 5
    assert after["by_board"]["default"]["total"] == 4
    assert after["by_board"]["default"]["archived"] == 1
    assert after["by_board"]["beacon"]["total"] == 2
    assert after["by_board"]["beacon"]["archived"] == 1
    # 归档卡单列，不计入热卡，也不会丢：total_with_archived 与归档前一致
    assert after["archived"]["total"] == 2
    assert after["archived"]["ids"] == ["T-0004", "T-1002"]
    assert after["archived"]["by_board"] == {"beacon": 1, "default": 1}
    assert after["total_with_archived"] == 12
    # 窗口列表也不再包含已归档卡（它们离开四板热目录）
    window_ids = {c["id"] for c in after["window_cards"]}
    assert "T-0004" not in window_ids and "T-1002" not in window_ids


def test_empty_repo_reports_zeros_without_error(tmp_path, capsys):
    (tmp_path / "tasks").mkdir()
    rc = wr.main(["--dir", str(tmp_path), "--days", "7", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["total_cards"] == 0
    assert out["window_card_count"] == 0
    assert out["manual_done_without_result"] == []
    assert out["archived"]["total"] == 0
    assert out["window_results"]["agent_hours"] == 0.0
    assert out["window_results"]["agents"] == []
    assert all(out["by_state"][k] == 0 for k in wr.CANONICAL_STATES)
    # --md 也能正常渲染
    assert wr.main(["--dir", str(tmp_path), "--days", "7", "--md"]) == 0
    md = capsys.readouterr().out
    assert "蜂巢周报统计" in md and "（无）" in md
    # 目录不存在 → rc=2
    assert wr.main(["--dir", str(tmp_path / "nope"), "--json"]) == 2
    capsys.readouterr()


def test_cli_json_and_md_output(tmp_path, capsys):
    _build_mini(tmp_path)
    rc = wr.main(["--dir", str(tmp_path), "--days", "7",
                  "--as-of", AS_OF, "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["total_cards"] == 12
    assert data["schema"] == "hive.weekly_report.v1"
    assert data["window"]["days"] == 7
    rc = wr.main(["--dir", str(tmp_path), "--days", "7",
                  "--as-of", AS_OF, "--md"])
    assert rc == 0
    md = capsys.readouterr().out
    for token in ("蜂巢周报统计", "default", "beacon", "hiveteam", "liang",
                  "缺 results 的 manual done 卡", "T-0003", "T-2001",
                  "归档卡", "3.5 agent-hours"):
        assert token in md, f"md 输出缺：{token}"
    # 写出文件
    out_file = tmp_path / "report.md"
    rc = wr.main(["--dir", str(tmp_path), "--days", "7",
                  "--as-of", AS_OF, "--md", "--out", str(out_file)])
    assert rc == 0
    assert out_file.is_file() and "蜂巢周报统计" in out_file.read_text(encoding="utf-8")
    # 非法 as-of / 负 days → rc=2
    assert wr.main(["--dir", str(tmp_path), "--as-of", "not-a-date",
                    "--json"]) == 2
    assert wr.main(["--dir", str(tmp_path), "--days", "-1", "--json"]) == 2
    capsys.readouterr()


def test_parse_frontmatter_real_style_card():
    text = (
        "---\n"
        "id: T-1042\n"
        "title: 凭据预检\n"
        "repo: beacon\n"
        "state: closed\n"
        "project: beacon\n"
        "paths:\n"
        "  - tests/test_preflight.py\n"
        "verify:\n"
        "  - python -m pytest -q tests/test_preflight.py\n"
        "created: 2026-12-18T11:02:16+08:00\n"
        "---\n"
        "**关闭作废（2026-12-22T23:58:55+08:00）**：重复卡\n")
    meta, body = wr.parse_frontmatter(text)
    assert meta["id"] == "T-1042"
    assert meta["title"] == "凭据预检"
    assert meta["state"] == "closed"
    assert meta["project"] == "beacon"
    assert meta["created"] == "2026-12-18T11:02:16+08:00"
    assert "关闭作废（2026-12-22T23:58:55+08:00）" in body


# --------------------------------------------------------------------------
# hive_archive --ids 最小扩展（只归档指定卡；不改 done 卡既有行为）
# --------------------------------------------------------------------------

def test_archive_ids_filter_and_escape_valve(tmp_path):
    _build_mini(tmp_path)
    # --days 0 仍是逃生阀（即使给了 ids 也不归档）
    assert ha.plan(tmp_path, days=0, ids=["T-0004", "T-1002"]) == []
    # 不给 ids：全量口径（done 卡过冷窗口也会入选，默认行为不变）
    # 把 as-of 放到 12-28，2 天冷窗口 cutoff=12-26 23:59，五张 12-22~12-26 完成的卡都过窗
    all_items = ha.plan(tmp_path, days=2,
                        now=wr._parse_ts("2026-12-28T23:59:59+08:00"))
    all_ids = {i["id"] for i in all_items}
    assert {"T-0002", "T-0004", "T-1001", "T-1002", "T-3002"} <= all_ids
    # 给 ids：只挑指定卡（大小写/空白容错）
    items = ha.plan(tmp_path, days=1, now=wr._parse_ts(AS_OF),
                    ids="t-0004, T-1002 ,,T-0004")
    assert sorted(i["id"] for i in items) == ["T-0004", "T-1002"]
    assert ha.parse_ids("t-1042, T-1043") == ["T-1042", "T-1043"]
    # dry-run 不动文件
    before = {p.name for p in (tmp_path / "tasks").glob("T-*.md")}
    assert "T-0004.md" in before and "T-0002.md" in before


def test_archive_cli_ids_apply_json_only_moves_selected(tmp_path, capsys):
    _build_mini(tmp_path)
    rc = ha.main(["--dir", str(tmp_path), "--days", "1", "--apply",
                  "--ids", "T-0004,T-1002", "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["applied"] is True
    assert data["ids"] == ["T-0004", "T-1002"]
    assert data["moved"] == 2
    assert sorted(i["id"] for i in data["candidates"]) == ["T-0004", "T-1002"]
    # 只移动了指定的两张 closed 卡；done 卡（T-0002 / T-1001 / T-3002）原样留在热目录
    hot_paths = {
        "T-0002": tmp_path / "tasks" / "T-0002.md",
        "T-1001": tmp_path / "tasks" / "beacon" / "T-1001.md",
        "T-3002": tmp_path / "tasks" / "liang" / "T-3002.md",
    }
    for tid, path in hot_paths.items():
        assert path.is_file(), f"{tid} 不应被归档移动"
    assert not (tmp_path / "tasks" / "T-0004.md").exists()
    assert (tmp_path / "tasks" / "archive" / "2026-12" / "T-0004.md").is_file()
    assert (tmp_path / "tasks" / "beacon" / "archive" / "2026-12" / "T-1002.md").is_file()
    # 关闭说明原文保留，且加了 archived 标记
    txt = (tmp_path / "tasks" / "beacon" / "archive" / "2026-12" / "T-1002.md").read_text(
        encoding="utf-8")
    assert "archived: true" in txt
    assert "关闭作废（2026-12-22T23:58:55+08:00）" in txt


def test_hive_cli_archive_accepts_ids_flag():
    """hive.py 的 archive 子命令解析器必须接受 --ids 并转发给 hive_archive。"""
    src = (ROOT / "hive.py").read_text(encoding="utf-8")
    assert '"--ids"' in src
    assert 'getattr(args, "ids"' in src
    assert '"--ids", str(args.ids)' in src