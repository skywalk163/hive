#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""FDE 周流程编排（T-1456）：巡检 + 指标 + 多组简报 → 可归档周报。

纯标准库、纯离线；只读协调仓，唯一写盘是 `--out-dir DIR` 下的 `<week>.md`。

CLI：
    python scripts/fde_weekly.py [--dir <协调仓>] [--week YYYY-Www]
                                 [--out-dir DIR] [--skip-check] [--json]

固定动作（依次执行）：
  1. ``scripts/fde_check.py --dir <dir> --strict --json``（``--skip-check`` 可跳过；
     巡检失败不抛崩，仍产出报告与文件，退出码 1）
  2. ``scripts/fde_digest.py --dir <dir> --metrics --json``：不带 ``--group``，
     输出全组聚合指标（fde.metrics/v1）；失败记 null
  3. ``hive_fde_brief.build_all_briefs(<dir>)``（等价 ``hive fde brief --all --json``）：
     得到各正式 Discovery 组简报（fde.brief.all/v1）；失败记空列表

退出码：check 通过（或跳过）→ 0；check 失败 → 1；参数/目录/写盘错误 → 2。
`--json` stdout 输出：
    {"schema":"fde.weekly/v1","week":...,"ok":bool,
     "check":{"errors":N,"warnings":N,"ok":bool},
     "metrics":{...}|null,"brief":{...},"out":<path|null>}
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WEEKLY_SCHEMA = "fde.weekly/v1"
BRIEF_ALL_SCHEMA = "fde.brief.all/v1"
_WEEK_RE = re.compile(r"^\d{4}-W\d{2}$")


def default_week(today=None) -> str:
    """当前 ISO 周（ISO 周年 + 周序号，如 2026-W53）。"""
    d = today or date.today()
    iso = d.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def check_week(value) -> str:
    s = str(value or "").strip()
    if not _WEEK_RE.match(s):
        raise ValueError(f"非法 --week {s!r}：格式必须是 YYYY-Www（如 2026-W53）")
    week = int(s[-2:])
    if not 1 <= week <= 53:
        raise ValueError(f"非法 --week {s!r}：周序号须在 01~53")
    return s


def _run_json(script: Path, root: Path, extra: list) -> tuple:
    """跑子脚本并尝试把 stdout 解析成 JSON 对象：(rc, data|None, stdout, stderr)。"""
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    try:
        p = subprocess.run(
            [sys.executable, str(script), "--dir", str(root), *extra],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, timeout=300)
    except (OSError, subprocess.SubprocessError) as exc:
        return 2, None, "", str(exc)
    data = None
    try:
        parsed = json.loads(p.stdout)
        if isinstance(parsed, dict):
            data = parsed
    except ValueError:
        data = None
    return p.returncode, data, p.stdout, p.stderr


def run_check(root: Path, skip: bool = False, profile: str = "") -> dict:
    """跑 fde_check（缺省 --strict --json；给了 --profile 则透传该档位）；失败不抛异常。"""
    if skip:
        return {"errors": 0, "warnings": 0, "ok": True, "issues": [],
                "skipped": True, "error": ""}
    prof = str(profile or "").strip()
    extra = (["--profile", prof, "--json"] if prof
             else ["--strict", "--json"])
    rc, data, _out, err = _run_json(
        SCRIPTS / "fde_check.py", root, extra)
    if data is None:
        msg = (err or _out or "fde_check 未输出可解析 JSON").strip()
        return {"errors": 1, "warnings": 0, "ok": False, "issues": [],
                "skipped": False, "error": msg[:300]}
    issues = data.get("issues")
    if not isinstance(issues, list):
        issues = []
    return {
        "errors": int(data.get("errors") or 0),
        "warnings": int(data.get("warnings") or 0),
        "ok": bool(rc == 0),
        "issues": issues,
        "skipped": False,
        "error": "",
    }


def run_metrics(root: Path) -> dict | None:
    """跑 fde_digest --metrics --json（全组聚合）；失败返回 None。"""
    rc, data, _out, _err = _run_json(
        SCRIPTS / "fde_digest.py", root, ["--metrics", "--json"])
    if rc != 0 or data is None:
        return None
    if str(data.get("schema") or "") != "fde.metrics/v1":
        return None
    return data


