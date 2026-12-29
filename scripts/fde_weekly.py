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


def run_check(root: Path, skip: bool = False) -> dict:
    """跑 fde_check --strict --json；结果结构化，失败不抛异常。"""
    if skip:
        return {"errors": 0, "warnings": 0, "ok": True, "issues": [],
                "skipped": True, "error": ""}
    rc, data, _out, err = _run_json(
        SCRIPTS / "fde_check.py", root, ["--strict", "--json"])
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


def render_report(week: str, generated_at: str, root: Path,
                  check: dict, metrics: dict | None, brief: dict | None) -> str:
    """渲染周报 Markdown（含生成时间 / 巡检结果 / 指标摘要 / 各组简报 / 问题列表）。"""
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
    return "\n".join(lines).rstrip("\n") + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="FDE 周流程编排：巡检 + 指标 + 多组简报 → 周报（只读协调仓）")
    ap.add_argument("--dir", default=".", help="协调仓路径（缺省当前目录）")
    ap.add_argument("--week", default="", help="ISO 周次 YYYY-Www（缺省当前 ISO 周）")
    ap.add_argument("--out-dir", dest="out_dir", default="",
                    help="把周报写入 <DIR>/<week>.md（父目录不存在自动建）")
    ap.add_argument("--skip-check", dest="skip_check", action="store_true",
                    help="跳过 fde_check --strict 巡检（仍产出报告，退出码 0）")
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
    check = run_check(root, skip=bool(args.skip_check))
    metrics = run_metrics(root)
    brief = run_brief(root)
    report = render_report(week, generated_at, root, check, metrics, brief)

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
    }
    if args.json:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    else:
        sys.stdout.write(report)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
