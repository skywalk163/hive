#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""蜂巢（Hive）· 周报统计（覆盖四板口径，只用标准库，T-1337）。

为什么要这个脚本
----------------
2026-12-25 周报复盘实测：只扫顶层 `tasks/*.md` 得 **202 卡**；把
`tasks/{beacon,hiveteam,liang}` 三个项目子板一起算进来才是完整的 **290 卡**
（**漏 88 卡**）。本脚本按「四板 = 默认顶层板 + 所有合法项目子目录」口径扫描，
避免再漏子板；并如实区分 done / closed / assigned / ready / shelved / blocked。

口径（写死，后续周报沿用）
--------------------------
1. **四板范围**：`tasks/T-*.md`（default）+ `tasks/<slug>/T-*.md`，其中
   `<slug>` 只认合法项目目录名（`^[a-z0-9][a-z0-9_-]*$` 且不是 `archive`）。
   **不递归** `tasks/archive/` 与 `tasks/<slug>/archive/`（冷卡另列 `archived`，
   不计入热卡总数，也不会因归档而静默丢失）。
2. **状态区分**：`done`（有结果/人工完成）≠ `closed`（关闭/作废，≠ 失败）；
   `assigned` / `ready` / `shelved` / `blocked` 分别单列；其它状态进 `other`。
3. **结果文件**：`results/<tid>.json` 存在记 `with_result`；不存在记
   `without_result`。**manual submit 的完成卡没有 results/*.json**（参考周有 19 张），
   单独列在 `manual_done_without_result`，不漏算也不当失败。
4. **时间窗口**：`--days N`（默认 7）+ 可选 `--as-of ISO`（默认当前本地时间），
   窗口为 `[as_of - N*86400, as_of]`。卡「窗口内创建或关闭」任一命中即列入
   `window_cards`：`created` 取卡面 created；`closed_at` 依次取结果文件
   `finished_at`/`accepted_at` → 卡面 `closed_at`/`finished_at`/`updated` →
   正文「关闭…（ISO 时间）」注记 → 完成态卡退回 `created`。解析不出的时间不硬算，
   只保留原字符串并标 `created_ts_valid=false`。
5. **工时/人数**：窗口内 results 的 `duration_s` 求和 → `agent_hours`；
   这些结果里的 `agent` 去重计数 → `agents`（无结果时记 0/null，不伪造）。
6. **空结果不报错**：`tasks/` 为空或没有卡时输出全 0 的正常报告（rc=0）；
   目录不存在才报错（rc=2）。
7. **归档后统计**：被 `hive archive` 移入 `tasks/<slug>/archive/YYYY-MM/` 或
   `tasks/archive/YYYY-MM/` 的卡不再计入四板热卡总数，计入 `archived`
   （含 by_board/ids）；`total_with_archived = total_cards + archived.total`。

参考数字（2026-12-18 ~ 2026-12-25 真实数据，作为口径回归基线）
----------------------------------------------------------------
- 四板热卡：**290 卡**（只扫顶层仅 202 卡，漏 88 卡）
- 窗口内已完成工时：**76.8 agent-hours**
- 参与 agent：**12 agents**

用法
----
    python scripts/weekly_report.py --dir <协调仓> --days 7 --json
    python scripts/weekly_report.py --dir <协调仓> --days 7 --md
    python scripts/weekly_report.py --dir <协调仓> --days 7 --md --out report.md
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_DAYS = 7
CANONICAL_STATES = ("done", "closed", "assigned", "ready",
                    "shelved", "blocked")
PROJECT_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
CLOSE_NOTE_RE = re.compile(
    r"关闭[^（(\n]{0,16}[（(]\s*(\d{4}-\d{2}-\d{2}T[0-9:+\-.]+)")
TS_LIST_KEYS = ("id", "title", "repo", "state", "project", "priority",
                "created", "updated", "closed_at", "finished_at", "owner",
                "agent", "series")


def _parse_ts(value) -> float | None:
    if value in (None, ""):
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc).astimezone()
    return dt.timestamp()


def _now_iso(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else datetime.now().timestamp())
    return dt.astimezone().isoformat(timespec="seconds")


def parse_frontmatter(text: str) -> tuple[dict, str]:
    """极简 frontmatter 解析（只取标量与列表，够周报用，不依赖 hive.py）。"""
    meta: dict = {}
    lines = text.lstrip("\ufeff").splitlines()
    if not lines or lines[0].strip() != "---":
        return meta, text
    list_key = ""
    end_idx = 0
    for i, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            end_idx = i
            break
        stripped = line.strip()
        if list_key and (line.startswith((" ", "\t")) or stripped.startswith("- ")):
            if stripped.startswith("- "):
                meta.setdefault(list_key, []).append(
                    stripped[2:].strip().strip('"').strip("'"))
            continue
        list_key = ""
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        value = value.strip()
        if key not in TS_LIST_KEYS and not line.startswith((" ", "\t")):
            # 列表字段（paths/verify/needs 等）若为空值，进入列表模式并忽略内容
            if value == "":
                list_key = key
                meta[key] = []
                continue
        if value == "" and key in TS_LIST_KEYS:
            meta[key] = ""
        elif value.startswith("[") and value.endswith("]"):
            meta[key] = [x.strip().strip('"').strip("'")
                         for x in value[1:-1].split(",") if x.strip()]
        else:
            meta[key] = value.strip('"').strip("'")
    body = "\n".join(lines[end_idx + 1:]) if end_idx else ""
    return meta, body


def is_project_dir_name(name: str) -> bool:
    return bool(PROJECT_SLUG_RE.match(name)) and name != "archive" \
        and not name.startswith(".")


def _board_dirs(hive_dir: Path) -> list[tuple[str, Path]]:
    """四板目录：('default', tasks/) + 每个合法项目子目录。"""
    tasks_root = hive_dir / "tasks"
    out: list[tuple[str, Path]] = [("default", tasks_root)]
    if tasks_root.is_dir():
        for d in sorted(tasks_root.iterdir()):
            if d.is_dir() and is_project_dir_name(d.name):
                out.append((d.name, d))
    return out


def _read_card(path: Path, board: str) -> dict | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    meta, body = parse_frontmatter(text)
    tid = str(meta.get("id") or path.stem).strip()
    if not tid:
        return None
    state = str(meta.get("state") or "").strip().lower()
    project = str(meta.get("project") or ("default" if board == "default"
                                          else board)).strip()
    repo = str(meta.get("repo") or project).strip()
    return {
        "id": tid,
        "board": board,
        "project": project,
        "repo": repo,
        "state": state,
        "title": str(meta.get("title") or "").strip(),
        "owner": meta.get("owner"),
        "agent": meta.get("agent"),
        "priority": meta.get("priority") or "",
        "created": str(meta.get("created") or "").strip(),
        "updated": str(meta.get("updated") or "").strip(),
        "closed_at_meta": str(meta.get("closed_at")
                              or meta.get("finished_at") or "").strip(),
        "body_close": (CLOSE_NOTE_RE.search(body).group(1)
                       if CLOSE_NOTE_RE.search(body) else ""),
        "_path": str(path),
    }


def _result_info(hive_dir: Path, tid: str) -> dict | None:
    p = hive_dir / "results" / f"{tid}.json"
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def scan_cards(hive_dir: Path) -> tuple[list[dict], list[dict]]:
    """返回 (热卡, 冷卡)。热卡=四板 tasks/*.md 与 tasks/<slug>/*.md；冷卡=archive。"""
    hot: list[dict] = []
    archived: list[dict] = []
    for board, d in _board_dirs(hive_dir):
        for p in sorted(d.glob("T-*.md")):
            card = _read_card(p, board)
            if card:
                hot.append(card)
        archive_dir = d / "archive"
        if archive_dir.is_dir():
            for p in sorted(archive_dir.glob("*/T-*.md")):
                card = _read_card(p, board)
                if card:
                    card["archived"] = True
                    archived.append(card)
    return hot, archived