def run_brief(root: Path) -> dict:
    """取各组 fde brief 摘要（fde.brief.all/v1）；失败返回空 groups。"""
    try:
        import hive_fde_brief  # noqa: WPS433
        data = hive_fde_brief.build_all_briefs(root)
        if isinstance(data, dict) and isinstance(data.get("groups"), list):
            return data
    except Exception:  # noqa: BLE001 - 简报失败只记空列表，不拖垮周报
        pass
    return {"schema": BRIEF_ALL_SCHEMA, "groups": []}


CHECKLIST_ALL_SCHEMA = "fde.checklist.all/v1"
RISK_SCHEMA = "fde.risk/v1"
TREND_SCHEMA = "fde.trend.report/v1"


def run_checklist(root: Path, groups: list) -> dict:
    """对各组跑交付前检查清单并汇总（fde.checklist.all/v1）；坏组如实标未通过。"""
    out_groups = []
    try:
        import hive_fde_checklist
    except Exception as exc:  # noqa: BLE001 - 清单失败不拖垮周报
        return {"schema": CHECKLIST_ALL_SCHEMA, "ok": False, "groups": [],
                "error": f"hive_fde_checklist 不可用：{exc}"}
    for g in groups or []:
        series = str(g or "")
        try:
            data = hive_fde_checklist.build_checklist(root, series)
            items = [it for it in (data.get("items") or []) if isinstance(it, dict)]
            levels = [str(it.get("level") or "") for it in items]
            out_groups.append({
                "series": series,
                "ok": bool(data.get("ok")),
                "pass": levels.count("pass"),
                "warn": levels.count("warn"),
                "fail": levels.count("fail"),
                "items": items,
            })
        except Exception as exc:  # noqa: BLE001 - 坏组如实标未通过
            out_groups.append({
                "series": series, "ok": False, "pass": 0, "warn": 0,
                "fail": 1, "items": [], "error": str(exc),
            })
    return {
        "schema": CHECKLIST_ALL_SCHEMA,
        "ok": all(bool(g.get("ok")) for g in out_groups),
        "groups": out_groups,
    }


def run_risk(root: Path) -> dict:
    """跑跨组风险清单（fde.risk/v1）；失败返回带 error 的空态。"""
    try:
        import hive_fde_risk
        rep = hive_fde_risk.build_risk_report(root)
        if isinstance(rep, dict) and isinstance(rep.get("groups"), list):
            return rep
    except Exception as exc:  # noqa: BLE001
        return {"schema": RISK_SCHEMA, "groups": [], "error": str(exc)}
    return {"schema": RISK_SCHEMA, "groups": [], "error": "fde_risk 输出不可用"}


