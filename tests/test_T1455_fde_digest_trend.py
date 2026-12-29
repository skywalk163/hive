"""T-1455 scripts/fde_digest.py --record / --trend 指标台账与环比趋势判据。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "fde_digest.py"


def _write(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode("utf-8"))
    return p


def _doc(series: str, status: str = "已签字") -> str:
    return (f"# Discovery：{series}\n\n"
            f"> 当前状态：{status}\n"
            f"> 关联任务组：{series}\n"
            f"> 业务负责人签字：张三（负责人）\n")


def _card(tid: str, series: str, state: str, *, demo_ref: str = "") -> str:
    lines = ["---", f"id: {tid}", f"title: 卡 {tid}", "repo: hive",
             f"state: {state}", f"series: {series}",
             f"discovery_ref: discovery/{series}.md#signed",
             "discovery_status: signed", "business_outcome: 业务结果",
             "created: 2026-12-28T10:00:00+08:00"]
    if demo_ref:
        lines.append(f"demo_ref: {demo_ref}")
    lines += ["---", "", f"# 卡 {tid}", ""]
    return "\n".join(lines)


def _fixture(tmp_path: Path):
    root = tmp_path / "coord"
    _write(root, "discovery/g1.md", _doc("g1"))
    _write(root, "discovery/g2.md", _doc("g2"))
    _write(root, "tasks/T-5001.md", _card(
        "T-5001", "g1", "done", demo_ref="https://example.com/demo/5001"))
    _write(root, "tasks/T-5002.md", _card("T-5002", "g1", "ready"))
    _write(root, "tasks/T-5003.md", _card("T-5003", "g1", "ready"))
    _write(root, "tasks/T-5004.md", _card("T-5004", "g2", "ready"))
    _write(root, "results/T-5001.json", json.dumps({"duration_s": 100}))
    return root


def _run(root: Path, ledger: Path, *args):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1",
           "HIVE_FDE_METRICS_LEDGER": str(ledger)}
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--dir", str(root), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env)


def test_record_twice_trend_two_points_and_deltas(tmp_path):
    root = _fixture(tmp_path)
    ledger = tmp_path / "ledger" / "fde_metrics.jsonl"
    assert not ledger.exists()

    # 第 1 次记录（聚合全部组）
    p1 = _run(root, ledger, "--metrics", "--record", "--json")
    assert p1.returncode == 0, p1.stdout + p1.stderr
    row1 = json.loads(p1.stdout)
    assert set(row1) == {
        "at", "group", "cards_total", "done", "running", "blocked",
        "demo_covered_done", "demo_coverage", "avg_done_seconds"}
    assert row1["group"] == ""
    assert row1["cards_total"] == 4
    assert row1["done"] == 1 and row1["running"] == 0 and row1["blocked"] == 0
    assert row1["demo_covered_done"] == 1 and row1["demo_coverage"] == 1.0
    assert row1["avg_done_seconds"] == 100.0
    assert ledger.is_file()

    # 改变卡状态/新增卡/补结果
    _write(root, "tasks/T-5002.md", _card("T-5002", "g1", "blocked"))
    _write(root, "tasks/T-5003.md", _card("T-5003", "g1", "done"))
    _write(root, "tasks/T-5005.md", _card("T-5005", "g1", "running"))
    _write(root, "results/T-5003.json", json.dumps({"duration_s": 80}))

    p2 = _run(root, ledger, "--metrics", "--record", "--json")
    assert p2.returncode == 0, p2.stdout + p2.stderr
    row2 = json.loads(p2.stdout)
    assert row2["cards_total"] == 5
    assert row2["done"] == 2 and row2["running"] == 1 and row2["blocked"] == 1
    assert row2["demo_covered_done"] == 1 and row2["demo_coverage"] == 0.5
    assert row2["avg_done_seconds"] == 90.0

    lines = ledger.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0]) == row1 and json.loads(lines[1]) == row2

    # trend --json：2 点 + delta
    t = _run(root, ledger, "--trend", "--json")
    assert t.returncode == 0, t.stdout + t.stderr
    trend = json.loads(t.stdout)
    assert trend["schema"] == "fde.trend/v1"
    assert trend["group"] is None
    pts = trend["points"]
    assert len(pts) == 2
    assert pts[0]["at"] == row1["at"] and pts[0]["group"] == ""
    for k in ("done_delta", "blocked_delta",
              "avg_done_seconds_delta", "demo_coverage_delta"):
        assert pts[0][k] is None
    assert pts[1]["done_delta"] == 1
    assert pts[1]["blocked_delta"] == 1
    assert pts[1]["avg_done_seconds_delta"] == -10.0
    assert pts[1]["demo_coverage_delta"] == -0.5
    # 点里保留原记录字段
    assert pts[1]["cards_total"] == 5 and pts[1]["done"] == 2
    assert pts[1]["demo_coverage"] == 0.5 and pts[1]["avg_done_seconds"] == 90.0

    # --last 1：只取最近一条，首条 delta 为 null
    t1 = _run(root, ledger, "--trend", "--last", "1", "--json")
    assert t1.returncode == 0
    pts1 = json.loads(t1.stdout)["points"]
    assert len(pts1) == 1 and pts1[0]["at"] == row2["at"]
    for k in ("done_delta", "blocked_delta",
              "avg_done_seconds_delta", "demo_coverage_delta"):
        assert pts1[0][k] is None

    # --last 3（超过条数）仍 2 点
    t3 = _run(root, ledger, "--trend", "--last", "3", "--json")
    assert len(json.loads(t3.stdout)["points"]) == 2

    # 缺省 Markdown 表格
    tm = _run(root, ledger, "--trend")
    assert tm.returncode == 0, tm.stdout + tm.stderr
    assert "# FDE 指标趋势" in tm.stdout
    assert "done_delta" in tm.stdout and "avg_done_seconds_delta" in tm.stdout
    assert "-10.0" in tm.stdout and "-0.5" in tm.stdout

    # --last 负数报错
    bad = _run(root, ledger, "--trend", "--last", "-1")
    assert bad.returncode == 2
    # --record 单独使用报错
    rec = _run(root, ledger, "--record")
    assert rec.returncode == 2 and "--metrics" in (rec.stdout + rec.stderr)


def test_trend_group_filter_and_last(tmp_path):
    root = _fixture(tmp_path)
    ledger = tmp_path / "ledger.jsonl"

    # g1 两次记录（第二次 T-5002 → blocked）
    p = _run(root, ledger, "--metrics", "--record", "--group", "g1")
    assert p.returncode == 0, p.stdout + p.stderr
    r1 = json.loads(p.stdout)
    assert r1["group"] == "g1" and r1["cards_total"] == 3
    assert r1["done"] == 1 and r1["blocked"] == 0
    assert r1["demo_coverage"] == 1.0 and r1["avg_done_seconds"] == 100.0

    _write(root, "tasks/T-5002.md", _card("T-5002", "g1", "blocked"))
    p2 = _run(root, ledger, "--metrics", "--record", "--group", "g1", "--json")
    r2 = json.loads(p2.stdout)
    assert r2["group"] == "g1" and r2["cards_total"] == 3
    assert r2["done"] == 1 and r2["blocked"] == 1
    assert r2["demo_coverage"] == 1.0 and r2["avg_done_seconds"] == 100.0

    # g2 一次记录
    p3 = _run(root, ledger, "--metrics", "--record", "--group", "g2")
    assert p3.returncode == 0, p3.stdout + p3.stderr
    r3 = json.loads(p3.stdout)
    assert r3["group"] == "g2" and r3["cards_total"] == 1 and r3["done"] == 0
    assert r3["demo_coverage"] is None and r3["avg_done_seconds"] is None

    # --group g1 只看到 2 条 g1，point2 的 delta 基于 g1 上一条
    tg1 = _run(root, ledger, "--trend", "--group", "g1", "--json")
    assert tg1.returncode == 0
    d1 = json.loads(tg1.stdout)
    assert d1["group"] == "g1"
    assert [x["group"] for x in d1["points"]] == ["g1", "g1"]
    assert d1["points"][0]["done_delta"] is None
    assert d1["points"][1]["done_delta"] == 0
    assert d1["points"][1]["blocked_delta"] == 1
    assert d1["points"][1]["avg_done_seconds_delta"] == 0.0
    assert d1["points"][1]["demo_coverage_delta"] == 0.0
    assert d1["points"][1]["at"] == r2["at"]

    # --group g2 单点，delta null
    tg2 = _run(root, ledger, "--trend", "--group", "g2", "--json")
    d2 = json.loads(tg2.stdout)
    assert d2["group"] == "g2" and len(d2["points"]) == 1
    assert d2["points"][0]["group"] == "g2"
    assert d2["points"][0]["done_delta"] is None
    assert d2["points"][0]["demo_coverage"] is None

    # 不带 --group：全部 3 条
    tall = json.loads(_run(root, ledger, "--trend", "--json").stdout)
    assert len(tall["points"]) == 3
    assert tall["group"] is None

    # --group g1 --last 1：窗口内首条 delta null
    tl = json.loads(_run(root, ledger, "--trend", "--group", "g1",
                         "--last", "1", "--json").stdout)
    assert len(tl["points"]) == 1
    assert tl["points"][0]["at"] == r2["at"]
    assert tl["points"][0]["blocked_delta"] is None

    # 没有任何记录的组 → 空 points
    te = json.loads(_run(root, ledger, "--trend", "--group", "empty-g",
                         "--json").stdout)
    assert te["points"] == [] and te["group"] == "empty-g"


def test_empty_ledger_and_bad_lines(tmp_path):
    root = _fixture(tmp_path)
    missing = tmp_path / "no-such-dir" / "ledger.jsonl"
    t = _run(root, missing, "--trend", "--json")
    assert t.returncode == 0, t.stdout + t.stderr
    assert json.loads(t.stdout) == {
        "schema": "fde.trend/v1", "group": None, "points": []}
    tg = _run(root, missing, "--trend", "--group", "g1", "--json")
    assert tg.returncode == 0
    assert json.loads(tg.stdout) == {
        "schema": "fde.trend/v1", "group": "g1", "points": []}
    tm = _run(root, missing, "--trend")
    assert tm.returncode == 0 and "暂无指标记录" in tm.stdout
    # 空台账不造文件
    assert not missing.exists()

    # 坏行跳过（坏 JSON / 非对象），有效行照常计算
    ledger = tmp_path / "mixed.jsonl"
    good1 = {"at": "2026-12-29T08:00:00+08:00", "group": "",
             "cards_total": 3, "done": 1, "running": 0, "blocked": 0,
             "demo_covered_done": 1, "demo_coverage": 0.5,
             "avg_done_seconds": 10.0}
    good2 = {"at": "2026-12-29T09:00:00+08:00", "group": "",
             "cards_total": 4, "done": 2, "running": 0, "blocked": 1,
             "demo_covered_done": 1, "demo_coverage": 0.25,
             "avg_done_seconds": None}
    ledger.write_bytes(
        (json.dumps(good1, ensure_ascii=False) + "\n"
         + "{broken json\n\n"
         + "[1, 2, 3]\n"
         + "\"just a string\"\n"
         + json.dumps(good2, ensure_ascii=False) + "\n").encode("utf-8"))
    t2 = _run(root, ledger, "--trend", "--json")
    assert t2.returncode == 0, t2.stdout + t2.stderr
    pts = json.loads(t2.stdout)["points"]
    assert len(pts) == 2
    assert pts[0]["at"] == good1["at"] and pts[1]["at"] == good2["at"]
    assert pts[1]["done_delta"] == 1 and pts[1]["blocked_delta"] == 1
    assert pts[1]["avg_done_seconds_delta"] is None  # cur 缺失 → null
    assert pts[1]["demo_coverage_delta"] == -0.25


def test_existing_metrics_and_digest_regression(tmp_path):
    root = _fixture(tmp_path)
    ledger = tmp_path / "ledger.jsonl"

    # 既有 --metrics 输出不变，且不写台账
    pm = _run(root, ledger, "--metrics", "--json", "--group", "g1")
    assert pm.returncode == 0, pm.stdout + pm.stderr
    m = json.loads(pm.stdout)
    assert m["schema"] == "fde.metrics/v1"
    assert m["group"] == "g1"
    assert m["cards_total"] == 3 and m["done"] == 1
    assert m["demo_covered_done"] == 1 and m["demo_coverage"] == 1.0
    assert m["avg_done_seconds"] == 100.0
    assert "sign_to_first_card_hours" in m and "sign_age_days" in m
    assert not ledger.exists()

    # --metrics --record 文本模式也输出写入行，且与台账行一致
    pr = _run(root, ledger, "--metrics", "--record", "--group", "g1")
    assert pr.returncode == 0
    row = json.loads(pr.stdout)
    assert json.loads(ledger.read_text(encoding="utf-8").splitlines()[-1]) == row

    # 既有周报（不带 metrics/trend/record）回归不变
    pd = _run(root, ledger, "--json")
    assert pd.returncode == 0, pd.stdout + pd.stderr
    digest = json.loads(pd.stdout)
    assert digest["schema"] == "fde.digest/v1"
    assert [g["group"] for g in digest["groups"]] == ["g1", "g2"]
    assert digest["groups"][0]["cards"]["total"] == 3
    pt = _run(root, ledger)
    assert pt.returncode == 0
    assert "# FDE 进展摘要" in pt.stdout and "## 组：g1" in pt.stdout

    # 未知组 --metrics 报错
    pg = _run(root, ledger, "--metrics", "--group", "nope")
    assert pg.returncode == 2 and "没有 Discovery 文档" in (pg.stdout + pg.stderr)