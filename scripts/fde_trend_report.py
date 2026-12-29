#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""FDE 趋势报告（T-1499，fde.trend.report/v1）。

面向负责人的 Markdown 环比表 + done 环比下降阈值告警。
读 metrics 台账（缺省同 fde_digest：HIVE_FDE_METRICS_LEDGER 或
~/.hive/fde_metrics.jsonl）；无台账/空台账如实空态，不造数。

用法：
    python scripts/fde_trend_report.py [--ledger FILE] [--group G] [--last N]
        [--warn-done-drop N] [--json] [--out FILE]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import fde_digest  # noqa: E402

REPORT_SCHEMA = "fde.trend.report/v1"
_METRIC_KEYS = ("done", "demo_coverage", "avg_done_seconds", "blocked")


def _num(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return v


def build_report(records: list, group: str = "", last: int = 8,
                 warn_done_drop: float = 0) -> dict:
    g = str(group or "").strip()
    rows = []
    for r in records or []:
        if not isinstance(r, dict):
            continue
        if g and str(r.get("group") or "") != g:
            continue
        rows.append(r)
    n = int(last)
    if n >= 0:
        rows = rows[-n:] if n else []
    warn = _num(warn_done_drop) or 0
    points = []
    alerts = []
    prev = None
    for idx, r in enumerate(rows, 1):
        p = {
            "period": idx,
            "at": r.get("at"),
            "group": r.get("group") or "",
            "cards_total": r.get("cards_total"),
        }
        for k in _METRIC_KEYS:
            p[k] = r.get(k)
        p["done_delta"] = fde_digest._delta(r, prev, "done")
        p["demo_coverage_delta"] = fde_digest._delta(
            r, prev, "demo_coverage", 6)
        p["avg_done_seconds_delta"] = fde_digest._delta(
            r, prev, "avg_done_seconds", 2)
        p["blocked_delta"] = fde_digest._delta(r, prev, "blocked")
        points.append(p)
        if prev is not None and warn > 0:
            dd = p["done_delta"]
            if dd is not None and dd < 0 and abs(dd) > warn:
                alerts.append({
                    "period": idx,
                    "at": r.get("at"),
                    "group": p["group"],
                    "metric": "done",
                    "delta": dd,
                    "warn_done_drop": warn,
                    "message": (f"第 {idx} 期 done 环比下降 {abs(dd)}"
                                f"（阈值 >{warn:g}）"),
                })
        prev = r
    return {
        "schema": REPORT_SCHEMA,
        "group": g or None,
        "generated_at": fde_digest.datetime.now().astimezone().isoformat(
            timespec="seconds"),
        "warn_done_drop": warn,
        "points": points,
        "alerts": alerts,
    }


def _cell(v) -> str:
    return "—" if v is None else str(v)


def _signed(v) -> str:
    if v is None:
        return "—"
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return f"{v:+g}" if v else "0"
    return str(v)


def render_markdown(report: dict) -> str:
    g = report.get("group")
    lines = [
        "# FDE 趋势报告",
        "",
        f"- 组：{g if g else '（全部行）'}",
        f"- 生成时间：{report.get('generated_at') or '—'}",
        f"- done 下降告警阈值：{report.get('warn_done_drop', 0):g}（0=关闭）",
        "",
    ]
    points = report.get("points") or []
    if not points:
        lines.append("（暂无指标记录，未生成趋势）")
        return "\n".join(lines) + "\n"
    lines += [
        "| 期次 | at | done | Δdone | demo_coverage | Δdemo | "
        "avg_done_seconds | Δavg | blocked | Δblocked |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for p in points:
        lines.append("| " + " | ".join([
            _cell(p.get("period")), _cell(p.get("at")),
            _cell(p.get("done")), _signed(p.get("done_delta")),
            _cell(p.get("demo_coverage")),
            _signed(p.get("demo_coverage_delta")),
            _cell(p.get("avg_done_seconds")),
            _signed(p.get("avg_done_seconds_delta")),
            _cell(p.get("blocked")), _signed(p.get("blocked_delta")),
        ]) + " |")
    alerts = report.get("alerts") or []
    lines += ["", "## 告警", ""]
    if not alerts:
        lines.append("（无告警）")
    else:
        for a in alerts:
            lines.append(f"- ⚠ 第 {a.get('period')} 期（{a.get('at') or '—'}）："
                         f"{a.get('message')}；delta={a.get('delta')}")
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="FDE 趋势报告（环比表 + done 下降阈值告警，fde.trend.report/v1）")
    ap.add_argument("--ledger", default="",
                    help="指标台账路径（缺省同 fde_digest：HIVE_FDE_METRICS_LEDGER "
                         "或 ~/.hive/fde_metrics.jsonl）")
    ap.add_argument("--group", default="", help="只看指定 Discovery 组")
    ap.add_argument("--last", type=int, default=8, help="取最近 N 期（缺省 8）")
    ap.add_argument("--warn-done-drop", dest="warn_done_drop", type=float,
                    default=0,
                    help="done 环比下降 >N 时告警（缺省 0=关闭）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--out", default="", help="把输出写入文件（UTF-8）")
    args = ap.parse_args(argv)

    ledger = (Path(args.ledger).expanduser() if str(args.ledger or "").strip()
              else fde_digest.ledger_path())
    records = fde_digest.read_ledger(ledger) if ledger.is_file() else []
    report = build_report(records, group=args.group, last=args.last,
                          warn_done_drop=args.warn_done_drop)
    if args.json:
        text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    else:
        text = render_markdown(report)
    out_file = str(args.out or "").strip()
    if out_file:
        out_path = Path(out_file).expanduser()
        if out_path.parent and not out_path.parent.exists():
            out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(text.encode("utf-8"))
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())