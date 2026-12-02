"""T-0607：系列完成事件 → 计划组件联动（有效集 / 自动完成 / 审计 / 简报）。

覆盖任务书的验收点：
* 8 张卡逐张置 done → 计划自动 completed，审计含 series:<name> 与终态快照；
* 最后一张仍 submitted → 不完成，pending_reasons 点名该卡；
* 缺 series_role=verify 卡 + require_series_verify=true → 不完成，理由「缺少收尾核验卡」；
* 只有 task_ids 的旧计划：行为不变（不会因为快照里有系列卡而多算）；
* series 与 task_ids 混合：有效集是并集且去重；
* `@command:plan link` / create 只给 series 时服务端展开并回报；
* /api/plans 带 series_briefs / pending_reasons，/api/series 带 can_archive。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DASH = ROOT / "dashboard"
sys.path.insert(0, str(DASH))

import plan_store as ps  # noqa: E402
import serve  # noqa: E402
from test_dashboard_auth import _serve, audit, status_file, tokens  # noqa: E402,F401

SERIES = "light-ci-debt-20261201"
# 真实整改系列是 8 张卡：T-0590~T-0597（这里不造跳号，跳号由 T-0606 测）。
TIDS = ["T-%04d" % n for n in range(590, 598)]
WORKER = {"agent": "alice", "role": "worker"}


@pytest.fixture(autouse=True)
def _isolate_cluster(monkeypatch):
    """别让留言入口碰到本机真集群（沿用计划测试的做法）。"""
    monkeypatch.setenv("HIVE_CLUSTER_PORT", "9")


@pytest.fixture()
def plans_file(tmp_path, monkeypatch):
    path = tmp_path / "plans.json"
    monkeypatch.setenv("HIVE_PLANS_FILE", str(path))
    return path


def _cards(states=None, verify=True):
    states = states or {}
    rows = []
    for idx, tid in enumerate(TIDS):
        rows.append({
            "id": tid,
            "title": "CI 整改 %d" % idx,
            "state": states.get(tid, "done"),
            "result_status": "",
            "owner": "alice",
            "series": SERIES,
            "series_role": "verify" if (verify and idx == 0) else "main",
        })
    return rows


def _by_id(rows):
    return {row["id"]: row for row in rows}


def _status(tmp_path, rows):
    p = tmp_path / "status.json"
    p.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    return p


# --------------------------------------------------------------------------- #
# 有效任务集与进度
# --------------------------------------------------------------------------- #
def test_effective_ids_union_and_dedup(plans_file):
    plan = ps.create_plan("CI", "12 月 CI 清零", task_ids=["T-0591", "T-0999"],
                          series=[SERIES], path=plans_file)
    cards = _by_id(_cards())
    effective = ps.effective_task_ids(plan, cards)
    assert effective[:2] == ["T-0591", "T-0999"], "手工卡保持在最前"
    assert len(effective) == 9, "8 张系列卡 + 1 张系列外散卡，重复的 T-0591 只算一次"
    assert len(set(effective)) == 9


def test_progress_uses_effective_set_and_reports_sources(plans_file):
    plan = ps.create_plan("CI", "清零", task_ids=["T-0591"], series=[SERIES],
                          path=plans_file)
    cards = _by_id(_cards())
    detail = ps.get_plan(plan["id"], cards, path=plans_file)
    assert detail["progress"]["total"] == 8
    assert detail["progress"]["done"] == 8
    assert detail["progress"]["from_manual"] == 1
    assert detail["progress"]["from_series"] == 7
    assert detail["effective_task_ids"][0] == "T-0591", "手工卡在前"
    assert set(detail["effective_task_ids"]) == set(TIDS)


# --------------------------------------------------------------------------- #
# 自动完成判定
# --------------------------------------------------------------------------- #
def test_all_done_auto_completes_and_audits_snapshot(plans_file):
    plan = ps.create_plan("CI", "清零", series=[SERIES], require_series_verify=True,
                          path=plans_file)
    cards = _by_id(_cards())
    _progress, events = ps.sync_progress_events(cards, path=plans_file)
    assert [e["plan"] for e in events] == [plan["id"]]
    assert events[0]["auto"] == "series:" + SERIES
    assert len(events[0]["snapshot"]) == 8

    again = ps.get_plan(plan["id"], cards, path=plans_file)
    assert again["status"] == "completed"
    assert again["auto_complete_audit"]["auto"] == "series:" + SERIES
    assert again["auto_complete_audit"]["snapshot"]["T-0597"]["state"] == "done"
    assert again["pending_reasons"] == []


def test_last_card_submitted_blocks_and_names_it(plans_file):
    plan = ps.create_plan("CI", "清零", series=[SERIES], require_series_verify=True,
                          path=plans_file)
    rows = _cards(states={"T-0597": "submitted"})
    ps.sync_progress(_by_id(rows), path=plans_file)
    detail = ps.get_plan(plan["id"], _by_id(rows), path=plans_file)
    assert detail["status"] == "active"
    text = "；".join(detail["pending_reasons"])
    assert "T-0597" in text and "submitted" in text


def test_require_verify_without_verify_card_blocks(plans_file):
    plan = ps.create_plan("CI", "清零", series=[SERIES], require_series_verify=True,
                          path=plans_file)
    cards = _by_id(_cards(verify=False))
    ps.sync_progress(cards, path=plans_file)
    detail = ps.get_plan(plan["id"], cards, path=plans_file)
    assert detail["status"] == "active"
    assert any("缺少收尾核验卡" in r for r in detail["pending_reasons"])


def test_verify_card_not_done_blocks(plans_file):
    plan = ps.create_plan("CI", "清零", series=[SERIES], require_series_verify=True,
                          path=plans_file)
    cards = _by_id(_cards(states={"T-0590": "submitted"}))
    ps.sync_progress(cards, path=plans_file)
    detail = ps.get_plan(plan["id"], cards, path=plans_file)
    assert detail["status"] == "active"
    assert any("T-0590" in r for r in detail["pending_reasons"])


def test_closed_with_reason_counts_as_series_complete(plans_file):
    """T-0606：closed 且卡面有作废理由算终态；计划不应被它永久卡住。"""
    plan = ps.create_plan("CI", "清零", series=[SERIES], require_series_verify=True,
                          path=plans_file)
    rows = _cards(states={"T-0597": "closed"})
    for row in rows:
        if row["id"] == "T-0597":
            row["close_reason"] = "关闭作废：上游取消该整改项"
    ps.sync_progress(_by_id(rows), path=plans_file)
    assert ps.get_plan(plan["id"], _by_id(rows), path=plans_file)["status"] == "completed"


def test_unknown_series_is_reported_not_ignored(plans_file):
    plan = ps.create_plan("CI", "空系列", series=["no-such-series"], path=plans_file)
    ps.sync_progress({}, path=plans_file)
    detail = ps.get_plan(plan["id"], {}, path=plans_file)
    assert detail["status"] == "active"
    assert any("没有任何成员" in r for r in detail["pending_reasons"])


# --------------------------------------------------------------------------- #
# 向后兼容
# --------------------------------------------------------------------------- #
def test_legacy_plan_with_only_task_ids_is_untouched(plans_file):
    """旧计划：快照里有一堆系列卡，也不能被它们影响（只看 task_ids）。"""
    plan = ps.create_plan("OLD", "老计划", task_ids=["T-0590"], path=plans_file)
    raw = json.loads(plans_file.read_text(encoding="utf-8"))
    assert "series" not in raw["plans"][0], "没挂系列时不该凭空写 series 键"

    cards = _by_id(_cards(states={"T-0590": "submitted"}))
    progress = ps.sync_progress(cards, path=plans_file)
    detail = ps.get_plan(plan["id"], cards, path=plans_file)
    assert detail["status"] == "active"
    assert progress[plan["id"]] == {"total": 1, "done": 0, "rate": 0.0,
                                    "missing": [], "known": 1}
    assert detail["pending_reasons"] == ["T-0590 仍在 submitted"]


def test_legacy_plan_still_auto_completes(plans_file):
    plan = ps.create_plan("OLD", "老计划", task_ids=["T-0001"], path=plans_file)
    ps.sync_progress({"T-0001": {"state": "done"}}, path=plans_file)
    detail = ps.get_plan(plan["id"], {"T-0001": {"state": "done"}}, path=plans_file)
    assert detail["status"] == "completed"
    assert detail["auto_complete_audit"]["auto"] == "task_ids"


# --------------------------------------------------------------------------- #
# 留言指令 / 展开
# --------------------------------------------------------------------------- #
def test_create_with_only_series_expands_and_reports(plans_file):
    out = ps.run_command(
        "@command:plan create 前缀=CI 标题=12月CI清零 系列=%s 收尾核验=on" % SERIES,
        WORKER, _by_id(_cards()), path=plans_file)
    assert out["ok"], out
    assert out["plan"]["task_ids"] == [], "只给系列时不该把成员抄进 task_ids"
    assert out["plan"]["series"] == [SERIES]
    assert out["expansion"]["effective"] == 8
    assert out["expansion"]["from_series"] == 8


def test_link_series_command_is_idempotent(plans_file):
    plan = ps.create_plan("CI", "清零", created_by="alice", path=plans_file)
    cards = _by_id(_cards())
    first = ps.run_command("@command:plan link %s 系列=%s" % (plan["id"], SERIES),
                           WORKER, cards, path=plans_file)
    assert first["ok"] and first["plan"]["series"] == [SERIES]
    assert first["expansion"]["effective"] == 8
    second = ps.run_command("@command:plan link %s 系列=%s" % (plan["id"], SERIES),
                            WORKER, cards, path=plans_file)
    assert second["ok"] and second["plan"]["series"] == [SERIES], "重复挂不产生重复项"


def test_bad_series_name_is_rejected(plans_file):
    plan = ps.create_plan("CI", "清零", path=plans_file)
    out = ps.run_command("@command:plan link %s 系列=Light CI" % plan["id"],
                         WORKER, {}, path=plans_file)
    assert out["ok"] is False and "系列名" in out["error"]


# --------------------------------------------------------------------------- #
# HTTP：/api/plans 与 /api/series
# --------------------------------------------------------------------------- #
def test_api_plans_exposes_briefs_and_pending(tmp_path, plans_file):
    plan = ps.create_plan("CI", "清零", series=[SERIES], require_series_verify=True,
                          created_by="alice", path=plans_file)
    rows = _cards(states={"T-0597": "submitted"})
    base, shutdown = _serve(_status(tmp_path, rows), write_auth="off")
    try:
        import urllib.request
        with urllib.request.urlopen(base + "/api/plans", timeout=10) as r:
            body = json.loads(r.read().decode("utf-8"))
    finally:
        shutdown()
    item = body["plans"][0]
    assert item["id"] == plan["id"] and item["status"] == "active"
    assert item["progress"]["total"] == 8
    assert item["progress"]["from_series"] == 8
    assert item["pending_reasons"] and any("T-0597" in x for x in item["pending_reasons"])
    assert item["series_briefs"][0]["name"] == SERIES
    assert "T-0597" in item["series_briefs"][0]["text"]
    assert item["series_briefs"][0]["verify_total"] == 1


def test_api_auto_complete_audit_carries_series_and_snapshot(tmp_path, plans_file, audit):
    ps.create_plan("CI", "清零", series=[SERIES], require_series_verify=True,
                   created_by="alice", path=plans_file)
    base, shutdown = _serve(_status(tmp_path, _cards()), write_auth="off")
    try:
        import urllib.request
        with urllib.request.urlopen(base + "/api/plans", timeout=10) as r:
            r.read()
    finally:
        shutdown()
    rows = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines()]
    auto = [r for r in rows if r.get("action") == "plan.auto-complete"]
    assert auto and auto[0]["ok"] and auto[0]["agent"] == "rule"
    assert auto[0]["auto"] == "series:" + SERIES
    assert len(auto[0]["snapshot"]) == 8


def test_api_series_marks_complete_series_archivable(tmp_path, plans_file):
    rows = _cards()
    base, shutdown = _serve(_status(tmp_path, rows), write_auth="off")
    try:
        import urllib.request
        with urllib.request.urlopen(base + "/api/series", timeout=10) as r:
            body = json.loads(r.read().decode("utf-8"))
        item = body["series"][0]
        assert item["complete"] is True
        assert item["can_archive"] is True and item["plan_ids"] == []

        plan = ps.create_plan("SER", SERIES, series=[SERIES], created_by="alice",
                              path=plans_file)
        with urllib.request.urlopen(base + "/api/series", timeout=10) as r:
            body2 = json.loads(r.read().decode("utf-8"))
    finally:
        shutdown()
    item2 = body2["series"][0]
    assert item2["plan_ids"] == [plan["id"]]
    assert item2["can_archive"] is False


def test_api_link_creates_same_semantics_as_command(tmp_path, plans_file):
    plan = ps.create_plan("CI", "清零", created_by="alice", path=plans_file)
    base, shutdown = _serve(_status(tmp_path, _cards()), write_auth="off")
    try:
        from test_dashboard_auth import _post
        code, body, _headers = _post(base, "/api/plans",
                                     {"action": "link", "plan_id": plan["id"],
                                      "series": [SERIES]})
    finally:
        shutdown()
    assert code == 200 and body["ok"], (code, body)
    assert body["plan"]["series"] == [SERIES]
    assert body["expansion"]["effective"] == 8
    assert ps.get_plan(plan["id"], {}, path=plans_file)["series"] == [SERIES]
