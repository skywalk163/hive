"""T-0705：store 写回失败必须有终态、落本地队列、可补写、doctor 能检出分叉。

现场：`hive submit` 打一行「写入 leader store 失败（unavailable），2s 后重试（1/3）」
之后就没有下文；重试成功也没有一句「写进去了」。失败时 Git 侧 done、store 侧
submitted，两边各说各话，只能人肉 `hive result` 反查。

本文件锁住四件事：
1. 成功/失败都给终态文案（含 version 或队列路径）；
2. 失败落本地待同步队列（一卡一条，重放幂等）；
3. `hive store sync` 能补写，写成功才删队列文件；
4. `hive doctor` 把队列积压与 store 缺结果列出来，并给修复命令。
"""

from __future__ import annotations

import json

import pytest

import hive
from hive import (ResultWriteError, StoreCallError, enqueue_store_result,
                  flush_store_queue, queued_store_results, record_store_result,
                  store_queue_dir, store_queue_path, store_result, store_version)


def _boom(*_a, **_kw):
    raise StoreCallError("store result 失败（集群不可用/无主，HTTP None）",
                         kind="unavailable", code="", http=None)


def test_store_result_keeps_retrying_then_raises(monkeypatch):
    calls = {"n": 0}

    def fake_call(action, payload, timeout=3.0):
        calls["n"] += 1
        raise StoreCallError("集群不可用", kind="unavailable")

    monkeypatch.setattr(hive, "store_call", fake_call)
    sleeps: list[float] = []
    with pytest.raises(ResultWriteError) as ei:
        store_result("T-1", "a", "L1", {"status": "done"}, retries=1,
                     sleeps=sleeps)
    assert calls["n"] == 2
    assert sleeps and sleeps[0] >= 0
    assert "已尝试 2 次" in str(ei.value)


def test_store_version_reads_seq():
    assert store_version({"seq": 42}) == "42"
    assert store_version({"task": {"version": 7}}) == "7"
    assert store_version(None) == "?"
    assert store_version({"ok": True}) == "?"


def test_record_store_result_success_has_terminal_message(tmp_path, monkeypatch,
                                                          capsys):
    monkeypatch.setattr(hive, "store_call",
                        lambda *a, **k: {"ok": True, "seq": 128})
    ok, msg = record_store_result(tmp_path, "T-1", "a", "L1", {"status": "done"})
    assert ok is True
    assert "store 写入成功" in msg and "128" in msg
    captured = capsys.readouterr()
    assert "store 写入成功" in (captured.out + captured.err)
    assert queued_store_results(tmp_path) == [], "成功不该落队列"


def test_record_store_result_failure_enqueues(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(hive, "store_call", _boom)
    monkeypatch.setattr(hive, "_result_write_sleep", lambda *_: None)
    ok, msg = record_store_result(tmp_path, "T-1", "a", "L1",
                                  {"status": "done", "task": "T-1"})
    assert ok is False
    assert "已落本地队列" in msg and "hive store sync" in msg
    captured = capsys.readouterr()
    stream = captured.out + captured.err
    assert "store 写入失败" in stream and "store-queue" in stream

    items = queued_store_results(tmp_path)
    assert [i["task"] for i in items] == ["T-1"]
    assert items[0]["result"]["status"] == "done"
    assert items[0]["lease_id"] == "L1"


def test_queue_is_idempotent_per_task(tmp_path):
    p1 = enqueue_store_result(tmp_path, "T-1", "a", "L1", {"status": "done"})
    p2 = enqueue_store_result(tmp_path, "T-1", "a", "L2", {"status": "failed"})
    assert p1 == p2
    items = queued_store_results(tmp_path)
    assert len(items) == 1, "同一张卡只该有一条待同步"
    assert items[0]["lease_id"] == "L2", "后写覆盖前写（排队即最新结果）"


def test_flush_syncs_and_deletes(tmp_path, monkeypatch):
    enqueue_store_result(tmp_path, "T-1", "a", "L1", {"status": "done"})
    enqueue_store_result(tmp_path, "T-2", "b", "L2", {"status": "done"})
    seen: list[str] = []

    def fake_call(action, payload, timeout=3.0):
        seen.append(payload["task"])
        return {"ok": True, "seq": 9}

    monkeypatch.setattr(hive, "store_call", fake_call)
    report = flush_store_queue(tmp_path)
    assert sorted(t for t, _ in report["synced"]) == ["T-1", "T-2"]
    assert sorted(seen) == ["T-1", "T-2"]
    assert queued_store_results(tmp_path) == []


def test_flush_keeps_failed_items(tmp_path, monkeypatch):
    enqueue_store_result(tmp_path, "T-1", "a", "L1", {"status": "done"})
    monkeypatch.setattr(hive, "store_call", _boom)
    monkeypatch.setattr(hive, "_result_write_sleep", lambda *_: None)
    report = flush_store_queue(tmp_path)
    assert report["synced"] == [] and report["failed"]
    items = queued_store_results(tmp_path)
    assert len(items) == 1 and items[0]["attempts"] == 1, "失败要留队列并记一次尝试"


def test_flush_dry_run_does_not_touch(tmp_path, monkeypatch):
    enqueue_store_result(tmp_path, "T-1", "a", "L1", {"status": "done"})
    called = {"n": 0}

    def fake_call(*_a, **_kw):
        called["n"] += 1
        return {"ok": True}

    monkeypatch.setattr(hive, "store_call", fake_call)
    report = flush_store_queue(tmp_path, dry_run=True)
    assert report["kept"] and called["n"] == 0
    assert len(queued_store_results(tmp_path)) == 1


def test_flush_task_filter(tmp_path, monkeypatch):
    enqueue_store_result(tmp_path, "T-1", "a", "L1", {"status": "done"})
    enqueue_store_result(tmp_path, "T-2", "b", "L2", {"status": "done"})
    monkeypatch.setattr(hive, "store_call", lambda *a, **k: {"ok": True, "seq": 1})
    report = flush_store_queue(tmp_path, tasks=["T-2"])
    assert [t for t, _ in report["synced"]] == ["T-2"]
    assert [i["task"] for i in queued_store_results(tmp_path)] == ["T-1"]


def test_queue_dir_layout(tmp_path):
    assert store_queue_dir(tmp_path) == tmp_path / ".hive" / "store-queue"
    assert store_queue_path(tmp_path, "T-9").name == "T-9.json"


def test_broken_queue_file_reported_not_crashing(tmp_path):
    d = store_queue_dir(tmp_path)
    d.mkdir(parents=True)
    (d / "T-3.json").write_text("{不是 json", encoding="utf-8")
    items = queued_store_results(tmp_path)
    assert items and items[0]["task"] == "T-3" and items[0].get("_error")
    report = flush_store_queue(tmp_path)
    assert report["failed"] and "队列文件损坏" in report["failed"][0][1]


def test_doctor_flags_queue_backlog(tmp_path, monkeypatch):
    """doctor 必须把「队列里有结果」喊出来，并给 `hive store sync` 修复命令。"""
    (tmp_path / ".git").mkdir()
    h = hive.Hive(tmp_path)
    enqueue_store_result(tmp_path, "T-1", "a", "L1", {"status": "done"})
    warns: list[str] = []
    errors: list[str] = []
    monkeypatch.setattr(hive, "local_store", lambda: None)
    h._doctor_store_consistency({"T-1": {"state": "done"}}, errors, warns)
    text = "\n".join(warns)
    assert "待同步结果队列" in text and "hive store sync" in text
