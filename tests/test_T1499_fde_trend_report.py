"""T-1499 判据：scripts/fde_trend_report.py（环比表 + done 下降阈值告警）。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "fde_trend_report.py"

ROW1 = {"at": "2026-12-20T09:00:00+08:00", "group": "g1", "cards_total": 10,
        "done": 5, "running": 2, "blocked": 1, "demo_covered_done": 3,
        "demo_coverage": 0.6, "avg_done_seconds": 100}
ROW2 = {"at": "2026-12-27T09:00:00+08:00", "group": "g1", "cards_total": 10,
        "done": 2, "running": 6, "blocked": 1, "demo_covered_done": 1,
        "demo_coverage": 0.5, "avg_done_seconds": 130}
ROW_OTHER = {"at": "2026-12-27T10:00:00+08:00", "group": "g2", "cards_total": 3,
             "done": 9, "running": 0, "blocked": 0, "demo_covered_done": 9,
             "demo_coverage": 1.0, "avg_done_seconds": 50}


def _write_ledger(path: Path, rows: list) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(("\n".join(json.dumps(r, ensure_ascii=False)
                                for r in rows) + "\n").encode("utf-8"))
    return path


def _run(ledger: Path, *args):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--ledger", str(ledger), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env)


def test_two_periods_deltas_and_no_alert_by_default(tmp_path):
    ledger = _write_ledger(tmp_path / "ledger.jsonl", [ROW1, ROW2])
    p = _run(ledger, "--json", "--last", "2")
    assert p.returncode == 0, p.stdout + p.stderr
    d = json.loads(p.stdout)
    assert d["schema"] == "fde.trend.report/v1"
    assert d["group"] is None and d["alerts"] == []
    assert len(d["points"]) == 2
    p1, p2 = d["points"]
    assert p1["done"] == 5 and p1["done_delta"] is None
    assert p2["done"] == 2 and p2["done_delta"] == -3
    assert abs(p2["demo_coverage_delta"] - (-0.1)) < 1e-9
    assert p2["avg_done_seconds_delta"] == 30
    assert p2["blocked_delta"] == 0

    md = _run(ledger, "--last", "2")
    assert md.returncode == 0
    assert "| 期次 |" in md.stdout and "Δdone" in md.stdout
    assert "（无告警）" in md.stdout


def test_warn_done_drop_triggers_alert(tmp_path):
    ledger = _write_ledger(tmp_path / "ledger.jsonl", [ROW1, ROW2])
    # 下降 3，阈值 2 → 告警
    p = _run(ledger, "--json", "--warn-done-drop", "2")
    assert p.returncode == 0, p.stdout + p.stderr
    d = json.loads(p.stdout)
    assert len(d["alerts"]) == 1
    a = d["alerts"][0]
    assert a["period"] == 2 and a["delta"] == -3
    assert "done" in a["message"] and "阈值" in a["message"]

    md = _run(ledger, "--warn-done-drop", "2")
    assert md.returncode == 0 and "告警" in md.stdout and "⚠" in md.stdout

    # 下降 3，阈值 3 → 未超过不告警
    p2 = _run(ledger, "--json", "--warn-done-drop", "3")
    d2 = json.loads(p2.stdout)
    assert d2["alerts"] == []


def test_group_filter(tmp_path):
    ledger = _write_ledger(tmp_path / "ledger.jsonl", [ROW1, ROW2, ROW_OTHER])
    p = _run(ledger, "--group", "g2", "--json")
    d = json.loads(p.stdout)
    assert d["group"] == "g2"
    assert all(x["group"] == "g2" for x in d["points"])
    assert len(d["points"]) == 1 and d["alerts"] == []


def test_empty_or_missing_ledger_is_empty_state(tmp_path):
    empty = _write_ledger(tmp_path / "empty.jsonl", [])
    for ledger in (empty, tmp_path / "nope.jsonl"):
        p = _run(ledger, "--json")
        assert p.returncode == 0, p.stdout + p.stderr
        d = json.loads(p.stdout)
        assert d["schema"] == "fde.trend.report/v1"
        assert d["points"] == [] and d["alerts"] == []
        md = _run(ledger)
        assert md.returncode == 0 and "暂无指标记录" in md.stdout


def test_out_file_written(tmp_path):
    ledger = _write_ledger(tmp_path / "ledger.jsonl", [ROW1, ROW2])
    out = tmp_path / "reports" / "trend.json"
    p = _run(ledger, "--json", "--warn-done-drop", "1", "--out", str(out))
    assert p.returncode == 0
    saved = out.read_text(encoding="utf-8")
    assert saved == p.stdout
    d = json.loads(saved)
    assert d["schema"] == "fde.trend.report/v1" and len(d["alerts"]) == 1