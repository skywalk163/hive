#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""`hive fde brief <组>`：一页 FDE 简报（T-1420，只读，schema fde.brief/v1）。

T12 结论：Discovery 与轻量计划保持两份文档不合并（单一真源、审计清晰），
由本模块提供合并只读视图：Discovery/签字/会签/外部凭证/合同台账/租户/计划/卡统计。
纯标准库、纯只读，不改任何文件。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import hive_fde

BRIEF_SCHEMA = "fde.brief/v1"
RUNNING_STATES = ("assigned", "running", "submitted")
_CHANGE_HEADER_RE = re.compile(
    r"^\s*\|\s*日期\s*\|\s*变化\s*\|\s*原因\s*\|\s*影响\s*\|\s*$", re.MULTILINE)
_TID_RE = re.compile(r"^T-(\d+)$")
_SECTION_MAX = 80


class BriefError(ValueError):
    """简报生成失败（如 Discovery 组不存在）。"""


def _parse_frontmatter(text: str) -> dict:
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
        key, val = key.strip(), val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            out[key] = val
    return out


def _card_files(root: Path) -> list:
    tasks_dir = root / "tasks"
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


def _card_sort_key(cid: str):
    m = _TID_RE.match(cid)
    return (0, int(m.group(1)), cid) if m else (1, 0, cid)


def _cards_for_group(root: Path, group: str) -> list:
    cards = []
    doc_rel = f"discovery/{group}.md"
    for p in _card_files(root):
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        data = _parse_frontmatter(text)
        if not data or not hive_fde.is_fde_card(data):
            continue
        data.setdefault("id", p.stem)
        ref = str(data.get("discovery_ref") or "").strip()
        if ref:
            doc_part = ref.split("#", 1)[0].strip().replace("\\", "/")
            if doc_part != doc_rel:
                continue
        else:
            if str(data.get("series") or "").strip() != group:
                continue
        cards.append(data)
    cards.sort(key=lambda c: _card_sort_key(str(c.get("id") or "")))
    return cards


def _read_sign(root: Path, group: str) -> tuple[dict, list]:
    path = root / "discovery" / f"{group}.sign.json"
    if not path.is_file():
        return None, []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, []
    if not isinstance(data, dict):
        return None, []
    events = data.get("events")
    if not isinstance(events, list) or not events:
        return None, []
    last = events[-1] if isinstance(events[-1], dict) else {}
    latest = {
        "seq": last.get("seq"),
        "action": str(last.get("action") or ""),
        "at": str(last.get("at") or ""),
        "signer": str(last.get("signer") or ""),
        "role": str(last.get("role") or ""),
    }
    cs = last.get("cosigners")
    cosigners = list(cs) if isinstance(cs, list) else []
    return latest, cosigners


def _read_attest(root: Path, group: str) -> dict:
    path = root / "discovery" / f"{group}.attest.json"
    if not path.is_file():
        return {"exists": False, "count": 0, "latest": None}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        attests = data.get("attests") if isinstance(data, dict) else None
        if not isinstance(attests, list):
            attests = []
        latest = attests[-1] if attests and isinstance(attests[-1], dict) else None
        return {"exists": True, "count": len(attests), "latest": latest}
    except (OSError, ValueError) as exc:
        return {"exists": True, "count": 0, "latest": None, "error": str(exc)}


def _read_contract(root: Path, group: str):
    path = root / "contracts" / f"{group}.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _read_tenants(root: Path, group: str) -> list:
    tdir = root / "tenants"
    if not tdir.is_dir():
        return []
    out = []
    for p in sorted(tdir.glob("*.json")):
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        series = data.get("series")
        if isinstance(series, list) and group in [str(x) for x in series]:
            out.append(data)
    return out


