#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""FDE 一致性巡检（T-1379）：只读校验 Discovery 文档 ↔ 卡片 ↔ series 关联。

检查项（ERROR 阻断 / WARN 提示）：
  1. discovery_ref（去 #锚点）指向的 discovery/*.md 存在            → 缺失 ERROR
  2. 卡片 discovery_status 与文档机读行「当前状态」映射一致        → 不一致 ERROR
  3. 文档「关联任务组」与卡 series 一致                            → 缺失/不一致 ERROR
  4. FDE 卡缺 business_outcome                                     → ERROR
  5. discovery_status == signed 但 discovery_ref 为空              → ERROR
  6. 有 FDE 卡关联的组缺 plans/<组>-plan.md，或计划缺变更记录表    → WARN
  7. 非 FDE 卡不参与；discovery/_template.md、plans/_template.md 不参与；
     扫描跳过 tasks/archive/。

退出码：有 ERROR → 1；只有 WARN 或全绿 → 0；--strict 时 WARN 也返回 1。
只用标准库 + 复用 hive_fde.py；纯只读，不写、不改任何卡/文档。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import hive_fde  # noqa: E402


# --------------------------------------------------------------------------- #
# 解析
# --------------------------------------------------------------------------- #
def parse_frontmatter(text: str) -> dict:
    """轻量 frontmatter 解析（只需标量字段；不依赖第三方库）。"""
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