def run_trend() -> dict:
    """跑趋势报告 fde_trend_report.py --json（读指标台账）；失败返回带 error 的空态。"""
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    try:
        p = subprocess.run(
            [sys.executable, str(SCRIPTS / "fde_trend_report.py"), "--json"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"schema": TREND_SCHEMA, "group": None, "points": [],
                "alerts": [], "error": str(exc)[:300]}
    data = None
    try:
        parsed = json.loads(p.stdout)
        if isinstance(parsed, dict):
            data = parsed
    except ValueError:
        data = None
    if p.returncode != 0 or data is None:
        msg = (p.stderr or p.stdout or "fde_trend_report 未输出可解析 JSON").strip()
        return {"schema": TREND_SCHEMA, "group": None, "points": [],
                "alerts": [], "error": msg[:300]}
    return data


def render_report(week: str, generated_at: str, root: Path,
                  check: dict, metrics: dict | None, brief: dict | None,
                  checklist: dict | None = None, risk: dict | None = None,
                  trend: dict | None = None, profile: str = "") -> str:
    """渲染周报 Markdown（巡检 / 指标 / 各组简报 / 检查清单 / 风险 / 趋势摘要）。"""
    if check.get("skipped"):
        check_txt = "已跳过（--skip-check）"
    elif check.get("ok"):
        check_txt = "通过"
    else:
        check_txt = "未通过"
    lines = [
        f"# FDE 周报 {week}",
        "",
        f"- 生成时间：{generated_at}",
        f"- 协调仓：{root}",
        f"- 周次：{week}",
    ]
    if str(profile or "").strip():
        lines.append(f"- 体检档位：{profile}")
    lines += [
        "",
        "## 巡检结果",
        "",
        f"- 状态：{check_txt}",
        f"- errors：{check.get('errors', 0)} · warnings：{check.get('warnings', 0)}",
    ]
    if check.get("error"):
        lines.append(f"- 巡检执行错误：{check['error']}")

    issues = check.get("issues") or []
    if issues:
        lines += ["", "## 问题列表", ""]
        for it in issues:
            if isinstance(it, dict):
                lines.append(
                    f"- {it.get('level', '')} [{it.get('code', '')}] "
                    f"{it.get('message', '')}")
            else:
                lines.append(f"- {it}")

    lines += ["", "## 指标摘要", ""]
    if not metrics:
        lines.append("- 指标生成失败（null）")
    else:
        m = metrics
        lines.append(
            f"- 卡统计：total {m.get('cards_total', 0)} · done {m.get('done', 0)}"
            f" · running {m.get('running', 0)} · blocked {m.get('blocked', 0)}")
        cov = m.get("demo_coverage")
        if cov is None:
            lines.append("- demo 覆盖率：不适用（done=0）")
        else:
            lines.append(
                f"- demo 覆盖率：{cov * 100:.1f}%（"
                f"{m.get('demo_covered_done', 0)}/{m.get('done', 0)}）")
        avg = m.get("avg_done_seconds")
        lines.append(f"- 平均完成时长：{avg} 秒" if avg is not None
                     else "- 平均完成时长：无数据")
        h = m.get("sign_to_first_card_hours")
        lines.append(f"- 签字到建卡：{h} 小时" if h is not None
                     else "- 签字到建卡：无数据")
        d = m.get("sign_age_days")
        lines.append(f"- 签字距今：{d} 天" if d is not None
                     else "- 签字距今：无数据")

    lines += ["", "## 各组简报", ""]
    groups = (brief or {}).get("groups") or []
    if not groups:
        lines.append("（暂无正式 Discovery 文档）")
    for g in groups:
        c = g.get("cards") or {}
        lines += [
            f"### 组：{g.get('series')}",
            f"- 状态：{g.get('status_raw') or '（空）'}（{g.get('status') or '未知'}）",
            f"- 业务负责人签字：{g.get('signer') or '—'}",
            f"- 卡统计：total {c.get('total', 0)} · done {c.get('done', 0)}"
            f" · running {c.get('running', 0)} · blocked {c.get('blocked', 0)}",
            "- 待补 demo：" + ("、".join(g.get("pending_demo") or []) or "无"),
            "- 已可用：" + ("、".join(g.get("available_cards") or []) or "无"),
            "",
        ]

    # ---- v0.6：检查清单摘要 / 风险摘要 / 趋势摘要 ----
    lines += ["", "## 检查清单摘要", ""]
    ck = checklist or {}
    if ck.get("error"):
        lines.append(f"- 检查清单生成失败：{ck.get('error')}")
    ck_groups = ck.get("groups") or []
    if not ck_groups:
        lines.append("（暂无组）")
    for g in ck_groups:
        head = "通过" if g.get("ok") else "未通过"
        lines.append(
            f"- 组 {g.get('series')}：{head}（pass {g.get('pass', 0)} · "
            f"warn {g.get('warn', 0)} · fail {g.get('fail', 0)}）")
        if g.get("error"):
            lines.append(f"  - 检查组失败：{g.get('error')}")
        for it in g.get("items") or []:
            lv = str(it.get("level") or "")
            if lv == "pass":
                continue
            lines.append(
                f"  - [{lv}] {it.get('key')} {it.get('label')}：{it.get('detail')}")

    lines += ["", "## 风险摘要", ""]
    rk = risk or {}
    if rk.get("error"):
        lines.append(f"- 风险清单生成失败：{rk.get('error')}")
    rk_groups = rk.get("groups") or []
    if not rk_groups:
        lines.append("（无风险数据）")
    else:
        counts = {"high": 0, "warn": 0, "ok": 0}
        for rg in rk_groups:
            lv = str(rg.get("level") or "ok")
            counts[lv] = counts.get(lv, 0) + 1
        lines.append(
            f"- 风险等级：high {counts.get('high', 0)} · "
            f"warn {counts.get('warn', 0)} · ok {counts.get('ok', 0)}")
        for rg in rk_groups:
            items = rg.get("items") or []
            if not items:
                continue
            lines.append(f"- [{rg.get('level')}] {rg.get('series')}")
            for it in items:
                lines.append(f"  - {it.get('code')}：{it.get('detail')}")

    lines += ["", "## 趋势摘要", ""]
    tr = trend or {}
    if tr.get("error"):
        lines.append(f"- 趋势生成失败：{tr.get('error')}")
    points = tr.get("points") or []
    alerts = tr.get("alerts") or []
    if not points:
        lines.append("（暂无指标记录，未生成趋势）")
    else:
        lines.append(f"- 期次：{len(points)} 条 · 告警：{len(alerts)} 条")
        lines += [
            "| 期次 | at | group | done | Δdone | demo_coverage | blocked |",
            "|---|---|---|---|---|---|---|",
        ]
        for p in points:
            cells = []
            for key in ("period", "at", "group", "done", "done_delta",
                        "demo_coverage", "blocked"):
                v = p.get(key)
                cells.append("—" if v is None else str(v))
            lines.append("| " + " | ".join(cells) + " |")
        for a in alerts:
            lines.append(f"- ⚠ {a.get('message')}")
    return "\n".join(lines).rstrip("\n") + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="FDE 周流程编排：巡检 + 指标 + 多组简报 → 周报（只读协调仓）")
    ap.add_argument("--dir", default=".", help="协调仓路径（缺省当前目录）")
    ap.add_argument("--week", default="", help="ISO 周次 YYYY-Www（缺省当前 ISO 周）")
    ap.add_argument("--out-dir", dest="out_dir", default="",
                    help="把周报写入 <DIR>/<week>.md（父目录不存在自动建）")
    ap.add_argument("--skip-check", dest="skip_check", action="store_true",
                    help="跳过 fde_check 巡检（仍产出报告，退出码 0）")
    ap.add_argument("--profile", default="", choices=["pilot", "release"],
                    help="透传给 fde_check 的体检档位 pilot|release"
                         "（缺省沿用 --strict；与 --skip-check 同给时跳过巡检）")
    ap.add_argument("--json", action="store_true",
                    help="stdout 输出结构化 JSON（fde.weekly/v1），不输出 Markdown")
    args = ap.parse_args(argv)

    try:
        week = (check_week(args.week) if str(args.week or "").strip()
                else default_week())
    except ValueError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    root = Path(args.dir).expanduser().resolve()
    if not root.is_dir():
        print(f"错误：协调仓目录不存在：{root}", file=sys.stderr)
        return 2

    generated_at = datetime.now().astimezone().isoformat(timespec="seconds")
    profile = str(args.profile or "").strip()
    check = run_check(root, skip=bool(args.skip_check), profile=profile)
    metrics = run_metrics(root)
    brief = run_brief(root)
    groups = [str(g.get("series")) for g in (brief.get("groups") or [])
              if isinstance(g, dict) and g.get("series")]
    checklist = run_checklist(root, groups)
    risk = run_risk(root)
    trend = run_trend()
    report = render_report(week, generated_at, root, check, metrics, brief,
                           checklist=checklist, risk=risk, trend=trend,
                           profile=profile)

    out_str = None
    if str(args.out_dir or "").strip():
        try:
            out_dir = Path(args.out_dir).expanduser().resolve()
            out_dir.mkdir(parents=True, exist_ok=True)
            out_path = out_dir / f"{week}.md"
            out_path.write_bytes(report.encode("utf-8"))
            out_str = str(out_path)
        except OSError as exc:
            print(f"错误：写周报失败：{exc}", file=sys.stderr)
            return 2

    ok = bool(check.get("ok"))
    payload = {
        "schema": WEEKLY_SCHEMA,
        "week": week,
        "ok": ok,
        "check": {
            "errors": int(check.get("errors") or 0),
            "warnings": int(check.get("warnings") or 0),
            "ok": ok,
        },
        "metrics": metrics,
        "brief": brief,
        "out": out_str,
        "profile": profile or None,
        "checklist": checklist,
        "risk": risk,
        "trend": trend,
    }
    if args.json:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    else:
        sys.stdout.write(report)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
