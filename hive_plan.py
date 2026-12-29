#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""轻量计划解析与变更记录登记（T-1389）。

只读解析 `plans/<组>-plan.md` 的 5 节与 `## 变更记录` 表；
`append_change` 在变更记录表最后一行后追加一行（单元格规范化、保持 LF）。
只用标准库。
"""

from __future__ import annotations

import json
import re
from datetime import datetime

PLAN_SECTIONS = ("当前假设", "本阶段目标", "验证路径", "明确不做", "变更记录")
_GROUP_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_CHANGE_HEADER_RE = re.compile(
    r"^\s*\|\s*日期\s*\|\s*变化\s*\|\s*原因\s*\|\s*影响\s*\|\s*$", re.MULTILINE)
_SECTION_RE = re.compile(r"^##\s+(.+?)\s*$")


class PlanError(ValueError):
    """计划文件 / 参数非法。"""


def validate_group(group) -> str:
    name = str(group or "").strip()
    if not _GROUP_RE.match(name):
        raise PlanError(
            f"非法计划组名 {group!r}：应为小写字母/数字/中划线，"
            "1-32 位且以字母或数字开头")
    return name


def validate_date(value) -> str:
    raw = str(value or "").strip()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", raw):
        raise PlanError(f"非法日期 {value!r}：应为 YYYY-MM-DD")
    try:
        datetime.strptime(raw, "%Y-%m-%d")
    except ValueError as exc:
        raise PlanError(f"非法日期 {value!r}：{exc}") from exc
    return raw


def default_date() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d")


def _norm_text_lines(text: str) -> list[str]:
    lines = str(text or "").splitlines()
    return lines


def has_change_table(text: str) -> bool:
    """与 scripts/fde_check.py 同口径：`## 变更记录` 节内含固定表头。"""
    m = re.search(r"^##\s*变更记录\s*$", str(text or ""), re.MULTILINE)
    if not m:
        return False
    tail = str(text)[m.end():]
    nxt = re.search(r"^##\s+\S", tail, re.MULTILINE)
    section = tail[:nxt.start()] if nxt else tail
    return bool(_CHANGE_HEADER_RE.search(section))


def _split_cells(line: str) -> list[str]:
    s = line.strip()
    if not (s.startswith("|") and s.endswith("|")) or len(s) < 2:
        return []
    return [c.strip() for c in s.strip("|").split("|")]


def _is_sep_row(cells: list[str]) -> bool:
    return bool(cells) and all(re.match(r"^:?-{2,}:?$", c or "") for c in cells)


def parse_plan(text: str) -> dict:
    """解析 5 节内容与变更记录表格行。"""
    src = str(text or "")
    lines = _norm_text_lines(src)
    title = ""
    for line in lines:
        if line.strip().startswith("# "):
            title = line.strip()[2:].strip()
            break
    sections: dict[str, str] = {name: "" for name in PLAN_SECTIONS}
    current: str | None = None
    buf: dict[str, list[str]] = {}
    for line in lines:
        m = _SECTION_RE.match(line)
        if m:
            heading = m.group(1).strip()
            if current is not None:
                sections[current] = "\n".join(buf.get(current, [])).strip()
            current = heading if heading in PLAN_SECTIONS else heading
            buf.setdefault(current, [])
            if current not in sections:
                sections[current] = ""
            continue
        if current is not None:
            buf.setdefault(current, []).append(line)
    if current is not None:
        sections[current] = "\n".join(buf.get(current, [])).strip()

    rows: list[dict] = []
    chg_lines = buf.get("变更记录", [])
    if has_change_table(src):
        header_idx = None
        for i, line in enumerate(chg_lines):
            if _CHANGE_HEADER_RE.match(line):
                header_idx = i
                break
        if header_idx is not None:
            for line in chg_lines[header_idx + 1:]:
                s = line.strip()
                if not s.startswith("|"):
                    break
                cells = _split_cells(line)
                if not cells or _is_sep_row(cells):
                    continue
                if len(cells) < 4:
                    continue
                rows.append({
                    "date": cells[0], "change": cells[1],
                    "reason": cells[2], "impact": cells[3],
                })
    return {
        "title": title,
        "sections": sections,
        "change_rows": rows,
        "has_change_table": has_change_table(src),
    }


def normalize_cell(value) -> str:
    s = str(value if value is not None else "")
    s = s.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    s = s.replace("|", "／")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def append_change(text: str, change: str, reason: str, impact: str,
                  date: str | None = None) -> str:
    """返回追加一行后的完整计划文本（不改入参文件）。"""
    src = str(text or "")
    if not has_change_table(src):
        raise PlanError(
            "计划缺少 `## 变更记录` 表头（| 日期 | 变化 | 原因 | 影响 |）；"
            "请按 plans/_template.md 补齐表头后再追加")
    date_s = validate_date(date if date is not None else default_date())
    vals = [normalize_cell(x) for x in (change, reason, impact)]
    if any(not v for v in vals):
        raise PlanError("--change / --reason / --impact 均不能为空")
    row = f"| {date_s} | {vals[0]} | {vals[1]} | {vals[2]} |"

    lines = _norm_text_lines(src)
    # 找 `## 变更记录` 标题行
    start = None
    for i, line in enumerate(lines):
        if re.match(r"^##\s*变更记录\s*$", line):
            start = i
            break
    if start is None:
        raise PlanError("计划缺少 `## 变更记录` 小节")
    header_idx = None
    for i in range(start + 1, len(lines)):
        if re.match(r"^##\s+\S", lines[i]):
            break
        if _CHANGE_HEADER_RE.match(lines[i]):
            header_idx = i
            break
    if header_idx is None:
        raise PlanError("计划 `## 变更记录` 缺少表头（| 日期 | 变化 | 原因 | 影响 |）")
    end = header_idx
    i = header_idx + 1
    while i < len(lines) and lines[i].strip().startswith("|"):
        end = i
        i += 1
    lines.insert(end + 1, row)
    out = "\n".join(lines)
    if not out.endswith("\n"):
        out += "\n"
    return out


def format_plan(group: str, parsed: dict) -> str:
    lines = [f"轻量计划：{group}"]
    if parsed.get("title"):
        lines.append(parsed["title"])
    for name in PLAN_SECTIONS:
        body = (parsed.get("sections") or {}).get(name) or "（空）"
        lines.append("")
        lines.append(f"## {name}")
        lines.append(body)
        if name == "变更记录":
            rows = parsed.get("change_rows") or []
            if rows:
                lines.append(f"（变更记录 {len(rows)} 行）")
    return "\n".join(lines)
