"""看板项目组视图（T-0605）：服务端过滤、组维度统计、组选择器数据源。

分三层测：
* 服务端过滤段 —— 起真实 serve.build_handler（临时端口），造 3 张卡分属
  default / stream-workbench，验证 ?project= / ?all=1 / 不带参数三条路径，
  以及「非法项目名返回空集 + 空态标记，不回退全量」；
* /api/projects 段 —— 计数与磁盘上的卡文件一致、本机项目带 local 标记、
  成员数 / 在跑数来自快照；
* 计划联动段 —— /api/plans 同样尊重当前项目选择。

红线断言：?all=1 的输出与升级前逐字段一致（行对象深比较 + 不额外加项目响应头）。
"""
from __future__ import annotations

import json
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DASH = ROOT / "dashboard"
sys.path.insert(0, str(DASH))

import serve  # noqa: E402

DEFAULT_TID = "T-0101"
STREAM_TIDS = ("T-0102", "T-0103")


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #
CARD_TMPL = """---
id: {tid}
title: {title}
repo: hive
base: main
state: {state}
owner: null
agent: null
priority: P2
paths:
  - dashboard/serve.py
verify:
  - python -m pytest -q tests/test_dashboard_projects.py
---

# {title}

夹具卡：只关心项目归属，不参与真实派发。
"""


def _write_card(path: Path, tid: str, title: str, state: str = "ready") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(CARD_TMPL.format(tid=tid, title=title, state=state),
                    encoding="utf-8")


def _row(tid: str, **kw) -> dict:
    row = {
        "id": tid,
        "state": "ready",
        "stage": "pending",
        "title": tid + " 的标题",
        "owner": "",
        "claim_agent": "",
        "dispatched_to": "",
        "result_status": "",
        "result": "",
        "finished_at": "",
    }
    row.update(kw)
    return row