def read_card(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    card = parse_frontmatter(text)
    card.setdefault("id", path.stem)
    return card


def iter_card_files(hive_dir: Path) -> list[Path]:
    """tasks/*.md 与 tasks/<project>/*.md；跳过 tasks/archive/。"""
    tasks_dir = hive_dir / "tasks"
    if not tasks_dir.is_dir():
        return []
    out: list[Path] = []
    for p in sorted(tasks_dir.rglob("T-*.md")):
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


# --------------------------------------------------------------------------- #
# 检查
# --------------------------------------------------------------------------- #
def _issue(level: str, code: str, message: str, task: str = "") -> dict:
    return {"level": level, "code": code, "task": task, "message": message}


_CHANGE_HEADER_RE = re.compile(
    r"^\s*\|\s*日期\s*\|\s*变化\s*\|\s*原因\s*\|\s*影响\s*\|\s*$", re.MULTILINE)


def plan_has_change_table(text: str) -> bool:
    """计划含 `## 变更记录` 二级标题，且该节内有固定表头（日期/变化/原因/影响）。"""
    m = re.search(r"^##\s*变更记录\s*$", text, re.MULTILINE)
    if not m:
        return False
    tail = text[m.end():]
    nxt = re.search(r"^##\s+\S", tail, re.MULTILINE)
    section = tail[:nxt.start()] if nxt else tail
    return bool(_CHANGE_HEADER_RE.search(section))


def check_hive(hive_dir: Path) -> dict:
    """对协调仓做只读巡检，返回结构化结果。"""
    issues: list[dict] = []
    card_files = iter_card_files(hive_dir)
    fde_cards = 0
    groups: dict[str, dict] = {}

    for path in card_files:
        card = read_card(path)
        tid = str(card.get("id") or path.stem)
        if not hive_fde.is_fde_card(card):
            continue
        fde_cards += 1
        ref = str(card.get("discovery_ref") or "").strip()
        status = str(card.get("discovery_status") or "").strip().lower()
        outcome = str(card.get("business_outcome") or "").strip()
        series = str(card.get("series") or "").strip()

        # 4. FDE 卡缺 business_outcome → ERROR
        if not outcome:
            issues.append(_issue("ERROR", "missing_business_outcome",
                                 f"{tid} 是 FDE 卡但缺少 business_outcome", tid))

        # 5. signed 但 discovery_ref 为空 → ERROR
        if status == "signed" and not ref:
            issues.append(_issue("ERROR", "signed_without_ref",
                                 f"{tid} discovery_status=signed 但 discovery_ref 为空", tid))

        if not ref:
            continue

        # 1. discovery_ref 形状与文件存在
        try:
            norm = hive_fde.validate_discovery_ref(ref)
        except hive_fde.FdeError as exc:
            issues.append(_issue("ERROR", "invalid_discovery_ref",
                                 f"{tid} 的 discovery_ref 非法：{exc}", tid))
            continue
        rel_doc = norm.split("#", 1)[0]
        doc_path = hive_dir / rel_doc
        if not doc_path.is_file():
            issues.append(_issue("ERROR", "missing_discovery_doc",
                                 f"{tid} 引用的 Discovery 文档不存在：{rel_doc}", tid))
            continue

        try:
            doc_text = doc_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            issues.append(_issue("ERROR", "missing_discovery_doc",
                                 f"{tid} 的 Discovery 文档读不到：{rel_doc}（{exc}）", tid))
            continue
        doc = hive_fde.parse_discovery_doc(doc_text)

        # 2. 卡片 discovery_status 与文档机读行「当前状态」映射一致
        doc_status = doc.get("status") or ""
        if not doc_status:
            issues.append(_issue(
                "ERROR", "missing_doc_status",
                f"{tid} 引用的文档 {rel_doc} 缺少可识别的「> 当前状态：…」机读行", tid))
        elif status != doc_status:
            issues.append(_issue(
                "ERROR", "status_mismatch",
                f"{tid} discovery_status={status or '（空）'} 与文档当前状态 "
                f"{doc.get('status_raw') or '（空）'}→{doc_status} 不一致", tid))

        # 3. 文档「关联任务组」与卡 series 一致
        doc_series = str(doc.get("series") or "").strip()
        if not doc_series:
            issues.append(_issue(
                "ERROR", "missing_doc_series",
                f"{tid} 引用的文档 {rel_doc} 缺少「> 关联任务组：…」机读行", tid))
        elif not series:
            issues.append(_issue(
                "ERROR", "series_mismatch",
                f"{tid} 缺少 series，但文档关联任务组={doc_series}", tid))
        elif doc_series != series:
            issues.append(_issue(
                "ERROR", "series_mismatch",
                f"{tid} series={series} 与文档关联任务组={doc_series} 不一致", tid))

        # 记录有 FDE 卡关联的组，供第 6 项 WARN 用
        group = series or doc_series
        if group:
            groups.setdefault(group, {"tasks": []})["tasks"].append(tid)

    # 6. 有 FDE 卡关联的组缺计划 / 计划缺变更记录表 → WARN（按组去重）
    for group in sorted(groups):
        plan_path = hive_dir / "plans" / f"{group}-plan.md"
        tids = ",".join(groups[group]["tasks"])
        if not plan_path.is_file():
            issues.append(_issue(
                "WARN", "missing_plan",
                f"组 {group}（FDE 卡 {tids}）缺轻量计划 plans/{group}-plan.md"))
            continue
        try:
            plan_text = plan_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            plan_text = ""
        if not plan_has_change_table(plan_text):
            issues.append(_issue(
                "WARN", "plan_missing_change_log",
                f"组 {group} 的 plans/{group}-plan.md 缺「## 变更记录」表"
                f"（表头：| 日期 | 变化 | 原因 | 影响 |）"))

    # ---- T-1388：签字记录 / 哈希链 / 文档篡改 / 过期一致性 ----
    signed_groups: dict[str, list[str]] = {}
    for path in card_files:
        card = read_card(path)
        tid = str(card.get("id") or path.stem)
        if not hive_fde.is_fde_card(card):
            continue
        status = str(card.get("discovery_status") or "").strip().lower()
        if status != "signed":
            continue
        group = str(card.get("series") or "").strip()
        ref = str(card.get("discovery_ref") or "").strip()
        if ref:
            try:
                rel = hive_fde.validate_discovery_ref(ref).split("#", 1)[0]
                dp = hive_dir / rel
                if dp.is_file():
                    dtext = dp.read_text(encoding="utf-8", errors="replace")
                    doc = hive_fde.parse_discovery_doc(dtext)
                    group = str(doc.get("series") or "").strip() or group
            except (hive_fde.FdeError, OSError):
                pass
        if group:
            signed_groups.setdefault(group, []).append(tid)

    # 所有存在 sign.json 的组：链校验 + 文档 sha 一致性 + expire 一致性
    sign_groups: set[str] = set(signed_groups)
    disc_dir = hive_dir / "discovery"
    if disc_dir.is_dir():
        for sp in sorted(disc_dir.glob("*.sign.json")):
            sign_groups.add(sp.name[:-len(".sign.json")])

    for group in sorted(sign_groups):
        sign_path = disc_dir / f"{group}.sign.json"
        doc_path = disc_dir / f"{group}.md"
        if not sign_path.is_file():
            tids = ",".join(signed_groups.get(group, []))
            issues.append(_issue(
                "ERROR", "missing_sign_record",
                f"组 {group} 被 signed FDE 卡（{tids}）引用，但缺签字记录 "
                f"discovery/{group}.sign.json"))
            continue
        try:
            record = json.loads(sign_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            issues.append(_issue(
                "ERROR", "sign_chain_broken",
                f"组 {group} 的签字记录不是合法 JSON：{exc}"))
            continue
        vr = hive_fde.verify_sign_chain(record)
        if not vr.get("ok"):
            first = (vr.get("errors") or ["未知错误"])[0]
            issues.append(_issue(
                "ERROR", "sign_chain_broken",
                f"组 {group} 签字链校验失败：{first}"))
            continue
        latest = vr.get("latest") or {}
        if doc_path.is_file():
            doc_bytes = doc_path.read_bytes()
            import hashlib as _hashlib
            cur_sha = _hashlib.sha256(doc_bytes).hexdigest()
            ev_sha = str(latest.get("doc_sha256") or "")
            if ev_sha != cur_sha:
                issues.append(_issue(
                    "ERROR", "signed_doc_tampered",
                    f"组 {group} 签字后文档被改动（最新事件 doc_sha256="
                    f"{ev_sha[:12]}…，当前={cur_sha[:12]}…），需重新签字"))
        if str(latest.get("action") or "") == "expire":
            doc_status = ""
            if doc_path.is_file():
                try:
                    doc_status = hive_fde.parse_discovery_doc(
                        doc_path.read_text(encoding="utf-8", errors="replace")
                    ).get("status") or ""
                except OSError:
                    doc_status = ""
            if doc_status == "signed":
                issues.append(_issue(
                    "ERROR", "status_mismatch",
                    f"组 {group} 最新签字事件为 expire（已过期），"
                    f"但 Discovery 文档机读行仍为已签字"))
            tids = ",".join(signed_groups.get(group, []))
            if tids:
                issues.append(_issue(
                    "ERROR", "sign_not_active",
                    f"组 {group} 签字已过期，但 FDE 卡 {tids} 仍为 "
                    f"discovery_status=signed"))

    errors = sum(1 for i in issues if i["level"] == "ERROR")
    warnings = sum(1 for i in issues if i["level"] == "WARN")
    return {
        "dir": str(hive_dir),
        "cards_scanned": len(card_files),
        "fde_cards": fde_cards,
        "groups": sorted(groups),
        "errors": errors,
        "warnings": warnings,
        "issues": issues,
    }


# --------------------------------------------------------------------------- #
# 输出
# --------------------------------------------------------------------------- #
def format_text(result: dict, strict: bool) -> str:
    lines = [
        f"FDE 一致性巡检：{result['dir']}",
        f"卡片扫描 {result['cards_scanned']} 张（FDE 卡 {result['fde_cards']} 张）",
    ]
    for issue in result["issues"]:
        lines.append(f"{issue['level']} [{issue['code']}] {issue['message']}")
    verdict = "全部通过" if result["errors"] == 0 and not (
        strict and result["warnings"] > 0) else "未通过"
    lines.append(
        f"结果：{verdict}（{result['errors']} error，{result['warnings']} warn"
        + ("，strict" if strict else "") + "）")
    return "\n".join(lines)


def format_md(result: dict, strict: bool) -> str:
    lines = [
        "# FDE 一致性巡检",
        "",
        f"- 协调仓：`{result['dir']}`",
        f"- 扫描卡片：{result['cards_scanned']} 张（FDE 卡 {result['fde_cards']} 张）",
        f"- 结果：{result['errors']} error，{result['warnings']} warn"
        + ("（strict）" if strict else ""),
        "",
    ]
    if result["issues"]:
        lines += ["| 级别 | 代码 | 卡 | 说明 |", "|---|---|---|---|"]
        for issue in result["issues"]:
            lines.append(
                f"| {issue['level']} | {issue['code']} | "
                f"{issue['task'] or '-'} | {issue['message']} |")
    else:
        lines.append("全部通过（0 error，0 warn）。")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="FDE 一致性巡检（只读）")
    ap.add_argument("--dir", default=".", help="协调仓路径（缺省 .）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--md", action="store_true", help="输出 Markdown")
    ap.add_argument("--strict", action="store_true", help="WARN 也算失败")
    args = ap.parse_args(argv)

    hive_dir = Path(args.dir).expanduser().resolve()
    if not hive_dir.is_dir():
        print(f"错误：协调仓目录不存在：{hive_dir}", file=sys.stderr)
        return 2

    result = check_hive(hive_dir)
    failed = result["errors"] > 0 or (args.strict and result["warnings"] > 0)
    result["strict"] = bool(args.strict)
    result["ok"] = not failed

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.md:
        print(format_md(result, args.strict))
    else:
        print(format_text(result, args.strict))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