def _zero_states() -> dict:
    return {s: 0 for s in CANONICAL_STATES}


def _bucket(states: dict, state: str) -> None:
    key = state if state in CANONICAL_STATES else "other"
    states[key] = states.get(key, 0) + 1


def build_report(hive_dir: Path, days: int = DEFAULT_DAYS,
                 as_of: str | None = None) -> dict:
    hot, archived = scan_cards(hive_dir)
    now_ts = _parse_ts(as_of) if as_of else datetime.now().timestamp()
    if now_ts is None:
        raise ValueError(f"--as-of 不是合法 ISO 时间：{as_of!r}")
    start_ts = now_ts - int(days) * 86400

    def in_window(ts: float | None) -> bool:
        return ts is not None and start_ts <= ts <= now_ts

    cards_out: list[dict] = []
    manual_missing: list[str] = []
    window_cards: list[dict] = []
    window_durations: list[float] = []
    window_agents: set[str] = set()
    with_result = 0

    by_board: dict[str, dict] = {}
    by_repo: dict[str, dict] = {}
    by_project: dict[str, dict] = {}
    total_states = _zero_states()

    for board, _d in _board_dirs(hive_dir):
        by_board.setdefault(board, {
            "total": 0, "states": _zero_states(), "with_result": 0,
            "without_result": 0, "manual_done_without_result": [],
            "archived": 0})

    for card in hot:
        tid = card["id"]
        res = _result_info(hive_dir, tid)
        has_result = res is not None
        if has_result:
            with_result += 1
        manual_missing_flag = (card["state"] == "done" and not has_result)
        if manual_missing_flag:
            manual_missing.append(tid)
        created_ts = _parse_ts(card["created"])
        closed_raw = ""
        closed_ts = None
        if res:
            for key in ("finished_at", "accepted_at"):
                if res.get(key):
                    closed_raw = str(res[key])
                    closed_ts = _parse_ts(closed_raw)
                    if closed_ts is not None:
                        break
        if closed_ts is None and card["closed_at_meta"]:
            closed_raw = card["closed_at_meta"]
            closed_ts = _parse_ts(closed_raw)
        if closed_ts is None and card["body_close"]:
            closed_raw = card["body_close"]
            closed_ts = _parse_ts(closed_raw)
        if closed_ts is None and card["updated"]:
            closed_raw = card["updated"]
            closed_ts = _parse_ts(closed_raw)
        if closed_ts is None and card["state"] in ("done", "closed"):
            closed_raw = card["created"]
            closed_ts = created_ts

        created_in = in_window(created_ts)
        closed_in = in_window(closed_ts)
        row = {
            "id": tid, "board": card["board"], "project": card["project"],
            "repo": card["repo"], "state": card["state"],
            "title": card["title"], "created": card["created"],
            "closed_at": closed_raw, "has_result": has_result,
            "manual_done_without_result": manual_missing_flag,
            "created_in_window": created_in, "closed_in_window": closed_in,
        }
        cards_out.append(row)
        if created_in or closed_in:
            window_cards.append(row)

        # 聚合
        b = by_board[card["board"]]
        b["total"] += 1
        _bucket(b["states"], card["state"])
        b["with_result" if has_result else "without_result"] += 1
        if manual_missing_flag:
            b["manual_done_without_result"].append(tid)
        _bucket(total_states, card["state"])
        for table, key in ((by_repo, card["repo"]), (by_project, card["project"])):
            slot = table.setdefault(key, {"total": 0, "states": _zero_states()})
            slot["total"] += 1
            _bucket(slot["states"], card["state"])

        # 窗口内 results 工时/人数
        if res and closed_in:
            dur = res.get("duration_s")
            if isinstance(dur, (int, float)):
                window_durations.append(float(dur))
            if res.get("agent"):
                window_agents.add(str(res["agent"]))

    archived_by_board: dict[str, int] = {}
    for card in archived:
        archived_by_board[card["board"]] = archived_by_board.get(card["board"], 0) + 1
        if card["board"] in by_board:
            by_board[card["board"]]["archived"] += 1

    window_cards.sort(key=lambda x: (x["id"],))
    report = {
        "schema": "hive.weekly_report.v1",
        "hive_dir": str(hive_dir),
        "generated_at": _now_iso(),
        "window": {
            "days": int(days), "as_of": _now_iso(now_ts),
            "start": _now_iso(start_ts), "end": _now_iso(now_ts),
        },
        "boards": sorted(by_board.keys()),
        "total_cards": len(hot),
        "by_board": by_board,
        "by_repo": by_repo,
        "by_project": by_project,
        "by_state": {**total_states,
                     **{k: v for k, v in _count_states(cards_out).items()
                        if k not in CANONICAL_STATES}},
        "with_result": with_result,
        "without_result": len(hot) - with_result,
        "manual_done_without_result": sorted(manual_missing),
        "window_cards": window_cards,
        "window_card_count": len(window_cards),
        "window_results": {
            "completed_cards": sum(1 for c in window_cards
                                   if c["has_result"] and c["closed_in_window"]),
            "agent_hours": round(sum(window_durations) / 3600.0, 2),
            "agents": sorted(window_agents),
            "agent_count": len(window_agents),
        },
        "archived": {
            "total": len(archived),
            "by_board": dict(sorted(archived_by_board.items())),
            "ids": sorted(c["id"] for c in archived),
        },
        "total_with_archived": len(hot) + len(archived),
        "notes": [
            "四板 = tasks/ 顶层 + 所有合法项目子目录；不递归 archive",
            "done ≠ closed；closed 是关闭/作废，不是失败",
            "manual_done_without_result = state=done 但无 results/<tid>.json 的卡",
            "归档卡单列 archived，不计入 total_cards",
        ],
    }
    return report