class Board:
    """一份临时看板：临时 tasks/ + agents/ + status 快照 + 真 serve 实例。"""

    def __init__(self, tmp_path: Path, rows: list[dict]):
        self.tmp = tmp_path
        self.tasks = tmp_path / "tasks"
        self.agents = tmp_path / "agents"
        self.agents.mkdir(parents=True, exist_ok=True)
        self.tasks.mkdir(parents=True, exist_ok=True)
        self.rows = rows
        self.status_path = tmp_path / "status.json"
        self.status_path.write_text(
            json.dumps({"tasks": rows, "sync_health": {"lsdb_seq": 7}},
                       ensure_ascii=False),
            encoding="utf-8")
        self.base = None
        self._shutdown = None

    def set_agents(self, mapping: dict[str, list[str] | None]) -> None:
        """重写 agents/*.json；mapping 为 {agent 名: projects}。"""
        for old in self.agents.glob("*.json"):
            old.unlink()
        for name, projects in mapping.items():
            cfg = {"name": name, "host": "win10"}
            if projects is not None:
                cfg["projects"] = projects
            (self.agents / ("%s.json" % name)).write_text(
                json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

    def start(self):
        handler = serve.build_handler(str(self.status_path), write_auth="off")
        srv = serve.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % srv.server_address[1]
        self._shutdown = srv.shutdown
        return self

    def stop(self):
        if self._shutdown:
            self._shutdown()

    def get(self, path: str):
        try:
            with urllib.request.urlopen(self.base + path, timeout=20) as r:
                return r.status, json.loads(r.read().decode("utf-8") or "{}"), dict(r.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8") or "{}"), dict(exc.headers)


@pytest.fixture()
def board(tmp_path, monkeypatch):
    """3 张卡：1 张 default + 2 张 stream-workbench；本机 agent 只加入 default。"""
    rows = [
        _row(DEFAULT_TID),
        _row(STREAM_TIDS[0], state="running", stage="running",
             claim_agent="alice", owner="alice"),
        _row(STREAM_TIDS[1], state="done", stage="done", result_status="done",
             finished_at="2026-12-02T10:00:00+08:00"),
    ]
    b = Board(tmp_path, rows)
    _write_card(b.tasks / ("%s.md" % DEFAULT_TID), DEFAULT_TID, "默认组卡")
    for tid in STREAM_TIDS:
        _write_card(b.tasks / "stream-workbench" / ("%s.md" % tid), tid, "流工作台卡")
    b.set_agents({"doubao-win": ["default"]})

    monkeypatch.setattr(serve, "TASKS_DIR", b.tasks)
    monkeypatch.setattr(serve, "AGENTS_DIR", b.agents)
    # 不碰本机真集群 / 真直推文件：这两条合并通道会让快照行被现场数据改写
    monkeypatch.setattr(serve, "load_pushed", lambda: {})
    monkeypatch.setattr(serve, "load_cluster_state", lambda: ({}, False))
    monkeypatch.setenv("HIVE_CLUSTER_PORT", "9")
    serve._PROJECT_INDEX_CACHE.update({"key": None, "at": 0.0, "index": {}})
    b.start()
    try:
        yield b
    finally:
        b.stop()


# --------------------------------------------------------------------------- #
# 服务端过滤
# --------------------------------------------------------------------------- #
def test_selected_project_only_returns_its_cards(board):
    code, body, headers = board.get("/api/status?project=stream-workbench")
    assert code == 200
    ids = [r["id"] for r in body["tasks"]]
    assert ids == list(STREAM_TIDS), ids
    assert headers.get("X-Hive-Project-Mode") == "selected"
    assert headers.get("X-Hive-Projects") == "stream-workbench"
    assert "X-Hive-Project-Empty" not in headers
    # 每张卡的字段与快照完全一致（只是集合变小）
    by_id = {r["id"]: r for r in board.rows}
    for row in body["tasks"]:
        assert row == by_id[row["id"]]


def test_multi_project_query_returns_union(board):
    code, body, _ = board.get("/api/status?project=default&project=stream-workbench")
    assert code == 200
    assert {r["id"] for r in body["tasks"]} == {DEFAULT_TID, *STREAM_TIDS}


def test_all_view_matches_snapshot_field_by_field(board):
    code, body, headers = board.get("/api/status?all=1")
    assert code == 200
    assert body["tasks"] == board.rows          # 逐字段一致，顺序也一致
    assert headers.get("X-Hive-Project-Mode") is None
    assert headers.get("X-Hive-Projects") is None
    assert headers.get("X-Hive-Project-Empty") is None


def test_default_view_follows_local_agent_projects(board):
    # 只有 default → 只返回默认组那张
    code, body, headers = board.get("/api/status")
    assert code == 200
    assert [r["id"] for r in body["tasks"]] == [DEFAULT_TID]
    assert headers.get("X-Hive-Project-Mode") == "local"

    # 再登记一台加入 stream-workbench 的 agent → 并集扩大
    board.set_agents({"doubao-win": ["default"], "workbuddy": ["stream-workbench"]})
    code, body, _ = board.get("/api/status")
    assert code == 200
    assert {r["id"] for r in body["tasks"]} == {DEFAULT_TID, *STREAM_TIDS}


def test_no_agent_falls_back_to_default(tmp_path, monkeypatch):
    b = Board(tmp_path, [_row(DEFAULT_TID), _row(STREAM_TIDS[0])])
    _write_card(b.tasks / ("%s.md" % DEFAULT_TID), DEFAULT_TID, "默认组卡")
    _write_card(b.tasks / "stream-workbench" / ("%s.md" % STREAM_TIDS[0]),
                STREAM_TIDS[0], "流工作台卡")
    monkeypatch.setattr(serve, "TASKS_DIR", b.tasks)
    monkeypatch.setattr(serve, "AGENTS_DIR", b.agents)
    monkeypatch.setattr(serve, "load_pushed", lambda: {})
    monkeypatch.setattr(serve, "load_cluster_state", lambda: ({}, False))
    serve._PROJECT_INDEX_CACHE.update({"key": None, "at": 0.0, "index": {}})
    b.start()
    try:
        assert serve.local_agent_projects() == [serve.DEFAULT_PROJECT]
        code, body, _ = b.get("/api/status")
        assert code == 200
        assert [r["id"] for r in body["tasks"]] == [DEFAULT_TID]
    finally:
        b.stop()


def test_unknown_project_empty_with_marker_no_fallback(board):
    code, body, headers = board.get("/api/status?project=ghost-project")
    assert code == 200
    assert body["tasks"] == []
    assert headers.get("X-Hive-Project-Empty") == "1"
    assert headers.get("X-Hive-Project-Mode") == "selected"


def test_invalid_project_name_is_empty_not_full(board):
    code, body, headers = board.get("/api/status?project=Bad_Name")
    assert code == 200
    assert body["tasks"] == []
    assert headers.get("X-Hive-Project-Empty") == "1"


def test_wildcard_is_full_view(board):
    code, body, headers = board.get("/api/status?project=*")
    assert code == 200
    assert body["tasks"] == board.rows
    assert headers.get("X-Hive-Project-Mode") is None


def test_filtered_view_never_answers_unchanged(board):
    """过滤视图不能吃全量视图的增量游标，否则页面会停在上一组卡上。"""
    code, _, headers = board.get("/api/status?all=1")
    assert code == 200
    cursor = headers.get("X-Hive-LSDB-Seq")
    assert cursor
    code, body, _ = board.get("/api/status?project=stream-workbench&since=%s" % cursor)
    assert code == 200
    assert body.get("unchanged") is not True
    assert [r["id"] for r in body["tasks"]] == list(STREAM_TIDS)


def test_all_view_still_supports_incremental(board):
    _, _, headers = board.get("/api/status?all=1")
    cursor = headers.get("X-Hive-LSDB-Seq")
    code, body, _ = board.get("/api/status?all=1&since=%s" % cursor)
    assert code == 200
    assert body.get("unchanged") is True


def test_filtered_view_has_its_own_stable_cursor(board):
    """过滤视图有自己的游标：同一集合可增量，换集合必须回全量。"""
    _, _, headers = board.get("/api/status?project=stream-workbench")
    cursor = headers.get("X-Hive-LSDB-Seq")
    assert cursor
    code, body, headers2 = board.get(
        "/api/status?project=stream-workbench&since=%s" % cursor)
    assert code == 200
    assert body.get("unchanged") is True
    assert headers2.get("X-Hive-LSDB-Seq") == cursor

    _, _, other = board.get("/api/status?project=default")
    assert other.get("X-Hive-LSDB-Seq") != cursor
    code, body, _ = board.get("/api/status?project=default&since=%s" % cursor)
    assert body.get("unchanged") is not True
    assert [r["id"] for r in body["tasks"]] == [DEFAULT_TID]


def test_array_form_snapshot_keeps_array_shape(tmp_path, monkeypatch):
    """裸数组快照：过滤后仍是数组（旧契约），元信息只走响应头。"""
    rows = [_row(DEFAULT_TID), _row(STREAM_TIDS[0])]
    b = Board(tmp_path, rows)
    b.status_path.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    _write_card(b.tasks / ("%s.md" % DEFAULT_TID), DEFAULT_TID, "默认组卡")
    _write_card(b.tasks / "stream-workbench" / ("%s.md" % STREAM_TIDS[0]),
                STREAM_TIDS[0], "流工作台卡")
    b.set_agents({"doubao-win": ["default"]})
    monkeypatch.setattr(serve, "TASKS_DIR", b.tasks)
    monkeypatch.setattr(serve, "AGENTS_DIR", b.agents)
    monkeypatch.setattr(serve, "load_pushed", lambda: {})
    monkeypatch.setattr(serve, "load_cluster_state", lambda: ({}, False))
    serve._PROJECT_INDEX_CACHE.update({"key": None, "at": 0.0, "index": {}})
    b.start()
    try:
        code, body, headers = b.get("/api/status?project=stream-workbench")
        assert code == 200
        assert isinstance(body, list)
        assert [r["id"] for r in body] == [STREAM_TIDS[0]]
        assert headers.get("X-Hive-Projects") == "stream-workbench"
    finally:
        b.stop()


# --------------------------------------------------------------------------- #
# /api/projects
# --------------------------------------------------------------------------- #
def test_projects_endpoint_counts_and_local_flag(board):
    board.set_agents({"doubao-win": ["default", "infra"]})
    code, body, _ = board.get("/api/projects")
    assert code == 200 and body["ok"] is True
    by_name = {p["name"]: p for p in body["projects"]}

    assert set(by_name) == {"default", "stream-workbench", "infra"}
    assert by_name["default"]["count"] == 1
    assert by_name["stream-workbench"]["count"] == 2
    assert by_name["infra"]["count"] == 0
    assert body["total"] == 3

    assert by_name["default"]["local"] is True
    assert by_name["infra"]["local"] is True
    assert by_name["stream-workbench"]["local"] is False
    # 本机项目置顶
    assert [p["name"] for p in body["projects"]][:2] == ["default", "infra"]

    # 成员数 / 在跑数来自快照
    assert by_name["stream-workbench"]["members"] == 1
    assert by_name["stream-workbench"]["running"] == 1
    assert by_name["default"]["running"] == 0


def test_projects_counts_match_card_files(board):
    _, body, _ = board.get("/api/projects")
    on_disk = len(list(board.tasks.glob("*.md"))) + len(
        list((board.tasks / "stream-workbench").glob("*.md")))
    assert sum(p["count"] for p in body["projects"]) == on_disk


# --------------------------------------------------------------------------- #
# 计划联动
# --------------------------------------------------------------------------- #
def test_plans_respect_project_selection(board, tmp_path, monkeypatch):
    plans_file = tmp_path / "plans.json"
    monkeypatch.setenv("HIVE_PLANS_FILE", str(plans_file))
    import plan_store as ps

    ps.create_plan("DEF", "默认组计划", task_ids=[DEFAULT_TID],
                   created_by="alice", path=plans_file)
    ps.create_plan("STR", "流工作台计划", task_ids=[STREAM_TIDS[0]],
                   created_by="alice", path=plans_file)
    ps.create_plan("NUL", "还没挂任务的计划", task_ids=[],
                   created_by="alice", path=plans_file)

    code, body, _ = board.get("/api/plans?project=stream-workbench")
    assert code == 200
    prefixes = {p["prefix"] for p in body["plans"]}
    assert prefixes == {"STR", "NUL"}          # 默认组计划被过滤掉

    code, body, _ = board.get("/api/plans?all=1")
    assert code == 200
    assert {p["prefix"] for p in body["plans"]} == {"DEF", "STR", "NUL"}

    code, body, _ = board.get("/api/plans")
    assert code == 200
    assert {p["prefix"] for p in body["plans"]} == {"DEF", "NUL"}   # 本机=default
