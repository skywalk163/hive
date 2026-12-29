#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多租户模型 tenants/<tenant>.json（T-1419，fde.tenant/v1）。

纯标准库。对外入口：
    TenantError
    TENANT_SCHEMA / TENANT_STATUSES
    load_tenants(root) -> list[dict]
    load_tenant(root, tenant) -> dict
    validate_tenant_data(data, tenant=None) -> list[str]
    validate_tenant_file(path) -> list[dict]
    tenancy_issues(root) -> list[dict]   # {level, code, message}
    new_tenant(root, tenant, name, series) -> str
    format_list(rows) / format_show(detail) / format_check(issues)
"""

from __future__ import annotations

import json
import re
from pathlib import Path

TENANT_SCHEMA = "fde.tenant/v1"
TENANT_STATUSES = ("active", "disabled")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


class TenantError(ValueError):
    """多租户档案不合法、已存在或读不到。"""


def check_slug(value, label="tenant") -> str:
    s = str(value or "").strip()
    if not _SLUG_RE.match(s):
        raise TenantError(
            f"非法 {label} slug {s!r}：须为 1~32 位小写字母/数字/连字符")
    return s


def load_tenants(root) -> list:
    """读取 tenants/*.json 中所有可解析为 JSON 对象的档案（按文件名排序）。"""
    tdir = Path(root) / "tenants"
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
        if isinstance(data, dict):
            out.append(data)
    return out


def load_tenant(root, tenant) -> dict:
    name = check_slug(tenant)
    p = Path(root) / "tenants" / f"{name}.json"
    if not p.is_file():
        raise TenantError(f"没有租户档案：tenants/{name}.json")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise TenantError(
            f"租户档案 tenants/{name}.json 读不到或不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise TenantError(f"租户档案 tenants/{name}.json 不是 JSON 对象")
    return data


def validate_tenant_data(data, tenant=None) -> list:
    """校验租户档案对象，返回错误消息列表（空列表=合法）。"""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["租户档案不是 JSON 对象"]
    schema = str(data.get("schema") or "")
    if schema != TENANT_SCHEMA:
        errors.append(f"schema={schema!r} 应为 {TENANT_SCHEMA}")
    tname = str(data.get("tenant") or "")
    if not _SLUG_RE.match(tname):
        errors.append(f"tenant={tname!r} 非法 slug")
    if tenant is not None and tname != tenant:
        errors.append(f"tenant={tname!r} 与文件名 {tenant!r} 不一致")
    name = str(data.get("name") or "").strip()
    if not name:
        errors.append("name 不能为空")
    series = data.get("series")
    if not isinstance(series, list) or not series:
        errors.append("series 不能为空列表")
    else:
        seen = set()
        for item in series:
            s = str(item or "")
            if not _SLUG_RE.match(s):
                errors.append(f"series={item!r} 非法 slug")
            if s in seen:
                errors.append(f"series 重复：{s!r}")
            seen.add(s)
    status = str(data.get("status") or "")
    if status not in TENANT_STATUSES:
        errors.append(
            f"status={status!r} 非法：只能是 " + " / ".join(TENANT_STATUSES))
    return errors


def validate_tenant_file(path) -> list:
    p = Path(path)
    tenant = p.stem
    if not _SLUG_RE.match(tenant):
        return [{"level": "ERROR", "code": "tenant_invalid",
                 "message": f"租户档案文件名非法（租户须为 slug）：{p.name}"}]
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [{"level": "ERROR", "code": "tenant_invalid",
                 "message": f"租户档案 {p.name} 读不到或不是合法 JSON：{exc}"}]
    errs = validate_tenant_data(data, tenant)
    return [{"level": "ERROR", "code": "tenant_invalid",
             "message": f"租户档案 {p.name} 非法：{err}"} for err in errs]


def tenancy_issues(root) -> list:
    """扫描 tenants/*.json：tenant_invalid + 同一 series 多租户声明 tenant_conflict。"""
    tdir = Path(root) / "tenants"
    if not tdir.is_dir():
        return []
    issues: list[dict] = []
    series_owners: dict[str, list] = {}
    for p in sorted(tdir.glob("*.json")):
        if not p.is_file():
            continue
        tenant = p.stem
        issues.extend(validate_tenant_file(p))
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        owner = str(data.get("tenant") or tenant)
        series = data.get("series")
        if isinstance(series, list):
            for s in sorted({str(x or "") for x in series if str(x or "")}):
                series_owners.setdefault(s, []).append(owner)
    for s in sorted(series_owners):
        owners = series_owners[s]
        if len(owners) > 1:
            issues.append({
                "level": "ERROR", "code": "tenant_conflict",
                "message": f"series {s} 被多个租户声明：{'、'.join(owners)}",
            })
    return issues


def _write_tenant(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def new_tenant(root, tenant, name, series, status="active") -> str:
    """新建租户档案（已存在报错不覆盖）；series 去重保序。返回相对协调仓路径。"""
    tname = check_slug(tenant)
    root_p = Path(root)
    path = root_p / "tenants" / f"{tname}.json"
    if path.exists():
        raise TenantError(f"租户档案已存在：tenants/{tname}.json（不覆盖）")
    raw_series = series if isinstance(series, (list, tuple)) else [series]
    deduped = []
    for item in raw_series:
        s = str(item or "").strip()
        if s and s not in deduped:
            deduped.append(s)
    data = {
        "schema": TENANT_SCHEMA,
        "tenant": tname,
        "name": str(name or "").strip(),
        "series": deduped,
        "status": str(status or "active").strip(),
    }
    errs = validate_tenant_data(data, tname)
    if errs:
        raise TenantError("租户档案字段非法：" + "；".join(errs))
    _write_tenant(path, data)
    return f"tenants/{tname}.json"


def format_list(rows: list) -> str:
    if not rows:
        return "（tenants/ 下没有租户档案）"
    lines = ["租户\t显示名\t状态\tseries"]
    for r in rows:
        lines.append("\t".join([
            str(r.get("tenant") or "—"),
            str(r.get("name") or "—"),
            str(r.get("status") or "—"),
            ",".join(str(x) for x in (r.get("series") or [])),
        ]))
    return "\n".join(lines)


def format_show(detail: dict) -> str:
    lines = [
        f"租户：{detail.get('tenant') or '—'}（{detail.get('schema') or '—'}）",
        f"显示名：{detail.get('name') or '—'}",
        f"状态：{detail.get('status') or '—'}",
        f"series：{','.join(str(x) for x in (detail.get('series') or [])) or '—'}",
    ]
    return "\n".join(lines)


def format_check(issues: list) -> str:
    if not issues:
        return "多租户检查通过（0 问题）"
    lines = [f"多租户检查未通过（{len(issues)} 个问题）："]
    for i in issues:
        lines.append(f"{i.get('level')} [{i.get('code')}] {i.get('message')}")
    return "\n".join(lines)