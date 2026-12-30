#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Discovery 生命周期查询与建档（T-1386）：`hive discovery list|show|new` 的数据层。

FDE v0.2 主线 A：把 Discovery 从「手改 Markdown」升级为可查询、可新建的生命周期工具。

- 纯标准库，与 ``hive_series.py`` 同风格；复用 ``hive_fde.parse_discovery_doc``
  的机读行口径，不改既有判定语义。
- 只读：``discovery_docs`` / ``load_doc`` / ``list_docs`` / ``show_doc``；
  唯一写入口：``new_doc``（读 ``discovery/_template.md`` 生成 ``discovery/<组>.md``，
  已存在则报错不覆盖；提交推送由 ``hive.py`` 的 ``commit_and_push`` 负责）。
- 组名规则沿用 series slug：``^[a-z0-9][a-z0-9-]{0,31}$``。

对外入口：

    DiscoveryError
    check_group_slug(value) -> str
    discovery_docs(root) -> list[Path]
    load_doc(root, path) -> dict
    list_docs(root) -> list[dict]
    show_doc(root, group) -> dict
    new_doc(root, group, scenario) -> str   # 返回相对协调仓的路径 discovery/<组>.md
    format_list(rows) -> str
    format_show(detail) -> str
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import hive_fde
import hive_series

SERIES_SLUG_RE = hive_series.SERIES_SLUG_RE  # 与 series 同一份正则，避免两处规则漂移
_GROUP_RULE = hive_series.SERIES_RULE

# list --json / show --json 的稳定字段（顺序即输出顺序）。
LIST_FIELDS = (
    "series", "status", "status_raw", "doc_series", "signer",
    "fde_cards", "plan_exists", "sign_record_exists",
)

TITLE_PLACEHOLDER = "<客户 / 业务场景名>"
SERIES_PLACEHOLDER = "<series 名>"

# T-1415：Discovery 8 字段（与 fde_check.DOC_FIELDS 同一口径，键名即字段名）。
DOC_FIELD_NAMES = (
    "客户原始诉求", "真实问题假设", "伪需求 / 排除项", "最小验证实验",
    "成功标准", "业务负责人签字", "当前状态", "关联任务组",
)


class DiscoveryError(ValueError):
    """组名 / 文档 / 模板不合法，或建档目标已存在。"""


def check_group_slug(value) -> str:
    """校验并归一化 Discovery 组名（与 series slug 同一规则）。"""
    if isinstance(value, (list, tuple)):
        if len(value) > 1:
            raise DiscoveryError("组名只能给一个")
        value = value[0] if value else None
    name = "" if value is None else str(value).strip()
    if not SERIES_SLUG_RE.match(name):
        raise DiscoveryError(
            f"非法组名 {name!r}：必须与 series 名同规则，{_GROUP_RULE}")
    return name


def _root(root) -> Path:
    return Path(root).expanduser().resolve()


def discovery_docs(root) -> list:
    """扫描 ``<协调仓>/discovery/*.md``，跳过 ``_template.md``；按文件名排序。"""
    ddir = _root(root) / "discovery"
    if not ddir.is_dir():
        return []
    out = []
    for p in sorted(ddir.glob("*.md")):
        if not p.is_file() or p.name == "_template.md":
            continue
        out.append(p)
    return out


# --------------------------------------------------------------------------- #
# 卡片 / 计划 / 签字记录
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


def _card_files(root) -> list:
    """``tasks/*.md``、``tasks/<project>/*.md``（含更深层）；跳过 ``tasks/archive/``。"""
    tasks_dir = _root(root) / "tasks"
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


def _load_cards(root) -> list:
    cards = []
    for p in _card_files(root):
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        data = parse_frontmatter(text)
        if not data:
            continue
        data.setdefault("id", p.stem)
        cards.append(data)
    return cards


def _card_tid(card: dict) -> str:
    return str(card.get("id") or "").strip()


def _card_matches_doc(card: dict, group: str, doc_rel: str) -> bool:
    """FDE 卡是否关联本文档：discovery_ref 指向本文档；无 ref 时退化为 series==组。"""
    ref = str(card.get("discovery_ref") or "").strip()
    if ref:
        doc_part = ref.split("#", 1)[0].strip().replace("\\", "/")
        return doc_part == doc_rel
    return str(card.get("series") or "").strip() == group


def _fde_cards_for(root, group: str, doc_rel: str) -> list:
    out = []
    for card in _load_cards(root):
        if not hive_fde.is_fde_card(card):
            continue
        if _card_matches_doc(card, group, doc_rel):
            out.append(_card_tid(card))
    return sorted(t for t in out if t)


_CHANGE_HEADER_RE = re.compile(
    r"^\s*\|\s*日期\s*\|\s*变化\s*\|\s*原因\s*\|\s*影响\s*\|\s*$", re.MULTILINE)


def count_plan_changes(root, group: str) -> tuple:
    """返回 ``(plan_exists, change_count)``；只数 ``## 变更记录`` 表的数据行。"""
    plan = _root(root) / "plans" / f"{group}-plan.md"
    if not plan.is_file():
        return False, 0
    try:
        text = plan.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return True, 0
    m = re.search(r"^##\s*变更记录\s*$", text, re.MULTILINE)
    if not m:
        return True, 0
    tail = text[m.end():]
    nxt = re.search(r"^##\s+\S", tail, re.MULTILINE)
    section = tail[:nxt.start()] if nxt else tail
    if not _CHANGE_HEADER_RE.search(section):
        return True, 0
    count = 0
    for line in section.splitlines():
        s = line.strip()
        if not s.startswith("|"):
            continue
        if _CHANGE_HEADER_RE.match(s):
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if not cells or all(set(c) <= set("-: ") for c in cells):
            continue
        if cells[0] == "日期":
            continue
        count += 1
    return True, count


def read_sign_record(root, group: str) -> dict | None:
    """读 ``discovery/<组>.sign.json`` 概要：events 数 + 最近事件 action/at/signer。"""
    path = _root(root) / "discovery" / f"{group}.sign.json"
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
# 续签提醒聚合（T-1547，fde.renewal/v1，纯只读）
# --------------------------------------------------------------------------- #
RENEWAL_SCHEMA = "fde.renewal/v1"


