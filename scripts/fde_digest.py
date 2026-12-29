#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""FDE 周报 / 进展摘要 CLI（T-1393）：给 FDE / 主控的一周一条命令进展摘要。

只读扫描协调仓（不写卡、不写文档；唯一写盘是显式 ``--out FILE``）：

    discovery/*.md（跳过 _template.md） + 关联 FDE 卡（tasks/**/*.md，跳过 tasks/archive/）
    + plans/<组>-plan.md + discovery/<组>.sign.json（可选）

每组输出：
  - Discovery 状态（中文 + 枚举）/ 业务负责人签字 / 签字记录有无（events 数 + 最近事件）；
  - 计划变更最近 3 条（``## 变更记录`` 表）；
  - 卡统计 total / done / running / blocked；
  - 被门禁阻塞的卡（``hive_fde.fde_block_reason`` 非空，含原因）；
  - done 但无 demo_ref 的「待补 demo」卡；
  - done + demo_ref 的「已可用」卡；
  - 无 FDE 卡时输出「本组暂无 FDE 卡」，exit 0。

用法：
    python scripts/fde_digest.py --dir <协调仓> [--group <组>] [--json] [--md]
                                 [--out FILE] [--limit N]

纯标准库，复用 ``hive_fde``。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import hive_fde  # noqa: E402

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_GATE_REASON = hive_fde.BLOCK_REASON
_CHANGE_HEADER_RE = re.compile(
    r"^\s*\|\s*日期\s*\|\s*变化\s*\|\s*原因\s*\|\s*影响\s*\|\s*$", re.MULTILINE)
NO_CARDS_TEXT = "本组暂无 FDE 卡"
DEFAULT_LIMIT = 10
RUNNING_STATES = ("assigned", "running", "submitted")


