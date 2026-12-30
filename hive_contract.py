#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""签约台账 contracts/<组>.json（T-1418，fde.contract/v1）。

纯标准库；与 ``hive_series`` / ``hive_discovery`` 同风格。
对外入口：
    ContractError
    CONTRACT_SCHEMA / CONTRACT_STATUSES
    validate_contract_data(data, group) -> list[str]
    validate_contract_file(path) -> list[dict]   # {level, code, message}
    contract_issues(root) -> list[dict]
    load_contract(root, group) -> dict
    list_contracts(root) -> list[dict]
    new_contract(root, group, ...) -> str
    set_contract_status(root, group, status) -> dict
    format_list(rows) / format_show(detail)
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from pathlib import Path

CONTRACT_SCHEMA = "fde.contract/v1"
CONTRACT_STATUSES = ("draft", "active", "ended")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class ContractError(ValueError):
    """合同台账不合法、已存在或读不到。"""


def check_group_slug(value) -> str:
    name = str(value or "").strip()
    if not _SLUG_RE.match(name):
        raise ContractError(
            f"非法组名 {name!r}：须为 1~32 位小写字母/数字/连字符")
    return name


def _check_date(value) -> str:
    s = str(value or "").strip()
    if not _DATE_RE.match(s):
        raise ContractError(f"非法日期 {s!r}：格式必须是 YYYY-MM-DD")
    try:
        datetime.strptime(s, "%Y-%m-%d")
    except ValueError as exc:
        raise ContractError(f"非法日期 {s!r}：不是有效日历日期") from exc
    return s


def validate_contract_data(data, group: str) -> list:
    """校验一份合同台账对象，返回错误消息列表（空列表=合法）。"""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["合同台账不是 JSON 对象"]
    schema = str(data.get("schema") or "")
    if schema != CONTRACT_SCHEMA:
        errors.append(f"schema={schema!r} 应为 {CONTRACT_SCHEMA}")
    series = str(data.get("series") or "")
    if series != group:
        errors.append(f"series={series!r} 与文件名/组名 {group!r} 不一致")
    for key in ("customer", "contract_no", "scope"):
        if not str(data.get(key) or "").strip():
            errors.append(f"{key} 不能为空")
    start = str(data.get("start") or "").strip()
    end = str(data.get("end") or "").strip()
    start_ok = end_ok = False
    try:
        start_ok = bool(_check_date(start))
    except ContractError as exc:
        errors.append(f"start 非法：{exc}")
    try:
        end_ok = bool(_check_date(end))
    except ContractError as exc:
        errors.append(f"end 非法：{exc}")
    if start_ok and end_ok and start > end:
        errors.append(f"start（{start}）不能晚于 end（{end}）")
    status = str(data.get("status") or "")
    if status not in CONTRACT_STATUSES:
        errors.append(
            f"status={status!r} 非法：只能是 " + " / ".join(CONTRACT_STATUSES))
    deliverables = data.get("deliverables")
    if deliverables is not None:
        if not isinstance(deliverables, list) or any(
                not isinstance(x, str) or not x.strip() for x in deliverables):
            errors.append("deliverables 必须是非空字符串数组")
    milestones = data.get("milestones")
    if milestones is not None:
        if not isinstance(milestones, list):
            errors.append("milestones 必须是数组")
        else:
            for idx, item in enumerate(milestones, 1):
                if not isinstance(item, dict):
                    errors.append(f"milestones 第 {idx} 项不是对象")
                    continue
                if not str(item.get("name") or "").strip():
                    errors.append(f"milestones 第 {idx} 项缺 name")
                try:
                    _check_date(item.get("due"))
                except ContractError as exc:
                    errors.append(f"milestones 第 {idx} 项 due 非法：{exc}")
    return errors


def validate_contract_file(path) -> list:
    """校验单个合同台账文件，返回 {level, code, message} 列表。"""
    p = Path(path)
    group = p.stem
    if not _SLUG_RE.match(group):
        return [{"level": "ERROR", "code": "contract_invalid",
                 "message": f"合同台账文件名非法（组名须为 slug）：{p.name}"}]
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [{"level": "ERROR", "code": "contract_invalid",
                 "message": f"合同台账 {p.name} 读不到或不是合法 JSON：{exc}"}]
    errs = validate_contract_data(data, group)
    return [{"level": "ERROR", "code": "contract_invalid",
             "message": f"合同台账 {p.name} 非法：{err}"} for err in errs]


def contract_issues(root) -> list:
    """扫描 contracts/*.json，返回 {level, code, message} 风格问题列表。"""
    cdir = Path(root) / "contracts"
    if not cdir.is_dir():
        return []
    out = []
    for p in sorted(cdir.glob("*.json")):
        if p.is_file():
            out.extend(validate_contract_file(p))
    return out