def _parse_plan(root: Path, group: str) -> tuple[dict, list]:
    """解析轻量计划：5 节摘要（每节首行截断）+ 变更记录数 + 最近 5 条变更行。"""
    path = root / "plans" / f"{group}-plan.md"
    if not path.is_file():
        return {"exists": False, "sections": [], "change_count": 0}, []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {"exists": False, "sections": [], "change_count": 0}, []

    # 按二级标题切节
    sections_raw: list[tuple[str, str]] = []
    cur_title = None
    cur_lines: list[str] = []
    for line in text.splitlines():
        m = re.match(r"^##\s+(.+?)\s*$", line)
        if m:
            if cur_title is not None:
                sections_raw.append((cur_title, "\n".join(cur_lines)))
            cur_title, cur_lines = m.group(1), []
        elif cur_title is not None:
            cur_lines.append(line)
    if cur_title is not None:
        sections_raw.append((cur_title, "\n".join(cur_lines)))

    sections = []
    change_rows = []
    for title, body in sections_raw:
        first = ""
        for ln in body.splitlines():
            s = ln.strip()
            if s:
                first = s
                break
        if len(first) > _SECTION_MAX:
            first = first[:_SECTION_MAX] + "…"
        sections.append({"title": title, "summary": first})
        if title == "变更记录":
            for ln in body.splitlines():
                s = ln.strip()
                if not s.startswith("|") or _CHANGE_HEADER_RE.match(s):
                    continue
                cells = [c.strip() for c in s.strip("|").split("|")]
                if not cells or all(set(c) <= set("-: ") for c in cells):
                    continue
                if cells[0] == "日期":
                    continue
                cells += [""] * (4 - len(cells))
                change_rows.append({"date": cells[0], "change": cells[1],
                                    "reason": cells[2], "impact": cells[3]})
    plan = {"exists": True, "sections": sections,
            "change_count": len(change_rows)}
    return plan, change_rows[-5:]


def build_brief(root, group) -> dict:
    """生成一页 FDE 简报的结构化数据（只读，schema fde.brief/v1）。"""
    group_s = str(group or "").strip()
    if not re.match(r"^[a-z0-9][a-z0-9-]{0,31}$", group_s):
        raise BriefError(f"非法组名 {group_s!r}（须为 1~32 位小写字母/数字/连字符）")
    root_p = Path(root).expanduser().resolve()
    doc_path = root_p / "discovery" / f"{group_s}.md"
    if not doc_path.is_file():
        raise BriefError(f"没有 Discovery 文档：discovery/{group_s}.md")
    text = doc_path.read_text(encoding="utf-8", errors="replace")
    machine = hive_fde.parse_discovery_doc(text)

    latest_event, cosigners = _read_sign(root_p, group_s)
    signer = machine.get("signer") or ""
    if not signer and latest_event:
        signer = str(latest_event.get("signer") or "")

    cards = _cards_for_group(root_p, group_s)
    done_ids, running_ids, blocked_ids = [], [], []
    pending_demo, available_cards = [], []
    for c in cards:
        cid = str(c.get("id") or "")
        state = str(c.get("state") or "").strip().lower()
        demo_ref = str(c.get("demo_ref") or "").strip()
        if state == "done":
            done_ids.append(cid)
            if demo_ref:
                available_cards.append(cid)
            else:
                pending_demo.append(cid)
        elif state == "blocked":
            blocked_ids.append(cid)
        elif state in RUNNING_STATES:
            running_ids.append(cid)
    cards_stats = {
        "total": len(cards),
        "done": len(done_ids),
        "running": len(running_ids),
        "blocked": len(blocked_ids),
    }
    plan, recent_changes = _parse_plan(root_p, group_s)
    return {
        "schema": BRIEF_SCHEMA,
        "series": group_s,
        "doc": f"discovery/{group_s}.md",
        "status": machine.get("status") or "",
        "status_raw": machine.get("status_raw") or "",
        "signer": signer,
        "cosigners": cosigners,
        "latest_event": latest_event,
        "attest": _read_attest(root_p, group_s),
        "contract": _read_contract(root_p, group_s),
        "tenant": _read_tenants(root_p, group_s),
        "plan": plan,
        "cards": cards_stats,
        "blocked_cards": blocked_ids,
        "pending_demo": pending_demo,
        "available_cards": available_cards,
        "recent_changes": recent_changes,
    }


def _format_cosigners(cs) -> str:
    items = []
    for it in cs or []:
        if isinstance(it, dict):
            name = str(it.get("name") or "").strip()
            role = str(it.get("role") or "").strip()
            if name:
                items.append(f"{name}（{role}）" if role else name)
    return "、".join(items) if items else "无"