# --------------------------------------------------------------------------- #
# 读取
# --------------------------------------------------------------------------- #
def parse_frontmatter(text: str) -> dict:
    """轻量 frontmatter 解析（只需标量字段，不依赖第三方库）。"""
    lines = str(text or "").splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    out: dict = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if ":" not in line or line.lstrip().startswith("#"):
            continue
        key, val = line.split(":", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            out[key] = val
    return out


def discovery_docs(root: Path) -> list:
    ddir = Path(root) / "discovery"
    if not ddir.is_dir():
        return []
    return [p for p in sorted(ddir.glob("*.md"))
            if p.is_file() and p.name != "_template.md"]


def iter_card_files(root: Path) -> list:
    """tasks/*.md 与 tasks/<project>/*.md（含更深层）；跳过 tasks/archive/。"""
    tasks_dir = Path(root) / "tasks"
    if not tasks_dir.is_dir():
        return []
    out = []
    for p in sorted(tasks_dir.rglob("*.md")):
        if not p.is_file():
            continue
        try:
            rel = p.relative_to(tasks_dir)
        except ValueError:
            continue
        if "archive" in rel.parts:
            continue
        out.append(p)
    return out


def load_fde_cards(root: Path) -> list:
    cards = []
    for p in iter_card_files(root):
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        data = parse_frontmatter(text)
        if not data:
            continue
        data.setdefault("id", p.stem)
        if hive_fde.is_fde_card(data):
            cards.append(data)
    return cards


def card_matches_doc(card: dict, group: str) -> bool:
    """FDE 卡是否属于该组：discovery_ref 指向 discovery/<组>.md；无 ref 时退化为 series==组。"""
    ref = str(card.get("discovery_ref") or "").strip()
    if ref:
        doc_part = ref.split("#", 1)[0].strip().replace("\\", "/")
        return doc_part == f"discovery/{group}.md"
    return str(card.get("series") or "").strip() == group


def parse_plan_changes(root: Path, group: str) -> tuple:
    """返回 ``(plan_exists, rows)``；rows 为 ``[{date, change, reason, impact}, ...]``。"""
    plan = Path(root) / "plans" / f"{group}-plan.md"
    if not plan.is_file():
        return False, []
    try:
        text = plan.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True, []
    m = re.search(r"^##\s*变更记录\s*$", text, re.MULTILINE)
    if not m:
        return True, []
    tail = text[m.end():]
    nxt = re.search(r"^##\s+\S", tail, re.MULTILINE)
    section = tail[:nxt.start()] if nxt else tail
    rows = []
    for line in section.splitlines():
        s = line.strip()
        if not s.startswith("|") or _CHANGE_HEADER_RE.match(s):
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if not cells or all(set(c) <= set("-: ") for c in cells):
            continue
        if cells[0] == "日期":
            continue
        cells += [""] * (4 - len(cells))
        rows.append({"date": cells[0], "change": cells[1],
                     "reason": cells[2], "impact": cells[3]})
    return True, rows


def parse_sign_record(root: Path, group: str) -> dict | None:
    """读 ``discovery/<组>.sign.json`` 概要；不存在返回 None。"""
    path = Path(root) / "discovery" / f"{group}.sign.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"events": 0, "latest": None, "error": str(exc)}
    events = data.get("events") if isinstance(data, dict) else None
    if not isinstance(events, list):
        events = []
    latest = None
    if events and isinstance(events[-1], dict):
        ev = events[-1]
        latest = {
            "action": str(ev.get("action") or ""),
            "at": str(ev.get("at") or ""),
            "signer": str(ev.get("signer") or ""),
        }
    out = {"events": len(events), "latest": latest}
    if isinstance(data, dict) and data.get("schema"):
        out["schema"] = str(data.get("schema"))
    return out


# --------------------------------------------------------------------------- #
# 汇总
# --------------------------------------------------------------------------- #
def _card_brief(card: dict) -> dict:
    return {
        "id": str(card.get("id") or ""),
        "title": str(card.get("title") or ""),
        "state": str(card.get("state") or ""),
        "demo_ref": str(card.get("demo_ref") or "").strip(),
    }


def _id_sort_key(card: dict):
    cid = str(card.get("id") or "")
    m = re.match(r"^T-(\d+)$", cid)
    return (0, int(m.group(1)), cid) if m else (1, 0, cid)


def collect_group(root: Path, doc_path: Path, all_cards: list) -> dict:
    group = doc_path.stem
    try:
        text = doc_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    machine = hive_fde.parse_discovery_doc(text)
    sign_record = parse_sign_record(root, group)
    plan_exists, plan_rows = parse_plan_changes(root, group)

    cards = sorted([c for c in all_cards if card_matches_doc(c, group)],
                   key=_id_sort_key)
    stats = {"total": len(cards), "done": 0, "running": 0, "blocked": 0}
    gate_blocked = []
    demo_pending = []
    demo_ready = []
    for c in cards:
        state = str(c.get("state") or "").strip().lower()
        if state == "done":
            stats["done"] += 1
        elif state == "blocked":
            stats["blocked"] += 1
        elif state in RUNNING_STATES:
            stats["running"] += 1
        reason = hive_fde.fde_block_reason(c)
        if reason:
            gate_blocked.append({"id": str(c.get("id") or ""),
                                 "title": str(c.get("title") or ""),
                                 "state": state, "reason": reason})
        if state == "done":
            brief = _card_brief(c)
            if brief["demo_ref"]:
                demo_ready.append(brief)
            else:
                demo_pending.append(brief)

    return {
        "group": group,
        "doc": f"discovery/{doc_path.name}",
        "discovery_status": machine.get("status", ""),
        "discovery_status_raw": machine.get("status_raw", ""),
        "doc_series": machine.get("series", ""),
        "signer": machine.get("signer", ""),
        "sign_record_exists": sign_record is not None,
        "sign_record": sign_record,
        "plan_exists": bool(plan_exists),
        "plan_changes_total": len(plan_rows),
        "plan_changes_recent": plan_rows[-3:],
        "cards": stats,
        "empty": len(cards) == 0,
        "empty_note": NO_CARDS_TEXT if not cards else "",
        "gate_blocked": gate_blocked,
        "demo_pending": demo_pending,
        "demo_ready": demo_ready,
    }


def _truncate(items: list, limit: int) -> tuple:
    """返回 ``(shown, total)``；limit==0 表示不限。"""
    total = len(items)
    if limit and limit > 0:
        return items[:limit], total
    return list(items), total


def build_digest(root, group_filter=None, limit=DEFAULT_LIMIT) -> dict:
    root_p = Path(root).expanduser().resolve()
    docs = discovery_docs(root_p)
    if group_filter:
        docs = [p for p in docs if p.stem == group_filter]
    all_cards = load_fde_cards(root_p)
    groups = [collect_group(root_p, p, all_cards) for p in docs]
    groups.sort(key=lambda g: g["group"])
    return {
        "schema": "fde.digest/v1",
        "dir": str(root_p),
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "group_filter": group_filter or None,
        "limit": int(limit),
        "groups": groups,
    }


def apply_limit(digest: dict, limit: int) -> dict:
    """把每类卡列表按 limit 截断，并保留 *_total 计数（JSON 与 md 共用）。"""
    out = dict(digest)
    out_groups = []
    for g in digest["groups"]:
        g2 = dict(g)
        for key in ("gate_blocked", "demo_pending", "demo_ready"):
            shown, total = _truncate(list(g.get(key) or []), limit)
            g2[key] = shown
            g2[key + "_total"] = total
        out_groups.append(g2)
    out["groups"] = out_groups
    return out


def _cell(value) -> str:
    return str(value or "").replace("\n", " ").replace("|", "／").strip()


def render_md(digest: dict) -> str:
    lines = [
        "# FDE 进展摘要",
        "",
        f"- 协调仓：`{digest['dir']}`",
        f"- 生成时间：{digest['generated_at']}",
    ]
    if digest.get("group_filter"):
        lines.append(f"- 过滤组：{digest['group_filter']}")
    if not digest["groups"]:
        lines += ["", "（没有 Discovery 文档）"]
        return "\n".join(lines) + "\n"

    for g in digest["groups"]:
        status = g["discovery_status"] or "未知"
        lines += ["", f"## 组：{g['group']}", ""]
        lines.append(f"- Discovery 状态：{g['discovery_status_raw'] or '（空）'}"
                     f"（{status}）")
        lines.append(f"- 关联任务组：{g['doc_series'] or '—'}")
        lines.append(f"- 业务负责人签字：{g['signer'] or '—'}")
        rec = g.get("sign_record")
        if not g["sign_record_exists"]:
            lines.append("- 签字记录：无")
        elif rec and rec.get("error"):
            lines.append(f"- 签字记录：存在但解析失败（{rec['error']}）")
        else:
            latest = (rec or {}).get("latest") or {}
            if latest:
                lines.append(
                    f"- 签字记录：有（events={(rec or {}).get('events', 0)}，最近 "
                    f"{latest.get('action') or '—'} @{latest.get('at') or '—'} "
                    f"by {latest.get('signer') or '—'}）")
            else:
                lines.append(
                    f"- 签字记录：有（events={(rec or {}).get('events', 0)}，无事件）")
        plan_tail = ("计划：有" if g["plan_exists"] else "计划：无")
        lines.append(f"- {plan_tail}（变更记录 {g['plan_changes_total']} 条）")
        c = g["cards"]
        lines.append(f"- 卡统计：total {c['total']} · done {c['done']} · "
                     f"running {c['running']} · blocked {c['blocked']}")

        if g["empty"]:
            lines += ["", NO_CARDS_TEXT]
            continue

        lines += ["", "### 计划变更（最近 3 条）", ""]
        recent = g["plan_changes_recent"]
        if recent:
            lines += ["| 日期 | 变化 | 原因 | 影响 |", "|---|---|---|---|"]
            for r in recent:
                lines.append(
                    f"| {_cell(r.get('date'))} | {_cell(r.get('change'))} | "
                    f"{_cell(r.get('reason'))} | {_cell(r.get('impact'))} |")
        else:
            lines.append("（暂无变更记录）")

        def _card_lines(heading: str, key: str, suffix_fn) -> None:
            items = g.get(key) or []
            total = int(g.get(key + "_total", len(items)))
            lines.extend(["", f"### {heading}（{total}）", ""])
            if not items and total == 0:
                lines.append("（无）")
                return
            for item in items:
                lines.append(f"- {item['id']} {item['title']}{suffix_fn(item)}")
            if total > len(items):
                lines.append(f"- …另有 {total - len(items)} 条（--limit {digest['limit']} 截断）")

        _card_lines("被门禁阻塞", "gate_blocked",
                    lambda it: f"：{it.get('reason') or _GATE_REASON}")
        _card_lines("待补 demo", "demo_pending", lambda it: "")
        _card_lines("已可用", "demo_ready",
                    lambda it: f"（demo: {it.get('demo_ref')}）")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# 周期度量（T-1422，fde.metrics/v1）
# --------------------------------------------------------------------------- #
METRICS_SCHEMA = "fde.metrics/v1"


def _parse_iso_dt(value) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _latest_sign_event(root: Path, group: str) -> dict | None:
    """最新有效签字事件（sign/renew，忽略 expire）；无则 None。"""
    path = Path(root) / "discovery" / f"{group}.sign.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    events = data.get("events") if isinstance(data, dict) else None
    if not isinstance(events, list):
        return None
    for ev in reversed(events):
        if isinstance(ev, dict) and str(ev.get("action") or "") in ("sign", "renew"):
            return ev
    return None


def _group_metrics(root: Path, group: str, all_cards: list) -> dict:
    cards = [c for c in all_cards if card_matches_doc(c, group)]
    done = running = blocked = 0
    done_cards = []
    for c in cards:
        state = str(c.get("state") or "").strip().lower()
        if state == "done":
            done += 1
            done_cards.append(c)
        elif state == "blocked":
            blocked += 1
        elif state in RUNNING_STATES:
            running += 1
    demo_covered = sum(
        1 for c in done_cards if str(c.get("demo_ref") or "").strip())
    demo_coverage = (demo_covered / done) if done > 0 else None

    # 平均完成时长：done 卡对应 results/<tid>.json 的 duration_s
    durations = []
    for c in done_cards:
        tid = str(c.get("id") or "").strip()
        if not tid:
            continue
        rp = Path(root) / "results" / f"{tid}.json"
        if not rp.is_file():
            continue
        try:
            rd = json.loads(rp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        dur = rd.get("duration_s") if isinstance(rd, dict) else None
        if isinstance(dur, (int, float)) and not isinstance(dur, bool):
            durations.append(float(dur))
    avg_done_seconds = (round(sum(durations) / len(durations), 2)
                        if durations else None)

    latest_ev = _latest_sign_event(root, group)
    sign_at = _parse_iso_dt(latest_ev.get("at")) if latest_ev else None

    sign_to_first = None
    if sign_at is not None:
        created = [_parse_iso_dt(c.get("created")) for c in cards]
        created = [dt for dt in created if dt is not None]
        if created:
            diff_h = (min(created) - sign_at).total_seconds() / 3600.0
            if diff_h >= 0:
                sign_to_first = round(diff_h, 2)

    sign_age_days = None
    if sign_at is not None:
        delta = datetime.now(timezone.utc) - sign_at
        sign_age_days = int(delta.total_seconds() // 86400)

    return {
        "group": group,
        "cards_total": len(cards),
        "done": done,
        "running": running,
        "blocked": blocked,
        "demo_covered_done": demo_covered,
        "demo_coverage": demo_coverage,
        "avg_done_seconds": avg_done_seconds,
        "sign_to_first_card_hours": sign_to_first,
        "sign_age_days": sign_age_days,
    }


def build_metrics(root, group_filter=None) -> dict:
    """生成 FDE 周期度量（schema fde.metrics/v1，纯只读）。

    指定 group_filter 时度量该组；未指定时聚合全部 Discovery 组。
    demo_coverage / avg_done_seconds / sign_to_first_card_hours / sign_age_days
    无数据一律 null（不造 0）。
    """
    root_p = Path(root).expanduser().resolve()
    docs = discovery_docs(root_p)
    if group_filter:
        targets = [p.stem for p in docs if p.stem == group_filter]
    else:
        targets = [p.stem for p in docs]
    all_cards = load_fde_cards(root_p)
    per_group = [_group_metrics(root_p, g, all_cards) for g in targets]

    if group_filter:
        if not per_group:
            return {
                "schema": METRICS_SCHEMA, "group": group_filter,
                "cards_total": 0, "done": 0, "running": 0, "blocked": 0,
                "demo_covered_done": 0, "demo_coverage": None,
                "avg_done_seconds": None, "sign_to_first_card_hours": None,
                "sign_age_days": None,
            }
        m = dict(per_group[0])
    else:
        done = sum(g["done"] for g in per_group)
        covered = sum(g["demo_covered_done"] for g in per_group)
        # 平均完成时长按各 done 卡结果合并求平均
        all_cards_done = []
        for gname in targets:
            cards = [c for c in all_cards if card_matches_doc(c, gname)]
            all_cards_done.extend(
                c for c in cards
                if str(c.get("state") or "").strip().lower() == "done")
        durations = []
        for c in all_cards_done:
            tid = str(c.get("id") or "").strip()
            rp = root_p / "results" / f"{tid}.json" if tid else None
            if not rp or not rp.is_file():
                continue
            try:
                rd = json.loads(rp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            dur = rd.get("duration_s") if isinstance(rd, dict) else None
            if isinstance(dur, (int, float)) and not isinstance(dur, bool):
                durations.append(float(dur))
        avg_done_seconds = (round(sum(durations) / len(durations), 2)
                            if durations else None)
        valid_first = [g["sign_to_first_card_hours"] for g in per_group
                       if g["sign_to_first_card_hours"] is not None]
        sign_to_first = (round(sum(valid_first) / len(valid_first), 2)
                         if valid_first else None)
        # 签字距今取所有组里最新的有效签字事件
        latest_at = None
        for gname in targets:
            ev = _latest_sign_event(root_p, gname)
            dt = _parse_iso_dt(ev.get("at")) if ev else None
            if dt is not None and (latest_at is None or dt > latest_at):
                latest_at = dt
        sign_age_days = None
        if latest_at is not None:
            sign_age_days = int(
                (datetime.now(timezone.utc) - latest_at).total_seconds() // 86400)
        m = {
            "schema": METRICS_SCHEMA,
            "group": None,
            "cards_total": sum(g["cards_total"] for g in per_group),
            "done": done,
            "running": sum(g["running"] for g in per_group),
            "blocked": sum(g["blocked"] for g in per_group),
            "demo_covered_done": covered,
            "demo_coverage": (covered / done if done > 0 else None),
            "avg_done_seconds": avg_done_seconds,
            "sign_to_first_card_hours": sign_to_first,
            "sign_age_days": sign_age_days,
        }
    m["schema"] = METRICS_SCHEMA
    return m


def render_metrics(m: dict) -> str:
    """--metrics 缺省 Markdown 输出（简短表格/列表）。"""
    lines = [
        "# FDE 周期度量",
        "",
        f"- 组：{m.get('group') or '（全部组）'}",
        f"- 卡统计：total {m.get('cards_total', 0)} · done {m.get('done', 0)} · "
        f"running {m.get('running', 0)} · blocked {m.get('blocked', 0)}",
    ]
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
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# 指标台账与环比趋势（T-1455，fde.trend/v1）
# --------------------------------------------------------------------------- #
TREND_SCHEMA = "fde.trend/v1"
LEDGER_ENV = "HIVE_FDE_METRICS_LEDGER"
LEDGER_FIELDS = ("at", "group", "cards_total", "done", "running", "blocked",
                 "demo_covered_done", "demo_coverage", "avg_done_seconds")


def ledger_path() -> Path:
    """指标快照台账路径：HIVE_FDE_METRICS_LEDGER 或 ~/.hive/fde_metrics.jsonl。"""
    raw = str(os.environ.get(LEDGER_ENV) or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".hive" / "fde_metrics.jsonl"


def metrics_ledger_row(metrics: dict, group: str = "") -> dict:
    """把 fde.metrics/v1 压成台账一行（字段顺序固定）。"""
    m = metrics or {}
    return {
        "at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "group": str(group or ""),
        "cards_total": int(m.get("cards_total") or 0),
        "done": int(m.get("done") or 0),
        "running": int(m.get("running") or 0),
        "blocked": int(m.get("blocked") or 0),
        "demo_covered_done": int(m.get("demo_covered_done") or 0),
        "demo_coverage": m.get("demo_coverage"),
        "avg_done_seconds": m.get("avg_done_seconds"),
    }


def record_metrics(metrics: dict, group: str = "",
                   path: Path | None = None) -> dict:
    """追加一行 JSON 到指标台账（父目录自动建），返回写入的行对象。"""
    row = metrics_ledger_row(metrics, group)
    p = Path(path) if path is not None else ledger_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return row


def read_ledger(path: Path | None = None) -> list:
    """读台账；文件不存在返回 []；空行/坏 JSON/非对象行跳过。"""
    p = Path(path) if path is not None else ledger_path()
    if not p.is_file():
        return []
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        s = line.strip()
        if not s:
            continue
        try:
            data = json.loads(s)
        except ValueError:
            continue
        if isinstance(data, dict):
            out.append(data)
    return out


def _num_or_none(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _delta(cur: dict, prev: dict | None, key: str, ndigits: int | None = None):
    """cur[key] - prev[key]；任一缺失或非数值返回 None（不造 0）。"""
    if prev is None:
        return None
    a = _num_or_none((cur or {}).get(key))
    b = _num_or_none((prev or {}).get(key))
    if a is None or b is None:
        return None
    d = a - b
    return round(d, ndigits) if ndigits is not None else d


def build_trend(records: list, group: str = "", last: int = 5) -> dict:
    """最近 N 条记录 + 与上一条的 delta（首条或数据缺失 delta=null）。"""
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
    points = []
    prev = None
    for r in rows:
        p = {k: r.get(k) for k in LEDGER_FIELDS}
        p["done_delta"] = _delta(r, prev, "done")
        p["blocked_delta"] = _delta(r, prev, "blocked")
        p["avg_done_seconds_delta"] = _delta(r, prev, "avg_done_seconds", 2)
        p["demo_coverage_delta"] = _delta(r, prev, "demo_coverage", 6)
        points.append(p)
        prev = r
    return {"schema": TREND_SCHEMA, "group": g or None, "points": points}


def render_trend(trend: dict) -> str:
    """--trend 缺省 Markdown 表格。"""
    points = trend.get("points") or []
    lines = ["# FDE 指标趋势", ""]
    g = trend.get("group")
    lines.append(f"- 组：{g if g else '（全部行）'}")
    if not points:
        lines += ["", "（暂无指标记录）"]
        return "\n".join(lines) + "\n"

    def _cell(v) -> str:
        return "—" if v is None else str(v)

    lines += [
        "",
        "| at | group | cards_total | done | running | blocked | "
        "avg_done_seconds | demo_coverage | done_delta | blocked_delta | "
        "avg_done_seconds_delta | demo_coverage_delta |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for p in points:
        lines.append("| " + " | ".join(_cell(v) for v in [
            p.get("at"), p.get("group"), p.get("cards_total"), p.get("done"),
            p.get("running"), p.get("blocked"), p.get("avg_done_seconds"),
            p.get("demo_coverage"), p.get("done_delta"), p.get("blocked_delta"),
            p.get("avg_done_seconds_delta"), p.get("demo_coverage_delta"),
        ]) + " |")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="FDE 周报 / 进展摘要（只读；默认输出 Markdown）")
    ap.add_argument("--dir", default=".", help="协调仓路径（缺省 .）")
    ap.add_argument("--group", default="", help="只看指定 Discovery 组（同 series slug）")
    ap.add_argument("--json", action="store_true", help="输出结构化 JSON")
    ap.add_argument("--md", action="store_true", help="输出 Markdown（缺省行为）")
    ap.add_argument("--out", default="", help="把输出写入文件（UTF-8）")
    ap.add_argument("--limit", type=int, default=DEFAULT_LIMIT,
                    help=f"每类卡列表最多列出 N 条（缺省 {DEFAULT_LIMIT}；0=不限）")
    ap.add_argument("--metrics", action="store_true",
                    help="输出 FDE 周期度量（fde.metrics/v1；可与 --group/--json 组合）")
    ap.add_argument("--record", action="store_true",
                    help="与 --metrics 连用：把当前指标追加一行到快照台账"
                         "（HIVE_FDE_METRICS_LEDGER，缺省 ~/.hive/fde_metrics.jsonl）；"
                         "输出写入行（--record --json 输出该行 JSON）")
    ap.add_argument("--trend", action="store_true",
                    help="输出指标台账环比趋势（fde.trend/v1，纯只读；"
                         "可配 --group/--last/--json）")
    ap.add_argument("--last", type=int, default=5,
                    help="--trend 用：取最近 N 条记录（缺省 5）")
    args = ap.parse_args(argv)

    hive_dir = Path(args.dir).expanduser().resolve()
    if not hive_dir.is_dir():
        print(f"错误：协调仓目录不存在：{hive_dir}", file=sys.stderr)
        return 2
    if args.limit < 0:
        print("错误：--limit 不能为负数", file=sys.stderr)
        return 2
    if args.record and not args.metrics:
        print("错误：--record 需要与 --metrics 一起使用", file=sys.stderr)
        return 2
    if args.last < 0:
        print("错误：--last 不能为负数", file=sys.stderr)
        return 2
    group = str(args.group or "").strip()
    if group and not SLUG_RE.match(group):
        print(f"错误：非法组名 {group!r}（须为 1~32 位小写字母/数字/连字符）",
              file=sys.stderr)
        return 2

    if args.trend:
        trend = build_trend(read_ledger(), group=group, last=args.last)
        if args.json:
            text = json.dumps(trend, ensure_ascii=False, indent=2) + "\n"
        else:
            text = render_trend(trend)
        if args.out:
            out_path = Path(args.out).expanduser()
            if out_path.parent and not out_path.parent.exists():
                out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(text.encode("utf-8"))
        sys.stdout.write(text)
        return 0

    if args.metrics:
        docs = discovery_docs(hive_dir)
        if group and not any(p.stem == group for p in docs):
            print(f"错误：没有 Discovery 文档：discovery/{group}.md", file=sys.stderr)
            return 2
        metrics = build_metrics(hive_dir, group_filter=group or None)
        if args.record:
            try:
                row = record_metrics(metrics, group=group)
            except OSError as exc:
                print(f"错误：写指标台账失败：{exc}", file=sys.stderr)
                return 2
            text = json.dumps(row, ensure_ascii=False) + "\n"
            if args.out:
                out_path = Path(args.out).expanduser()
                if out_path.parent and not out_path.parent.exists():
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(text.encode("utf-8"))
            sys.stdout.write(text)
            return 0
        if args.json:
            text = json.dumps(metrics, ensure_ascii=False, indent=2) + "\n"
        else:
            text = render_metrics(metrics)
        if args.out:
            out_path = Path(args.out).expanduser()
            if out_path.parent and not out_path.parent.exists():
                out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(text.encode("utf-8"))
        sys.stdout.write(text)
        return 0

    digest = build_digest(hive_dir, group_filter=group or None, limit=args.limit)
    if group and not digest["groups"]:
        print(f"错误：没有 Discovery 文档：discovery/{group}.md", file=sys.stderr)
        return 2
    digest = apply_limit(digest, args.limit)
    if args.json:
        text = json.dumps(digest, ensure_ascii=False, indent=2) + "\n"
    else:
        text = render_md(digest)

    if args.out:
        out_path = Path(args.out).expanduser()
        if out_path.parent and not out_path.parent.exists():
            out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(text.encode("utf-8"))
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())