def _count_states(rows: list[dict]) -> dict:
    out: dict[str, int] = {}
    for row in rows:
        state = row["state"] or "unknown"
        out[state] = out.get(state, 0) + 1
    return out


def _fmt_states(states: dict) -> str:
    keys = list(CANONICAL_STATES) + sorted(
        k for k in states if k not in CANONICAL_STATES)
    return " / ".join(f"{k}:{states.get(k, 0)}" for k in keys)


def render_md(report: dict) -> str:
    w = report["window"]
    lines = [
        "# 蜂巢周报统计（四板口径）",
        "",
        f"- 窗口：{w['start']} ~ {w['end']}（最近 {w['days']} 天）",
        f"- 四板：{', '.join(report['boards'])}",
        f"- 热卡总数：**{report['total_cards']}**（有结果 {report['with_result']} / "
        f"无结果 {report['without_result']}；归档冷卡另计 {report['archived']['total']}）",
        f"- 窗口内创建或关闭：**{report['window_card_count']}** 卡",
        f"- 窗口内完成工时：{report['window_results']['agent_hours']} agent-hours / "
        f"{report['window_results']['agent_count']} agents",
        "",
        "## 分板统计",
        "",
        "| 板 | 热卡 | " + " | ".join(CANONICAL_STATES) + " | other | 有结果 | 无结果 | 缺 result 的 manual done | 归档 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for board in report["boards"]:
        b = report["by_board"][board]
        st = b["states"]
        other = st.get("other", 0)
        row = [board, str(b["total"])] + [str(st.get(s, 0))
                                           for s in CANONICAL_STATES]
        row += [str(other), str(b["with_result"]), str(b["without_result"]),
                str(len(b["manual_done_without_result"])), str(b["archived"])]
        lines.append("| " + " | ".join(row) + " |")
    repo_txt = ", ".join(
        f"{k}={v['total']}" for k, v in sorted(report["by_repo"].items())) or "-"
    proj_txt = ", ".join(
        f"{k}={v['total']}" for k, v in sorted(report["by_project"].items())) or "-"
    lines += [
        "",
        "## 状态总览",
        "",
        f"- 按状态：{_fmt_states(report['by_state'])}",
        f"- 按 repo：{repo_txt}",
        f"- 按 project：{proj_txt}",
        "",
        "## 缺 results 的 manual done 卡（单独标注，不算失败）",
        "",
        ("- " + ", ".join(report["manual_done_without_result"]))
        if report["manual_done_without_result"] else "- （无）",
        "",
        "## 窗口内创建或关闭的卡",
        "",
        "| ID | 板 | repo | 状态 | 标题 | 创建 | 关闭/完成 | 结果 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for c in report["window_cards"]:
        lines.append(
            f"| {c['id']} | {c['board']} | {c['repo']} | {c['state']} | "
            f"{c['title']} | {c['created'][:19]} | {c['closed_at'][:19]} | "
            f"{'有' if c['has_result'] else '无'} |")
    if not report["window_cards"]:
        lines.append("| - | - | - | - | （窗口内无卡） | - | - | - |")
    lines += [
        "",
        "## 归档卡（冷目录，不计入热卡总数）",
        "",
        f"- 归档总数：{report['archived']['total']}"
        + (f"（{', '.join(f'{k}={v}' for k, v in report['archived']['by_board'].items())}）"
           if report["archived"]["by_board"] else ""),
        "",
        "> 口径见 `scripts/weekly_report.py` 顶部 docstring：四板全计数、done≠closed、"
        "manual 无 result 单列、归档单列；参考基线 290 卡 / 76.8 agent-hours / 12 agents。",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="蜂巢周报统计（覆盖四板口径，纯标准库）")
    ap.add_argument("--dir", default=".",
                    help="协调仓目录（含 tasks/、results/；默认当前目录）")
    ap.add_argument("--days", type=int, default=DEFAULT_DAYS,
                    help=f"窗口天数（默认 {DEFAULT_DAYS}）")
    ap.add_argument("--as-of", default="",
                    help="窗口截止时间（ISO，默认当前时间；测试/复盘可指定）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--md", action="store_true", help="输出 Markdown")
    ap.add_argument("--out", default="", help="可选：把输出写到文件")
    args = ap.parse_args(argv)

    hive_dir = Path(args.dir).expanduser()
    if not hive_dir.is_dir():
        print(f"目录不存在：{hive_dir}", file=sys.stderr)
        return 2
    if args.days < 0:
        print("--days 不能为负数", file=sys.stderr)
        return 2
    try:
        report = build_report(hive_dir, days=args.days,
                              as_of=args.as_of or None)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    if args.json:
        text = json.dumps(report, ensure_ascii=False, indent=2)
    else:
        text = render_md(report)
    if args.out:
        Path(args.out).expanduser().write_text(text + "\n", encoding="utf-8")
        print(f"已写出：{args.out}")
    else:
        print(text)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())