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
from datetime import datetime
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
    errs = validate_contract_data(data, name)
    if errs:
        raise ContractError("合同台账字段非法：" + "；".join(errs))
    _write_contract(Path(root) / "contracts" / f"{name}.json", data)
    return data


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
    return "\n".join(lines)