def _parse_iso_dt(value):
    """ISO8601 字符串 → UTC aware datetime；空/非法返回 None。"""
    s = str(value or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def renewal_due(root, days=30, now=None) -> dict:
    """聚合已签字 Discovery 组的签字龄期，标出超龄/待续签组（T-1547）。

    口径与 scripts/fde_check.py --max-sign-age-days（T-1491）一致：
      - 只看 discovery/*.md（跳过 _ 开头模板）且文档机读行状态为 signed；
      - 读 discovery/<组>.sign.json，签字哈希链校验须通过；
      - 最新事件 action 为 sign/renew，at 可解析；
      - age_days = (now - at) 的天数；age_days > days 记 due=True。
    缺 sign.json / 链坏 / 最新事件非 sign|renew / 时间不可解析的组跳过
    （这些由 fde_check 的缺签字记录 / 链校验规则负责报错）。
    返回 fde.renewal/v1：{schema, days, groups:[{series, signer, signed_at,
    age_days, due}]}，按超龄天数从大到小（同天按组名）排序。
    """
    try:
        days_n = int(days)
    except (TypeError, ValueError) as exc:
        raise DiscoveryError(
            f"非法 --days {days!r}：必须是整数天数") from exc
    if days_n < 0:
        raise DiscoveryError("--days 不能为负数")
    root_p = _root(root)
    now_dt = now if isinstance(now, datetime) else datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    now_dt = now_dt.astimezone(timezone.utc)
    groups_out = []
    disc_dir = root_p / "discovery"
    if disc_dir.is_dir():
        for dp in sorted(disc_dir.glob("*.md")):
            if not dp.is_file() or dp.name.startswith("_"):
                continue
            group = dp.stem
            try:
                dtext = dp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            doc = hive_fde.parse_discovery_doc(dtext)
            if str(doc.get("status") or "") != "signed":
                continue
            sign_path = disc_dir / f"{group}.sign.json"
            if not sign_path.is_file():
                continue
            try:
                rec = json.loads(sign_path.read_text(encoding="utf-8"))
                vr = hive_fde.verify_sign_chain(rec)
            except (OSError, ValueError):
                continue
            if not vr.get("ok"):
                continue
            latest = vr.get("latest") or {}
            if str(latest.get("action") or "") not in ("sign", "renew"):
                continue
            sig_dt = _parse_iso_dt(latest.get("at"))
            if sig_dt is None:
                continue
            age_days = (now_dt - sig_dt).total_seconds() / 86400.0
            groups_out.append({
                "series": group,
                "signer": str(latest.get("signer") or ""),
                "signed_at": str(latest.get("at") or ""),
                "age_days": round(age_days, 2),
                "due": bool(age_days > float(days_n)),
            })
    groups_out.sort(key=lambda g: (-float(g.get("age_days") or 0.0),
                                   str(g.get("series") or "")))
    return {"schema": RENEWAL_SCHEMA, "days": days_n, "groups": groups_out}


def format_renewal_due(data: dict) -> str:
    """renewal-due 的人类可读摘要（不打印任何 key 内容）。"""
    days = data.get("days")
    groups = data.get("groups") or []
    due_n = sum(1 for g in groups if g.get("due"))
    lines = [
        f"FDE 续签提醒（{data.get('schema') or RENEWAL_SCHEMA}，阈值 {days} 天）："
        f"已签字组 {len(groups)} 个，待续签 {due_n} 个",
    ]
    if not groups:
        lines.append("（没有已签字的 Discovery 组）")
        return "\n".join(lines)
    for g in groups:
        tag = "DUE" if g.get("due") else "OK "
        lines.append(
            f"[{tag}] {g.get('series')}：最新签字 {g.get('signer') or '—'} "
            f"@{g.get('signed_at') or '—'}，已 {g.get('age_days')} 天")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 8 字段表格
# --------------------------------------------------------------------------- #
def parse_field_rows(text: str) -> list:
    """解析 Discovery 文档「字段说明」表格里的 ``| 字段 | 内容 | …`` 行。

    有 ``## 字段说明`` 二级节时只解析该节（避免把 v0.2 可选的业务术语表等
    其它表格误认成 8 字段）；没有该节时退回全文档表格行。
    返回 ``[{"field": 字段名, "content": 第二列原文}, ...]``。
    """
    raw = str(text or "")
    m = re.search(r"^##\s*字段说明\s*$", raw, re.MULTILINE)
    scope = raw
    if m:
        tail = raw[m.end():]
        nxt = re.search(r"^##\s+\S", tail, re.MULTILINE)
        scope = tail[:nxt.start()] if nxt else tail
    out = []
    for line in scope.splitlines():
        s = line.strip()
        if not s.startswith("|"):
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if len(cells) < 2:
            continue
        head = cells[0]
        if not head or head == "字段":
            continue
        if all(set(c) <= set("-: ") for c in cells):
            continue
        out.append({"field": head, "content": cells[1]})
    return out


def _norm_doc_field(name) -> str:
    s = str(name or "").strip().strip("*").strip()
    s = s.replace("·", "/").replace("／", "/")
    if "排除项" in s:
        return "伪需求 / 排除项"
    return s


def parse_doc_field_values(text) -> dict:
    """解析 8 字段的当前值（表格行或 - 字段：内容 都兼容），返回字段名→值。"""
    out: dict = {}
    for item in parse_field_rows(text):
        key = _norm_doc_field(item.get("field"))
        if key in DOC_FIELD_NAMES and key not in out:
            out[key] = str(item.get("content") or "").strip()
    for line in str(text or "").splitlines():
        m = re.match(r"^\s*[-*]\s*(.+?)\s*[：:]\s*(.*)$", line)
        if m:
            key = _norm_doc_field(m.group(1))
            if key in DOC_FIELD_NAMES and key not in out:
                out[key] = m.group(2).strip()
    return out


def field_digests_of(text) -> dict:
    """对 8 字段逐项算 sha256(值.strip().encode("utf-8"))（T-1415）。"""
    values = parse_doc_field_values(text)
    return {
        name: hashlib.sha256(
            str(values.get(name, "")).strip().encode("utf-8")).hexdigest()
        for name in DOC_FIELD_NAMES
    }


def parse_cosigner(value) -> tuple:
    """解析 ``--cosigner "姓名:角色"``（T-1416）；非法格式抛 DiscoveryError。"""
    raw = str(value or "").strip()
    if not raw:
        raise DiscoveryError("--cosigner 不能为空（格式：姓名:角色）")
    m = re.match(r"^([^:：]+)[:：]([^:：]+)$", raw)
    if not m:
        raise DiscoveryError(f"非法 --cosigner {raw!r}：格式必须为 姓名:角色")
    name, role = m.group(1).strip(), m.group(2).strip()
    if not name or not role:
        raise DiscoveryError(f"非法 --cosigner {raw!r}：姓名和角色都不能为空")
    return name, role


def normalize_cosigners(cosigners) -> list:
    """把 cosigners（字符串 `姓名:角色` 或 (name, role)）归一成事件里的对象数组。"""
    out = []
    for item in cosigners or []:
        if isinstance(item, (tuple, list)) and len(item) == 2:
            name = str(item[0] or "").strip()
            role = str(item[1] or "").strip()
            if not name or not role:
                raise DiscoveryError("--cosigner 姓名和角色都不能为空")
        else:
            name, role = parse_cosigner(item)
        out.append({"name": name, "role": role})
    return out


def _read_latest_cosigners(root_p: Path, group: str) -> list:
    """从 discovery/<组>.sign.json 最新事件读会签人（T-1416）；不改变 sign_record 形状。"""
    path = root_p / "discovery" / f"{group}.sign.json"
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    events = data.get("events") if isinstance(data, dict) else None
    if not isinstance(events, list) or not events or not isinstance(events[-1], dict):
        return []
    cs = events[-1].get("cosigners")
    return list(cs) if isinstance(cs, list) else []


# --------------------------------------------------------------------------- #
# 读取 / 汇总
# --------------------------------------------------------------------------- #
def load_doc(root, path) -> dict:
    """解析一份 Discovery 文档 + 关联统计，返回明细字典（show --json 的基础）。"""
    root_p = _root(root)
    p = Path(path)
    if not p.is_absolute():
        p = root_p / p
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise DiscoveryError(f"Discovery 文档读不到：{p}（{exc}）") from exc
    group = p.stem
    doc_rel = f"discovery/{p.name}"
    machine = hive_fde.parse_discovery_doc(text)
    fde_tids = _fde_cards_for(root_p, group, doc_rel)
    plan_exists, plan_changes = count_plan_changes(root_p, group)
    sign_record = read_sign_record(root_p, group)
    detail = {
        "series": group,
        "doc": doc_rel,
        "status": machine.get("status", ""),
        "status_raw": machine.get("status_raw", ""),
        "doc_series": machine.get("series", ""),
        "signer": machine.get("signer", ""),
        "cosigners": _read_latest_cosigners(root_p, group),
        "fde_cards": len(fde_tids),
        "plan_exists": bool(plan_exists),
        "sign_record_exists": sign_record is not None,
        "card_ids": fde_tids,
        "plan_changes": int(plan_changes),
        "sign_record": sign_record,
        "machine": dict(machine),
        "fields": parse_field_rows(text),
    }
    return detail


def _list_row(detail: dict) -> dict:
    row = {k: detail[k] for k in LIST_FIELDS}
    row["doc"] = detail["doc"]
    return row


def list_docs(root) -> list:
    """所有正式 Discovery 文档的列表行（按组名排序）。"""
    rows = []
    for p in discovery_docs(root):
        rows.append(_list_row(load_doc(root, p)))
    rows.sort(key=lambda r: r["series"])
    return rows


def show_doc(root, group) -> dict:
    """单组详情；文档不存在抛 DiscoveryError。"""
    name = check_group_slug(group)
    path = _root(root) / "discovery" / f"{name}.md"
    if not path.is_file():
        raise DiscoveryError(f"没有 Discovery 文档：discovery/{name}.md")
    return load_doc(root, path)


# --------------------------------------------------------------------------- #
# 建档
# --------------------------------------------------------------------------- #
def new_doc(root, group, scenario) -> str:
    """按 ``discovery/_template.md`` 生成 ``discovery/<组>.md``；已存在报错不覆盖。

    返回相对协调仓的路径（POSIX 风格，如 ``discovery/demo-group.md``）。
    """
    name = check_group_slug(group)
    scene = " ".join(str(scenario or "").split())
    if not scene:
        raise DiscoveryError("--scenario 不能为空：请给出业务场景名")
    root_p = _root(root)
    tpl = root_p / "discovery" / "_template.md"
    if not tpl.is_file():
        raise DiscoveryError("缺少模板 discovery/_template.md，无法新建 Discovery 文档")
    dst = root_p / "discovery" / f"{name}.md"
    if dst.exists():
        raise DiscoveryError(
            f"Discovery 文档已存在：discovery/{name}.md（不覆盖已有文档）")
    text = tpl.read_text(encoding="utf-8", errors="replace")
    if TITLE_PLACEHOLDER not in text or SERIES_PLACEHOLDER not in text:
        raise DiscoveryError(
            "discovery/_template.md 缺少占位符 "
            f"{TITLE_PLACEHOLDER} 或 {SERIES_PLACEHOLDER}，无法生成新文档")
    # 换行归一成 LF（fde.sign/v1 的 doc_sha256 按字节计算，Windows 下也须一致）。
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace(TITLE_PLACEHOLDER, scene)
    text = text.replace(SERIES_PLACEHOLDER, name)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(text.encode("utf-8"))
    return f"discovery/{name}.md"


# --------------------------------------------------------------------------- #
# 文本输出
# --------------------------------------------------------------------------- #
def _yes_no(flag) -> str:
    return "有" if flag else "无"


def _format_cosigners(cosigners) -> str:
    items = []
    for item in cosigners or []:
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
            role = str(item.get("role") or "").strip()
            if name:
                items.append(f"{name}（{role}）" if role else name)
    return "、".join(items) if items else "无"


def format_list(rows: list) -> str:
    if not rows:
        return "（discovery/ 下没有正式 Discovery 文档）"
    lines = ["组\t状态\t关联任务组\t签字人\tFDE卡\t计划\t签字记录"]
    for r in rows:
        status = r.get("status") or "未知"
        label = f"{r.get('status_raw') or '（空）'}（{status}）"
        lines.append("\t".join([
            str(r.get("series") or "—"),
            label,
            str(r.get("doc_series") or "—"),
            str(r.get("signer") or "—"),
            str(r.get("fde_cards", 0)),
            _yes_no(r.get("plan_exists")),
            _yes_no(r.get("sign_record_exists")),
        ]))
    return "\n".join(lines)


def format_show(detail: dict) -> str:
    status = detail.get("status") or "未知"
    rec = detail.get("sign_record")
    if rec is None:
        rec_text = "无"
    elif rec.get("error"):
        rec_text = f"存在但解析失败（{rec.get('error')}）"
    else:
        latest = rec.get("latest") or {}
        if latest:
            rec_text = (f"events={rec.get('events', 0)}，最近 "
                        f"{latest.get('action') or '—'} @{latest.get('at') or '—'} "
                        f"by {latest.get('signer') or '—'}")
        else:
            rec_text = f"events={rec.get('events', 0)}（无事件）"
    lines = [
        f"Discovery 文档：{detail.get('doc')}（组 {detail.get('series')}）",
        f"当前状态：{detail.get('status_raw') or '（空）'}（{status}）",
        f"关联任务组：{detail.get('doc_series') or '—'}",
        f"业务负责人签字：{detail.get('signer') or '—'}",
        f"会签人：{_format_cosigners(detail.get('cosigners'))}",
        f"FDE 卡：{detail.get('fde_cards', 0)} 张"
        + (f"（{'、'.join(detail.get('card_ids') or [])}）"
           if detail.get("card_ids") else ""),
        f"计划：{'plans/' + str(detail.get('series')) + '-plan.md' if detail.get('plan_exists') else '无'}"
        f"，变更记录 {detail.get('plan_changes', 0)} 条",
        f"签字记录："
        f"{'discovery/' + str(detail.get('series')) + '.sign.json，' if detail.get('sign_record_exists') else ''}"
        f"{rec_text}",
        "",
        "机读行：",
        f"> 当前状态：{detail.get('status_raw') or '（空）'}",
        f"> 关联任务组：{detail.get('doc_series') or '（空）'}",
        f"> 业务负责人签字：{detail.get('signer') or '（空）'}",
        "",
        "8 字段表格：",
    ]
    fields = detail.get("fields") or []
    if fields:
        for item in fields:
            lines.append(f"| {item.get('field')} | {item.get('content')} |")
    else:
        lines.append("（未解析到 | 字段 | 内容 | 行）")
    return "\n".join(lines)


if __name__ == "__main__":  # pragma: no cover —— 手工排查用
    import sys
    root = sys.argv[1] if len(sys.argv) > 1 else "."
    print(format_list(list_docs(root)))

# --------------------------------------------------------------------------- #
# 签字 / 过期 / 审计链（T-1387，fde.sign/v1）
# --------------------------------------------------------------------------- #
def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _doc_rel(group: str) -> str:
    return f"discovery/{group}.md"


def _sign_rel(group: str) -> str:
    return f"discovery/{group}.sign.json"


def _set_machine_value(text: str, key: str, value: str) -> str:
    lines = str(text or "").splitlines()
    pat = re.compile(r"^\s*>\s*" + re.escape(key) + r"\s*[：:]\s*.*$")
    for i, line in enumerate(lines):
        if pat.match(line):
            lines[i] = f"> {key}：{value}"
            return "\n".join(lines) + "\n"
    # 机读行缺失时补在末尾机读块附近（模板/正式文档一般都有，仅兜底）。
    lines.append(f"> {key}：{value}")
    return "\n".join(lines) + "\n"


def _set_table_row_value(text: str, field: str, value: str) -> str:
    lines = str(text or "").splitlines()
    changed = False
    out = []
    for line in lines:
        s = line.strip()
        if s.startswith("|") and s.endswith("|"):
            cells = [c.strip() for c in s.strip("|").split("|")]
            if cells and cells[0] == field and len(cells) >= 2:
                cells[1] = value
                out.append("| " + " | ".join(cells) + " |")
                changed = True
                continue
        out.append(line)
    return "\n".join(out) + "\n"


def _load_sign_record(sign_path: Path) -> dict:
    try:
        data = json.loads(sign_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise DiscoveryError(f"签字记录读不到或不是合法 JSON：{sign_path.name}（{exc}）") from exc
    if not isinstance(data, dict) or not isinstance(data.get("events"), list):
        raise DiscoveryError(f"签字记录结构非法：{sign_path.name}（缺 events 数组）")
    return data


def _write_sign_record(sign_path: Path, record: dict) -> None:
    sign_path.parent.mkdir(parents=True, exist_ok=True)
    sign_path.write_bytes(
        (json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def _require_doc_machine(root: Path, name: str):
    doc_path = root / "discovery" / f"{name}.md"
    if not doc_path.is_file():
        raise DiscoveryError(f"没有 Discovery 文档：discovery/{name}.md")
    text = doc_path.read_text(encoding="utf-8")
    machine = hive_fde.parse_discovery_doc(text)
    if not machine.get("status_raw") or not machine.get("series"):
        raise DiscoveryError(
            f"Discovery 文档缺少机读行（当前状态 / 关联任务组）：discovery/{name}.md")
    return doc_path, text, machine


def sign_doc(root, group, by, role, note="", cosigners=None) -> dict:
    """签字并追加 fde.sign/v1 sign 事件；更新机读行与 8 字段表格。"""
    name = check_group_slug(group)
    root_p = _root(root)
    signer = str(by or "").strip()
    role_s = str(role or "").strip()
    if not signer:
        raise DiscoveryError("--by 不能为空：签字人姓名必填")
    if not role_s:
        raise DiscoveryError("--role 不能为空：签字人角色必填")
    note_s = str(note or "").strip()
    cs = normalize_cosigners(cosigners)
    doc_path, text, _machine = _require_doc_machine(root_p, name)

    text = _set_machine_value(text, "当前状态", "已签字")
    text = _set_machine_value(text, "业务负责人签字", f"{signer}（{role_s}）")
    text = _set_table_row_value(text, "业务负责人签字", f"{signer}（{role_s}）")
    text = _set_table_row_value(text, "当前状态", "已签字")
    doc_bytes = text.encode("utf-8")
    doc_path.write_bytes(doc_bytes)
    sha = hashlib.sha256(doc_bytes).hexdigest()
    digests = field_digests_of(text)

    sign_path = root_p / "discovery" / f"{name}.sign.json"
    if sign_path.exists():
        record = _load_sign_record(sign_path)
        if str(record.get("schema") or "") not in ("", "fde.sign/v1"):
            raise DiscoveryError(f"签字记录 schema 非 fde.sign/v1：{record.get('schema')!r}")
        if record.get("series") and str(record.get("series")) != name:
            raise DiscoveryError(f"签字记录 series={record.get('series')!r} 与组 {name} 不一致")
        if record.get("doc") and str(record.get("doc")) != _doc_rel(name):
            raise DiscoveryError(f"签字记录 doc={record.get('doc')!r} 与 {_doc_rel(name)} 不一致")
        vr = hive_fde.verify_sign_chain(record)
        if not vr["ok"]:
            raise DiscoveryError("现有签字链校验失败：" + (vr["errors"][0] if vr["errors"] else "未知错误"))
        events = record.get("events") or []
    else:
        record = {"schema": "fde.sign/v1", "series": name,
                  "doc": _doc_rel(name), "events": []}
        events = []
    prev_hash = str(events[-1].get("hash") or "") if events else ""
    event = {
        "seq": len(events) + 1,
        "action": "sign",
        "signer": signer,
        "role": role_s,
        "at": _now_iso(),
        "note": note_s,
        "doc_sha256": sha,
        "prev_hash": prev_hash,
        "field_digests": digests,
    }
    if cs:
        event["cosigners"] = cs
    event["hash"] = hive_fde.sign_event_hash(event)
    events.append(event)
    record = {"schema": "fde.sign/v1", "series": name,
              "doc": _doc_rel(name), "events": events}
    _write_sign_record(sign_path, record)
    return {
        "series": name, "doc": _doc_rel(name), "sign_json": _sign_rel(name),
        "seq": event["seq"], "action": "sign", "signer": signer,
        "role": role_s, "note": note_s, "at": event["at"],
        "cosigners": list(cs),
        "doc_sha256": sha, "hash": event["hash"],
    }


def expire_doc(root, group, reason, by="") -> dict:
    """把 Discovery 置为已过期，并追加 fde.sign/v1 expire 事件（链延续）。"""
    name = check_group_slug(group)
    root_p = _root(root)
    reason_s = str(reason or "").strip()
    if not reason_s:
        raise DiscoveryError("--reason 不能为空：过期原因必填")
    operator = str(by or "").strip()
    doc_path, text, _machine = _require_doc_machine(root_p, name)
    sign_path = root_p / "discovery" / f"{name}.sign.json"
    if not sign_path.is_file():
        raise DiscoveryError(f"没有签字记录 discovery/{name}.sign.json，无法登记过期")
    record = _load_sign_record(sign_path)
    vr = hive_fde.verify_sign_chain(record)
    if not vr["ok"]:
        raise DiscoveryError("现有签字链校验失败：" + (vr["errors"][0] if vr["errors"] else "未知错误"))
    events = list(record.get("events") or [])

    text = _set_machine_value(text, "当前状态", "已过期")
    text = _set_table_row_value(text, "当前状态", "已过期")
    doc_bytes = text.encode("utf-8")
    doc_path.write_bytes(doc_bytes)
    sha = hashlib.sha256(doc_bytes).hexdigest()

    prev_hash = str(events[-1].get("hash") or "") if events else ""
    event = {
        "seq": len(events) + 1,
        "action": "expire",
        "signer": operator,
        "role": "",
        "at": _now_iso(),
        "note": reason_s,
        "doc_sha256": sha,
        "prev_hash": prev_hash,
    }
    event["hash"] = hive_fde.sign_event_hash(event)
    events.append(event)
    record = {"schema": "fde.sign/v1", "series": name,
              "doc": _doc_rel(name), "events": events}
    _write_sign_record(sign_path, record)
    return {
        "series": name, "doc": _doc_rel(name), "sign_json": _sign_rel(name),
        "seq": event["seq"], "action": "expire", "signer": operator,
        "reason": reason_s, "at": event["at"],
        "doc_sha256": sha, "hash": event["hash"],
    }


def _latest_effective_event(events: list):
    """最新一条 sign/renew 有效签字事件（忽略 expire）；没有返回 None。"""
    for ev in reversed(events or []):
        if isinstance(ev, dict) and str(ev.get("action") or "") in ("sign", "renew"):
            return ev
    return None


def renew_doc(root, group, by, role, note="", cosigners=None) -> dict:
    """续签（T-1415/T-1416）：要求最新事件为有效签字（sign/renew；expire 拒绝）。

    重新写机读行/字段表（当前状态=已签字、业务负责人签字=by（role））→
    重算文档字节 sha256 → 追加 action="renew" 事件（含 field_digests 与可选
    cosigners，链延续）。
    """
    name = check_group_slug(group)
    root_p = _root(root)
    signer = str(by or "").strip()
    role_s = str(role or "").strip()
    if not signer:
        raise DiscoveryError("--by 不能为空：续签人姓名必填")
    if not role_s:
        raise DiscoveryError("--role 不能为空：续签人角色必填")
    note_s = str(note or "").strip()
    cs = normalize_cosigners(cosigners)
    doc_path, text, _machine = _require_doc_machine(root_p, name)
    sign_path = root_p / "discovery" / f"{name}.sign.json"
    if not sign_path.is_file():
        raise DiscoveryError(f"没有签字记录 discovery/{name}.sign.json，无法续签")
    record = _load_sign_record(sign_path)
    if str(record.get("schema") or "") not in ("", "fde.sign/v1"):
        raise DiscoveryError(f"签字记录 schema 非 fde.sign/v1：{record.get('schema')!r}")
    vr = hive_fde.verify_sign_chain(record)
    if not vr["ok"]:
        raise DiscoveryError("现有签字链校验失败：" + (vr["errors"][0] if vr["errors"] else "未知错误"))
    events = list(record.get("events") or [])
    if not events:
        raise DiscoveryError(f"签字记录 discovery/{name}.sign.json 没有事件，无法续签")
    last = events[-1] if isinstance(events[-1], dict) else {}
    last_action = str(last.get("action") or "")
    if last_action == "expire":
        raise DiscoveryError(
            f"组 {name} 最新签字事件为 expire（已过期），不能续签；请重新签字（sign）")
    if last_action not in ("sign", "renew"):
        raise DiscoveryError(
            f"组 {name} 最新事件不是有效签字（action={last_action!r}），不能续签")

    text = _set_machine_value(text, "当前状态", "已签字")
    text = _set_machine_value(text, "业务负责人签字", f"{signer}（{role_s}）")
    text = _set_table_row_value(text, "业务负责人签字", f"{signer}（{role_s}）")
    text = _set_table_row_value(text, "当前状态", "已签字")
    doc_bytes = text.encode("utf-8")
    doc_path.write_bytes(doc_bytes)
    sha = hashlib.sha256(doc_bytes).hexdigest()
    digests = field_digests_of(text)

    prev_hash = str(last.get("hash") or "")
    event = {
        "seq": len(events) + 1,
        "action": "renew",
        "signer": signer,
        "role": role_s,
        "at": _now_iso(),
        "note": note_s,
        "doc_sha256": sha,
        "prev_hash": prev_hash,
        "field_digests": digests,
    }
    if cs:
        event["cosigners"] = cs
    event["hash"] = hive_fde.sign_event_hash(event)
    events.append(event)
    record = {"schema": "fde.sign/v1", "series": name,
              "doc": _doc_rel(name), "events": events}
    _write_sign_record(sign_path, record)
    return {
        "series": name, "doc": _doc_rel(name), "sign_json": _sign_rel(name),
        "seq": event["seq"], "action": "renew", "signer": signer,
        "role": role_s, "note": note_s, "at": event["at"],
        "cosigners": list(cs),
        "doc_sha256": sha, "hash": event["hash"],
    }


def diff_doc(root, group) -> dict:
    """当前文档 vs 最新 sign/renew 事件（T-1415，纯只读）。

    返回 changed / doc_sha256_changed / changed_fields（旧事件无 field_digests
    时为 null）/ current_fields；旧事件缺 field_digests 不崩。
    """
    name = check_group_slug(group)
    root_p = _root(root)
    doc_path = root_p / "discovery" / f"{name}.md"
    if not doc_path.is_file():
        raise DiscoveryError(f"没有 Discovery 文档：discovery/{name}.md")
    text = doc_path.read_text(encoding="utf-8", errors="replace")
    current_fields = parse_doc_field_values(text)
    current_digests = field_digests_of(text)
    cur_sha = hashlib.sha256(doc_path.read_bytes()).hexdigest()

    sign_path = root_p / "discovery" / f"{name}.sign.json"
    if not sign_path.is_file():
        raise DiscoveryError(f"没有签字记录 discovery/{name}.sign.json，无法对比")
    record = _load_sign_record(sign_path)
    vr = hive_fde.verify_sign_chain(record)
    if not vr["ok"]:
        raise DiscoveryError("现有签字链校验失败：" + (vr["errors"][0] if vr["errors"] else "未知错误"))
    events = list(record.get("events") or [])
    ev = _latest_effective_event(events)
    if ev is None:
        raise DiscoveryError(f"组 {name} 没有有效的 sign/renew 签字事件，无法对比")

    ev_sha = str(ev.get("doc_sha256") or "")
    doc_sha_changed = ev_sha != cur_sha
    old_digests = ev.get("field_digests")
    if isinstance(old_digests, dict):
        changed_fields = [
            key for key in DOC_FIELD_NAMES
            if str(old_digests.get(key) or "") != current_digests.get(key)
        ]
    else:
        changed_fields = None
    changed = bool(doc_sha_changed or (changed_fields is not None and bool(changed_fields)))
    latest_event = {
        "seq": ev.get("seq"),
        "action": str(ev.get("action") or ""),
        "at": str(ev.get("at") or ""),
        "signer": str(ev.get("signer") or ""),
        "doc_sha256": ev_sha,
    }
    return {
        "series": name, "doc": _doc_rel(name),
        "changed": changed, "doc_sha256_changed": doc_sha_changed,
        "changed_fields": changed_fields,
        "current_fields": current_fields,
        "latest_event": latest_event,
    }


def format_diff(result: dict) -> str:
    """discovery diff 的人类可读输出（T-1415）。"""
    changed = bool(result.get("changed"))
    lines = [
        f"Discovery 变更对比：{result.get('doc')}（组 {result.get('series')}）",
        f"是否变化：{'是' if changed else '否'}",
        f"文档哈希变化：{'是' if result.get('doc_sha256_changed') else '否'}",
    ]
    cf = result.get("changed_fields")
    if cf is None:
        lines.append("变更字段：无法判定（最新签字事件无 field_digests）")
    elif cf:
        lines.append("变更字段：" + "、".join(cf))
    else:
        lines.append("变更字段：无")
    fields = result.get("current_fields") or {}
    if fields:
        lines.append("当前字段：")
        for key in DOC_FIELD_NAMES:
            if key in fields:
                lines.append(f"- {key}：{fields[key]}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 外部签署凭证（T-1417，fde.attest/v1）
# --------------------------------------------------------------------------- #
ATTEST_SCHEMA = "fde.attest/v1"


def _attest_rel(group: str) -> str:
    return f"discovery/{group}.attest.json"


def _safe_repo_rel(root_p: Path, value) -> tuple:
    """校验相对协调仓路径：拒绝绝对路径/盘符/.. /越界/不存在。返回 (rel_posix, abs_path)。"""
    raw = str(value or "").strip()
    if not raw:
        raise DiscoveryError("--file 不能为空：请给出相对协调仓的凭证文件路径")
    norm = raw.replace("\\", "/")
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise DiscoveryError(
            f"非法凭证路径 {raw!r}：必须是协调仓内相对路径，不允许绝对路径或盘符")
    parts = [p for p in norm.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise DiscoveryError(
            f"非法凭证路径 {raw!r}：必须是协调仓内相对路径，不允许 ..")
    root_res = root_p.resolve()
    candidate = (root_res / Path(*parts)).resolve()
    try:
        rel = candidate.relative_to(root_res)
    except ValueError as exc:
        raise DiscoveryError(f"非法凭证路径 {raw!r}：越出协调仓目录") from exc
    if not candidate.is_file():
        raise DiscoveryError(f"凭证文件不存在：{raw}")
    return rel.as_posix(), candidate


def _load_attest_file(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise DiscoveryError(f"外部签署凭证记录读不到或不是合法 JSON：{path.name}（{exc}）") from exc
    if not isinstance(data, dict) or not isinstance(data.get("attests"), list):
        raise DiscoveryError(f"外部签署凭证记录结构非法：{path.name}（缺 attests 数组）")
    return data


def _latest_valid_sign_event(root_p: Path, name: str) -> dict:
    """读 discovery/<名>.sign.json，校验链并把最新事件（sign/renew、非 expire）作为有效签字。"""
    sign_path = root_p / "discovery" / f"{name}.sign.json"
    if not sign_path.is_file():
        raise DiscoveryError(f"没有签字记录 discovery/{name}.sign.json，无法登记外部签署凭证")
    record = _load_sign_record(sign_path)
    vr = hive_fde.verify_sign_chain(record)
    if not vr["ok"]:
        raise DiscoveryError("现有签字链校验失败：" + (vr["errors"][0] if vr["errors"] else "未知错误"))
    events = list(record.get("events") or [])
    if not events:
        raise DiscoveryError(f"签字记录 discovery/{name}.sign.json 没有事件")
    last = events[-1] if isinstance(events[-1], dict) else {}
    if str(last.get("action") or "") == "expire":
        raise DiscoveryError(
            f"组 {name} 最新签字事件为 expire（已过期），没有有效签字可登记凭证")
    ev = _latest_effective_event(events)
    if ev is None:
        raise DiscoveryError(f"组 {name} 没有有效的 sign/renew 签字事件")
    return ev


def attest_add(root, group, provider, signer, file, at="", note="") -> dict:
    """登记外部签署凭证（T-1417）：写 discovery/<组>.attest.json 并返回记录。"""
    name = check_group_slug(group)
    root_p = _root(root)
    provider_s = str(provider or "").strip()
    signer_s = str(signer or "").strip()
    if not provider_s:
        raise DiscoveryError("--provider 不能为空：凭证提供方标签必填")
    if not signer_s:
        raise DiscoveryError("--signer 不能为空：外部签署人姓名必填")
    doc_path = root_p / "discovery" / f"{name}.md"
    if not doc_path.is_file():
        raise DiscoveryError(f"没有 Discovery 文档：discovery/{name}.md")
    ev = _latest_valid_sign_event(root_p, name)
    doc_sha = str(ev.get("doc_sha256") or "")
    if not doc_sha:
        raise DiscoveryError(f"组 {name} 最新有效签字事件缺少 doc_sha256")
    proof_rel, proof_path = _safe_repo_rel(root_p, file)
    proof_sha = hashlib.sha256(proof_path.read_bytes()).hexdigest()
    at_s = str(at or "").strip() or _now_iso()
    note_s = str(note or "").strip()

    attest_path = root_p / "discovery" / f"{name}.attest.json"
    if attest_path.exists():
        record = _load_attest_file(attest_path)
        if str(record.get("schema") or "") != ATTEST_SCHEMA:
            raise DiscoveryError(
                f"外部签署凭证 schema 非 {ATTEST_SCHEMA}：{record.get('schema')!r}")
        if str(record.get("series") or "") != name:
            raise DiscoveryError(
                f"外部签署凭证 series={record.get('series')!r} 与组 {name} 不一致")
        if record.get("doc") and str(record.get("doc")) != _doc_rel(name):
            raise DiscoveryError(
                f"外部签署凭证 doc={record.get('doc')!r} 与 {_doc_rel(name)} 不一致")
        attests = list(record.get("attests") or [])
    else:
        record = {"schema": ATTEST_SCHEMA, "series": name,
                  "doc": _doc_rel(name), "attests": []}
        attests = []
    entry = {
        "seq": len(attests) + 1,
        "provider": provider_s,
        "signer": signer_s,
        "at": at_s,
        "doc_sha256": doc_sha,
        "proof": proof_rel,
        "proof_sha256": proof_sha,
        "note": note_s,
    }
    attests.append(entry)
    record = {"schema": ATTEST_SCHEMA, "series": name,
              "doc": _doc_rel(name), "attests": attests}
    attest_path.write_bytes(
        (json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    return {
        "series": name, "attest_json": _attest_rel(name),
        "count": len(attests), "attest": entry,
    }


def attest_show(root, group) -> dict:
    """查看外部签署凭证（T-1417）；无记录返回 exists=False 的空态（不抛错）。"""
    name = check_group_slug(group)
    root_p = _root(root)
    path = root_p / "discovery" / f"{name}.attest.json"
    if not path.is_file():
        return {"schema": ATTEST_SCHEMA, "series": name, "doc": _doc_rel(name),
                "exists": False, "attests": []}
    data = _load_attest_file(path)
    out = {"schema": str(data.get("schema") or ""),
           "series": str(data.get("series") or ""),
           "doc": str(data.get("doc") or ""),
           "exists": True,
           "attests": list(data.get("attests") or [])}
    return out


def attest_revoke(root, group, reason="", by="") -> dict:
    """吊销外部签署凭证（T-1492）：在 discovery/<组>.attest.json 标记已吊销（不删原凭证）。

    幂等：已有吊销记录时直接返回已有吊销信息，不重复改写。
    """
    name = check_group_slug(group)
    root_p = _root(root)
    attest_path = root_p / "discovery" / f"{name}.attest.json"
    if not attest_path.is_file():
        raise DiscoveryError(
            f"组 {name} 没有外部签署凭证记录 discovery/{name}.attest.json，无法吊销")
    record = _load_attest_file(attest_path)
    attests = [a for a in (record.get("attests") or []) if isinstance(a, dict)]
    if not attests:
        raise DiscoveryError(f"组 {name} 的外部签署凭证记录没有可吊销的条目")
    revoked_entries = [a for a in attests if a.get("revoked") is True]
    if revoked_entries:
        last = revoked_entries[-1]
        return {
            "series": name, "attest_json": _attest_rel(name),
            "already_revoked": True, "revoked": True,
            "revoked_at": str(last.get("revoked_at") or ""),
            "revoked_reason": str(last.get("revoked_reason") or ""),
            "revoked_by": str(last.get("revoked_by") or ""),
            "count": len(attests),
        }
    target = next(
        (a for a in reversed(attests) if str(a.get("provider") or "") == "local-hmac"),
        attests[-1])
    rev_at = _now_iso()
    target["revoked"] = True
    target["revoked_at"] = rev_at
    target["revoked_reason"] = str(reason or "").strip()
    target["revoked_by"] = str(by or "").strip()
    record["attests"] = attests
    attest_path.write_bytes(
        (json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    return {
        "series": name, "attest_json": _attest_rel(name),
        "already_revoked": False, "revoked": True,
        "revoked_at": rev_at,
        "revoked_reason": target["revoked_reason"],
        "revoked_by": target["revoked_by"],
        "count": len(attests),
        "seq": target.get("seq"),
    }


def format_attest(detail: dict) -> str:
    if not detail.get("exists"):
        return (f"外部签署凭证：无（discovery/{detail.get('series')}.attest.json 不存在）")
    attests = detail.get("attests") or []
    lines = [
        f"外部签署凭证：{detail.get('doc') or ('discovery/' + str(detail.get('series')) + '.md')}"
        f"（schema={detail.get('schema') or '—'}，共 {len(attests)} 条）",
    ]
    if not attests:
        lines.append("（暂无凭证记录）")
        return "\n".join(lines)
    for item in attests:
        lines.append(
            f"- seq={item.get('seq')} provider={item.get('provider')} "
            f"signer={item.get('signer')} at={item.get('at')} "
            f"proof={item.get('proof')} doc_sha256={item.get('doc_sha256')} "
            f"proof_sha256={item.get('proof_sha256')}"
            + (f" note={item.get('note')}" if item.get("note") else ""))
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 本地 HMAC 外部签署凭证签发与验签（T-1450，fde.attest.hmac/v1）
# --------------------------------------------------------------------------- #
HMAC_ATTEST_SCHEMA = "fde.attest.hmac/v1"
HMAC_ALGORITHM = "HMAC-SHA256"


def _hmac_proof_rel(group: str) -> str:
    return f"proofs/{group}.hmac.json"


def hmac_canonical(series, doc_sha256, signer, role, at) -> bytes:
    """fde.attest.hmac/v1 的规范化待签字节：固定 5 字段、sort_keys、紧凑分隔。"""
    payload = {
        "series": str(series or ""),
        "doc_sha256": str(doc_sha256 or ""),
        "signer": str(signer or ""),
        "role": str(role or ""),
        "at": str(at or ""),
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def hmac_signature(key_bytes: bytes, canonical: bytes) -> str:
    """HMAC-SHA256(key, canonical) 的小写 hex。"""
    return hmac.new(bytes(key_bytes), bytes(canonical), hashlib.sha256).hexdigest()


def _resolve_repo_rel(root_res: Path, raw: str):
    """协调仓内相对路径 → (rel_posix, abs_path)；非法/越界/不存在返回 None。"""
    norm = str(raw or "").replace("\\", "/")
    if (not norm or norm.startswith("/")
            or re.match(r"^[A-Za-z]:", str(raw or ""))):
        return None
    parts = [p for p in norm.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    candidate = (root_res / Path(*parts)).resolve()
    try:
        rel = candidate.relative_to(root_res)
    except ValueError:
        return None
    return rel.as_posix(), candidate


def _safe_key_file(root_p: Path, value) -> bytes:
    """读 HMAC key：只允许协调仓内相对路径、必须存在且非空。返回 key 字节。"""
    raw = str(value or "").strip()
    if not raw:
        raise DiscoveryError("--key-file 不能为空：请给出协调仓内相对路径的 key 文件")
    resolved = _resolve_repo_rel(root_p.resolve(), raw)
    if resolved is None:
        raise DiscoveryError(
            f"非法 key 文件路径 {raw!r}：必须是协调仓内相对路径，"
            "不允许绝对路径、盘符或 ..")
    _rel, path = resolved
    if not path.is_file():
        raise DiscoveryError(f"key 文件不存在：{raw}")
    data = path.read_bytes()
    if not data or not data.strip():
        raise DiscoveryError(f"key 文件为空：{raw}")
    return data


def attest_sign(root, group, signer, role, key_file, at="", note="") -> dict:
    """本地 HMAC 签发外部签署凭证（T-1450）：

    1. 读最新有效签字事件的 doc_sha256；
    2. 按 fde.attest.hmac/v1 算 mac，写 proofs/<组>.hmac.json；
    3. 复用 attest_add 追加 discovery/<组>.attest.json（provider=local-hmac）。
    """
    name = check_group_slug(group)
    root_p = _root(root)
    signer_s = str(signer or "").strip()
    role_s = str(role or "").strip()
    if not signer_s:
        raise DiscoveryError("--signer 不能为空：外部签署人姓名必填")
    if not role_s:
        raise DiscoveryError("--role 不能为空：外部签署人角色必填")
    doc_path = root_p / "discovery" / f"{name}.md"
    if not doc_path.is_file():
        raise DiscoveryError(f"没有 Discovery 文档：discovery/{name}.md")
    ev = _latest_valid_sign_event(root_p, name)
    doc_sha = str(ev.get("doc_sha256") or "")
    if not doc_sha:
        raise DiscoveryError(f"组 {name} 最新有效签字事件缺少 doc_sha256")
    key_bytes = _safe_key_file(root_p, key_file)
    at_s = str(at or "").strip() or _now_iso()
    note_s = str(note or "").strip()
    canonical = hmac_canonical(name, doc_sha, signer_s, role_s, at_s)
    mac = hmac_signature(key_bytes, canonical)
    proof_rel = _hmac_proof_rel(name)
    proof_data = {
        "schema": HMAC_ATTEST_SCHEMA,
        "series": name,
        "signer": signer_s,
        "role": role_s,
        "at": at_s,
        "doc_sha256": doc_sha,
        "algorithm": HMAC_ALGORITHM,
        "mac": mac,
    }
    proof_path = root_p / proof_rel
    proof_path.parent.mkdir(parents=True, exist_ok=True)
    old_bytes = proof_path.read_bytes() if proof_path.is_file() else None
    proof_path.write_bytes(
        (json.dumps(proof_data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    try:
        rec = attest_add(root_p, name, "local-hmac", signer_s, proof_rel,
                         at=at_s, note=note_s)
    except DiscoveryError:
        # 登记失败时回滚 proof（不留「无 attest 的孤儿 proof」）。
        if old_bytes is not None:
            proof_path.write_bytes(old_bytes)
        elif proof_path.is_file():
            proof_path.unlink()
        raise
    return {
        "series": name,
        "proof": proof_rel,
        "proof_sha256": hashlib.sha256(proof_path.read_bytes()).hexdigest(),
        "algorithm": HMAC_ALGORITHM,
        "mac": mac,
        "attest_json": rec["attest_json"],
        "count": rec["count"],
        "attest": rec["attest"],
    }


def attest_verify(root, group, key_file=None) -> dict:
    """校验本地 HMAC 外部签署凭证（T-1450，纯只读）。

    校验项：attest 记录存在且有条目 / proof 文件存在且 proof_sha256 一致 /
    attest.doc_sha256 与最新有效签字事件一致 / 给了 --key-file 时重算 mac。
    """
    name = check_group_slug(group)
    root_p = _root(root)
    out = {
        "ok": False, "series": name, "attest_count": 0,
        "proof_ok": False, "doc_sha_ok": False,
        "mac_checked": False, "mac_ok": None,
    }
    key_bytes = None
    if key_file is not None and str(key_file).strip():
        key_bytes = _safe_key_file(root_p, key_file)
        out["mac_checked"] = True
        out["mac_ok"] = False

    attest_path = root_p / "discovery" / f"{name}.attest.json"
    if not attest_path.is_file():
        return out
    try:
        record = _load_attest_file(attest_path)
    except DiscoveryError:
        return out
    attests = [a for a in (record.get("attests") or []) if isinstance(a, dict)]
    out["attest_count"] = len(attests)
    if not attests:
        return out
    if any(a.get("revoked") is True for a in attests):
        out["revoked"] = True
    entry = next(
        (a for a in reversed(attests) if str(a.get("provider") or "") == "local-hmac"),
        attests[-1])

    root_res = root_p.resolve()
    proof_rel = str(entry.get("proof") or "")
    resolved = _resolve_repo_rel(root_res, proof_rel) if proof_rel else None
    proof = None
    proof_ok = False
    if resolved is not None and resolved[1].is_file():
        try:
            proof_bytes = resolved[1].read_bytes()
            proof_ok = (hashlib.sha256(proof_bytes).hexdigest()
                        == str(entry.get("proof_sha256") or ""))
            if proof_ok:
                parsed = json.loads(proof_bytes.decode("utf-8"))
                if (isinstance(parsed, dict)
                        and str(parsed.get("schema") or "") == HMAC_ATTEST_SCHEMA
                        and str(parsed.get("series") or "") == name):
                    proof = parsed
                else:
                    proof_ok = False
        except (OSError, ValueError):
            proof_ok = False
    out["proof_ok"] = bool(proof_ok)

    try:
        ev = _latest_valid_sign_event(root_p, name)
        ev_sha = str(ev.get("doc_sha256") or "")
    except DiscoveryError:
        ev_sha = ""
    out["doc_sha_ok"] = bool(ev_sha) and (
        str(entry.get("doc_sha256") or "") == ev_sha)

    if out["mac_checked"]:
        mac_ok = False
        if proof is not None:
            try:
                canonical = hmac_canonical(
                    proof.get("series"), proof.get("doc_sha256"),
                    proof.get("signer"), proof.get("role"), proof.get("at"))
                expected = hmac_signature(key_bytes, canonical)
                mac_ok = hmac.compare_digest(
                    expected, str(proof.get("mac") or ""))
            except (TypeError, ValueError):
                mac_ok = False
        out["mac_ok"] = bool(mac_ok)

    out["ok"] = bool(
        out["proof_ok"] and out["doc_sha_ok"]
        and (out["mac_ok"] if out["mac_checked"] else True)
        and not out.get("revoked"))
    return out


def format_attest_verify(result: dict) -> str:
    """attest verify 的文本摘要（不打印任何 key 内容）。"""
    lines = [
        f"外部签署凭证校验：组 {result.get('series')}",
        f"结论：{'通过' if result.get('ok') else '未通过'}",
        f"凭证条数：{result.get('attest_count', 0)}",
        f"proof 文件校验：{'通过' if result.get('proof_ok') else '未通过'}",
        f"doc_sha256 校验：{'通过' if result.get('doc_sha_ok') else '未通过'}",
    ]
    if result.get("revoked"):
        lines.append("吊销状态：已吊销（凭证不可用）")
    if not result.get("mac_checked"):
        lines.append("MAC 校验：未指定 --key-file，未校验")
    else:
        lines.append(f"MAC 校验：{'通过' if result.get('mac_ok') else '未通过'}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 批量凭证验签（T-1548，fde.attest.verify.all/v1，纯只读）
# --------------------------------------------------------------------------- #
ATTEST_VERIFY_ALL_SCHEMA = "fde.attest.verify.all/v1"


def _attest_fail_reason(r: dict) -> str:
    """由单组 attest_verify 结果拼出人话失败原因。"""
    reasons = []
    if r.get("revoked"):
        reasons.append("凭证已吊销")
    if not int(r.get("attest_count") or 0):
        reasons.append("attest 记录非法或无凭证条目")
    else:
        if not r.get("proof_ok"):
            reasons.append("proof 缺失或哈希不符")
        if not r.get("doc_sha_ok"):
            reasons.append("doc_sha256 与最新有效签字不一致")
    if r.get("mac_checked") and not r.get("mac_ok"):
        reasons.append("MAC 校验未通过")
    return "；".join(reasons) or "校验未通过"


def attest_verify_all(root, key_file=None) -> dict:
    """批量校验所有含 discovery/*.attest.json 的组（T-1548，纯只读）。

    逐组复用 attest_verify；输出 fde.attest.verify.all/v1：
    {schema, ok, checked, passed, failed:[{series,reason}], revoked:[series]}。
    任一失败或已吊销 ok=False（由 CLI 转 exit 1）；没有任何 attest 记录时
    checked=0/passed=0/ok=True。指定 --key-file 时先校验 key 文件合法。
    """
    root_p = _root(root)
    if key_file is not None and str(key_file).strip():
        _safe_key_file(root_p, key_file)
    ddir = root_p / "discovery"
    groups = []
    if ddir.is_dir():
        suffix = ".attest.json"
        groups = sorted(
            p.name[:-len(suffix)] for p in ddir.glob(f"*{suffix}") if p.is_file())
    passed = 0
    failed = []
    revoked = []
    for g in groups:
        try:
            r = attest_verify(root_p, g, key_file=key_file)
        except DiscoveryError as exc:
            failed.append({"series": g, "reason": str(exc)})
            continue
        if r.get("ok") and not r.get("revoked"):
            passed += 1
            continue
        if r.get("revoked"):
            revoked.append(g)
        failed.append({"series": g, "reason": _attest_fail_reason(r)})
    return {
        "schema": ATTEST_VERIFY_ALL_SCHEMA,
        "ok": not failed and not revoked,
        "checked": len(groups),
        "passed": passed,
        "failed": failed,
        "revoked": revoked,
    }


def format_attest_verify_all(result: dict) -> str:
    """批量验签的文本摘要（不打印任何 key 内容）。"""
    lines = [
        f"外部签署凭证批量校验（{result.get('schema') or ATTEST_VERIFY_ALL_SCHEMA}）",
        f"结论：{'通过' if result.get('ok') else '未通过'}",
        f"已检查 {result.get('checked', 0)} 组，通过 {result.get('passed', 0)} 组",
    ]
    for item in result.get("failed") or []:
        lines.append(f"  - 未通过 {item.get('series')}：{item.get('reason')}")
    if result.get("revoked"):
        lines.append("已吊销：" + "、".join(str(x) for x in result.get("revoked") or []))
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 签字事件史与一键验链（T-1451，fde.verify/v1，纯只读）
# --------------------------------------------------------------------------- #
VERIFY_SCHEMA = "fde.verify/v1"


def history_doc(root, group) -> list:
    """返回 discovery/<组>.sign.json 的全部事件摘要（按 seq 升序）。"""
    name = check_group_slug(group)
    root_p = _root(root)
    sign_path = root_p / "discovery" / f"{name}.sign.json"
    if not sign_path.is_file():
        raise DiscoveryError(f"没有签字记录 discovery/{name}.sign.json，无法查看事件史")
    record = _load_sign_record(sign_path)
    events = record.get("events") or []
    if not events:
        raise DiscoveryError(f"签字记录 discovery/{name}.sign.json 没有事件")
    indexed = [(ev, i) for i, ev in enumerate(events) if isinstance(ev, dict)]

    def _key(item):
        ev, i = item
        try:
            return (0, int(ev.get("seq")), i)
        except (TypeError, ValueError):
            return (1, 0, i)

    indexed.sort(key=_key)
    rows = []
    for ev, _i in indexed:
        h = str(ev.get("hash") or "")
        ph = str(ev.get("prev_hash") or "")
        cs = ev.get("cosigners")
        rows.append({
            "seq": ev.get("seq"),
            "action": str(ev.get("action") or ""),
            "signer": str(ev.get("signer") or ""),
            "role": str(ev.get("role") or ""),
            "at": str(ev.get("at") or ""),
            "note": str(ev.get("note") or ""),
            "hash": h[:12],
            "prev_hash": ph[:12],
            "cosigners": len(cs) if isinstance(cs, list) else 0,
        })
    return rows


def format_history(rows: list) -> str:
    """discovery history 的文本表格。"""
    lines = ["seq\taction\tsigner\trole\tat\tnote\thash\tprev_hash\tcosigners"]
    for r in rows:
        lines.append("\t".join([
            str(r.get("seq") if r.get("seq") is not None else "—"),
            str(r.get("action") or "—"),
            str(r.get("signer") or "—"),
            str(r.get("role") or "—"),
            str(r.get("at") or "—"),
            str(r.get("note") or "—"),
            str(r.get("hash") or "—"),
            str(r.get("prev_hash") or "—"),
            str(r.get("cosigners", 0)),
        ]))
    return "\n".join(lines)


def verify_doc(root, group) -> dict:
    """一键验链（T-1451，纯只读）：哈希链 / 文档 sha256 / 字段摘要 / attest 概要。"""
    name = check_group_slug(group)
    root_p = _root(root)
    doc_path = root_p / "discovery" / f"{name}.md"
    if not doc_path.is_file():
        raise DiscoveryError(f"没有 Discovery 文档：discovery/{name}.md")
    sign_path = root_p / "discovery" / f"{name}.sign.json"
    if not sign_path.is_file():
        raise DiscoveryError(f"没有签字记录 discovery/{name}.sign.json，无法验链")
    record = _load_sign_record(sign_path)
    events = [ev for ev in (record.get("events") or []) if isinstance(ev, dict)]
    if not events:
        raise DiscoveryError(f"签字记录 discovery/{name}.sign.json 没有事件")

    vr = hive_fde.verify_sign_chain(record)
    chain_ok = bool(vr.get("ok"))
    latest = events[-1]
    latest_sha = str(latest.get("doc_sha256") or "")

    doc_bytes = doc_path.read_bytes()
    cur_sha = hashlib.sha256(doc_bytes).hexdigest()
    doc_sha_match = bool(latest_sha) and cur_sha == latest_sha
    text = doc_bytes.decode("utf-8", errors="replace")

    old_digests = latest.get("field_digests")
    if isinstance(old_digests, dict):
        current_digests = field_digests_of(text)
        changed_fields = [
            key for key in DOC_FIELD_NAMES
            if str(old_digests.get(key) or "") != current_digests.get(key)
        ]
    else:
        changed_fields = None

    attest = {"present": False, "count": 0, "doc_sha_ok": None}
    attest_path = root_p / "discovery" / f"{name}.attest.json"
    if attest_path.is_file():
        attest["present"] = True
        attests = []
        try:
            adata = json.loads(attest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            adata = {}
        if isinstance(adata, dict) and isinstance(adata.get("attests"), list):
            attests = [a for a in adata.get("attests") if isinstance(a, dict)]
        attest["count"] = len(attests)
        valid_sha = ""
        if chain_ok:
            vlatest = vr.get("latest") or {}
            if str(vlatest.get("action") or "") in ("sign", "renew"):
                valid_sha = str(vlatest.get("doc_sha256") or "")
        attest["doc_sha_ok"] = bool(
            attests and valid_sha
            and str(attests[-1].get("doc_sha256") or "") == valid_sha)

    ok = bool(
        chain_ok and doc_sha_match
        and (attest["doc_sha_ok"] if attest["present"] else True))
    return {
        "schema": VERIFY_SCHEMA,
        "ok": ok,
        "series": name,
        "chain_ok": chain_ok,
        "doc_sha_match": doc_sha_match,
        "changed_fields": changed_fields,
        "latest": {
            "seq": latest.get("seq"),
            "action": str(latest.get("action") or ""),
            "signer": str(latest.get("signer") or ""),
            "at": str(latest.get("at") or ""),
            "hash": str(latest.get("hash") or ""),
        },
        "attest": attest,
    }


def format_verify(result: dict) -> str:
    """discovery verify 的人类可读摘要。"""
    lines = [
        f"Discovery 验链：组 {result.get('series')}（{result.get('schema')}）",
        f"结论：{'通过' if result.get('ok') else '未通过'}",
        f"签字哈希链：{'通过' if result.get('chain_ok') else '未通过'}",
        f"文档 sha256 一致：{'是' if result.get('doc_sha_match') else '否'}",
    ]
    cf = result.get("changed_fields")
    if cf is None:
        lines.append("字段变更：无法判定（最新事件无 field_digests）")
    elif cf:
        lines.append("字段变更：" + "、".join(cf))
    else:
        lines.append("字段变更：无")
    latest = result.get("latest") or {}
    lines.append(
        f"最新事件：seq={latest.get('seq')} {latest.get('action') or '—'} "
        f"by {latest.get('signer') or '—'} @{latest.get('at') or '—'}")
    att = result.get("attest") or {}
    if not att.get("present"):
        lines.append("外部签署凭证：无")
    else:
        ok_text = ("一致" if att.get("doc_sha_ok") else "不一致")
        lines.append(
            f"外部签署凭证：共 {att.get('count', 0)} 条，doc_sha256 {ok_text}")
    return "\n".join(lines)