def _contract_rel(group: str) -> str:
    return f"contracts/{group}.json"


def load_contract(root, group) -> dict:
    """读取单个合同台账；不存在/非法 JSON 抛 ContractError。"""
    name = check_group_slug(group)
    p = Path(root) / "contracts" / f"{name}.json"
    if not p.is_file():
        raise ContractError(f"没有合同台账：contracts/{name}.json")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ContractError(
            f"合同台账 contracts/{name}.json 读不到或不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise ContractError(f"合同台账 contracts/{name}.json 不是 JSON 对象")
    return data


def list_contracts(root) -> list:
    cdir = Path(root) / "contracts"
    if not cdir.is_dir():
        return []
    rows = []
    for p in sorted(cdir.glob("*.json")):
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            data.setdefault("series", p.stem)
            rows.append(data)
    rows.sort(key=lambda r: str(r.get("series") or ""))
    return rows


def _write_contract(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def new_contract(root, group, customer, contract_no, scope, start, end,
                 deliverables=None, status="draft") -> str:
    """新建合同台账（已存在报错不覆盖），返回相对协调仓路径。"""
    name = check_group_slug(group)
    root_p = Path(root)
    path = root_p / "contracts" / f"{name}.json"
    if path.exists():
        raise ContractError(
            f"合同台账已存在：contracts/{name}.json（不覆盖已有档案）")
    status_s = str(status or "draft").strip()
    data = {
        "schema": CONTRACT_SCHEMA,
        "series": name,
        "customer": str(customer or "").strip(),
        "contract_no": str(contract_no or "").strip(),
        "scope": str(scope or "").strip(),
        "start": str(start or "").strip(),
        "end": str(end or "").strip(),
        "status": status_s,
        "deliverables": [str(x).strip() for x in (deliverables or []) if str(x).strip()],
        "created_at": _now_iso(),
    }
    errs = validate_contract_data(data, name)
    if errs:
        raise ContractError("合同台账字段非法：" + "；".join(errs))
    _write_contract(path, data)
    return _contract_rel(name)


def set_contract_status(root, group, status) -> dict:
    """更新合同台账状态（draft|active|ended）并写盘，返回更新后的对象。"""
    name = check_group_slug(group)
    status_s = str(status or "").strip()
    if status_s not in CONTRACT_STATUSES:
        raise ContractError(
            f"非法合同状态 {status_s!r}：只能是 " + " / ".join(CONTRACT_STATUSES))
    data = load_contract(root, name)
    data["status"] = status_s
    data["status_at"] = _now_iso()
    errs = validate_contract_data(data, name)
    if errs:
        raise ContractError("合同台账字段非法：" + "；".join(errs))
    _write_contract(Path(root) / "contracts" / f"{name}.json", data)
    return data


# --------------------------------------------------------------------------- #
# 合同生命周期（T-1452）：renew / end / expiring
# --------------------------------------------------------------------------- #
def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def renew_contract(root, group, new_end, dry_run=False) -> dict:
    """续签：仅 active 合同可续；新 end 必须晚于原 end 且不早于 start。

    更新 end，并在可选 history 数组追加 renew 记录；--dry-run 只返回结果不写盘。
    """
    name = check_group_slug(group)
    data = load_contract(root, name)
    errs = validate_contract_data(data, name)
    if errs:
        raise ContractError("合同台账字段非法：" + "；".join(errs))
    status = str(data.get("status") or "")
    if status != "active":
        raise ContractError(
            f"合同台账 {name} 当前状态为 {status!r}，只有 active 合同可以续签")
    end_s = _check_date(new_end)
    old_end = str(data.get("end") or "").strip()
    start = str(data.get("start") or "").strip()
    if end_s <= old_end:
        raise ContractError(
            f"新 end（{end_s}）必须晚于原 end（{old_end}）")
    if end_s < start:
        raise ContractError(
            f"新 end（{end_s}）不能早于 start（{start}）")
    at_s = _now_iso()
    updated = dict(data)
    updated["end"] = end_s
    raw_history = data.get("history")
    history = list(raw_history) if isinstance(raw_history, list) else []
    history.append({
        "at": at_s,
        "action": "renew",
        "old_end": old_end,
        "new_end": end_s,
    })
    updated["history"] = history
    errs2 = validate_contract_data(updated, name)
    if errs2:
        raise ContractError("续签后合同台账非法：" + "；".join(errs2))
    if not dry_run:
        _write_contract(Path(root) / "contracts" / f"{name}.json", updated)
    return {
        "series": name,
        "old_end": old_end,
        "new_end": end_s,
        "at": at_s,
        "history_count": len(history),
        "dry_run": bool(dry_run),
        "contract": updated,
    }


def end_contract(root, group) -> dict:
    """结束合同：status → ended 并记 ended_at；已 ended 的合同再次结束报错（非幂等）。"""
    name = check_group_slug(group)
    data = load_contract(root, name)
    errs = validate_contract_data(data, name)
    if errs:
        raise ContractError("合同台账字段非法：" + "；".join(errs))
    status = str(data.get("status") or "")
    if status == "ended":
        raise ContractError(
            f"合同台账 {name} 已结束（ended），无需重复结束")
    at_s = _now_iso()
    updated = dict(data)
    updated["status"] = "ended"
    updated["ended_at"] = at_s
    errs2 = validate_contract_data(updated, name)
    if errs2:
        raise ContractError("结束后的合同台账非法：" + "；".join(errs2))
    _write_contract(Path(root) / "contracts" / f"{name}.json", updated)
    return updated


def expiring_contracts(root, within=30, today=None) -> list:
    """扫描 contracts/*.json：active 且 end 距今 <= within 天（含已过期，days_left 可为负）。

    坏合同（非 JSON / 字段非法）跳过；结果按 end、series 升序。
    """
    try:
        within_n = int(within)
    except (TypeError, ValueError) as exc:
        raise ContractError(f"非法 --within {within!r}：必须是整数天数") from exc
    if within_n < 0:
        raise ContractError("--within 不能为负数")
    today_d = today if isinstance(today, date) else date.today()
    cdir = Path(root) / "contracts"
    if not cdir.is_dir():
        return []
    rows = []
    for p in sorted(cdir.glob("*.json")):
        if not p.is_file():
            continue
        group = p.stem
        if not _SLUG_RE.match(group):
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if validate_contract_data(data, group):
            continue
        if str(data.get("status") or "") != "active":
            continue
        end_s = str(data.get("end") or "").strip()
        try:
            end_d = datetime.strptime(end_s, "%Y-%m-%d").date()
        except ValueError:
            continue
        days_left = (end_d - today_d).days
        if days_left <= within_n:
            rows.append({
                "series": group,
                "customer": str(data.get("customer") or ""),
                "contract_no": str(data.get("contract_no") or ""),
                "end": end_s,
                "days_left": days_left,
            })
    rows.sort(key=lambda r: (r["end"], r["series"]))
    return rows


def format_expiring(rows: list, within=30) -> str:
    if not rows:
        return f"（未来 {within} 天内没有到期的 active 合同）"
    lines = ["组\t客户\t合同号\t到期日\t剩余天数"]
    for r in rows:
        lines.append("\t".join([
            str(r.get("series") or "—"),
            str(r.get("customer") or "—"),
            str(r.get("contract_no") or "—"),
            str(r.get("end") or "—"),
            str(r.get("days_left")),
        ]))
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 合同里程碑（T-1493）：milestone add / list / done
# --------------------------------------------------------------------------- #
def _contract_for_milestone(root, group) -> tuple:
    name = check_group_slug(group)
    data = load_contract(root, name)
    errs = validate_contract_data(data, name)
    if errs:
        raise ContractError("合同台账字段非法：" + "；".join(errs))
    return name, data


def _save_milestones(root, name: str, data: dict) -> None:
    errs = validate_contract_data(data, name)
    if errs:
        raise ContractError("里程碑更新后合同台账非法：" + "；".join(errs))
    _write_contract(Path(root) / "contracts" / f"{name}.json", data)


def milestone_add(root, group, name, due) -> dict:
    """追加合同里程碑 {"name","due","done":false}；重名/ended 合同/缺合同报错。"""
    gname, data = _contract_for_milestone(root, group)
    if str(data.get("status") or "") == "ended":
        raise ContractError(f"合同台账 {gname} 已结束（ended），不能新增里程碑")
    mname = str(name or "").strip()
    if not mname:
        raise ContractError("--name 不能为空：里程碑名称必填")
    due_s = _check_date(due)
    milestones = data.get("milestones")
    if milestones is None:
        milestones = []
    if not isinstance(milestones, list):
        raise ContractError("合同台账 milestones 必须是数组")
    if any(str(m.get("name") or "").strip() == mname
           for m in milestones if isinstance(m, dict)):
        raise ContractError(f"里程碑名称重复：{mname}")
    entry = {"name": mname, "due": due_s, "done": False}
    updated = dict(data)
    updated["milestones"] = list(milestones) + [entry]
    evs = list(data.get("events")) if isinstance(data.get("events"), list) else []
    evs.append({"at": _now_iso(), "action": "milestone_add",
                "name": mname, "due": due_s})
    updated["events"] = evs
    _save_milestones(root, gname, updated)
    return {"series": gname, "milestone": entry,
            "count": len(updated["milestones"])}


def milestone_list(root, group, today=None) -> list:
    """列出合同里程碑（name/due/done/overdue）。旧合同无 milestones 按空数组。"""
    gname, data = _contract_for_milestone(root, group)
    today_d = today if isinstance(today, date) else date.today()
    milestones = data.get("milestones")
    if not isinstance(milestones, list):
        milestones = []
    rows = []
    for m in milestones:
        if not isinstance(m, dict):
            continue
        name = str(m.get("name") or "")
        due = str(m.get("due") or "")
        done = bool(m.get("done"))
        overdue = False
        if not done and _DATE_RE.match(due):
            try:
                overdue = datetime.strptime(due, "%Y-%m-%d").date() < today_d
            except ValueError:
                overdue = False
        rows.append({
            "series": gname,
            "name": name,
            "due": due,
            "done": done,
            "done_at": str(m.get("done_at") or ""),
            "overdue": overdue,
        })
    return rows


def milestone_done(root, group, name) -> dict:
    """把里程碑置 done:true 并记 done_at；不存在/ended 合同报错。"""
    gname, data = _contract_for_milestone(root, group)
    if str(data.get("status") or "") == "ended":
        raise ContractError(f"合同台账 {gname} 已结束（ended），不能完成里程碑")
    mname = str(name or "").strip()
    if not mname:
        raise ContractError("--name 不能为空：里程碑名称必填")
    milestones = data.get("milestones")
    if not isinstance(milestones, list):
        milestones = []
    found = None
    new_list = []
    for m in milestones:
        if isinstance(m, dict) and str(m.get("name") or "").strip() == mname:
            found = m
            updated_m = dict(m)
            if not updated_m.get("done"):
                updated_m["done"] = True
                updated_m["done_at"] = _now_iso()
            new_list.append(updated_m)
        else:
            new_list.append(m)
    if found is None:
        raise ContractError(f"里程碑不存在：{mname}")
    updated = dict(data)
    updated["milestones"] = new_list
    if found is not None and not found.get("done"):
        evs = list(data.get("events")) if isinstance(data.get("events"), list) else []
        evs.append({"at": _now_iso(), "action": "milestone_done",
                    "name": mname})
        updated["events"] = evs
    _save_milestones(root, gname, updated)
    item = new_list[milestones.index(found)] if found in milestones else found
    return {"series": gname, "name": mname, "done": True,
            "done_at": str(item.get("done_at") or ""),
            "already_done": bool(found.get("done"))}


def format_milestones(rows: list) -> str:
    if not rows:
        return "（无里程碑）"
    total = len(rows)
    done = sum(1 for r in rows if r.get("done"))
    lines = [f"里程碑进度：{done}/{total} 已完成"]
    for r in rows:
        state = "已完成" if r.get("done") else (
            "已过期" if r.get("overdue") else "未完成")
        line = f"- [{'x' if r.get('done') else ' '}] {r.get('name')}（due {r.get('due')}，{state}"
        if r.get("done") and r.get("done_at"):
            line += f"，done_at {r.get('done_at')}"
        line += "）"
        lines.append(line)
    return "\n".join(lines)


def format_list(rows: list) -> str:
    if not rows:
        return "（contracts/ 下没有合同台账）"
    lines = ["组\t客户\t合同号\t状态\t起止\t交付物"]
    for r in rows:
        lines.append("\t".join([
            str(r.get("series") or "—"),
            str(r.get("customer") or "—"),
            str(r.get("contract_no") or "—"),
            str(r.get("status") or "—"),
            f"{r.get('start') or '—'}~{r.get('end') or '—'}",
            str(len(r.get("deliverables") or [])),
        ]))
    return "\n".join(lines)


def format_show(detail: dict) -> str:
    lines = [
        f"合同台账：组 {detail.get('series') or '—'}（{detail.get('schema') or '—'}）",
        f"客户：{detail.get('customer') or '—'}",
        f"合同号：{detail.get('contract_no') or '—'}",
        f"范围：{detail.get('scope') or '—'}",
        f"周期：{detail.get('start') or '—'} ~ {detail.get('end') or '—'}",
        f"状态：{detail.get('status') or '—'}",
    ]
    dels = detail.get("deliverables") or []
    if dels:
        lines.append("交付物：" + "、".join(str(x) for x in dels))
    else:
        lines.append("交付物：无")
    milestones = detail.get("milestones")
    if not isinstance(milestones, list):
        milestones = []
    done = sum(1 for m in milestones
               if isinstance(m, dict) and m.get("done"))
    lines.append(f"里程碑：{done}/{len(milestones)} 已完成")
    for m in milestones:
        if not isinstance(m, dict):
            continue
        mark = "x" if m.get("done") else " "
        lines.append(
            f"- [{mark}] {m.get('name') or '—'}（due {m.get('due') or '—'}"
            + (f"，done_at {m.get('done_at')}" if m.get("done_at") else "")
            + "）")
    return "\n".join(lines)