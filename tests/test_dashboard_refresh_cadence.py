"""看板刷新节拍自适应（T-0736）。

背景（2026-12-09 实测）：协调仓 586 张热卡时 `hive status --json` 单次 193s，
而 `refresh_loop` 固定 `sleep(max(5, interval))`（默认 30s）—— 一轮 140s
却只歇 30s，循环永远在跑、快照永远落后两三分钟，人看到的就是「刷新很慢」。

这组用例钉三件事：
* `next_sleep` 至少等 interval、也至少等本轮实际耗时；
* 心跳文件写出/读回 `last_duration_s` / `busy`（旧格式纯文本要安全降级）；
* `refresh_loop` 真的用上了耗时（睡眠秒数 = 本轮 duration），且开跑前标 busy。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))

import serve  # noqa: E402


# ---- 纯函数：下一拍 ---------------------------------------------------- #

def test_next_sleep_at_least_duration():
    """一轮 140s、interval 30s → 下一拍必须 ≥140s（不能再 30s 空转）。"""
    assert serve.next_sleep(30, 140.0) >= 140.0
    assert serve.next_sleep(30, 140.0) == 140.0


def test_next_sleep_at_least_interval():
    """一轮很快（2s）时仍按 interval 排，不能把节拍压成 2s。"""
    assert serve.next_sleep(30, 2.0) == 30.0


def test_next_sleep_floor_and_dirty_values():
    assert serve.next_sleep(0, 0) == 5.0            # 下限 5s，别把 CPU 打满
    assert serve.next_sleep("bad", None) == 30.0    # 脏配置退回默认 30s
    assert serve.next_sleep(30, "bad") == 30.0


# ---- 心跳文件 ---------------------------------------------------------- #

def test_heartbeat_roundtrip(tmp_path):
    status = tmp_path / "status.json"
    serve.touch_refresh_stamp(status, duration_s=138.4, busy=False, ok=True)
    hb = serve.read_refresh_heartbeat(status)
    assert hb["last_duration_s"] == pytest.approx(138.4)
    assert hb["busy"] is False
    assert hb["ok"] is True
    # 心跳文件仍落在 status.json.tmp.refresh（命中已有 .gitignore 规则）
    assert serve.refresh_stamp_path(status).name == "status.json.tmp.refresh"


def test_heartbeat_busy_flag(tmp_path):
    status = tmp_path / "status.json"
    serve.touch_refresh_stamp(status, busy=True)
    assert serve.read_refresh_heartbeat(status)["busy"] is True


def test_heartbeat_missing_or_legacy_degrades(tmp_path):
    """缺文件 / 旧格式（纯 ISO 文本）都必须返回 {}，不能抛。"""
    status = tmp_path / "status.json"
    assert serve.read_refresh_heartbeat(status) == {}
    serve.refresh_stamp_path(status).write_text("2026-12-09T12:00:00+08:00",
                                                encoding="utf-8")
    assert serve.read_refresh_heartbeat(status) == {}


def test_snapshot_age_uses_status_mtime(tmp_path):
    status = tmp_path / "status.json"
    status.write_text("[]", encoding="utf-8")
    import os
    mtime = os.stat(status).st_mtime
    assert serve.snapshot_age_s(status, now=mtime + 12.0) == pytest.approx(12.0)
    assert serve.snapshot_age_s(tmp_path / "nope.json") is None


# ---- refresh_loop 真的用上了耗时 --------------------------------------- #

class _StopLoop(Exception):
    pass


def _fake_proc():
    class _P:
        returncode = 0
        stdout = json.dumps([{"id": "T-0001", "state": "ready"}])
        stderr = ""
    return _P()


def test_refresh_loop_marks_busy_then_sleeps_duration(tmp_path, monkeypatch):
    status = tmp_path / "status.json"
    status.write_text("[]", encoding="utf-8")

    seen = {"busy_during_run": None, "sleep": None}
    clock = {"t": 1000.0}
    monkeypatch.setattr(serve.time, "time", lambda: clock["t"])

    def fake_run(argv, **kwargs):
        # 跑的时候心跳必须已经是 busy=1（面板据此放宽轮询）
        seen["busy_during_run"] = serve.read_refresh_heartbeat(status)["busy"]
        clock["t"] += 140.0        # 一轮 140s（586 卡实测量级）
        return _fake_proc()

    def fake_sleep(seconds):
        seen["sleep"] = seconds
        raise _StopLoop()

    monkeypatch.setattr(serve.subprocess, "run", fake_run)
    monkeypatch.setattr(serve.time, "sleep", fake_sleep)

    with pytest.raises(_StopLoop):
        serve.refresh_loop(status, 30)

    assert seen["busy_during_run"] is True
    assert seen["sleep"] == 140.0, "下一拍必须按本轮耗时排，不能固定 30s"

    hb = serve.read_refresh_heartbeat(status)
    assert hb["last_duration_s"] == pytest.approx(140.0)
    assert hb["busy"] is False
    assert hb["ok"] is True


def test_refresh_loop_failure_keeps_previous_snapshot(tmp_path, monkeypatch, capsys):
    status = tmp_path / "status.json"
    status.write_text('[{"id": "T-OLD"}]', encoding="utf-8")

    class _Bad:
        returncode = 1
        stdout = ""
        stderr = "boom"

    def fake_run(argv, **kwargs):
        return _Bad()

    def fake_sleep(seconds):
        raise _StopLoop()

    monkeypatch.setattr(serve.subprocess, "run", fake_run)
    monkeypatch.setattr(serve.time, "sleep", fake_sleep)

    with pytest.raises(_StopLoop):
        serve.refresh_loop(status, 30)

    assert json.loads(status.read_text(encoding="utf-8"))[0]["id"] == "T-OLD"
    assert serve.read_refresh_heartbeat(status)["ok"] is False
    assert "刷新失败" in capsys.readouterr().err