def format_brief(data: dict) -> str:
    """把 build_brief 的结构化数据渲染成一页 Markdown（只读视图）。"""
    lines = [
        f"# FDE 简报：{data.get('series')}",
        "",
        "## Discovery",
        f"- 文档：{data.get('doc')}",
        f"- 状态：{data.get('status_raw') or '（空）'}（{data.get('status') or '未知'}）",
        f"- 业务负责人签字：{data.get('signer') or '—'}",
        f"- 会签人：{_format_cosigners(data.get('cosigners'))}",
    ]
    ev = data.get("latest_event")
    if ev:
        lines.append(
            f"- 最新事件：{ev.get('action') or '—'}（seq={ev.get('seq')}）"
            f" @{ev.get('at') or '—'} by {ev.get('signer') or '—'}")
    else:
        lines.append("- 最新事件：无")

    lines += ["", "## 外部签署凭证"]
    att = data.get("attest") or {}
    if not att.get("exists"):
        lines.append("- 无（未登记外部签署凭证）")
    else:
        latest = att.get("latest") or {}
        lines.append(f"- 共 {att.get('count', 0)} 条；最近："
                     f"seq={latest.get('seq')} provider={latest.get('provider')} "
                     f"signer={latest.get('signer')} at={latest.get('at')}")

    lines += ["", "## 签约台账"]
    contract = data.get("contract")
    if not contract:
        lines.append("- 未建档")
    else:
        dels = contract.get("deliverables") or []
        lines.append(
            f"- 客户：{contract.get('customer') or '—'}；"
            f"合同号：{contract.get('contract_no') or '—'}；"
            f"状态：{contract.get('status') or '—'}")
        lines.append(
            f"- 范围：{contract.get('scope') or '—'}；"
            f"周期：{contract.get('start') or '—'}~{contract.get('end') or '—'}")
        lines.append("- 交付物：" + ("、".join(str(x) for x in dels) if dels else "无"))

    lines += ["", "## 所属租户"]
    tenants = data.get("tenant") or []
    if not tenants:
        lines.append("- 未归属")
    else:
        for t in tenants:
            lines.append(f"- {t.get('tenant') or '—'}（{t.get('name') or '—'}，"
                         f"{t.get('status') or '—'}）")

    lines += ["", "## 轻量计划"]
    plan = data.get("plan") or {}
    if not plan.get("exists"):
        lines.append("- 计划：无")
    else:
        lines.append(
            f"- 计划：plans/{data.get('series')}-plan.md"
            f"（变更记录 {plan.get('change_count', 0)} 条）")
        for sec in plan.get("sections") or []:
            lines.append(f"- {sec.get('title')}：{sec.get('summary') or '（空）'}")
        lines.append("- 最近变更：")
        recent = data.get("recent_changes") or []
        if not recent:
            lines.append("  - 无")
        else:
            for r in recent:
                lines.append(
                    f"  - {r.get('date')} | {r.get('change')} | "
                    f"{r.get('reason')} | {r.get('impact')}")

    c = data.get("cards") or {}
    lines += [
        "", "## 卡统计",
        f"- total：{c.get('total', 0)} · done：{c.get('done', 0)} · "
        f"running：{c.get('running', 0)} · blocked：{c.get('blocked', 0)}",
        "- 待补 demo：" + ("、".join(data.get("pending_demo") or []) or "无"),
        "- 已可用：" + ("、".join(data.get("available_cards") or []) or "无"),
    ]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# 多组简报汇总与落盘（T-1454，fde.brief.all/v1）
# --------------------------------------------------------------------------- #
ALL_SCHEMA = "fde.brief.all/v1"


def list_brief_groups(root) -> list:
    """discovery/ 下所有正式 Discovery 组名（跳过 _ 开头模板文件），按组名排序。"""
    ddir = Path(root).expanduser().resolve() / "discovery"
    if not ddir.is_dir():
        return []
    out = []
    for p in sorted(ddir.glob("*.md")):
        if not p.is_file() or p.name.startswith("_"):
            continue
        out.append(p.stem)
    return sorted(out)


def build_all_briefs(root) -> dict:
    """对 discovery/ 下所有正式组生成单组简报集合（只读，schema fde.brief.all/v1）。"""
    groups = [build_brief(root, g) for g in list_brief_groups(root)]
    return {"schema": ALL_SCHEMA, "groups": groups}


def format_all_briefs(data: dict) -> str:
    """多组简报的文本汇总：按组名分组，每组只列核心行。"""
    groups = data.get("groups") or []
    if not groups:
        return "# FDE 简报汇总\n\n（没有正式 Discovery 文档）\n"
    parts = ["# FDE 简报汇总"]
    for d in groups:
        c = d.get("cards") or {}
        block = [
            f"## 组：{d.get('series')}",
            "",
            f"- 状态：{d.get('status_raw') or '（空）'}（{d.get('status') or '未知'}）",
            f"- 业务负责人签字：{d.get('signer') or '—'}",
            f"- 卡统计：total {c.get('total', 0)} · done {c.get('done', 0)} · "
            f"running {c.get('running', 0)} · blocked {c.get('blocked', 0)}",
            "- 待补 demo：" + ("、".join(d.get("pending_demo") or []) or "无"),
            "- 已可用：" + ("、".join(d.get("available_cards") or []) or "无"),
        ]
        parts.append("\n".join(block))
    return "\n\n".join(parts) + "\n"